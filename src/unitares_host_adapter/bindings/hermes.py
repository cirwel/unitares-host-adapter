"""Hermes Agent binding.

Hermes plugin callbacks are synchronous: ``hermes_cli.plugins.invoke_hook`` calls
callbacks directly and does not await coroutine returns. This binding therefore
registers synchronous hook functions that drive the async ``UnitaresAdapter``
behind the scenes.

Default mode is deliberately light:

* ``pre_llm_call`` lazily onboards the current Hermes session.
* ``post_llm_call`` emits one turn-level check-in.
* per-tool gated, ambient, and outcome hooks are opt-in because they can create
  high-frequency governance traffic.

Usage in a Hermes plugin::

    # ~/.hermes/plugins/unitares/plugin.yaml
    # name: unitares
    # provides_hooks: [pre_llm_call, post_llm_call]

    # ~/.hermes/plugins/unitares/__init__.py
    from unitares_host_adapter.bindings.hermes import register as register_unitares

    def register(ctx):
        register_unitares(ctx)  # reads UNITARES_MCP_URL / UNITARES_BEARER from env
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import tempfile
import threading
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

from unitares_host_adapter.core import OnboardingInProgress, OwnershipRequired, UnitaresAdapter
from unitares_host_adapter.types import LocalConfigError, MissingServerURLError

_HOOK_TIMEOUT_SECONDS = 30.0
_HOOK_FAILURE_LIMIT = 3
_LINKS_MAX = 200
_TURN_PROVENANCE = {
    "harness_type": "hermes_plugin",
    "governance_mode": "automatic_turn_checkin",
    "tool_surface": "hermes_lifecycle_hook",
    "transport": "streamable_http",
    "verification_source": "hook_observation",
}
_LOGGER = logging.getLogger(__name__)


class SessionLinks:
    """Local map of Hermes session id -> the UNITARES agent UUID minted for it.

    Lets a compressed, resumed, or delegated Hermes session declare lineage to
    the identity its predecessor used. Only UUIDs are stored — never the
    ``client_session_id`` proof — so the file cannot be used to act as an
    identity. Bounded to the most recent ``_LINKS_MAX`` sessions, written
    atomically, and fail-open: a missing, corrupt, or unwritable file just
    means no lineage is declared.
    """

    def __init__(self, path: Optional[Path]) -> None:
        self._path = path
        self._data: Optional[dict[str, dict[str, Any]]] = None
        self._lock = threading.Lock()

    def _load(self) -> dict[str, dict[str, Any]]:
        if self._data is None:
            data: dict[str, dict[str, Any]] = {}
            try:
                if self._path is not None and self._path.is_file():
                    raw = json.loads(self._path.read_text(encoding="utf-8"))
                    if isinstance(raw, dict):
                        data = {
                            str(k): v
                            for k, v in raw.items()
                            if isinstance(v, dict) and isinstance(v.get("agent_uuid"), str)
                        }
            except Exception:
                data = {}
            self._data = data
        return self._data

    def get(self, session_id: str) -> Optional[str]:
        if not session_id:
            return None
        with self._lock:
            entry = self._load().get(session_id)
        return entry.get("agent_uuid") if entry else None

    def set(self, session_id: str, agent_uuid: Optional[str]) -> None:
        if not session_id or not agent_uuid:
            return
        with self._lock:
            data = self._load()
            data[session_id] = {"agent_uuid": agent_uuid, "t": int(time.time())}
            if len(data) > _LINKS_MAX:
                keep = sorted(data.items(), key=lambda kv: kv[1].get("t", 0))[-_LINKS_MAX:]
                data.clear()
                data.update(keep)
            if self._path is None:
                return
            try:
                self._path.parent.mkdir(parents=True, exist_ok=True)
                fd, tmp = tempfile.mkstemp(dir=str(self._path.parent), prefix=".links-")
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(data, fh)
                os.replace(tmp, self._path)
            except Exception:
                _LOGGER.debug("UNITARES Hermes session links not persisted", exc_info=True)


def _default_links_path() -> Optional[Path]:
    """``<HERMES_HOME>/plugin-data/unitares/sessions.json``; None outside Hermes."""
    try:
        from hermes_constants import get_hermes_home

        return Path(get_hermes_home()) / "plugin-data" / "unitares" / "sessions.json"
    except Exception:
        return None


def _default_session_lookup(session_id: str) -> Optional[dict[str, Any]]:
    """Return ``{"parent_session_id", "parent_end_reason"}`` from Hermes's session DB.

    Read-only; returns None when Hermes's state module or row is unavailable.
    """
    try:
        from hermes_state import SessionDB
    except Exception:
        return None
    db = None
    try:
        db = SessionDB(read_only=True)
        row = db.get_session(session_id) or {}
        parent = row.get("parent_session_id") or ""
        if not parent:
            return None
        parent_row = db.get_session(parent) or {}
        return {
            "parent_session_id": parent,
            "parent_end_reason": parent_row.get("end_reason") or "",
        }
    except Exception:
        return None
    finally:
        if db is not None:
            try:
                db.close()
            except Exception:
                pass


class _PerCallStreamableHTTPTransport:
    """Hermes-safe transport wrapper.

    The base StreamableHTTPTransport keeps an MCP session open across calls and
    must open/close its anyio task group from the same task. Hermes hooks are
    sync callbacks, so a naive ``asyncio.run`` per hook would reuse that session
    across different event loops/tasks. This wrapper opens a fresh MCP session
    for each governance call and closes it inside the same coroutine task.

    The UNITARES ``client_session_id`` still persists in ``UnitaresAdapter`` and
    is echoed into later calls, so governance attribution remains continuous
    even though the HTTP MCP transport session is per-call.
    """

    def __init__(
        self,
        mcp_url: str,
        *,
        bearer: Optional[str] = None,
        connect_timeout: float = 10.0,
        call_timeout: float = 30.0,
    ) -> None:
        self.mcp_url = mcp_url
        self._bearer = bearer
        self.connect_timeout = connect_timeout
        self.call_timeout = call_timeout

    @classmethod
    def from_env(cls) -> "_PerCallStreamableHTTPTransport":
        from unitares_host_adapter.transport import mcp_url_from_env
        import os

        return cls(
            mcp_url_from_env(),
            bearer=os.environ.get("UNITARES_BEARER"),
        )

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        from unitares_host_adapter.transport import StreamableHTTPTransport

        async with StreamableHTTPTransport(
            self.mcp_url,
            bearer=self._bearer,
            connect_timeout=self.connect_timeout,
            call_timeout=self.call_timeout,
        ) as transport:
            return await transport.call_tool(name, arguments)

    async def list_tools(self) -> set[str]:
        """Discover capabilities in the same bounded per-call transport lifecycle."""
        from unitares_host_adapter.transport import StreamableHTTPTransport

        async with StreamableHTTPTransport(
            self.mcp_url,
            bearer=self._bearer,
            connect_timeout=self.connect_timeout,
            call_timeout=self.call_timeout,
        ) as transport:
            return await transport.list_tools()


def _run(awaitable: Any) -> Any:
    """Resolve an awaitable from Hermes's synchronous hook surface.

    Always runs inside a helper thread with its own event loop bounded by both
    cooperative ``asyncio.wait_for`` cancellation and a wall-clock
    ``done.wait(timeout=_HOOK_TIMEOUT_SECONDS)``. That guarantees a stalled
    server, shielded transport cleanup, or blocking executor call cannot hold a
    Hermes turn past the hook timeout on either the direct or nested-loop path.
    """
    if not inspect_awaitable(awaitable):
        return awaitable

    timeout = _HOOK_TIMEOUT_SECONDS

    async def _bounded() -> Any:
        try:
            return await asyncio.wait_for(awaitable, timeout=timeout)
        except TimeoutError as exc:
            raise TimeoutError(
                f"UNITARES Hermes hook did not complete within {timeout:.0f}s"
            ) from exc

    outcome: dict[str, Any] = {}
    failure: dict[str, BaseException] = {}
    done = threading.Event()

    def _runner() -> None:
        try:
            outcome["value"] = asyncio.run(_bounded())
        except BaseException as exc:  # pragma: no cover - re-raised below
            failure["exc"] = exc
        finally:
            done.set()

    thread = threading.Thread(target=_runner, name="unitares-hermes-hook-await", daemon=True)
    thread.start()
    if not done.wait(timeout=timeout):
        raise TimeoutError(
            f"UNITARES Hermes hook did not complete within {timeout:.0f}s"
        )
    if "exc" in failure:
        raise failure["exc"]
    return outcome.get("value")


def inspect_awaitable(value: Any) -> bool:
    """Tiny indirection for tests/type clarity without importing inspect hot."""
    import inspect

    return inspect.isawaitable(value)


def _tool_success(kwargs: dict[str, Any]) -> bool:
    """Infer whether a Hermes post_tool_call result succeeded."""
    status = kwargs.get("status")
    if status is not None:
        return str(status) == "ok"

    result = kwargs.get("result")
    if isinstance(result, str):
        try:
            parsed = json.loads(result)
        except Exception:
            parsed = None
        if isinstance(parsed, dict):
            if parsed.get("error"):
                return False
            if parsed.get("success") is False:
                return False
    return True


def _turn_id(kwargs: dict[str, Any]) -> str:
    value = kwargs.get("turn_id")
    return value if isinstance(value, str) and value.strip() else ""


@dataclass
class _Turn:
    """One foreground turn. Tool hooks are ineligible until onboarding finishes."""

    turn_id: str
    started: float | None = None
    counts_complete: bool = True
    calls: int = 0
    errors: int = 0
    ms: float = 0.0

    def count(self, success: bool, duration: Any) -> None:
        self.calls += 1
        self.errors += int(not success)
        if isinstance(duration, (int, float)) and not isinstance(duration, bool) and duration >= 0:
            try:
                total = self.ms + duration
            except OverflowError:
                return
            if math.isfinite(total):
                self.ms = total

    def afferents(self) -> dict[str, float]:
        if self.started is None:
            return {}
        values: dict[str, float] = {"turn_wall_ms": round((time.monotonic() - self.started) * 1000)}
        if self.turn_id and self.counts_complete:
            values.update(turn_tool_calls=self.calls, turn_tool_errors=self.errors, turn_tool_ms=round(self.ms))
        return values


def register(
    ctx: Any,
    *,
    adapter: Optional[Any] = None,
    adapter_factory: Optional[Callable[[], Any]] = None,
    enable_gate: bool = False,
    enable_ambient: bool = False,
    enable_outcomes: bool = False,
    enable_turn_checkin: bool = True,
    session_links: Optional[SessionLinks] = None,
    session_lookup: Optional[Callable[[str], Optional[dict[str, Any]]]] = None,
) -> Any:
    """Register UNITARES governance hooks with a Hermes plugin context.

    Defaults restore the missing automatic behavior without flooding the server:
    one lazy onboard at the first Hermes turn, then one check-in per completed
    assistant turn. Per-tool gate/ambient/outcome modes are available but opt-in.

    Continuity: when a Hermes session descends from another (context
    compression, resume, delegated subagent), the new identity declares
    lineage to the predecessor's UNITARES UUID instead of starting unrelated.
    Tool hooks require the foreground session and turn IDs. By default,
    matched calls only contribute numeric observations to the turn check-in.
    """
    # Each registration owns its registry, even when two hosts use the same keys.
    _adapters: dict[str, Any] = {}
    creating: dict[str, object] = {}
    startup: dict[str, tuple[str, str]] = {}
    # Release can block. Drop callbacks during release, then wait for a new
    # turn before allowing the same label to create another adapter.
    retiring: set[str] = set()
    retired: set[str] = set()
    child_sessions: set[str] = set()
    ambiguous: set[str] = set()
    failure_counts: dict[str, int] = {}
    open_circuits: set[str] = set()
    adapter_lock = threading.Condition()
    starting: set[str] = set()
    links = session_links if session_links is not None else SessionLinks(_default_links_path())
    lookup = session_lookup or _default_session_lookup
    turns: dict[str, _Turn] = {}
    # After a hook timeout Hermes may skip starts but still send completions.
    # Suppress recent duplicates locally without treating a completion as a start.
    closed_turns: dict[str, deque[str]] = {}
    if adapter is not None:
        def factory() -> Any:
            return adapter
    else:
        factory = adapter_factory or _build_default_adapter

    def _remember_closed(session_id: str, turn_id: str) -> None:
        if turn_id:
            closed_turns.setdefault(session_id, deque(maxlen=32)).append(turn_id)

    def _session_key_locked(
        kwargs: dict[str, Any], *, tool: bool = False, terminal: bool = False, opening: bool = False,
    ) -> str:
        """Reject conflicting lifecycle evidence, including later unlabelled tools."""
        key = kwargs.get("session_id")
        if not isinstance(key, str) or not key.strip():
            return ""
        turn = turns.get(key)
        if (terminal or opening) and _turn_id(kwargs) in closed_turns.get(key, ()):
            return ""
        if terminal:
            # Discard stale events before interpreting their role hints.
            if turn and turn.turn_id != _turn_id(kwargs):
                return ""
        if tool:
            if not turn or not turn.turn_id or turn.turn_id != _turn_id(kwargs):
                return ""
        platform = kwargs.get("platform")
        candidate = _adapters.get(key)
        if isinstance(candidate, UnitaresAdapter):
            try:
                candidate._require_owner()
            except OwnershipRequired:
                return ""
        if tool and turn and turn.started is None:
            # The host can resume while a timed-out start hook is still
            # running. Partial observations must not look like a clean turn.
            turn.counts_complete = False
            return ""
        initial_platform, _ = startup.get(key, ("", ""))
        known_role = key in child_sessions or initial_platform == "subagent"
        if key == kwargs.get("parent_session_id") or (
            platform and (candidate is not None or initial_platform)
            and (platform == "subagent") != known_role
        ):
            if terminal and not turn:
                return ""  # An unmatched completion cannot retire the owner.
            # No caller, including the parent, can safely use this route.
            if isinstance(candidate, UnitaresAdapter):
                try:
                    candidate._retire(key, release=False)
                except OwnershipRequired:
                    return ""
            ambiguous.add(key)
            startup.pop(key, None)
            _adapters.pop(key, None)
            child_sessions.discard(key)
            turns.pop(key, None)
            closed_turns.pop(key, None)
        return "" if key in ambiguous else key

    def _run_guarded(
        session_id: str,
        operation: str,
        awaitable_factory: Callable[[], Any],
    ) -> tuple[bool, Any]:
        """Run fail-open and stop retrying after bounded consecutive failures."""
        with adapter_lock:
            if session_id in open_circuits:
                return False, None
        try:
            value = _run(awaitable_factory())
        except (OnboardingInProgress, OwnershipRequired):
            # A foreign dispatch must not open the owner's failure circuit.
            return False, None
        except (Exception, asyncio.CancelledError) as exc:
            with adapter_lock:
                count = failure_counts.get(session_id, 0) + 1
                failure_counts[session_id] = count
                if count >= _HOOK_FAILURE_LIMIT:
                    open_circuits.add(session_id)
            if count == 1 or count == _HOOK_FAILURE_LIMIT:
                # Only local-config advice (missing URL, refused Host) is logged
                # verbatim; its message is built locally. Other errors may carry
                # server text, so they are logged by type alone.
                reason = type(exc).__name__
                if isinstance(exc, LocalConfigError):
                    reason = f"{reason}: {exc}"
                _LOGGER.warning(
                    "UNITARES Hermes %s failed (%s); consecutive_failures=%d; circuit_open=%s",
                    operation,
                    reason,
                    count,
                    count >= _HOOK_FAILURE_LIMIT,
                )
            return False, None
        with adapter_lock:
            failure_counts.pop(session_id, None)
        return True, value

    def _new_adapter(session_id: str, is_child: bool, attempt: object) -> Any:
        candidate = factory()
        with adapter_lock:
            if creating.get(session_id) is not attempt or session_id in ambiguous:
                return None
            if isinstance(candidate, UnitaresAdapter):
                candidate._reserve_session(session_id, fresh=True)
            elif getattr(candidate, "session_id", None) is not None or any(
                candidate is active for active in _adapters.values()
            ):
                raise PermissionError("each Hermes session requires its own adapter")
            if is_child:
                child_sessions.add(session_id)
            retired.discard(session_id)
            _adapters[session_id] = candidate
        return candidate

    def _ensure_session(session_id: str, kwargs: dict[str, Any], *, opening: _Turn | None = None) -> Any:
        with adapter_lock:
            if not session_id or session_id in open_circuits:
                return None
            if session_id in retiring or session_id in creating or session_id in ambiguous:
                return None
            if turns.get(session_id) is not opening:
                return None  # Superseded or closed while the hook was pending.
            if opening is None and session_id in retired:
                return None
            initial_platform, initial_parent = startup.get(session_id, ("", ""))
            platform = str(kwargs.get("platform") or initial_platform or "hermes")
            adapter_for_session = _adapters.get(session_id)
            if adapter_for_session is None:
                attempt = creating[session_id] = object()
        if adapter_for_session is None:
            try:
                ok, adapter_for_session = _run_guarded(
                    session_id, "adapter_factory",
                    lambda: _new_adapter(session_id, platform == "subagent", attempt),
                )
            finally:
                with adapter_lock:
                    if creating.get(session_id) is attempt:
                        del creating[session_id]
            if not ok or adapter_for_session is None:
                return None
        current = getattr(adapter_for_session, "session_id", None)
        if current == session_id:
            return adapter_for_session
        hook_model = kwargs.get("model")
        model = (
            hook_model
            if isinstance(hook_model, str) and hook_model.strip()
            else "unknown-model"
        )
        purpose = f"hermes:{platform}:{model}"
        parent_uuid, spawn_reason, parent_session = _lineage_for(
            session_id, platform, kwargs.get("parent_session_id") or initial_parent
        )
        if spawn_reason == "compaction":
            # The host has ended this binding, even if Core omitted its UUID
            # or the next mint fails. Never retire a replacement by label.
            with adapter_lock:
                predecessor = _adapters.get(parent_session)
            if predecessor is not None:
                parent_uuid = getattr(predecessor, "agent_uuid", None)
                _retire(parent_session, expected_adapter=predecessor)
        lineage: dict[str, Any] = {}
        if parent_uuid and spawn_reason:
            lineage = {"parent_agent_id": parent_uuid, "spawn_reason": spawn_reason}

        def _onboard() -> Any:
            """Bind the hook-observed model before minting this session's identity."""
            if isinstance(adapter_for_session, UnitaresAdapter):
                # The core adapter reads its configured model during onboarding.
                # Hermes is the harness, not a model; absent evidence stays unknown.
                adapter_for_session._model_type = model
            return adapter_for_session.on_session_start(session_id, purpose=purpose, **lineage)

        ok, _ = _run_guarded(
            session_id,
            "onboard",
            _onboard,
        )
        if not ok:
            return None
        links.set(session_id, getattr(adapter_for_session, "agent_uuid", None))
        return adapter_for_session

    def _lineage_for(
        session_id: str, platform: str, parent_hint: Any
    ) -> tuple[Optional[str], Optional[str], str]:
        """(parent UUID, spawn_reason, parent Hermes session) for a new identity."""
        try:
            info = lookup(session_id) or {}
        except Exception:
            info = {}
        parent_session = str(info.get("parent_session_id") or parent_hint or "")
        if parent_session and parent_session != session_id:
            parent_uuid = links.get(parent_session)
            if platform == "subagent":
                return parent_uuid, "subagent", parent_session
            if info.get("parent_end_reason") == "compression":
                return parent_uuid, "compaction", parent_session
            return parent_uuid, "explicit", parent_session
        # Same Hermes session starting a new identity after it was finalized in
        # this or an earlier process (for example /resume): a successor.
        own_uuid = links.get(session_id)
        if own_uuid:
            return own_uuid, "explicit", session_id
        return None, None, ""

    def _retire(session_id: str, *, expected_adapter: Any = None) -> None:
        """Release presence and drop the adapter for a Hermes session; never raises."""
        with adapter_lock:
            if session_id in retiring or session_id in ambiguous:
                return
            adapter_for_session = _adapters.get(session_id)
            if expected_adapter is not None and adapter_for_session is not expected_adapter:
                return
            pending_release = None
            if isinstance(adapter_for_session, UnitaresAdapter):
                try:
                    pending_release = adapter_for_session._retire(session_id, release=True)
                except OwnershipRequired:
                    return  # Keep the real owner's registry entry intact.
            retiring.add(session_id)
            creating.pop(session_id, None)
            startup.pop(session_id, None)
            _adapters.pop(session_id, None)
            child_sessions.discard(session_id)
            turns.pop(session_id, None)
            closed_turns.pop(session_id, None)
        try:
            if isinstance(adapter_for_session, UnitaresAdapter):
                if pending_release is not None:
                    _run(pending_release)
            elif adapter_for_session is not None:
                release = getattr(adapter_for_session, "release_presence", None)
                try:
                    if release is not None:
                        _run(release())
                finally:
                    _run(adapter_for_session.on_session_end(session_id))
        except (Exception, asyncio.CancelledError) as exc:
            _LOGGER.warning(
                "UNITARES Hermes session finalization failed (%s); continuing fail-open",
                type(exc).__name__,
            )
        finally:
            with adapter_lock:
                failure_counts.pop(session_id, None)
                open_circuits.discard(session_id)
                retired.add(session_id)
                retiring.remove(session_id)

    def pre_llm_call(**kwargs: Any) -> None:
        turn = _Turn(_turn_id(kwargs))
        with adapter_lock:
            session_id = _session_key_locked(kwargs, opening=True)
            if not session_id or session_id in retiring:
                return
            current = turns.get(session_id)
            if current and current.turn_id == turn.turn_id:
                if session_id in starting or (turn.turn_id and current.started is not None):
                    return  # Repeated start for the same foreground turn.
                turn.counts_complete = current.counts_complete
            elif current:
                _remember_closed(session_id, current.turn_id)
            # Replace even on missing IDs or failed onboarding. Hermes can
            # abandon a timed-out hook while its worker is still running.
            turns[session_id] = turn
            # A previous hook worker may still be creating the session. Wait
            # without holding the registry lock, then recheck this caller.
            if session_id in starting:
                ready = adapter_lock.wait_for(lambda: session_id not in starting, _HOOK_TIMEOUT_SECONDS)
                if not ready or turns.get(session_id) is not turn or not _session_key_locked(kwargs):
                    return
            starting.add(session_id)
        try:
            active = _ensure_session(session_id, kwargs, opening=turn)
            with adapter_lock:
                if turns.get(session_id) is turn and active is not None and _adapters.get(session_id) is active:
                    turn.started = time.monotonic()
        finally:
            with adapter_lock:
                starting.remove(session_id)
                adapter_lock.notify_all()

    def on_session_end(**kwargs: Any) -> None:
        """Hermes also ends interrupted turns here, without post_llm_call."""
        with adapter_lock:
            key = kwargs.get("session_id")
            if not isinstance(key, str) or key not in turns:
                return
            session_id = _session_key_locked(kwargs, terminal=True)
            if session_id:
                _remember_closed(session_id, turns.pop(session_id).turn_id)

    def post_llm_call(**kwargs: Any) -> None:
        with adapter_lock:
            session_id = _session_key_locked(kwargs, terminal=True)
            if not session_id:
                return
            if session_id in retired or session_id in retiring:
                return
            turn = turns.pop(session_id, None)
            _remember_closed(session_id, _turn_id(kwargs))
            adapter_for_session = _adapters.get(session_id)
            if getattr(adapter_for_session, "session_id", None) != session_id:
                adapter_for_session = None
        # A legacy host or a session rotated mid-turn may supply only a
        # completion. Preserve its check-in without opening a tool route.
        if adapter_for_session is None:
            adapter_for_session = _ensure_session(session_id, kwargs)
        if adapter_for_session is None or not enable_turn_checkin:
            return
        afferents = turn.afferents() if turn else {}
        _run_guarded(
            session_id,
            "turn_checkin",
            lambda: adapter_for_session.checkin(
                "Hermes assistant turn completed",
                response_mode="minimal",
                complexity=0.2,
                epistemic_class="substrate_interpretation",
                provenance_context=dict(_TURN_PROVENANCE),
                afferents=afferents,
            ),
        )
        return None

    def _tool_adapter(kwargs: dict[str, Any], *, success: bool | None = None) -> Any:
        # Background reviews share the session but never open a foreground
        # turn. A tool callback cannot create a binding or select by task ID.
        with adapter_lock:
            session_id = _session_key_locked(kwargs, tool=True)
            if not session_id:
                return None
            if success is not None:
                turns[session_id].count(success, kwargs.get("duration_ms"))
            return _adapters.get(session_id)

    def pre_tool_call(**kwargs: Any) -> Optional[dict[str, str]]:
        if not enable_gate:
            return None
        adapter_for_session = _tool_adapter(kwargs)
        if adapter_for_session is None:
            return None
        tool_name = kwargs.get("tool_name", "")
        args = kwargs.get("args", {}) or {}
        ok, directive = _run_guarded(
            kwargs["session_id"],
            "tool_gate",
            lambda: adapter_for_session.gate(tool_name, args),
        )
        if not ok:
            return None
        return directive.as_dict() if directive else None

    def post_tool_call(**kwargs: Any) -> None:
        try:
            success = _tool_success(kwargs)
            adapter_for_session = _tool_adapter(kwargs, success=success)
        except Exception:
            return  # Malformed host telemetry must not interrupt a tool call.
        if not enable_outcomes or adapter_for_session is None:
            return None
        tool_name = kwargs.get("tool_name", "")
        details = {
            "status": kwargs.get("status") or ("ok" if success else "error"),
            "error_type": kwargs.get("error_type") or "",
            "governance_mode": "automatic_tool_outcome",
            "harness": "hermes_plugin",
            "verification_source": "hook_observation",
        }
        _run_guarded(
            kwargs["session_id"],
            "tool_outcome",
            lambda: adapter_for_session.outcome_event(
                tool_name, success=success, details=details
            ),
        )
        return None

    def transform_tool_result(**kwargs: Any) -> Any:
        if not enable_ambient:
            return kwargs.get("result")
        adapter_for_session = _tool_adapter(kwargs)
        if adapter_for_session is None:
            return kwargs.get("result")
        tool_name = kwargs.get("tool_name", "")
        args = kwargs.get("args", {}) or {}
        result = kwargs.get("result")
        ok, annotated = _run_guarded(
            kwargs["session_id"],
            "tool_annotation",
            lambda: adapter_for_session.annotate(tool_name, args, result),
        )
        if not ok:
            return result
        return annotated.render() if annotated.annotation else result

    def on_session_start(**kwargs: Any) -> None:
        # Startup may precede the session row. Retain only routing hints and
        # defer minting until a turn, when the host can supply full lineage.
        with adapter_lock:
            session_id = _session_key_locked(kwargs)
            if session_id and session_id not in _adapters and session_id not in retiring:
                platform, parent = startup.get(session_id, ("", ""))
                startup[session_id] = (
                    str(kwargs.get("platform") or platform),
                    str(kwargs.get("parent_session_id") or parent),
                )

    def _close_session(**kwargs: Any) -> None:
        with adapter_lock:
            session_id = _session_key_locked(kwargs)
        if not session_id:
            return None
        _retire(session_id)
        return None

    ctx.register_hook("pre_llm_call", pre_llm_call)
    ctx.register_hook("post_llm_call", post_llm_call)
    if enable_gate:
        ctx.register_hook("pre_tool_call", pre_tool_call)
    if enable_turn_checkin or enable_outcomes:
        ctx.register_hook("post_tool_call", post_tool_call)
    if enable_ambient:
        ctx.register_hook("transform_tool_result", transform_tool_result)
    ctx.register_hook("on_session_start", on_session_start)
    ctx.register_hook("on_session_end", on_session_end)
    ctx.register_hook("on_session_finalize", _close_session)
    ctx.register_hook("on_session_reset", _close_session)

    return adapter


def _build_default_adapter() -> UnitaresAdapter:
    """Construct an adapter wired to the Hermes-safe per-call transport."""
    return UnitaresAdapter.for_exclusive_owner(
        _PerCallStreamableHTTPTransport.from_env(),
        agent_label="Hermes Agent",
        model_type="unknown-model",
    )


def build_adapter(mcp_url: str, *, bearer: Optional[str] = None) -> UnitaresAdapter:
    """Construct an adapter for an explicit server URL, with no default.

    Like ``_build_default_adapter``, this has no fallback server: a caller that
    has no configured server gets an error instead of sending governance
    traffic to a server it did not choose.
    """
    url = (mcp_url or "").strip()
    if not url:
        raise ValueError("a UNITARES MCP URL is required")
    return UnitaresAdapter.for_exclusive_owner(
        _PerCallStreamableHTTPTransport(url, bearer=bearer or None),
        agent_label="Hermes Agent",
        model_type="unknown-model",
    )
