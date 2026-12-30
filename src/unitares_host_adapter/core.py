"""UnitaresAdapter — the core client that maps UNITARES MCP tools onto three delivery modes."""

from __future__ import annotations

import inspect
import logging
import os
import re
import threading
from collections.abc import Awaitable, Callable
from typing import Any, Optional, Protocol, Self

from unitares_host_adapter.types import (
    AnnotatedResult,
    BlockDirective,
    CheckpointRecorded,
    ResponseMode,
    Verdict,
)

_LOGGER = logging.getLogger(__name__)


class MCPTransport(Protocol):
    """Minimal transport surface the adapter needs. The real implementation wraps mcp.ClientSession."""

    async def list_tools(self) -> set[str]: ...

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]: ...


REQUIRED_LIFECYCLE_TOOLS = frozenset({"sync_state"})
# Onboarding entry points in preference order. ``start_session`` is the
# workflow alias of ``onboard`` with the same arguments. A server may list
# either name in tools/list; ``onboard`` is used when listed, otherwise
# ``start_session``.
ONBOARD_TOOLS = ("onboard", "start_session")


class OnboardingInProgress(ValueError):
    """Another caller owns an in-flight onboarding attempt, not a failure."""


class OwnershipRequired(PermissionError):
    """The host has not established a live, exclusive caller for this operation."""


