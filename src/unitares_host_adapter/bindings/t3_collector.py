"""Hookless passive external-signal collector for T3 Code (`uhaa-t3-collector`).

Implements a "two identities, one correlated turn" model for T3 Code across all
configured providers (Codex, Antigravity, Cursor, Claude, etc.) with zero inline
IDE hooks:

  * The agent checks into UNITARES as itself (explicit MCP calls).
  * Out-of-band, this collector reads T3 Code's SQLite WAL store
    (`~/.t3/userdata/statev2.sqlite`, strictly read-only: `mode=ro`,
    `PRAGMA query_only=ON`) and records terminal run & delegation outcomes under
    its own persistent `t3_code_harness` identity via UNITARES's operator-gated
    REST endpoint (`POST /v1/harness/outcome`) with
    `verification_source="external_signal"`.

Privacy & epistemic guarantees:
  * Metadata-only output: reads only `run.updated` / `subagent.updated` rows
    and never emits prompts, user/assistant message text, tool arguments,
    file paths, thread titles, or raw error prose.
  * Never invents or forwards a `confidence` value.
  * Never speaks as the agent or touches any agent session/continuity token.
  * At-least-once delivery with incremental cursor, bounded `emitted_keys`
    cache, and `detail.dedupe_key` under `~/.local/state/unitares/t3-collector/`.
  * Explicit server URL required on live writes (`--governance-url`,
    `UNITARES_GOVERNANCE_URL`, or derived from `UNITARES_MCP_URL`).
  * Never disturbs T3 Code or agents: `--daemon` logs warnings and backs off on
    transient SQLite lock/busy or UNITARES outages; `--once` exits non-zero on
    emission errors, corrupt cursor state, or permanent DB schema errors.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime, timezone
import errno
import hashlib
import http.client
import json
import logging
import os
from pathlib import Path
import signal
import sqlite3
import stat
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Any, Sequence


LOGGER = logging.getLogger("t3_outcome_collector")

DEFAULT_T3_DB = Path.home() / ".t3" / "userdata" / "statev2.sqlite"
DEFAULT_STATE_DIR = Path.home() / ".local" / "state" / "unitares" / "t3-collector"
DEFAULT_SECRETS_FILE = Path.home() / ".config" / "unitares" / "secrets.env"

SUCCESS_STATUSES = frozenset({"completed", "succeeded"})
# Exclude user-initiated cancellations (`cancelled`/`aborted`/`interrupted`) so
# pressing Stop on a healthy turn never writes a verified `is_bad=True` outcome.
FAILURE_STATUSES = frozenset({
    "failed",
    "error",
    "errored",
    "timed_out",
    "timeout",
    "crashed",
})
TERMINAL_STATUSES = SUCCESS_STATUSES | FAILURE_STATUSES

MAX_EMITTED_KEYS = 2000
MAX_BATCH_EVENTS = 500


@dataclass(frozen=True)
class CollectorEvent:
    """Normalized terminal T3 run or delegation observation (metadata only)."""

    dedupe_key: str
    sequence: int
    outcome_type: str
    is_bad: bool
    detail: dict[str, Any]
    row_identity: str = ""
    occurred_at_ms: int | None = None
    collapsed_dedupes: int = 0
    dedupe_only: bool = False


def _atomic_write_json(path: Path, data: dict[str, Any], *, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        path.parent.chmod(0o700)
    except OSError:
        pass
    fd, tmp_path = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, path)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _load_cursor(path: Path) -> dict[str, Any] | None:
    """Load and validate cursor.json: None means cold start; invalid/corrupt raises."""
    if not path.exists() and not path.is_symlink():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"corrupt or unreadable cursor at {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise RuntimeError(f"corrupt cursor at {path}: expected JSON object")
    raw_seq = data.get("last_sequence")
    if isinstance(raw_seq, bool) or not isinstance(raw_seq, int) or raw_seq < 0:
        raise RuntimeError(f"corrupt cursor at {path}: last_sequence must be a non-negative int")
    raw_keys = data.get("emitted_keys", [])
    if not isinstance(raw_keys, list) or not all(isinstance(k, str) for k in raw_keys):
        raise RuntimeError(f"corrupt cursor at {path}: emitted_keys must be a list of strings")
    raw_db_id = data.get("db_identity")
    if raw_db_id is not None and not isinstance(raw_db_id, str):
        raise RuntimeError(f"corrupt cursor at {path}: db_identity must be a string")
    raw_unblock = data.get("dead_letter_unblock_keys", [])
    if not isinstance(raw_unblock, list) or not all(isinstance(k, str) for k in raw_unblock):
        raise RuntimeError(f"corrupt cursor at {path}: dead_letter_unblock_keys must be a list of strings")
    return data


def _parse_iso_ms(ts: Any) -> int | None:
    if not isinstance(ts, str) or not ts.strip():
        return None
    text = ts.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp() * 1000)


def _duration_ms(start_ts: Any, end_ts: Any) -> int | None:
    s = _parse_iso_ms(start_ts)
    e = _parse_iso_ms(end_ts)
    if s is None or e is None or e < s:
        return None
    return e - s


def _safe_str(val: Any, *, max_len: int = 128) -> str | None:
    if not isinstance(val, str):
        return None
    cleaned = val.strip()
    if not cleaned:
        return None
    return cleaned[:max_len]


def _extract_run_event(sequence: int, payload: dict[str, Any]) -> CollectorEvent | None:
    status = str(payload.get("status") or "").strip().lower()
    if status not in TERMINAL_STATUSES:
        return None
    run_id = _safe_str(payload.get("id") or payload.get("runId"), max_len=256)
    thread_id = _safe_str(payload.get("threadId"), max_len=256)
    if not run_id or not thread_id:
        return None

    model_sel = payload.get("modelSelection") if isinstance(payload.get("modelSelection"), dict) else {}
    provider = _safe_str(
        payload.get("providerInstanceId")
        or model_sel.get("instanceId")
        or payload.get("provider"),
        max_len=64,
    ) or "unknown"
    model = _safe_str(model_sel.get("model") or payload.get("executedModel"), max_len=128)
    workspace = payload.get("workspacePreparation") if isinstance(payload.get("workspacePreparation"), dict) else {}
    workspace_mode = _safe_str(workspace.get("type"), max_len=32)

    ordinal = payload.get("ordinal") if isinstance(payload.get("ordinal"), int) else None
    dur_ms = _duration_ms(
        payload.get("startedAt") or payload.get("requestedAt"),
        payload.get("completedAt"),
    )

    is_bad = status in FAILURE_STATUSES
    outcome_type = "task_failed" if is_bad else "task_completed"
    detail: dict[str, Any] = {
        "harness": "t3_code",
        "kind": "run",
        "provider": provider,
        "t3_thread_id": thread_id,
        "t3_run_id": run_id,
        "status": status,
    }
    if model:
        detail["model"] = model
    if ordinal is not None:
        detail["ordinal"] = ordinal
    if dur_ms is not None:
        detail["duration_ms"] = dur_ms
    if workspace_mode:
        detail["workspace_mode"] = workspace_mode

    return CollectorEvent(
        dedupe_key=f"run:{run_id}:{status}",
        sequence=sequence,
        outcome_type=outcome_type,
        is_bad=is_bad,
        detail=detail,
    )


def _extract_subagent_event(sequence: int, payload: dict[str, Any]) -> CollectorEvent | None:
    origin = _safe_str(payload.get("origin"), max_len=32)
    # Only emit app_owned delegations (delegate_task); provider_native subagents
    # stay scoped to their own provider runtime and avoid noisy duplicates.
    if origin != "app_owned":
        return None
    status = str(payload.get("status") or "").strip().lower()
    if status not in TERMINAL_STATUSES:
        return None
    subagent_id = _safe_str(payload.get("id") or payload.get("subagentId"), max_len=256)
    parent_thread_id = _safe_str(payload.get("threadId"), max_len=256)
    if not subagent_id or not parent_thread_id:
        return None

    provider = _safe_str(
        payload.get("providerInstanceId") or payload.get("driver") or payload.get("provider"),
        max_len=64,
    ) or "unknown"
    child_thread_id = _safe_str(payload.get("childThreadId"), max_len=256)
    parent_run_id = _safe_str(payload.get("runId"), max_len=256)
    dur_ms = _duration_ms(payload.get("startedAt"), payload.get("completedAt"))

    is_bad = status in FAILURE_STATUSES
    outcome_type = "task_failed" if is_bad else "task_completed"
    detail: dict[str, Any] = {
        "harness": "t3_code",
        "kind": "delegation",
        "delegation_origin": origin,
        "provider": provider,
        "parent_thread_id": parent_thread_id,
        "t3_subagent_id": subagent_id,
        "status": status,
    }
    if child_thread_id:
        detail["child_thread_id"] = child_thread_id
    if parent_run_id:
        detail["parent_run_id"] = parent_run_id
    if dur_ms is not None:
        detail["duration_ms"] = dur_ms

    return CollectorEvent(
        dedupe_key=f"subagent:{subagent_id}:{status}",
        sequence=sequence,
        outcome_type=outcome_type,
        is_bad=is_bad,
        detail=detail,
    )


def open_t3_db_readonly(db_path: Path) -> sqlite3.Connection:
    """Open T3 Code's statev2.sqlite strictly read-only with busy_timeout."""
    encoded = urllib.parse.quote(str(db_path.expanduser().resolve()), safe="/:")
    uri = f"file:{encoded}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=2.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = ON")
    conn.execute("PRAGMA busy_timeout = 2000")
    return conn


def _parse_anchor_identity(db_id: str | None) -> tuple[int, str] | None:
    """Parse `row:<seq>:<sha16>` content-based watermark anchor identity."""
    if not db_id or not db_id.startswith("row:"):
        return None
    parts = db_id.split(":", 2)
    if len(parts) != 3 or not parts[1].isdigit() or not parts[2]:
        return None
    return int(parts[1]), parts[2]


def _row_identity(row: sqlite3.Row) -> str:
    seq = int(row["sequence"])
    payload_str = row["payload_json"] if isinstance(row["payload_json"], str) else ""
    sig = f"{seq}|{row['event_type']}|{row['occurred_at']}|{payload_str}"
    digest = hashlib.sha256(sig.encode("utf-8")).hexdigest()[:16]
    return f"row:{seq}:{digest}"


def _anchor_row_at_or_before(cur: sqlite3.Cursor, seq: int) -> tuple[str, int | None]:
    """Return `(row_identity, occurred_at_ms)` for the latest row at or below `seq`."""
    row = cur.execute(
        "SELECT sequence, event_type, occurred_at, payload_json FROM orchestration_events WHERE sequence <= ? ORDER BY sequence DESC LIMIT 1",
        (seq,),
    ).fetchone()
    if not row:
        return "empty", None
    return _row_identity(row), _parse_iso_ms(row["occurred_at"])


def _anchor_identity_at_or_before(cur: sqlite3.Cursor, seq: int) -> str:
    """Fingerprint the latest row at or below `seq` so cursor continuity is content-verified."""
    ident, _ = _anchor_row_at_or_before(cur, seq)
    return ident


def _genesis_identity(cur: sqlite3.Cursor) -> str:
    """Fingerprint the earliest event row to recognize same-DB backup restores."""
    row = cur.execute(
        "SELECT sequence, event_type, occurred_at, payload_json FROM orchestration_events ORDER BY sequence ASC LIMIT 1"
    ).fetchone()
    if not row:
        return "empty"
    return _row_identity(row)


def _anchor_matches(cur: sqlite3.Cursor, last_db_identity: str | None) -> bool:
    """True if the previously persisted anchor row still exists with the same content."""
    parsed = _parse_anchor_identity(last_db_identity)
    if parsed is None:
        return True
    anchor_seq, _ = parsed
    row = cur.execute(
        "SELECT sequence, event_type, occurred_at, payload_json FROM orchestration_events WHERE sequence = ?",
        (anchor_seq,),
    ).fetchone()
    if not row:
        return False
    return _row_identity(row) == last_db_identity


def _encode_db_identity(anchor_id: str, genesis_id: str, anchor_ms: int | None = None) -> str:
    if anchor_id == "empty":
        return "empty"
    if anchor_ms is not None:
        return f"{anchor_id}|{genesis_id}|ts:{anchor_ms}"
    return f"{anchor_id}|{genesis_id}"


def _split_db_identity(db_id: str | None) -> tuple[str | None, str | None, int | None]:
    if not db_id or db_id == "empty":
        return db_id, None, None
    parts = db_id.split("|")
    anchor_part = parts[0] if parts else None
    genesis_part = parts[1] if len(parts) >= 2 and parts[1] else None
    ts_ms: int | None = None
    if len(parts) >= 3 and parts[2].startswith("ts:"):
        raw_ts = parts[2][3:]
        if raw_ts.isdigit():
            ts_ms = int(raw_ts)
    return anchor_part, genesis_part, ts_ms