class UnitaresAdapter:
    """Adapter that exposes UNITARES governance as three delivery modes.

    Use one instance per live owner. On shared hosts, ``owns_execution`` must
    synchronously verify that this dispatch belongs to that exact owner.
    Without a trusted check, governance calls are disabled by default.

    For host-specific wiring, import from unitares_host_adapter.bindings.<host>.
    """

    def __init__(
        self,
        transport: MCPTransport,
        *,
        agent_label: Optional[str] = None,
        model_type: str = "host-adapter",
        owns_execution: Callable[[], bool] | None = None,
    ) -> None:
        self._transport = transport
        self._owns_execution = owns_execution
        self._owner_pid = os.getpid()
        self._closed = False
        self._owner_session: str | None = None
        self._agent_label = agent_label
        self._model_type = model_type
        self._session_id: Optional[str] = None
        # The host session labels this lifetime. Only Core issues the proof.
        self._client_session_id: Optional[str] = None
        self._agent_uuid: Optional[str] = None
        # A returned but unusable response may follow a successful mint. Do not
        # silently repeat force_new on the same adapter and create more identities.
        self._onboard_unconfirmed = False
        self._onboard_in_progress = False
        self._onboard_lock = threading.Lock()
        self._release_unsupported = False
        self._available_tools: Optional[set[str]] = None
        self._unassessed_disclosed: set[str] = set()

    @classmethod
    def for_exclusive_owner(
        cls,
        transport: MCPTransport,
        *,
        agent_label: str | None = None,
        model_type: str = "host-adapter",
    ) -> Self:
        """Only for a private host channel dedicated to one live owner.

        The host must prevent other actors from invoking this adapter. A
        worker, connection or conversation ID alone gives no such guarantee.
        """
        return cls(
            transport, agent_label=agent_label, model_type=model_type,
            owns_execution=lambda: True,
        )

    def _require_owner(self) -> None:
        if self._closed:
            raise OwnershipRequired("UNITARES owner ended")
        self._require_dispatch()

    def _require_dispatch(self) -> None:
        if os.getpid() != self._owner_pid or self._owns_execution is None:
            raise OwnershipRequired("UNITARES requires a verified live host owner")
        try:
            allowed = self._owns_execution()
        except Exception:
            raise OwnershipRequired("UNITARES ownership check failed") from None
        if allowed is not True:
            if inspect.iscoroutine(allowed):
                allowed.close()
            raise OwnershipRequired("UNITARES ownership not confirmed")

    @property
    def session_id(self) -> Optional[str]:
        return self._session_id

    @property
    def client_session_id(self) -> Optional[str]:
        try:
            self._require_owner()
        except OwnershipRequired:
            return None
        return self._client_session_id

    @property
    def agent_uuid(self) -> Optional[str]:
        """UUID of the identity minted by the last ``on_session_start``, if reported."""
        return self._agent_uuid

    def _reserve_session(self, session_id: str, *, fresh: bool) -> None:
        """Claim a lifetime before a host publishes this instance in its registry.

        Separate host registrations have different locks and may reuse labels.
        Only the winning registration may drive onboarding, including retries.
        """
        self._require_owner()
        if not isinstance(session_id, str) or not session_id.strip():
            raise OwnershipRequired("UNITARES requires a host session")
        with self._onboard_lock:
            if self._closed:
                raise OwnershipRequired("UNITARES owner ended")
            if self._owner_session is not None and (fresh or self._owner_session != session_id):
                raise OwnershipRequired("a different session requires a separate adapter")
            self._owner_session = session_id

    async def on_session_start(
        self,
        session_id: str,
        *,
        purpose: str = "",
        parent_agent_id: Optional[str] = None,
        spawn_reason: Optional[str] = None,
        **_: Any,
    ) -> None:
        """Mint governance identity for a new host session. Host-agnostic lifecycle entry point.

        ``parent_agent_id`` + ``spawn_reason`` declare lineage to a predecessor
        identity (for example ``"compaction"`` when the host compressed its
        context into a new session). The server records the declaration as
        provisional lineage; it never transfers proof, so this is not a resume.
        A dispatched mint without a valid proof remains unconfirmed: this
        adapter will not automatically retry it, because the server may have
        created an identity even if the response was lost. Bindings retain
        their existing fail-open behavior; a new adapter starts a new attempt.
        """
        self._reserve_session(session_id, fresh=False)
        await self._ensure_tools(REQUIRED_LIFECYCLE_TOOLS)
        arguments: dict[str, Any] = {
            "name": self._agent_label or f"host-session:{session_id}",
            "model_type": self._model_type,
            "client_hint": purpose or f"host-session:{session_id}",
            "force_new": True,
        }
        if parent_agent_id and spawn_reason:
            arguments["parent_agent_id"] = parent_agent_id
            arguments["spawn_reason"] = spawn_reason
        onboard_tool = self._onboard_tool()
        # Discovery can yield to another caller (or run on another event loop).
        # Atomically recheck and reserve the mint only after discovery succeeds.
        self._require_owner()
        with self._onboard_lock:
            if self._closed:
                raise OwnershipRequired("UNITARES owner ended")
            if self._onboard_in_progress:
                raise OnboardingInProgress("UNITARES onboarding is in progress")
            if self._onboard_unconfirmed:
                raise ValueError("UNITARES onboarding response was not confirmed")
            if self._session_id == session_id and self._client_session_id:
                return
            # A timeout or disconnect can hide a successful force_new mint.
            self._onboard_unconfirmed = True
            self._onboard_in_progress = True
        try:
            raw = await self._transport.call_tool(onboard_tool, arguments)
            nested = raw.get("raw_governance") if isinstance(raw, dict) else None
            envelopes = (raw, nested) if isinstance(nested, dict) else (raw,)
            proof = _find(raw, "client_session_id")
            if (
                not isinstance(raw, dict)
                or any(
                    item.get("success") is False or "error" in item or item.get("refused") is True
                    for item in envelopes if isinstance(item, dict)
                )
                or not isinstance(proof, str)
                or not proof.strip()
            ):
                raise ValueError("UNITARES onboarding response was not confirmed")
            agent_uuid = _find(raw, "agent_uuid")
            self._require_owner()
            with self._onboard_lock:
                if self._closed:
                    raise OwnershipRequired("UNITARES owner ended during onboarding")
                self._session_id = session_id
                self._client_session_id = proof
                self._agent_uuid = agent_uuid if isinstance(agent_uuid, str) and agent_uuid.strip() else None
                self._onboard_unconfirmed = False
        finally:
            # Cancellation after dispatch is ambiguous too: clear only the
            # contention marker, never the unconfirmed-mint protection.
            with self._onboard_lock:
                self._onboard_in_progress = False

    async def on_session_end(self, session_id: str, **_: Any) -> None:
        """Retire this adapter permanently, including any outstanding mint."""
        self._retire(session_id, release=False)

    def _retire(self, session_id: str, *, release: bool) -> Awaitable[bool] | None:
        """Validate and detach synchronously. Only a fixed presence release may follow."""
        self._require_owner()
        with self._onboard_lock:
            if self._closed or (self._owner_session is not None and self._owner_session != session_id):
                raise OwnershipRequired("cannot end another host session")
            proof = self._client_session_id
            self._closed = True
            self._session_id = self._client_session_id = self._agent_uuid = None
        if release and proof and not self._release_unsupported:
            return self._send_release(proof)
        return None

    async def release_presence(self) -> bool:
        """Tell the server this identity's process has exited; ``True`` when released.

        ``agent(action="release_presence")`` exists only on newer servers, and
        actions are not listed in tools/list, so this is best effort: any
        refusal or error marks it unsupported for this adapter and returns
        ``False`` without raising. It is never retried.
        """
        if self._release_unsupported or not self.client_session_id:
            return False
        return await self._send_release()

    async def _send_release(self, retiring_proof: str | None = None) -> bool:
        try:
            if self._available_tools is None:
                self._available_tools = await self._transport.list_tools()
            available = self._available_tools
            if "agent" in available:
                tool = "agent"
                arguments: dict[str, Any] = {"action": "release_presence"}
            elif "use_tool" in available:
                tool = "use_tool"
                arguments = {"tool_name": "agent", "arguments": {"action": "release_presence"}}
            else:
                self._release_unsupported = True
                return False
            if retiring_proof is None:
                self._bind(arguments)
            else:
                self._require_dispatch()
                arguments["client_session_id"] = retiring_proof
            raw = await self._transport.call_tool(tool, arguments)
        except OwnershipRequired:
            return False
        except Exception:
            self._release_unsupported = True
            return False
        released = isinstance(raw, dict) and raw.get("released") is True
        if not released:
            self._release_unsupported = True
        return released

    def _bind(self, arguments: dict[str, Any]) -> dict[str, Any]:
        """Recheck dispatch after discovery, immediately before transport handoff."""
        self._require_owner()
        with self._onboard_lock:
            if self._closed or self._onboard_unconfirmed or "client_session_id" in arguments:
                raise OwnershipRequired("UNITARES binding unavailable")
            if self._client_session_id:
                arguments["client_session_id"] = self._client_session_id
            elif self._owner_session is not None:
                raise OwnershipRequired("UNITARES onboarding incomplete")
        return arguments

    async def _ensure_tools(self, required: set[str] | frozenset[str]) -> None:
        """Fail before a write when the server omits required public tool names."""
        self._require_owner()
        if self._available_tools is None:
            self._available_tools = await self._transport.list_tools()
        missing = sorted(set(required) - self._available_tools)
        if missing:
            raise RuntimeError(
                "UNITARES MCP public tool contract is incompatible; missing: "
                + ", ".join(missing)
            )

    def _onboard_tool(self) -> str:
        """The advertised onboarding tool; call after ``_ensure_tools`` loaded the list."""
        available = self._available_tools or set()
        for name in ONBOARD_TOOLS:
            if name in available:
                return name
        raise RuntimeError(
            "UNITARES MCP public tool contract is incompatible; missing: "
            + " or ".join(ONBOARD_TOOLS)
        )

    async def checkin(
        self,
        purpose: str,
        *,
        response_mode: ResponseMode = "auto",
        confidence: Optional[float] = None,
        complexity: float = 0.3,
        epistemic_class: Optional[str] = None,
        provenance_context: Optional[dict[str, Any]] = None,
        afferents: Optional[dict[str, float]] = None,
    ) -> Verdict | CheckpointRecorded:
        """Mode 1: Explicit delivery. Agent initiates a check-in.

        Returns ``CheckpointRecorded`` instead of a ``Verdict`` when the server
        runs without an assessor: the check-in is on record, and nothing
        decided whether the work should proceed.

        ``afferents`` are numeric host measurements sent as
        ``sensor_data.afferents``; the server records them as measurement-only
        telemetry. Non-numeric values are dropped here, so text cannot ride
        along.
        """
        await self._ensure_tools({"sync_state"})
        arguments: dict[str, Any] = {
            "response_text": purpose,
            "complexity": complexity,
            **_mode_args(response_mode),
        }
        numeric = _numeric_afferents(afferents)
        if numeric:
            arguments["sensor_data"] = {
                "afferents": {"values": numeric, "provenance": dict(_AFFERENT_PROVENANCE)}
            }
        if confidence is not None:
            arguments["confidence"] = confidence
        if epistemic_class is not None:
            arguments["epistemic_class"] = epistemic_class
        safe_provenance = _redact_sensitive(provenance_context or {})
        if not isinstance(safe_provenance, dict):
            safe_provenance = {}
        safe_provenance["public_operation"] = "sync_state"
        arguments["provenance_context"] = safe_provenance
        raw = await self._transport.call_tool("sync_state", self._bind(arguments))
        return self._recorded_from_raw(raw) or self._verdict_from_raw(raw)

    async def gate(
        self,
        tool_name: str,
        args: dict[str, Any],
    ) -> Optional[BlockDirective]:
        """Mode 3: Gated delivery. Return a BlockDirective to block the tool call, or None to allow.

        Intended for host pre_tool_call hooks. The caller converts the returned
        BlockDirective to the host's native block shape (e.g. as_dict() for Hermes).

        NOTE: this issues a real check-in (process_agent_update) per gated call,
        because the proceed/pause verdict is only produced by that tool — the
        read-only get_governance_metrics returns EISV/risk but no verdict. The
        tool context is folded into response_text (the server has no
        tool_context parameter). Low complexity keeps these synthetic check-ins
        from inflating the agent's state.

        A server without an assessor records the call but decides nothing, so
        the call is allowed and a warning says the gate has no effect there.
        """
        await self._ensure_tools({"sync_state"})
        raw = await self._transport.call_tool(
            "sync_state",
            self._bind({
                "response_text": f"gate:{tool_name} args={_preview(args)}",
                "complexity": 0.1,
                "response_mode": "minimal",
            }),
        )
        recorded = self._recorded_from_raw(raw)
        if recorded is not None:
            self.disclose_unassessed(
                "tool gate", "every tool call is allowed", is_replay=recorded.is_replay
            )
            return None
        verdict = self._verdict_from_raw(raw)
        if verdict.blocks:
            return BlockDirective(
                message=verdict.message or f"UNITARES governance {verdict.action}ed this call."
            )
        return None

    async def annotate(
        self,
        tool_name: str,
        args: dict[str, Any],
        result: Any,
        *,
        response_mode: ResponseMode = "lite",
    ) -> AnnotatedResult:
        """Mode 2: Ambient delivery. Annotate a tool result with proprioceptive state.

        Like gate(), this issues a low-complexity check-in (the only verdict
        source) with the tool context folded into response_text.
        """
        await self._ensure_tools({"sync_state"})
        raw = await self._transport.call_tool(
            "sync_state",
            self._bind({
                "response_text": f"ambient:{tool_name} args={_preview(args)}",
                "complexity": 0.1,
                **_mode_args(response_mode),
            }),
        )
        recorded = self._recorded_from_raw(raw)
        if recorded is not None:
            self.disclose_unassessed(
                "ambient mode", "tool results are not annotated", is_replay=recorded.is_replay
            )
            return AnnotatedResult(result=result, annotation="")
        verdict = self._verdict_from_raw(raw)
        annotation = _format_ambient(verdict)
        return AnnotatedResult(result=result, annotation=annotation)

    async def outcome_event(
        self,
        tool_name: str,
        *,
        success: bool,
        details: dict[str, Any] | None = None,
        prediction_id: str | None = None,
    ) -> None:
        """Feed calibration ground truth after a tool call completes.

        The server keys outcomes on a required ``outcome_type`` enum, not a
        success bool. A generic per-tool result maps to task_completed /
        task_failed; the tool name and any caller metadata go in ``detail``
        """
        await self._ensure_tools({"record_result"})
        detail = _redact_sensitive(details or {})
        if not isinstance(detail, dict):
            detail = {}
        # Host-observed identity and public operation are authoritative; caller
        # metadata cannot relabel the evidence source.
        detail["tool_name"] = tool_name
        detail["public_operation"] = "record_result"
        arguments: dict[str, Any] = {
            "outcome_type": "task_completed" if success else "task_failed",
            "detail": detail,
            "verification_source": "agent_reported_tool_result",
        }
        if prediction_id:
            arguments["prediction_id"] = prediction_id
        await self._transport.call_tool(
            "record_result",
            self._bind(arguments),
        )

    def disclose_unassessed(
        self, feature: str, effect: str, *, is_replay: bool = False
    ) -> None:
        """Warn, once per feature and cause, that no policy decision was supplied.

        Without it, a gate that never blocks looks the same as one that
        approved every call. Replay and no-assessor disclosures are tracked
        separately so a replayed check-in does not mislabel an assessed server
        or silence a later no-assessor warning.
        """
        cause = "replay" if is_replay else "unassessed"
        key = f"{cause}:{feature}"
        if key in self._unassessed_disclosed:
            return
        self._unassessed_disclosed.add(key)
        if is_replay:
            _LOGGER.warning(
                "UNITARES %s had no new assessment: this check-in replayed a "
                "prior accepted checkpoint, so %s.",
                feature,
                effect,
            )
            return
        _LOGGER.warning(
            "UNITARES %s has no effect: this server records check-ins without "
            "assessing them, so %s.",
            feature,
            effect,
        )

    @staticmethod
    def _has_policy_signal(raw: dict[str, Any]) -> bool:
        """True when a reply carries an explicit policy action or typed pause."""
        if raw.get("error_code") == "AGENT_PAUSED" or raw.get("refused") is True:
            return True
        nested = raw.get("raw_governance")
        if isinstance(nested, dict) and UnitaresAdapter._has_policy_signal(nested):
            return True
        summary = raw.get("action_summary")
        if isinstance(summary, dict) and summary.get("action"):
            return True
        state = raw.get("state_summary")
        if isinstance(state, dict) and state.get("action"):
            return True
        source = raw
        decision = source.get("decision")
        if isinstance(decision, dict) and decision.get("action"):
            return True
        verdict = source.get("verdict")
        if isinstance(verdict, str) and verdict.strip():
            return True
        if isinstance(verdict, dict) and (
            verdict.get("decision_action") or verdict.get("action") or verdict.get("value")
        ):
            return True
        return bool(source.get("action"))

    @classmethod
    def _recorded_from_raw(cls, raw: dict[str, Any]) -> Optional[CheckpointRecorded]:
        """The receipt for an accepted check-in with no new assessment, else ``None``.

        Only an accepted checkpoint from a no-assessor server
        (``assessor: "none"``) or an explicit accepted idempotent replay
        (``checkpoint.idempotent_replay: True``) counts, and only when the
        reply carries no policy action or typed ``AGENT_PAUSED`` refusal. Any
        other reply without a policy action stays an error so broken or
        unconfirmed assessments are never mistaken for approval.
        """
        checkpoint = raw.get("checkpoint")
        if any(item.get("success") is False or "error" in item
               for item in _governance_envelopes(raw)):
            return None
        if (
            raw.get("success") is True
            and "error" not in raw
            and not cls._has_policy_signal(raw)
            and isinstance(checkpoint, dict)
            and checkpoint.get("status") == "accepted"
            and (
                raw.get("assessor") == "none"
                or checkpoint.get("idempotent_replay") is True
            )
        ):
            return CheckpointRecorded(checkpoint=checkpoint, raw=raw)
        return None

    @staticmethod
    def _verdict_from_raw(raw: dict[str, Any]) -> Verdict:
        # Friendly aliases put the final policy decision in action_summary.
        # Its action outranks advisory verdicts, including cold-start pauses
        # deferred by policy. Older servers return canonical payloads instead.
        # Once paused, the server refuses new check-ins before producing a
        # decision envelope. This typed policy refusal is not a network error.
        envelopes = _governance_envelopes(raw)
        if any(item.get("success") is False or "error" in item for item in envelopes):
            # With inconsistent error envelopes, no approval is trustworthy.
            # Honor the most restrictive explicit action in any supported
            # field; absent a block, preserve the binding's fail-open error.
            block = _blocking_error_verdict(raw, envelopes)
            if block is not None:
                return block
            raise ValueError("UNITARES response contains no supported policy action")
        for item in envelopes:
            if item.get("error_code") == "AGENT_PAUSED":
                return Verdict(action="pause", message=item.get("error") or "Agent is paused", raw=raw)
        if any(item.get("refused") is True for item in envelopes):
            return Verdict(action="reject", message="UNITARES refused this request", raw=raw)
        source = raw
        summary = raw.get("action_summary")
        summary = summary if isinstance(summary, dict) else {}
        state = raw.get("state_summary")
        state = state if isinstance(state, dict) else {}
        action = summary.get("action") or state.get("action")
        sub_action = summary.get("sub_action") or state.get("sub_action")
        message = (
            summary.get("reason")
            or raw.get("reason")
            or raw.get("next_action")
            or raw.get("recovery_hint")
            or ""
        )
        margin = state.get("margin") or raw.get("margin")
        if not action:
            nested = raw.get("raw_governance")
            root_policy = {key: value for key, value in raw.items() if key != "raw_governance"}
            if not UnitaresAdapter._has_policy_signal(root_policy) and isinstance(nested, dict):
                # Parse the nested envelope using the same precedence rules.
                nested_verdict = UnitaresAdapter._verdict_from_raw(nested)
                return Verdict(
                    action=nested_verdict.action, message=nested_verdict.message,
                    margin=nested_verdict.margin, raw=raw,
                )
            decision = source.get("decision")
            decision = decision if isinstance(decision, dict) else {}
            verdict = source.get("verdict")
            verdict_obj = verdict if isinstance(verdict, dict) else {}
            action = (
                decision.get("action")
                or verdict_obj.get("decision_action")
                or source.get("action")
                or verdict_obj.get("action")
                or verdict_obj.get("value")
                or (verdict if isinstance(verdict, str) else None)
            )
            sub_action = decision.get("sub_action") or source.get("sub_action")
            message = (
                decision.get("reason")
                or verdict_obj.get("meaning")
                or verdict_obj.get("next_action")
                or source.get("guidance")
                or source.get("message")
                or source.get("reason")
                or source.get("recovery_hint")
                or message
            )
            margin = margin or decision.get("margin") or source.get("margin") or verdict_obj.get("margin")

        aliases = {
            "approve": "proceed", "continue": "proceed", "healthy": "proceed",
            "ok": "proceed", "safe": "proceed", "resumed": "proceed",
            "not_paused": "proceed", "caution": "guide", "block": "pause",
            "high-risk": "pause", "stop": "pause",
        }
        action = str(action).strip().lower() if action is not None else ""
        action = aliases.get(action, action)
        if action == "proceed" and sub_action == "guide":
            action = "guide"
        if action not in {"proceed", "guide", "pause", "reject"}:
            # Bindings already handle errors fail-open. Do not manufacture a
            # successful governance decision from an unrecognized response.
            raise ValueError("UNITARES response contains no supported policy action")
        if not message and action != "proceed":
            caveat = raw.get("verdict_caveat")
            if isinstance(caveat, str) and caveat:
                message = caveat
        return Verdict(
            action=action,  # type: ignore[arg-type]
            message=message,
            margin=margin,
            raw=raw,
        )