def poll_t3_events(
    db_path: Path,
    *,
    last_sequence: int | None,
    last_db_identity: str | None = None,
    backfill: int = 0,
    batch_limit: int = MAX_BATCH_EVENTS,
    emitted_keys: set[str] | frozenset[str] = frozenset(),
    unblock_keys: set[str] | frozenset[str] = frozenset(),
) -> tuple[int, int, str | None, list[CollectorEvent]]:
    """Read new terminal run/delegation events in a single read snapshot.

    Returns `(effective_start_seq, new_watermark_seq, current_db_identity, events)`.
    `current_db_identity` encodes both the watermark anchor row and the earliest
    genesis row (`row:<anchor>:<hash>|row:<genesis>:<hash>`):
      * Matching anchor -> same DB, continue after `last_sequence`.
      * Missing anchor (or lower max sequence) + matching genesis -> same DB
        lineage (e.g. older backup restored) -> re-anchor past rows at or before
        the saved anchor timestamp (or `snapshot_max_seq` when no timestamp was
        saved) so skipped history is not replayed while newer post-restore rows
        still emit.
      * Neither anchor nor genesis matches -> genuine DB replacement -> reset
        watermark to 0.
    """
    if not db_path.is_file():
        LOGGER.warning("T3 SQLite database not found at %s", db_path)
        seq = last_sequence or 0
        return seq, seq, last_db_identity, []

    conn = open_t3_db_readonly(db_path)
    try:
        conn.execute("BEGIN DEFERRED")
        cur = conn.cursor()
        # Defensive table check in case T3 schema evolves across versions.
        tbl = cur.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='orchestration_events'"
        ).fetchone()
        if not tbl:
            LOGGER.warning("orchestration_events table absent in %s", db_path)
            seq = last_sequence or 0
            # Keep last_db_identity unchanged so a replacement DB seen before
            # schema creation still triggers db_replaced once the table appears.
            return seq, seq, last_db_identity, []

        max_row = cur.execute("SELECT COALESCE(MAX(sequence), 0) AS m FROM orchestration_events").fetchone()
        snapshot_max_seq = int(max_row["m"]) if max_row else 0
        anchor_id, anchor_ms = _anchor_row_at_or_before(cur, snapshot_max_seq)
        genesis_id = _genesis_identity(cur)
        current_db_id = _encode_db_identity(anchor_id, genesis_id, anchor_ms)

        last_anchor, last_genesis, last_anchor_ms = _split_db_identity(last_db_identity)
        anchor_ok = _anchor_matches(cur, last_anchor)
        genesis_ok = (
            last_genesis is not None
            and genesis_id != "empty"
            and last_genesis == genesis_id
        )
        # Same genesis with a missing/changed anchor or lower max sequence means
        # a same-lineage backup restore (whether below, at, or regrown past the
        # old cursor): advance start_seq past rows at or before last_anchor_ms so
        # skipped history is never replayed while all post-restore rows emit.
        same_lineage_rewound = (
            (last_sequence is not None)
            and genesis_ok
            and ((not anchor_ok) or snapshot_max_seq < last_sequence)
        )
        # Divergent genesis (or missing anchor with no matching genesis) means a
        # genuine DB replacement: reset watermark to 0.
        db_replaced = (last_sequence is not None) and (not same_lineage_rewound) and (
            (not anchor_ok)
            or (last_anchor == "empty" and last_genesis is not None and not genesis_ok)
        )
        if last_sequence is None:
            if backfill <= 0:
                return snapshot_max_seq, snapshot_max_seq, current_db_id, []
            start_seq = max(0, snapshot_max_seq - backfill)
        elif same_lineage_rewound:
            # Advance start_seq past every row whose timestamp is at or before the
            # prior watermark timestamp so historical rows are skipped even across
            # retries, while post-restore rows (newer timestamp) are emitted.
            rewind_seq = 0
            if last_anchor_ms is not None:
                for ts_row in cur.execute(
                    "SELECT sequence, occurred_at FROM orchestration_events WHERE sequence <= ? ORDER BY sequence ASC",
                    (snapshot_max_seq,),
                ):
                    row_ms = _parse_iso_ms(ts_row["occurred_at"])
                    if row_ms is not None and row_ms <= last_anchor_ms:
                        rewind_seq = int(ts_row["sequence"])
                    elif row_ms is not None and row_ms > last_anchor_ms:
                        break
            else:
                rewind_seq = snapshot_max_seq
            LOGGER.info(
                "T3 DB backup/rewind detected on same lineage (db max=%d, cursor=%d); re-anchoring start_seq=%d",
                snapshot_max_seq,
                last_sequence,
                rewind_seq,
            )
            start_seq = rewind_seq
        elif db_replaced:
            LOGGER.info(
                "T3 DB replacement detected (id %s -> %s); resetting watermark from %d to 0",
                last_db_identity,
                current_db_id,
                last_sequence,
            )
            start_seq = 0
        elif snapshot_max_seq < last_sequence:
            # T3 compacted or truncated orchestration_events in place; reset safely.
            LOGGER.info("T3 sequence reset detected (db max=%d < cursor=%d); resetting watermark", snapshot_max_seq, last_sequence)
            start_seq = 0
        else:
            start_seq = last_sequence

        # Scan in chunks inside this single read snapshot until we collect up to
        # `batch_limit` distinct fresh (not-yet-emitted) terminal events or reach
        # `snapshot_max_seq`, so neither >500 non-terminal updates nor >=500
        # already-emitted duplicate rows can hide a later fresh event (which
        # could otherwise leave a leading HTTP 422 permanently unblocked).
        events: list[CollectorEvent] = []
        fresh_keys: set[str] = set()
        seen_unblock: set[str] = set()
        scan_seq = start_seq
        reached_snapshot_end = True
        chunk_size = max(1, batch_limit)
        while len(fresh_keys) < batch_limit and scan_seq < snapshot_max_seq:
            rows = cur.execute(
                """
                SELECT sequence, event_type, occurred_at, payload_json
                FROM orchestration_events
                WHERE sequence > ?
                  AND sequence <= ?
                  AND event_type IN ('run.updated', 'subagent.updated')
                ORDER BY sequence ASC
                LIMIT ?
                """,
                (scan_seq, snapshot_max_seq, chunk_size),
            ).fetchall()
            if not rows:
                break
            for row in rows:
                seq = int(row["sequence"])
                scan_seq = seq
                raw_json = row["payload_json"]
                if not isinstance(raw_json, str):
                    continue
                try:
                    payload = json.loads(raw_json)
                except ValueError:
                    continue
                if not isinstance(payload, dict):
                    continue
                ev_type = row["event_type"]
                parsed = (
                    _extract_run_event(seq, payload)
                    if ev_type == "run.updated"
                    else _extract_subagent_event(seq, payload)
                )
                if parsed is not None:
                    is_emitted = parsed.dedupe_key in emitted_keys
                    is_first_unblock = (
                        is_emitted
                        and parsed.dedupe_key in unblock_keys
                        and parsed.dedupe_key not in seen_unblock
                    )
                    is_dup_row = (is_emitted and not is_first_unblock) or (parsed.dedupe_key in fresh_keys)
                    ev_obj = CollectorEvent(
                        dedupe_key=parsed.dedupe_key,
                        sequence=parsed.sequence,
                        outcome_type=parsed.outcome_type,
                        is_bad=parsed.is_bad,
                        detail=parsed.detail,
                        row_identity=_row_identity(row),
                        occurred_at_ms=_parse_iso_ms(row["occurred_at"]),
                        dedupe_only=is_dup_row,
                    )
                    if is_dup_row:
                        # Collapse consecutive duplicate rows (already-emitted or
                        # repeated fresh keys) so unbounded duplicate history stays
                        # O(batch_limit) in memory while preserving the highest
                        # deduped sequence before any later fresh event.
                        if events and events[-1].dedupe_only:
                            events[-1] = CollectorEvent(
                                dedupe_key=ev_obj.dedupe_key,
                                sequence=ev_obj.sequence,
                                outcome_type=ev_obj.outcome_type,
                                is_bad=ev_obj.is_bad,
                                detail=ev_obj.detail,
                                row_identity=ev_obj.row_identity,
                                occurred_at_ms=ev_obj.occurred_at_ms,
                                collapsed_dedupes=events[-1].collapsed_dedupes + 1,
                                dedupe_only=True,
                            )
                        else:
                            events.append(ev_obj)
                    elif is_first_unblock:
                        seen_unblock.add(parsed.dedupe_key)
                        events.append(ev_obj)
                    else:
                        fresh_keys.add(parsed.dedupe_key)
                        events.append(ev_obj)
                        if len(fresh_keys) >= batch_limit:
                            reached_snapshot_end = False
                            break
            if len(rows) < chunk_size:
                break

        new_seq = snapshot_max_seq if reached_snapshot_end else scan_seq
        returned_anchor, returned_ms = _anchor_row_at_or_before(cur, new_seq)
        return start_seq, new_seq, _encode_db_identity(returned_anchor, genesis_id, returned_ms), events
    finally:
        try:
            conn.rollback()
        except sqlite3.Error:
            pass
        conn.close()