def _governance_envelopes(raw: dict[str, Any]) -> list[dict[str, Any]]:
    """Return the root and nested governance envelopes in order."""
    result = []
    current: Any = raw
    while isinstance(current, dict) and all(current is not item for item in result):
        result.append(current)
        current = current.get("raw_governance")
    return result


def _blocking_error_verdict(
    raw: dict[str, Any], envelopes: list[dict[str, Any]]
) -> Optional[Verdict]:
    """In an error, rank explicit reject above pause across supported fields."""
    best: Optional[Verdict] = None
    for item in envelopes:
        candidates: list[tuple[Any, Any]] = []
        if item.get("refused") is True:
            candidates.append(("reject", "UNITARES refused this request"))
        if item.get("error_code") == "AGENT_PAUSED":
            candidates.append(("pause", item.get("error") or "Agent is paused"))
        for key in ("action_summary", "state_summary", "decision", "verdict"):
            part = item.get(key)
            if isinstance(part, dict):
                reason = part.get("reason") or part.get("meaning") or part.get("next_action")
                fields = ("decision_action", "action", "value") if key == "verdict" else ("action",)
                candidates.extend((part.get(field), reason)
                                  for field in fields)
            elif key == "verdict":
                candidates.append((part, None))
        candidates.append((item.get("action"), None))
        for candidate, reason in candidates:
            action = candidate.strip().lower() if isinstance(candidate, str) else ""
            if action in {"block", "high-risk", "stop"}:
                action = "pause"
            if action not in {"pause", "reject"}:
                continue
            if best is None or (best.action == "pause" and action == "reject"):
                message = reason or item.get("reason") or item.get("message") or ""
                best = Verdict(action=action, message=message, raw=raw)  # type: ignore[arg-type]
    return best