def _is_loopback_base_url(base_url: str) -> bool:
    host = (urllib.parse.urlsplit(base_url.strip()).hostname or "").lower()
    return host in {"", "localhost", "127.0.0.1", "::1"}


def _read_optional_secrets_file(path: Path) -> dict[str, str]:
    """Read KEY=VALUE pairs from a private (mode 0600, current UID) secrets.env file.

    Returns `{}` when absent, unreadable, or unsafe (non-regular, wrong owner,
    or group/world accessible) so alternative bearer tokens can be loaded
    without hard-failing hosts that only configure one of the two keys.
    """
    try:
        info = path.lstat()
    except OSError:
        return {}
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or (info.st_mode & 0o077):
        return {}
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return {}
    out: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        key = key.strip()
        if key.startswith("export "):
            key = key[len("export "):].strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] == "'":
            val = val[1:-1]
        elif len(val) >= 2 and val[0] == val[-1] == '"':
            buf: list[str] = []
            i, body = 0, val[1:-1]
            while i < len(body):
                if body[i] == "\\" and i + 1 < len(body) and body[i + 1] in '\\"$`':
                    buf.append(body[i + 1])
                    i += 2
                else:
                    buf.append(body[i])
                    i += 1
            val = "".join(buf)
        if key:
            out[key] = val
    return out


def _resolve_bearer_tokens(base_url: str, *, secrets_file: Path | None = None) -> list[str]:
    """Return ordered HTTP bearer candidates for `/v1/tools/call`.

    Honors `UNITARES_REST_STRICT` when set; otherwise tries `UNITARES_MCP_BEARER_TOKEN`
    (and `UNITARES_BEARER`) first on non-loopback URLs and `UNITARES_HTTP_API_TOKEN`
    first on loopback, with alternate tokens kept as 401 fallback candidates. Checks
    `os.environ` first and optionally supplements missing keys from a private
    `secrets_file`.
    """
    strict = os.environ.get("UNITARES_REST_STRICT", "").strip().lower()
    if strict in {"1", "true", "yes", "on"}:
        env_order = ("UNITARES_MCP_BEARER_TOKEN", "UNITARES_BEARER", "UNITARES_HTTP_API_TOKEN")
    elif strict in {"0", "false", "no", "off"}:
        env_order = ("UNITARES_HTTP_API_TOKEN", "UNITARES_MCP_BEARER_TOKEN", "UNITARES_BEARER")
    elif not _is_loopback_base_url(base_url):
        env_order = ("UNITARES_MCP_BEARER_TOKEN", "UNITARES_BEARER", "UNITARES_HTTP_API_TOKEN")
    else:
        env_order = ("UNITARES_HTTP_API_TOKEN", "UNITARES_MCP_BEARER_TOKEN", "UNITARES_BEARER")

    file_secrets = _read_optional_secrets_file(secrets_file) if secrets_file is not None else {}
    tokens: list[str] = []
    for env_name in env_order:
        val = (os.environ.get(env_name) or file_secrets.get(env_name) or "").strip()
        if val and val not in tokens:
            tokens.append(val)
    return tokens


class GovernanceHttpClient:
    """Minimal stdlib HTTP client for UNITARES harness onboarding and outcome posts."""

    def __init__(
        self,
        base_url: str,
        *,
        operator_token: str | None = None,
        bearer_tokens: Sequence[str] | None = None,
        timeout: float = 10.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.operator_token = (operator_token or "").strip() or None
        if bearer_tokens is None:
            self.bearer_tokens = _resolve_bearer_tokens(self.base_url)
        else:
            deduped: list[str] = []
            for tok in bearer_tokens:
                cleaned = (tok or "").strip()
                if cleaned and cleaned not in deduped:
                    deduped.append(cleaned)
            self.bearer_tokens = deduped
        self.timeout = timeout

    def _post_json(
        self,
        path: str,
        body: dict[str, Any],
        *,
        include_operator: bool = True,
        extra_headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        url = f"{self.base_url}{path}"
        data = json.dumps(body).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "unitares-host-adapter-t3-collector/0.1",
        }
        if include_operator and self.operator_token:
            headers["X-Unitares-Operator"] = self.operator_token
        if extra_headers:
            headers.update(extra_headers)
        req = urllib.request.Request(url, data=data, headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return json.loads(raw) if raw.strip() else {}

    def _call_tool_with_bearer(
        self,
        name: str,
        arguments: dict[str, Any],
        *,
        session_id: str,
    ) -> dict[str, Any]:
        body = {"name": name, "arguments": arguments}
        candidates: list[str | None] = list(self.bearer_tokens) if self.bearer_tokens else [None]
        resp: dict[str, Any] | None = None
        for idx, bearer in enumerate(candidates):
            extra = {"X-Session-ID": session_id}
            if bearer:
                extra["Authorization"] = f"Bearer {bearer}"
            try:
                resp = self._post_json(
                    "/v1/tools/call",
                    body,
                    include_operator=False,
                    extra_headers=extra,
                )
                if bearer and idx > 0:
                    # Promote the winning bearer token so future calls avoid 401s.
                    self.bearer_tokens = [bearer] + [t for t in self.bearer_tokens if t != bearer]
                break
            except urllib.error.HTTPError as exc:
                if exc.code == 401 and idx + 1 < len(candidates):
                    continue
                raise
        assert resp is not None
        return resp

    def onboard_harness(
        self,
        *,
        parent_agent_id: str | None = None,
        resume_session_id: str | None = None,
    ) -> str:
        """Mint (or resume) a durable `t3_code_harness` identity (never speaking as an agent).

        Note: `persistent`/`autonomous` are server-gated PRIVILEGED_TAGS granted
        only via `UNITARES_RESIDENTS` roster matching, not self-assignable via
        `agent(action="update")`. If UNITARES archives an idle harness identity,
        the collector transparently re-onboards a successor with `parent_agent_id`.
        """
        if resume_session_id:
            session_hdr = resume_session_id
            args: dict[str, Any] = {
                "client_session_id": session_hdr,
                "model_type": "t3-outcome-collector",
                "client_hint": "t3_code_harness",
            }
        else:
            session_hdr = (
                f"t3-collector:harness:{parent_agent_id}"
                if parent_agent_id
                else "t3-collector:harness"
            )
            args = {
                "force_new": True,
                "client_session_id": session_hdr,
                "model_type": "t3-outcome-collector",
                "client_hint": "t3_code_harness",
                "spawn_reason": "t3_code_harness",
            }
            if parent_agent_id:
                args["parent_agent_id"] = parent_agent_id
        resp = self._call_tool_with_bearer("start_session", args, session_id=session_hdr)
        return _extract_uuid_from_tool_response(resp)

    def emit_external_outcome(self, agent_uuid: str, event: CollectorEvent) -> dict[str, Any]:
        """POST /v1/harness/outcome with verification_source=external_signal (no confidence)."""
        detail = {**event.detail, "dedupe_key": event.dedupe_key}
        payload = {
            "agent_uuid": agent_uuid,
            "outcome_type": event.outcome_type,
            "verification_source": "external_signal",
            "is_bad": event.is_bad,
            "detail": detail,
        }
        return self._post_json("/v1/harness/outcome", payload, include_operator=True)


def _is_ambiguous_transport_error(exc: BaseException) -> bool:
    """True only when a request may have committed server-side without returning a response.

    Excludes definitive pre-connect failures (`ECONNREFUSED`, host unreachable)
    and explicit HTTP/JSON refusals so a boot-order startup before UNITARES is
    listening never wedges onboarding.
    """
    if isinstance(exc, urllib.error.HTTPError):
        return False
    reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
    if isinstance(reason, ConnectionRefusedError):
        return False
    if isinstance(reason, OSError) and reason.errno in (
        errno.ECONNREFUSED,
        errno.EHOSTUNREACH,
        errno.ENETUNREACH,
        errno.ENOENT,
    ):
        return False
    return isinstance(reason, (TimeoutError, ConnectionResetError, BrokenPipeError, http.client.HTTPException))


def _is_definitive_resume_refusal(exc: BaseException) -> bool:
    """True only when the server explicitly refused a resume probe (4xx or JSON refusal).

    Pre-connect errors (ECONNREFUSED), timeouts, and transient 5xx responses do
    NOT prove the earlier onboard failed to commit, so the ambiguous-session
    marker must be preserved across them.
    """
    if isinstance(exc, urllib.error.HTTPError):
        return 400 <= exc.code < 500
    # `_extract_uuid_from_tool_response` raises RuntimeError on explicit JSON refusal.
    return isinstance(exc, RuntimeError)


def _extract_uuid_from_tool_response(resp: Any) -> str:
    """Extract an agent UUID from either a direct REST dict or an MCP content[].text envelope."""
    candidates: list[dict[str, Any]] = []
    if isinstance(resp, dict):
        result = resp.get("result")
        if isinstance(result, dict):
            candidates.append(result)
            content = result.get("content")
            if isinstance(content, list):
                for item in content:
                    if isinstance(item, dict) and isinstance(item.get("text"), str):
                        try:
                            parsed = json.loads(item["text"])
                            if isinstance(parsed, dict):
                                candidates.append(parsed)
                        except ValueError:
                            pass
        elif isinstance(result, str):
            try:
                parsed = json.loads(result)
                if isinstance(parsed, dict):
                    candidates.append(parsed)
            except ValueError:
                pass
        candidates.append(resp)

    for obj in candidates:
        for key in ("uuid", "agent_uuid", "agent_id"):
            val = obj.get(key)
            if isinstance(val, str) and val.strip():
                uuid.UUID(val.strip())
                return val.strip()
    raise RuntimeError(f"start_session response missing agent UUID: {resp!r}")


def _read_http_error_body(exc: urllib.error.HTTPError, limit: int = 300) -> str:
    try:
        raw = exc.read()
    except Exception:
        return ""
    if not raw:
        return ""
    text = raw.decode("utf-8", errors="replace").strip()
    return text[:limit]


def _is_unknown_agent_http_error(code: int, body: str) -> bool:
    """True only when HTTP 404/410 body explicitly signals an unknown/archived agent UUID."""
    if code not in (404, 410):
        return False
    low = body.lower()
    return ("agent" in low or "uuid" in low) and any(
        tok in low for tok in ("not found", "unknown", "archived", "missing", "gone")
    )


def _append_dead_letter(state_dir: Path, ev: CollectorEvent, status_code: int, body: str) -> None:
    dl_path = state_dir / "dead_letter.jsonl"
    state_dir.mkdir(parents=True, exist_ok=True)
    record = {
        "recorded_at": datetime.now(timezone.utc).isoformat(),
        "dedupe_key": ev.dedupe_key,
        "sequence": ev.sequence,
        "outcome_type": ev.outcome_type,
        "http_status": status_code,
        "error_body": body,
        "detail": ev.detail,
    }
    with dl_path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, sort_keys=True) + "\n")