def _mode_args(mode: "ResponseMode") -> dict[str, str]:
    """Map the adapter's ResponseMode onto process_agent_update's vocabulary.

    The server accepts response_mode in {minimal, compact, standard, full,
    mirror, auto, receipt}; the adapter's "lite" is its alias for "minimal"."""
    return {"response_mode": "minimal" if mode == "lite" else mode}


_MAX_AFFERENTS = 16
# Declared inline so the server records what these numbers are instead of
# "undeclared". Host-side counters, not a body or physical sensor.
_AFFERENT_PROVENANCE = {
    "schema": "unitares_host_adapter.turn_counts.v1",
    "source": "host_adapter",
    "role": "host_turn_counters",
    "units": "count|ms",
}


def _numeric_afferents(values: Optional[dict[str, Any]]) -> dict[str, float]:
    """Keep at most 16 finite numeric values under short identifier keys."""
    if not isinstance(values, dict):
        return {}
    kept: dict[str, float] = {}
    for key, value in values.items():
        if len(kept) >= _MAX_AFFERENTS:
            break
        if not isinstance(key, str) or not _AFFERENT_KEY.fullmatch(key):
            continue
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        if value != value or value in (float("inf"), float("-inf")):
            continue
        kept[key] = value
    return kept


_AFFERENT_KEY = re.compile(r"[a-z][a-z0-9_]{0,47}")