def _write_harness_identity(state_dir: Path, agent_uuid: str) -> None:
    _atomic_write_json(
        state_dir / "identity.json",
        {
            "agent_uuid": agent_uuid,
            "harness": "t3_code",
            "created_at": datetime.now(timezone.utc).isoformat(),
        },
        mode=0o600,
    )


def _load_harness_identity(id_path: Path) -> str | None:
    """Load and validate identity.json: None if absent; raises on corrupt/unreadable file."""
    if not id_path.exists() and not id_path.is_symlink():
        return None
    try:
        data = json.loads(id_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"corrupt or unreadable harness identity at {id_path}: {exc}") from exc
    if not isinstance(data, dict):
        raise RuntimeError(f"corrupt harness identity at {id_path}: expected JSON object")
    existing = data.get("agent_uuid")
    if not isinstance(existing, str) or not existing.strip():
        raise RuntimeError(f"corrupt harness identity at {id_path}: missing agent_uuid")
    try:
        uuid.UUID(existing.strip())
    except ValueError as exc:
        raise RuntimeError(f"corrupt harness identity at {id_path}: invalid agent_uuid") from exc
    return existing.strip()


def ensure_harness_identity(
    state_dir: Path,
    client: GovernanceHttpClient,
    *,
    runtime_state: dict[str, Any] | None = None,
) -> str:
    # An in-memory pending UUID from an earlier poll whose identity.json write
    # failed takes precedence over any stale on-disk UUID so we persist it on
    # recovery instead of minting orphan identities.
    pending = runtime_state.get("pending_agent_uuid") if runtime_state is not None else None
    if isinstance(pending, str) and pending.strip():
        cleaned = pending.strip()
        _write_harness_identity(state_dir, cleaned)
        assert runtime_state is not None
        runtime_state.pop("pending_agent_uuid", None)
        runtime_state["agent_uuid"] = cleaned
        LOGGER.info("Persisted pending t3_code_harness identity: %s", cleaned)
        return cleaned

    id_path = state_dir / "identity.json"
    existing = _load_harness_identity(id_path)
    if existing is not None:
        if runtime_state is not None:
            runtime_state["agent_uuid"] = existing
        return existing

    # If a previous onboard attempt timed out / dropped mid-flight where the
    # server may have committed, probe by resuming that session ID without
    # `force_new`. Clear the marker ONLY on an explicit refusal (4xx or JSON
    # refusal); keep it across ECONNREFUSED, timeouts, and transient 5xx.
    session_key = "t3-collector:harness"
    ambiguous_session = runtime_state.get("ambiguous_onboard_session") if runtime_state is not None else None
    new_uuid: str | None = None
    if isinstance(ambiguous_session, str) and ambiguous_session:
        try:
            new_uuid = client.onboard_harness(resume_session_id=ambiguous_session)
            assert runtime_state is not None
            runtime_state.pop("ambiguous_onboard_session", None)
        except Exception as resume_exc:
            if not _is_definitive_resume_refusal(resume_exc):
                raise
            assert runtime_state is not None
            runtime_state.pop("ambiguous_onboard_session", None)

    if new_uuid is None:
        try:
            new_uuid = client.onboard_harness()
        except Exception as ob_exc:
            if runtime_state is not None and _is_ambiguous_transport_error(ob_exc):
                runtime_state["ambiguous_onboard_session"] = session_key
            raise

    if runtime_state is not None:
        runtime_state["pending_agent_uuid"] = new_uuid
    _write_harness_identity(state_dir, new_uuid)
    if runtime_state is not None:
        runtime_state.pop("pending_agent_uuid", None)
        runtime_state["agent_uuid"] = new_uuid
    LOGGER.info("Onboarded durable t3_code_harness identity: %s", new_uuid)
    return new_uuid


def run_once(
    *,
    db_path: Path,
    state_dir: Path,
    client: GovernanceHttpClient | None,
    dry_run: bool = False,
    backfill: int = 0,
    advance_cursor_on_dry_run: bool = False,
    cursor_state: dict[str, Any] | None = None,
    runtime_state: dict[str, Any] | None = None,
) -> dict[str, int]:
    """Execute one incremental poll pass. Returns counters for emitted/skipped/failed."""
    cursor_path = state_dir / "cursor.json"
    if cursor_state is not None and cursor_state:
        cursor_data: dict[str, Any] | None = cursor_state
    else:
        cursor_data = _load_cursor(cursor_path)
    if cursor_data is None:
        last_seq: int | None = None
        last_db_id: str | None = None
        emitted_list: list[str] = []
        unblock_keys: set[str] = set()
    else:
        last_seq = int(cursor_data["last_sequence"])
        raw_db_id = cursor_data.get("db_identity")
        last_db_id = raw_db_id if isinstance(raw_db_id, str) and raw_db_id else None
        emitted_list = list(cursor_data.get("emitted_keys", []))
        unblock_keys = set(cursor_data.get("dead_letter_unblock_keys", []))
    emitted_set = set(emitted_list)
    if runtime_state is not None:
        for mem_key in runtime_state.get("emitted_keys", []):
            if isinstance(mem_key, str) and mem_key not in emitted_set:
                emitted_set.add(mem_key)
                emitted_list.append(mem_key)
        for mem_unblock in runtime_state.get("dead_letter_unblock_keys", []):
            if isinstance(mem_unblock, str):
                unblock_keys.add(mem_unblock)

    start_seq, new_seq, current_db_id, events = poll_t3_events(
        db_path,
        last_sequence=last_seq,
        last_db_identity=last_db_id,
        backfill=backfill,
        emitted_keys=emitted_set,
        unblock_keys=unblock_keys,
    )
    counts = {
        "seen": sum(1 + ev.collapsed_dedupes for ev in events),
        "emitted": 0,
        "deduped": 0,
        "failed": 0,
    }

    last_committed_ev: CollectorEvent | None = None

    def _db_id_for_seq(seq_value: int, *, ev: CollectorEvent | None = None) -> str | None:
        """Compute the anchor+genesis+timestamp identity purely from the original read snapshot."""
        _, cur_gen, _ = _split_db_identity(current_db_id)
        chosen_ev = ev if (ev is not None and ev.sequence == seq_value) else (
            last_committed_ev if (last_committed_ev is not None and last_committed_ev.sequence == seq_value) else None
        )
        if chosen_ev is not None and chosen_ev.row_identity and cur_gen:
            return _encode_db_identity(chosen_ev.row_identity, cur_gen, chosen_ev.occurred_at_ms)
        if seq_value >= new_seq:
            return current_db_id
        if last_seq is not None and seq_value == last_seq and last_db_id:
            return last_db_id
        return f"empty|{cur_gen}" if cur_gen else None

    def _save_cursor(seq_value: int, *, ev: CollectorEvent | None = None) -> None:
        payload: dict[str, Any] = {
            "last_sequence": seq_value,
            "emitted_keys": emitted_list[-MAX_EMITTED_KEYS:],
        }
        if unblock_keys:
            payload["dead_letter_unblock_keys"] = sorted(unblock_keys)[-MAX_EMITTED_KEYS:]
        db_id_to_save = _db_id_for_seq(seq_value, ev=ev)
        if db_id_to_save:
            payload["db_identity"] = db_id_to_save
        if cursor_state is not None and dry_run and not advance_cursor_on_dry_run:
            cursor_state.clear()
            cursor_state.update(payload)
            return
        _atomic_write_json(cursor_path, payload)

    # Cold-start initialization with no backfill: persist starting watermark once
    # the database and orchestration_events table actually exist (never persist
    # last_sequence=0 while the DB/schema is absent, or historical events would
    # be backfilled once the DB appears).
    if last_seq is None and not events:
        if current_db_id is not None and (not dry_run or advance_cursor_on_dry_run or cursor_state is not None):
            _save_cursor(new_seq)
        return counts

    # Cold-start with `--backfill`: persist `start_seq` BEFORE any network call
    # so a SIGKILL during onboarding or the first POST leaves the backfill window
    # retryable by subsequent default (`backfill=0`) polls.
    if last_seq is None and events and current_db_id is not None and (not dry_run or advance_cursor_on_dry_run or cursor_state is not None):
        _save_cursor(start_seq)

    agent_uuid: str | None = None
    reonboarded_this_pass = False
    cursor_save_failed = False
    batch_halted = False
    # Hold leading HTTP 400/422 rejections until a subsequent event in the batch
    # succeeds (or was already accepted on an earlier poll): if one succeeds, all
    # held 400/422 events are isolated poison pills and get dead-lettered; if none
    # succeed (systemic contract mismatch), none are discarded or dead-lettered.
    pending_4xx: list[tuple[CollectorEvent, int, str]] = []
    pending_4xx_keys: set[str] = set()
    # Start retry bookkeeping from effective `start_seq` (which is 0 after a DB
    # sequence reset or file replacement, never the obsolete pre-reset watermark).
    max_committed_seq = start_seq

    def _flush_pending_4xx() -> bool:
        """Dead-letter all held 400/422 events. Returns False if dead-letter write fails."""
        nonlocal batch_halted
        while pending_4xx:
            bad_ev, bad_code, bad_body = pending_4xx[0]
            try:
                _append_dead_letter(state_dir, bad_ev, bad_code, bad_body)
            except OSError as dl_exc:
                LOGGER.error(
                    "Failed to write dead-letter record for %s (retaining earlier watermark): %s",
                    bad_ev.dedupe_key,
                    dl_exc,
                )
                counts["failed"] += 1
                batch_halted = True
                return False
            pending_4xx.pop(0)
            pending_4xx_keys.discard(bad_ev.dedupe_key)
            counts["failed"] += 1
            LOGGER.error(
                "HTTP %d rejecting poison-pill event %s (dead-lettered) | body=%s",
                bad_code,
                bad_ev.dedupe_key,
                bad_body,
            )
        return True

    for ev in events:
        if ev.dedupe_only or ev.dedupe_key in emitted_set:
            if pending_4xx:
                if not ev.dedupe_only and ev.dedupe_key in unblock_keys:
                    if not _flush_pending_4xx():
                        break
                    unblock_keys.discard(ev.dedupe_key)
                    if runtime_state is not None:
                        mem_ub = runtime_state.get("dead_letter_unblock_keys")
                        if isinstance(mem_ub, set):
                            mem_ub.discard(ev.dedupe_key)
                else:
                    # An old emitted key or repeated duplicate does not prove the
                    # endpoint accepts payloads right now; keep probing.
                    counts["deduped"] += 1 + ev.collapsed_dedupes
                    continue
            elif ev.dedupe_key in unblock_keys:
                # Prior held 422 was already accepted or cleared; retire stale unblock key.
                unblock_keys.discard(ev.dedupe_key)
                if runtime_state is not None:
                    mem_ub = runtime_state.get("dead_letter_unblock_keys")
                    if isinstance(mem_ub, set):
                        mem_ub.discard(ev.dedupe_key)
            counts["deduped"] += 1 + ev.collapsed_dedupes
            if ev.sequence >= max_committed_seq:
                max_committed_seq = ev.sequence
                last_committed_ev = ev
            continue
        if ev.dedupe_key in pending_4xx_keys:
            counts["deduped"] += 1 + ev.collapsed_dedupes
            continue

        if dry_run:
            print(json.dumps({
                "outcome_type": ev.outcome_type,
                "verification_source": "external_signal",
                "is_bad": ev.is_bad,
                "detail": ev.detail,
            }, sort_keys=True))
            counts["emitted"] += 1
            emitted_set.add(ev.dedupe_key)
            emitted_list.append(ev.dedupe_key)
            max_committed_seq = max(max_committed_seq, ev.sequence)
            continue

        assert client is not None
        # Onboarding runs outside the 4xx-skip handler: a failing /v1/tools/call
        # start_session (even HTTP 400/404/422) must retain all pending events.
        if agent_uuid is None:
            try:
                agent_uuid = ensure_harness_identity(state_dir, client, runtime_state=runtime_state)
            except (urllib.error.URLError, TimeoutError, OSError, RuntimeError, ValueError) as exc:
                LOGGER.warning("Failed to onboard harness identity (retaining pending events): %s", exc)
                counts["failed"] += 1
                batch_halted = True
                break

        accepted = False
        permanently_rejected = False
        try:
            try:
                resp = client.emit_external_outcome(agent_uuid, ev)
            except urllib.error.HTTPError as http_exc:
                err_body = _read_http_error_body(http_exc)
                if _is_unknown_agent_http_error(http_exc.code, err_body) and not reonboarded_this_pass:
                    # Only re-onboard when the server explicitly rejects the agent UUID
                    # (never on a generic route 404). Record the newly minted candidate
                    # immediately (in runtime_state + best-effort identity.json) so a
                    # subsequent timeout, non-success response, or disk error never
                    # discards it and mints orphan identities on later polls.
                    LOGGER.warning(
                        "Harness identity %s rejected (HTTP %d: %s); re-onboarding once",
                        agent_uuid,
                        http_exc.code,
                        err_body,
                    )
                    reonboarded_this_pass = True
                    reonboard_session = f"t3-collector:harness:{agent_uuid}"
                    amb_reonb = runtime_state.get("ambiguous_reonboard_session") if runtime_state is not None else None
                    candidate_uuid: str | None = None
                    if isinstance(amb_reonb, str) and amb_reonb:
                        try:
                            candidate_uuid = client.onboard_harness(resume_session_id=amb_reonb)
                            assert runtime_state is not None
                            runtime_state.pop("ambiguous_reonboard_session", None)
                        except Exception as res_exc:
                            if not _is_definitive_resume_refusal(res_exc):
                                raise RuntimeError(f"re-onboarding resume failed: {res_exc}") from res_exc
                            assert runtime_state is not None
                            runtime_state.pop("ambiguous_reonboard_session", None)
                    if candidate_uuid is None:
                        try:
                            candidate_uuid = client.onboard_harness(parent_agent_id=agent_uuid)
                        except (urllib.error.URLError, TimeoutError, OSError, RuntimeError, ValueError, http.client.HTTPException) as ob_exc:
                            if runtime_state is not None and _is_ambiguous_transport_error(ob_exc):
                                runtime_state["ambiguous_reonboard_session"] = reonboard_session
                            raise RuntimeError(f"re-onboarding failed: {ob_exc}") from ob_exc
                    agent_uuid = candidate_uuid
                    if runtime_state is not None:
                        runtime_state["pending_agent_uuid"] = candidate_uuid
                    try:
                        _write_harness_identity(state_dir, candidate_uuid)
                        if runtime_state is not None:
                            runtime_state.pop("pending_agent_uuid", None)
                            runtime_state["agent_uuid"] = candidate_uuid
                        LOGGER.info("Replaced durable t3_code_harness identity: %s", candidate_uuid)
                    except OSError as id_save_exc:
                        LOGGER.warning(
                            "Failed to persist replacement identity %s (keeping in memory): %s",
                            candidate_uuid,
                            id_save_exc,
                        )
                    try:
                        resp = client.emit_external_outcome(candidate_uuid, ev)
                    except urllib.error.HTTPError as retry_exc:
                        retry_exc._collector_body = _read_http_error_body(retry_exc)  # type: ignore[attr-defined]
                        raise
                else:
                    # Attach already-read error body so outer handler can log it.
                    http_exc._collector_body = err_body  # type: ignore[attr-defined]
                    raise
            if not isinstance(resp, dict) or resp.get("success") is not True:
                raise RuntimeError(f"harness outcome not affirmatively acknowledged: {resp!r}")
            accepted = True
        except urllib.error.HTTPError as http_exc:
            err_body = getattr(http_exc, "_collector_body", None)
            if err_body is None:
                err_body = _read_http_error_body(http_exc)
            if http_exc.code in (400, 422):
                if counts["emitted"] > 0:
                    # Prior events in this same batch succeeded, proving the contract
                    # is healthy and only this single event was rejected: dead-letter
                    # it so subsequent events keep flowing (without marking emitted).
                    LOGGER.error(
                        "HTTP %d rejecting single event %s (dead-lettered): %s | body=%s",
                        http_exc.code,
                        ev.dedupe_key,
                        http_exc,
                        err_body,
                    )
                    try:
                        _append_dead_letter(state_dir, ev, http_exc.code, err_body)
                    except OSError as dl_exc:
                        LOGGER.error("Failed to write dead-letter record for %s: %s", ev.dedupe_key, dl_exc)
                        counts["failed"] += 1
                        batch_halted = True
                        break
                    permanently_rejected = True
                else:
                    # Hold this 400/422 until a subsequent event succeeds in this batch.
                    pending_4xx.append((ev, http_exc.code, err_body))
                    pending_4xx_keys.add(ev.dedupe_key)
                    continue
            else:
                LOGGER.warning(
                    "HTTP %d emitting %s (halting batch to retain pending events): %s | body=%s",
                    http_exc.code,
                    ev.dedupe_key,
                    http_exc,
                    err_body,
                )
                counts["failed"] += 1
                batch_halted = True
                break
        except (urllib.error.URLError, TimeoutError, OSError, RuntimeError, ValueError) as exc:
            LOGGER.warning("Failed to emit %s (stopping batch to retry next poll): %s", ev.dedupe_key, exc)
            counts["failed"] += 1
            batch_halted = True
            break

        def _remember_emitted(key: str) -> None:
            emitted_set.add(key)
            emitted_list.append(key)
            if runtime_state is not None:
                mem_keys = runtime_state.setdefault("emitted_keys", [])
                if key not in mem_keys:
                    mem_keys.append(key)
                    if len(mem_keys) > MAX_EMITTED_KEYS:
                        del mem_keys[:-MAX_EMITTED_KEYS]

        if accepted and pending_4xx:
            if not _flush_pending_4xx():
                # Record the accepted event's dedupe_key (and mark it as a valid
                # dead-letter unblock witness) so retry after storage recovery
                # flushes pending_4xx without double-emitting this event.
                counts["emitted"] += 1
                _remember_emitted(ev.dedupe_key)
                unblock_keys.add(ev.dedupe_key)
                if runtime_state is not None:
                    runtime_state.setdefault("dead_letter_unblock_keys", set()).add(ev.dedupe_key)
                break

        if accepted or permanently_rejected:
            if accepted:
                counts["emitted"] += 1
                _remember_emitted(ev.dedupe_key)
            else:
                counts["failed"] += 1
            if ev.sequence >= max_committed_seq:
                max_committed_seq = ev.sequence
                last_committed_ev = ev
            try:
                _save_cursor(max_committed_seq, ev=ev)
            except OSError as save_exc:
                LOGGER.error("Failed to persist cursor after %s: %s", ev.dedupe_key, save_exc)
                counts["failed"] += 1
                cursor_save_failed = True
                batch_halted = True
                break

    if pending_4xx:
        # An entire batch (up to MAX_BATCH_EVENTS=500 consecutive events) failed
        # HTTP 400/422 with zero successes: intentionally treat as a systemic
        # contract error and halt without dead-lettering or draining the stream.
        LOGGER.warning(
            "HTTP 4xx rejected %d event(s) with no subsequent success (retaining pending); first=%s | body=%s",
            len(pending_4xx),
            pending_4xx[0][0].dedupe_key,
            pending_4xx[0][2],
        )
        counts["failed"] += 1
        batch_halted = True

    # If the batch was not halted by a transient error, advance to new_seq (covers non-terminal rows).
    # If halted (including on an initial backfill), persist max_committed_seq
    # (initialized to effective start_seq) so subsequent polls retain pending events.
    if not cursor_save_failed and (not dry_run or advance_cursor_on_dry_run or cursor_state is not None):
        final_seq = new_seq if not batch_halted else max_committed_seq
        try:
            _save_cursor(final_seq)
        except OSError as save_exc:
            LOGGER.error("Failed to persist final cursor %d: %s", final_seq, save_exc)
            counts["failed"] += 1
    return counts