def _find(obj: Any, key: str) -> Optional[str]:
    """First non-empty value for `key` anywhere in a nested dict/list, else None.

    The onboard response shape varies (top-level on canonical names, nested
    under raw_governance / agent_signature on friendly aliases), so search
    rather than assume a fixed path."""
    if isinstance(obj, dict):
        if obj.get(key):
            return obj[key]
        for value in obj.values():
            found = _find(value, key)
            if found:
                return found
    elif isinstance(obj, list):
        for value in obj:
            found = _find(value, key)
            if found:
                return found
    return None


_SECRET_KEY = re.compile(
    r"api[_-]?key|auth(?:orization)?|bearer|cookie|credential|"
    r"pass(?:word|wd)?|private[_-]?key|secret|token",
    re.IGNORECASE,
)
_SECRET_ASSIGNMENT = re.compile(
    r"\b(api[_-]?key|authorization|bearer|cookie|credential|password|passwd|secret|token)"
    r"(\s*[:=]\s*)([^\s,;]+)",
    re.IGNORECASE,
)
_BEARER_VALUE = re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]+", re.IGNORECASE)
_DSN_CREDENTIALS = re.compile(
    r"([a-z][a-z0-9+.-]*://)([^/@\s:]+):([^@\s]+)@",
    re.IGNORECASE,
)