def _resolve_governance_url(cli_url: str | None) -> str | None:
    """Resolve explicit UNITARES base URL from CLI, UNITARES_GOVERNANCE_URL, or UNITARES_MCP_URL."""
    direct = (cli_url or "").strip() or os.environ.get("UNITARES_GOVERNANCE_URL", "").strip()
    if direct:
        return direct.rstrip("/")
    mcp_url = os.environ.get("UNITARES_MCP_URL", "").strip()
    if not mcp_url:
        return None
    parts = urllib.parse.urlsplit(mcp_url)
    if not parts.scheme or not parts.netloc:
        return None
    path = parts.path or ""
    for suffix in ("/mcp/full/", "/mcp/full", "/mcp/", "/mcp"):
        if path.endswith(suffix):
            path = path[: -len(suffix)]
            break
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, path.rstrip("/"), "", "")).rstrip("/")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="uhaa-t3-collector", description=__doc__.splitlines()[0])
    p.add_argument("--db", type=Path, default=Path(os.environ.get("T3_STATE_DB", str(DEFAULT_T3_DB))))
    p.add_argument("--state-dir", type=Path, default=Path(os.environ.get("T3_COLLECTOR_STATE_DIR", str(DEFAULT_STATE_DIR))))
    p.add_argument(
        "--governance-url",
        default=None,
        help="UNITARES server base URL (or set UNITARES_GOVERNANCE_URL / UNITARES_MCP_URL).",
    )
    p.add_argument("--once", action="store_true", help="Run a single poll pass and exit.")
    p.add_argument("--daemon", action="store_true", help="Poll continuously until SIGTERM/SIGINT.")
    p.add_argument("--interval", type=float, default=10.0, help="Poll interval in seconds for --daemon (default: 10).")
    p.add_argument("--dry-run", action="store_true", help="Print normalized events to stdout without posting to UNITARES.")
    p.add_argument("--backfill", type=int, default=0, help="On cold start (no cursor), inspect the last N orchestration_events.")
    p.add_argument("--verbose", action="store_true")
    return p


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    governance_url = _resolve_governance_url(args.governance_url)
    if not args.dry_run and not governance_url:
        LOGGER.error(
            "UNITARES server URL is required (pass --governance-url or set "
            "UNITARES_GOVERNANCE_URL / UNITARES_MCP_URL)"
        )
        return 2

    operator_token = (os.environ.get("UNITARES_OPERATOR_TOKEN") or "").strip() or None
    if not args.dry_run and not operator_token:
        LOGGER.error("UNITARES_OPERATOR_TOKEN is required for /v1/harness/outcome")
        return 2

    secrets_env_path = os.environ.get("UNITARES_SECRETS_ENV") or str(DEFAULT_SECRETS_FILE)
    bearer_tokens = None if args.dry_run else _resolve_bearer_tokens(
        governance_url or "", secrets_file=Path(secrets_env_path)
    )
    client = None if args.dry_run else GovernanceHttpClient(
        governance_url or "",
        operator_token=operator_token,
        bearer_tokens=bearer_tokens,
    )

    if not args.daemon:
        if not args.db.is_file():
            LOGGER.error("T3 SQLite database not found at %s", args.db)
            return 1
        try:
            chk_conn = open_t3_db_readonly(args.db)
            try:
                has_tbl = chk_conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='orchestration_events'"
                ).fetchone()
            finally:
                chk_conn.close()
            if not has_tbl:
                LOGGER.error("orchestration_events table absent in %s", args.db)
                return 1
            counts = run_once(
                db_path=args.db,
                state_dir=args.state_dir,
                client=client,
                dry_run=args.dry_run,
                backfill=args.backfill,
            )
            if counts["emitted"] or counts["failed"]:
                LOGGER.info(
                    "poll complete: seen=%d emitted=%d deduped=%d failed=%d",
                    counts["seen"],
                    counts["emitted"],
                    counts["deduped"],
                    counts["failed"],
                )
            return 1 if counts["failed"] > 0 else 0
        except sqlite3.OperationalError as exc:
            msg = str(exc).lower()
            if "locked" in msg or "busy" in msg:
                LOGGER.warning("T3 SQLite temporarily busy/locked (fail-open): %s", exc)
                return 0
            LOGGER.error("T3 SQLite error: %s", exc)
            return 1
        except (RuntimeError, OSError) as exc:
            LOGGER.error("Collector run failed: %s", exc)
            return 1

    stop = {"flag": False}

    def _on_sig(_signum: int, _frame: object) -> None:
        stop["flag"] = True

    signal.signal(signal.SIGTERM, _on_sig)
    signal.signal(signal.SIGINT, _on_sig)

    base_interval = max(1.0, args.interval)
    max_backoff = max(60.0, base_interval * 4.0)
    backoff = base_interval
    dry_run_cursor: dict[str, Any] | None = {} if args.dry_run else None
    daemon_runtime: dict[str, Any] = {}
    while not stop["flag"]:
        try:
            counts = run_once(
                db_path=args.db,
                state_dir=args.state_dir,
                client=client,
                dry_run=args.dry_run,
                backfill=args.backfill,
                cursor_state=dry_run_cursor,
                runtime_state=daemon_runtime,
            )
            backoff = base_interval if counts["failed"] == 0 else min(max_backoff, backoff * 2)
        except Exception as exc:
            LOGGER.warning("daemon poll error (backing off %.1fs): %s", backoff, exc)
            backoff = min(max_backoff, backoff * 2)
        deadline = time.monotonic() + backoff
        while not stop["flag"] and time.monotonic() < deadline:
            time.sleep(min(0.5, max(0.0, deadline - time.monotonic())))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