def _redact_secret_text(value: str) -> str:
    """Redact common secret assignments, bearer values, and DSN credentials."""
    redacted = _DSN_CREDENTIALS.sub(r"\1[REDACTED]@", value)
    redacted = _BEARER_VALUE.sub("Bearer [REDACTED]", redacted)
    return _SECRET_ASSIGNMENT.sub(r"\1\2[REDACTED]", redacted)


def _redact_sensitive(value: Any) -> Any:
    """Recursively redact telemetry while preserving non-sensitive structure."""
    if isinstance(value, dict):
        return {
            key: (
                "[REDACTED]"
                if _SECRET_KEY.search(str(key))
                else _redact_sensitive(item)
            )
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_redact_sensitive(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_redact_sensitive(item) for item in value)
    if isinstance(value, str):
        return _redact_secret_text(value)
    return value


def _preview(args: dict[str, Any], *, max_chars: int = 200) -> str:
    s = str(_redact_sensitive(args))
    return s if len(s) <= max_chars else s[: max_chars - 1] + "…"


def _format_ambient(verdict: Verdict) -> str:
    if verdict.action == "proceed" and not verdict.margin:
        return ""
    parts = [verdict.action]
    if verdict.margin:
        parts.append(f"margin:{verdict.margin}")
    if verdict.message:
        parts.append(verdict.message)
    return " · ".join(parts)
