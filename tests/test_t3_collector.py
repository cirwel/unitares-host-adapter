"""Hermetic tests for `unitares_host_adapter.bindings.t3_collector`."""

from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import uuid

import pytest

from unitares_host_adapter.bindings import t3_collector as collector


@pytest.fixture(autouse=True)
def _isolate_secrets_env(tmp_path: Path, monkeypatch):
    """Keep tests strictly hermetic: never read host secrets or server URLs."""
    monkeypatch.setenv("UNITARES_SECRETS_ENV", str(tmp_path / "nonexistent-secrets.env"))
    monkeypatch.delenv("UNITARES_BEARER", raising=False)
    monkeypatch.delenv("UNITARES_MCP_URL", raising=False)
    monkeypatch.setenv("UNITARES_GOVERNANCE_URL", "http://127.0.0.1:8767")


def _init_fixture_db(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute(
        """
        CREATE TABLE orchestration_events (
            sequence INTEGER PRIMARY KEY,
            event_type TEXT NOT NULL,
            occurred_at TEXT NOT NULL,
            payload_json TEXT NOT NULL
        )
        """
    )
    conn.commit()
    return conn


def _insert_event(
    conn: sqlite3.Connection,
    seq: int,
    ev_type: str,
    payload: dict,
    *,
    occurred_at: str = "2026-12-27T11:00:00.000Z",
) -> None:
    conn.execute(
        "INSERT INTO orchestration_events (sequence, event_type, occurred_at, payload_json) VALUES (?, ?, ?, ?)",
        (seq, ev_type, occurred_at, json.dumps(payload)),
    )
    conn.commit()


class FakeClient:
    def __init__(self, *, fail_on_key: str | None = None) -> None:
        self.harness_uuid = str(uuid.uuid4())
        self.onboard_calls = 0
        self.emitted: list[tuple[str, object]] = []
        self.fail_on_key = fail_on_key

    def onboard_harness(
        self,
        *,
        parent_agent_id: str | None = None,
        resume_session_id: str | None = None,
    ) -> str:
        self.onboard_calls += 1
        return self.harness_uuid

    def emit_external_outcome(self, agent_uuid: str, event) -> dict:
        if self.fail_on_key and event.dedupe_key == self.fail_on_key:
            raise RuntimeError("simulated transient 503")
        self.emitted.append((agent_uuid, event))
        return {"success": True, "outcome_id": f"out-{len(self.emitted)}"}


def test_collector_covers_all_four_providers_delegations_and_never_leaks_prompts(tmp_path: Path):
    db_path = tmp_path / "statev2.sqlite"
    state_dir = tmp_path / "state"
    conn = _init_fixture_db(db_path)

    secret_canary = "TOP_SECRET_PROMPT_CANARY_987654"
    # Cold start seeds cursor to 1; events 2..7 arrive after boot.
    _insert_event(conn, 1, "run.updated", {
        "id": "run-old", "threadId": "t-old", "status": "completed", "providerInstanceId": "codex",
    })

    client = FakeClient()
    init_counts = collector.run_once(db_path=db_path, state_dir=state_dir, client=client)
    assert init_counts == {"seen": 0, "emitted": 0, "deduped": 0, "failed": 0}
    assert client.onboard_calls == 0

    # Non-terminal running event (ignored).
    _insert_event(conn, 2, "run.updated", {
        "id": "run-codex-1", "threadId": "t-codex", "ordinal": 1, "status": "running",
        "providerInstanceId": "codex", "modelSelection": {"instanceId": "codex", "model": "gpt-6.3-astra"},
    })
    # Completed Codex run.
    _insert_event(conn, 3, "run.updated", {
        "id": "run-codex-1", "threadId": "t-codex", "ordinal": 1, "status": "completed",
        "providerInstanceId": "codex", "modelSelection": {"instanceId": "codex", "model": "gpt-6.3-astra"},
        "startedAt": "2026-12-27T11:00:00.000Z", "completedAt": "2026-12-27T11:00:04.500Z",
        "workspacePreparation": {"type": "worktree"},
        "prompt": secret_canary, "title": secret_canary,
    })
    # Failed Antigravity run.
    _insert_event(conn, 4, "run.updated", {
        "id": "run-agy-1", "threadId": "t-agy", "ordinal": 2, "status": "failed",
        "providerInstanceId": "antigravity", "modelSelection": {"instanceId": "antigravity", "model": "gemini-4-neon"},
        "startedAt": "2026-12-27T11:01:00.000Z", "completedAt": "2026-12-27T11:01:02.000Z",
        "error": secret_canary,
    })
    # Completed Grok Build (cursor) run.
    _insert_event(conn, 5, "run.updated", {
        "id": "run-cursor-1", "threadId": "t-cursor", "ordinal": 1, "status": "completed",
        "providerInstanceId": "cursor", "modelSelection": {"instanceId": "cursor", "model": "grok-4.7"},
    })
    # Completed app_owned delegation (delegate_task -> claudeAgent) with sensitive prompt field.
    _insert_event(conn, 6, "subagent.updated", {
        "id": "sub-del-1", "threadId": "t-codex", "runId": "run-codex-1",
        "childThreadId": "t-child-claude", "origin": "app_owned",
        "providerInstanceId": "claudeAgent", "status": "completed",
        "startedAt": "2026-12-27T11:02:00.000Z", "completedAt": "2026-12-27T11:02:10.000Z",
        "prompt": secret_canary,
    })
    # Provider-native subagent (must be skipped to avoid double-counting).
    _insert_event(conn, 7, "subagent.updated", {
        "id": "sub-native-1", "threadId": "t-codex", "runId": "run-codex-1",
        "childThreadId": "t-native", "origin": "provider_native",
        "providerInstanceId": "codex", "status": "completed",
    })
    conn.close()

    counts = collector.run_once(db_path=db_path, state_dir=state_dir, client=client)
    assert counts == {"seen": 4, "emitted": 4, "deduped": 0, "failed": 0}
    assert client.onboard_calls == 1
    assert len(client.emitted) == 4

    providers = [ev.detail["provider"] for _, ev in client.emitted]
    assert providers == ["codex", "antigravity", "cursor", "claudeAgent"]
    assert client.emitted[0][1].outcome_type == "task_completed"
    assert client.emitted[0][1].is_bad is False
    assert client.emitted[0][1].detail["duration_ms"] == 4500
    assert client.emitted[0][1].detail["workspace_mode"] == "worktree"
    assert client.emitted[1][1].outcome_type == "task_failed"
    assert client.emitted[1][1].is_bad is True
    assert client.emitted[3][1].detail["kind"] == "delegation"
    assert client.emitted[3][1].detail["parent_thread_id"] == "t-codex"
    assert client.emitted[3][1].detail["child_thread_id"] == "t-child-claude"

    # Zero prompt/title/error leakage across all emitted payloads.
    dumped = json.dumps([ev.detail for _, ev in client.emitted])
    assert secret_canary not in dumped

    # Persistent identity & cursor survive restart; second poll emits nothing.
    client2 = FakeClient()
    counts2 = collector.run_once(db_path=db_path, state_dir=state_dir, client=client2)
    assert counts2 == {"seen": 0, "emitted": 0, "deduped": 0, "failed": 0}
    assert client2.onboard_calls == 0


def test_transient_emit_failure_stops_batch_and_retries_without_duplicating(tmp_path: Path):
    db_path = tmp_path / "statev2.sqlite"
    state_dir = tmp_path / "state"
    conn = _init_fixture_db(db_path)
    _insert_event(conn, 1, "run.updated", {
        "id": "r1", "threadId": "t1", "status": "completed", "providerInstanceId": "codex",
    })
    _insert_event(conn, 2, "run.updated", {
        "id": "r2", "threadId": "t2", "status": "failed", "providerInstanceId": "antigravity",
    })
    conn.close()

    flaky = FakeClient(fail_on_key="run:r2:failed")
    c1 = collector.run_once(db_path=db_path, state_dir=state_dir, client=flaky, backfill=10)
    assert c1 == {"seen": 2, "emitted": 1, "deduped": 0, "failed": 1}

    # Retry succeeds on r2 without re-emitting r1.
    healthy = FakeClient()
    c2 = collector.run_once(db_path=db_path, state_dir=state_dir, client=healthy)
    assert c2 == {"seen": 1, "emitted": 1, "deduped": 0, "failed": 0}
    assert healthy.emitted[0][1].dedupe_key == "run:r2:failed"


def test_http_client_posts_external_signal_without_confidence(monkeypatch):
    captured: dict = {}

    class FakeResp:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return json.dumps({"success": True, "outcome_id": "abc"}).encode("utf-8")

    def fake_urlopen(req, timeout=10.0):
        captured["url"] = req.full_url
        captured["headers"] = dict(req.header_items())
        captured["body"] = json.loads(req.data.decode("utf-8"))
        return FakeResp()

    monkeypatch.setattr(collector.urllib.request, "urlopen", fake_urlopen)
    client = collector.GovernanceHttpClient("http://127.0.0.1:8767", operator_token="tok-123")
    ev = collector.CollectorEvent(
        dedupe_key="run:r1:completed",
        sequence=10,
        outcome_type="task_completed",
        is_bad=False,
        detail={"harness": "t3_code", "provider": "cursor", "t3_thread_id": "t1", "t3_run_id": "r1"},
    )
    resp = client.emit_external_outcome("11111111-1111-1111-1111-111111111111", ev)
    assert resp["success"] is True
    assert captured["url"] == "http://127.0.0.1:8767/v1/harness/outcome"
    assert captured["headers"].get("X-unitares-operator") == "tok-123"
    assert captured["body"]["verification_source"] == "external_signal"
    assert captured["body"]["detail"]["dedupe_key"] == "run:r1:completed"
    assert "confidence" not in captured["body"]


def test_onboard_unwraps_mcp_content_text_envelope(monkeypatch):
    expected_uuid = "22222222-2222-2222-2222-222222222222"

    class FakeResp:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return json.dumps({
                "name": "start_session",
                "success": True,
                "result": {
                    "content": [{"type": "text", "text": json.dumps({"agent_uuid": expected_uuid})}]
                },
            }).encode("utf-8")

    monkeypatch.setattr(collector.urllib.request, "urlopen", lambda req, timeout=10.0: FakeResp())
    client = collector.GovernanceHttpClient("http://127.0.0.1:8767", operator_token="tok")
    assert client.onboard_harness() == expected_uuid


def test_failed_initial_backfill_persists_start_cursor_and_mid_batch_persists_per_event(tmp_path: Path):
    db_path = tmp_path / "statev2.sqlite"
    state_dir = tmp_path / "state"
    conn = _init_fixture_db(db_path)
    _insert_event(conn, 100, "turn-item.updated", {"noop": True})
    _insert_event(conn, 101, "run.updated", {
        "id": "r1", "threadId": "t1", "status": "completed", "providerInstanceId": "codex",
    })
    _insert_event(conn, 102, "run.updated", {
        "id": "r2", "threadId": "t2", "status": "completed", "providerInstanceId": "cursor",
    })

    # Cold-start backfill fails on first event -> cursor MUST persist start_seq (92) so later
    # default scheduled polls (backfill=0) do not skip r1 and r2!
    flaky1 = FakeClient(fail_on_key="run:r1:completed")
    c1 = collector.run_once(db_path=db_path, state_dir=state_dir, client=flaky1, backfill=10)
    assert c1["failed"] == 1
    saved1 = json.loads((state_dir / "cursor.json").read_text(encoding="utf-8"))
    assert saved1["last_sequence"] == 92

    # Next default scheduled poll (backfill=0) fails on r2 after r1 succeeds -> r1 is already
    # persisted to cursor.json before the batch stops, so crash/restart never re-emits r1.
    flaky2 = FakeClient(fail_on_key="run:r2:completed")
    c2 = collector.run_once(db_path=db_path, state_dir=state_dir, client=flaky2, backfill=0)
    assert c2["emitted"] == 1 and c2["failed"] == 1
    saved2 = json.loads((state_dir / "cursor.json").read_text(encoding="utf-8"))
    assert saved2["last_sequence"] == 101
    assert "run:r1:completed" in saved2["emitted_keys"]

    # Final poll delivers only r2.
    conn.close()
    healthy = FakeClient()
    c3 = collector.run_once(db_path=db_path, state_dir=state_dir, client=healthy, backfill=0)
    assert c3["emitted"] == 1
    assert healthy.emitted[0][1].dedupe_key == "run:r2:completed"


def test_sequence_reset_recovers_after_db_recreation(tmp_path: Path):
    db_path = tmp_path / "statev2.sqlite"
    state_dir = tmp_path / "state"
    conn = _init_fixture_db(db_path)
    _insert_event(conn, 500, "run.updated", {
        "id": "r-old", "threadId": "t-old", "status": "completed", "providerInstanceId": "codex",
    })
    conn.close()

    client = FakeClient()
    collector.run_once(db_path=db_path, state_dir=state_dir, client=client)

    # Recreate DB with lower sequence numbers (simulating T3 DB reset).
    db_path.unlink()
    for suffix in ("-wal", "-shm"):
        p = Path(str(db_path) + suffix)
        if p.exists():
            p.unlink()
    conn2 = _init_fixture_db(db_path)
    _insert_event(conn2, 3, "run.updated", {
        "id": "r-new", "threadId": "t-new", "status": "completed", "providerInstanceId": "antigravity",
    })
    conn2.close()

    counts = collector.run_once(db_path=db_path, state_dir=state_dir, client=client)
    assert counts["emitted"] == 1
    assert client.emitted[0][1].dedupe_key == "run:r-new:completed"


def test_failed_emit_after_db_reset_persists_reset_cursor_not_obsolete_watermark(tmp_path: Path):
    db_path = tmp_path / "statev2.sqlite"
    state_dir = tmp_path / "state"
    conn = _init_fixture_db(db_path)
    _insert_event(conn, 500, "run.updated", {
        "id": "r-old", "threadId": "t-old", "status": "completed", "providerInstanceId": "codex",
    })
    conn.close()

    collector.run_once(db_path=db_path, state_dir=state_dir, client=FakeClient())

    # Recreate DB with sequence 3, then simulate offline UNITARES during first retry.
    db_path.unlink()
    for suffix in ("-wal", "-shm"):
        p = Path(str(db_path) + suffix)
        if p.exists():
            p.unlink()
    conn2 = _init_fixture_db(db_path)
    _insert_event(conn2, 3, "run.updated", {
        "id": "r-new", "threadId": "t-new", "status": "completed", "providerInstanceId": "antigravity",
    })

    flaky = FakeClient(fail_on_key="run:r-new:completed")
    c1 = collector.run_once(db_path=db_path, state_dir=state_dir, client=flaky)
    assert c1["failed"] == 1
    saved_cursor = json.loads((state_dir / "cursor.json").read_text(encoding="utf-8"))
    # Cursor MUST have dropped to 0 (reset start), NOT retained obsolete 500!
    assert saved_cursor["last_sequence"] == 0

    # Even if DB advances past 500 before UNITARES comes back, event 3 is STILL delivered.
    _insert_event(conn2, 505, "turn-item.updated", {"noop": True})
    conn2.close()

    healthy = FakeClient()
    c2 = collector.run_once(db_path=db_path, state_dir=state_dir, client=healthy)
    assert c2["emitted"] == 1
    assert healthy.emitted[0][1].dedupe_key == "run:r-new:completed"
    assert json.loads((state_dir / "cursor.json").read_text(encoding="utf-8"))["last_sequence"] == 505


def test_poll_uses_single_read_snapshot_without_second_max_query(tmp_path: Path, monkeypatch):
    db_path = tmp_path / "statev2.sqlite"
    conn = _init_fixture_db(db_path)
    _insert_event(conn, 10, "turn-item.updated", {"noop": True})
    conn.close()

    sql_log: list[str] = []
    injected = {"done": False}
    real_open = collector.open_t3_db_readonly

    def traced_open(path: Path) -> sqlite3.Connection:
        ro = real_open(path)

        def _trace(stmt: str) -> None:
            sql_log.append(stmt)
            # Simulate a concurrent T3 writer committing seq 20 right after the
            # snapshot's initial MAX(sequence) read inside BEGIN DEFERRED.
            if not injected["done"] and "MAX(sequence)" in stmt:
                injected["done"] = True
                w = sqlite3.connect(str(db_path))
                _insert_event(w, 20, "run.updated", {
                    "id": "r-concurrent", "threadId": "t1", "status": "completed", "providerInstanceId": "codex",
                })
                w.close()

        ro.set_trace_callback(_trace)
        return ro

    monkeypatch.setattr(collector, "open_t3_db_readonly", traced_open)
    start_seq, new_seq, db_id, events = collector.poll_t3_events(db_path, last_sequence=5)
    assert any("BEGIN DEFERRED" in s for s in sql_log)
    assert sum(1 for s in sql_log if "MAX(sequence)" in s) == 1
    assert injected["done"] is True
    assert start_seq == 5
    # Snapshot watermark stays at 10 (never jumps to 20 and skips r-concurrent).
    assert new_seq == 10
    assert db_id is not None
    assert events == []

    # Next poll observes the concurrently written seq 20 cleanly.
    monkeypatch.undo()
    _, new_seq2, _, events2 = collector.poll_t3_events(db_path, last_sequence=new_seq, last_db_identity=db_id)
    assert new_seq2 == 20
    assert [ev.dedupe_key for ev in events2] == ["run:r-concurrent:completed"]


def test_db_replacement_detected_even_when_new_db_exceeds_old_watermark(tmp_path: Path):
    db_path = tmp_path / "statev2.sqlite"
    state_dir = tmp_path / "state"
    conn = _init_fixture_db(db_path)
    # Include an earlier row at sequence 1 so min_seq starts at 1 (< replacement's min_seq=3).
    _insert_event(conn, 1, "turn-item.updated", {"noop": True})
    _insert_event(conn, 500, "run.updated", {
        "id": "r-old", "threadId": "t-old", "status": "completed", "providerInstanceId": "codex",
    })
    conn.close()
    collector.run_once(db_path=db_path, state_dir=state_dir, client=FakeClient())

    # Replace DB file with a brand-new DB starting at higher min_seq=3 and already at sequence 505!
    replacement = tmp_path / "statev2_new.sqlite"
    conn2 = _init_fixture_db(replacement)
    _insert_event(conn2, 3, "run.updated", {
        "id": "r-replacement", "threadId": "t-rep", "status": "completed", "providerInstanceId": "cursor",
    }, occurred_at="2026-12-27T12:00:00.000Z")
    _insert_event(conn2, 505, "turn-item.updated", {"noop": True})
    conn2.close()
    replacement.replace(db_path)

    client = FakeClient()
    counts = collector.run_once(db_path=db_path, state_dir=state_dir, client=client)
    assert counts["emitted"] == 1
    assert client.emitted[0][1].dedupe_key == "run:r-replacement:completed"


def test_empty_or_non_affirmative_ack_does_not_advance_cursor(tmp_path: Path):
    db_path = tmp_path / "statev2.sqlite"
    state_dir = tmp_path / "state"
    conn = _init_fixture_db(db_path)
    _insert_event(conn, 1, "run.updated", {
        "id": "r1", "threadId": "t1", "status": "completed", "providerInstanceId": "codex",
    })
    conn.close()

    class EmptyAckClient(FakeClient):
        def emit_external_outcome(self, agent_uuid: str, event) -> dict:
            return {}

    counts = collector.run_once(db_path=db_path, state_dir=state_dir, client=EmptyAckClient(), backfill=5)
    assert counts["emitted"] == 0
    assert counts["failed"] == 1
    saved = json.loads((state_dir / "cursor.json").read_text(encoding="utf-8"))
    assert saved["last_sequence"] == 0
    assert saved["emitted_keys"] == []


def test_replacement_db_seen_before_schema_creation_still_resets_watermark(tmp_path: Path):
    db_path = tmp_path / "statev2.sqlite"
    state_dir = tmp_path / "state"
    conn = _init_fixture_db(db_path)
    _insert_event(conn, 500, "run.updated", {
        "id": "r-old", "threadId": "t-old", "status": "completed", "providerInstanceId": "codex",
    })
    conn.close()
    collector.run_once(db_path=db_path, state_dir=state_dir, client=FakeClient())
    old_cursor = json.loads((state_dir / "cursor.json").read_text(encoding="utf-8"))
    old_db_id = old_cursor["db_identity"]

    # Replace DB file with an empty SQLite file (no orchestration_events table yet).
    replacement = tmp_path / "statev2_empty.sqlite"
    empty_conn = sqlite3.connect(str(replacement))
    empty_conn.execute("CREATE TABLE other_table (x INTEGER)")
    empty_conn.commit()
    empty_conn.close()
    replacement.replace(db_path)

    # First poll while table is absent must NOT overwrite db_identity with the new inode.
    c1 = collector.run_once(db_path=db_path, state_dir=state_dir, client=FakeClient())
    assert c1 == {"seen": 0, "emitted": 0, "deduped": 0, "failed": 0}
    mid_cursor = json.loads((state_dir / "cursor.json").read_text(encoding="utf-8"))
    assert mid_cursor["db_identity"] == old_db_id
    assert mid_cursor["last_sequence"] == 500

    # Now schema initializes with new content and surpasses 500 before the next poll.
    conn2 = _init_fixture_db(db_path)
    _insert_event(conn2, 4, "run.updated", {
        "id": "r-after-init", "threadId": "t-new", "status": "completed", "providerInstanceId": "cursor",
    }, occurred_at="2026-12-27T12:05:00.000Z")
    _insert_event(conn2, 510, "turn-item.updated", {"noop": True})
    conn2.close()

    client = FakeClient()
    c2 = collector.run_once(db_path=db_path, state_dir=state_dir, client=client)
    assert c2["emitted"] == 1
    assert client.emitted[0][1].dedupe_key == "run:r-after-init:completed"


def test_main_once_exits_nonzero_on_emit_failure(tmp_path: Path, monkeypatch):
    db_path = tmp_path / "statev2.sqlite"
    state_dir = tmp_path / "state"
    conn = _init_fixture_db(db_path)
    _insert_event(conn, 1, "run.updated", {
        "id": "r-fail", "threadId": "t1", "status": "completed", "providerInstanceId": "codex",
    })
    conn.close()

    monkeypatch.setenv("UNITARES_OPERATOR_TOKEN", "tok-test")
    monkeypatch.setattr(
        collector,
        "GovernanceHttpClient",
        lambda url, operator_token=None, **kwargs: FakeClient(fail_on_key="run:r-fail:completed"),
    )
    rc = collector.main([
        "--db", str(db_path),
        "--state-dir", str(state_dir),
        "--once",
        "--backfill", "5",
    ])
    assert rc == 1


def test_cold_start_with_missing_db_does_not_enable_historical_backfill(tmp_path: Path):
    db_path = tmp_path / "statev2.sqlite"
    state_dir = tmp_path / "state"

    # First poll before DB exists must NOT persist last_sequence=0.
    c1 = collector.run_once(db_path=db_path, state_dir=state_dir, client=FakeClient())
    assert c1 == {"seen": 0, "emitted": 0, "deduped": 0, "failed": 0}
    assert not (state_dir / "cursor.json").exists()

    # Now a pre-populated DB appears; with default backfill=0, historical events must NOT emit.
    conn = _init_fixture_db(db_path)
    _insert_event(conn, 1, "run.updated", {
        "id": "r-hist", "threadId": "t1", "status": "completed", "providerInstanceId": "codex",
    })
    conn.close()

    client = FakeClient()
    c2 = collector.run_once(db_path=db_path, state_dir=state_dir, client=client)
    assert c2 == {"seen": 0, "emitted": 0, "deduped": 0, "failed": 0}
    assert client.emitted == []
    saved = json.loads((state_dir / "cursor.json").read_text(encoding="utf-8"))
    assert saved["last_sequence"] == 1


def test_copying_same_db_to_new_inode_does_not_replay_history(tmp_path: Path):
    import shutil

    db_path = tmp_path / "statev2.sqlite"
    state_dir = tmp_path / "state"
    conn = _init_fixture_db(db_path)
    _insert_event(conn, 1, "run.updated", {
        "id": "r-hist", "threadId": "t1", "status": "completed", "providerInstanceId": "codex",
    })
    conn.close()
    # Cold start skips history (backfill=0) and records content db_identity.
    collector.run_once(db_path=db_path, state_dir=state_dir, client=FakeClient())

    # Copy DB to a new file/inode (simulating restore or macOS st_dev remount change).
    copy_path = tmp_path / "statev2_copy.sqlite"
    shutil.copy2(db_path, copy_path)
    copy_path.replace(db_path)

    client = FakeClient()
    c2 = collector.run_once(db_path=db_path, state_dir=state_dir, client=client)
    assert c2["emitted"] == 0
    assert client.emitted == []


def test_user_cancellations_not_emitted_as_bad_and_4xx_handling(tmp_path: Path):
    import io

    db_path = tmp_path / "statev2.sqlite"
    state_dir = tmp_path / "state"
    conn = _init_fixture_db(db_path)
    _insert_event(conn, 1, "run.updated", {
        "id": "r-cancel", "threadId": "t1", "status": "cancelled", "providerInstanceId": "codex",
    })
    _insert_event(conn, 2, "run.updated", {
        "id": "r-good-1", "threadId": "t2", "status": "completed", "providerInstanceId": "codex",
    })
    _insert_event(conn, 3, "run.updated", {
        "id": "r-bad-payload", "threadId": "t3", "status": "completed", "providerInstanceId": "antigravity",
    })
    _insert_event(conn, 4, "run.updated", {
        "id": "r-good-2", "threadId": "t4", "status": "completed", "providerInstanceId": "cursor",
    })
    conn.close()

    class RejectSingle422Client(FakeClient):
        def emit_external_outcome(self, agent_uuid: str, event) -> dict:
            if event.dedupe_key == "run:r-bad-payload:completed":
                raise collector.urllib.error.HTTPError(
                    "http://127.0.0.1:8767/v1/harness/outcome",
                    422, "Unprocessable Entity", {}, io.BytesIO(b"bad field"),
                )
            return super().emit_external_outcome(agent_uuid, event)

    # Single poison-pill 422 after a successful emit dead-letters only the bad event without marking emitted.
    client = RejectSingle422Client()
    counts = collector.run_once(db_path=db_path, state_dir=state_dir, client=client, backfill=10)
    assert counts["seen"] == 3
    assert counts["emitted"] == 2
    assert counts["failed"] == 1
    assert [ev.dedupe_key for _, ev in client.emitted] == ["run:r-good-1:completed", "run:r-good-2:completed"]
    saved = json.loads((state_dir / "cursor.json").read_text(encoding="utf-8"))
    assert "run:r-bad-payload:completed" not in saved["emitted_keys"]
    dl_lines = (state_dir / "dead_letter.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(dl_lines) == 1 and "r-bad-payload" in dl_lines[0]

    # Systemic 422 (multiple events fail before any emit succeeds) halts batch and retains all pending events!
    state_dir2 = tmp_path / "state-systemic"

    class Systemic422Client(FakeClient):
        def emit_external_outcome(self, agent_uuid: str, event) -> dict:
            raise collector.urllib.error.HTTPError(
                "http://127.0.0.1:8767/v1/harness/outcome",
                422, "Unprocessable Entity", {}, io.BytesIO(b"schema mismatch"),
            )

    c_sys = collector.run_once(db_path=db_path, state_dir=state_dir2, client=Systemic422Client(), backfill=10)
    assert c_sys["emitted"] == 0 and c_sys["failed"] == 1
    assert not (state_dir2 / "dead_letter.jsonl").exists()
    healthy = FakeClient()
    c_rec = collector.run_once(db_path=db_path, state_dir=state_dir2, client=healthy)
    assert c_rec["emitted"] == 3

    # Leading poison-pill 422 (at index 0!) followed by a healthy event dead-letters index 0 and delivers the rest!
    state_dir3 = tmp_path / "state-leading-poison"

    class LeadingPoisonClient(FakeClient):
        def emit_external_outcome(self, agent_uuid: str, event) -> dict:
            if event.dedupe_key == "run:r-good-1:completed":
                raise collector.urllib.error.HTTPError(
                    "http://127.0.0.1:8767/v1/harness/outcome",
                    422, "Unprocessable Entity", {}, io.BytesIO(b"bad leading event"),
                )
            return super().emit_external_outcome(agent_uuid, event)

    lead_client = LeadingPoisonClient()
    c_lead = collector.run_once(db_path=db_path, state_dir=state_dir3, client=lead_client, backfill=10)
    assert c_lead["emitted"] == 2 and c_lead["failed"] == 1
    assert [ev.dedupe_key for _, ev in lead_client.emitted] == ["run:r-bad-payload:completed", "run:r-good-2:completed"]
    dl_lead = (state_dir3 / "dead_letter.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(dl_lead) == 1 and "r-good-1" in dl_lead[0]


def test_corrupt_cursor_and_permanent_sqlite_schema_error_fail_nonzero(tmp_path: Path, monkeypatch):
    db_path = tmp_path / "statev2.sqlite"
    state_dir = tmp_path / "state"
    state_dir.mkdir()

    monkeypatch.setenv("UNITARES_OPERATOR_TOKEN", "tok-test")
    # Missing DB file exits 1 in --once mode.
    assert collector.main(["--db", str(db_path), "--state-dir", str(state_dir), "--once"]) == 1

    # DB missing orchestration_events table exits 1 in --once mode.
    empty_conn = sqlite3.connect(str(db_path))
    empty_conn.execute("CREATE TABLE other (x INTEGER)")
    empty_conn.commit()
    empty_conn.close()
    assert collector.main(["--db", str(db_path), "--state-dir", str(state_dir), "--once"]) == 1
    db_path.unlink()

    # Corrupt cursor JSON and malformed cursor field type both exit 1.
    conn = _init_fixture_db(db_path)
    conn.close()
    (state_dir / "cursor.json").write_text("{corrupt json", encoding="utf-8")
    assert collector.main(["--db", str(db_path), "--state-dir", str(state_dir), "--once"]) == 1
    (state_dir / "cursor.json").write_text(json.dumps({"last_sequence": "100"}), encoding="utf-8")
    assert collector.main(["--db", str(db_path), "--state-dir", str(state_dir), "--once"]) == 1

    # Permanent SQLite schema error (missing column) also returns 1, never 0.
    (state_dir / "cursor.json").unlink()
    db_path.unlink()
    bad_conn = sqlite3.connect(str(db_path))
    bad_conn.execute("CREATE TABLE orchestration_events (wrong_col INTEGER)")
    bad_conn.commit()
    bad_conn.close()
    assert collector.main(["--db", str(db_path), "--state-dir", str(state_dir), "--once"]) == 1


def test_onboarding_http_404_retains_pending_events_without_discarding(tmp_path: Path):
    import io

    db_path = tmp_path / "statev2.sqlite"
    state_dir = tmp_path / "state"
    conn = _init_fixture_db(db_path)
    _insert_event(conn, 1, "run.updated", {
        "id": "r-pending", "threadId": "t1", "status": "completed", "providerInstanceId": "codex",
    })
    conn.close()

    class BrokenOnboardClient(FakeClient):
        def onboard_harness(self, *, parent_agent_id: str | None = None) -> str:
            raise collector.urllib.error.HTTPError(
                "http://127.0.0.1:8767/v1/tools/call",
                404, "Not Found", {}, io.BytesIO(b"missing"),
            )

    c1 = collector.run_once(db_path=db_path, state_dir=state_dir, client=BrokenOnboardClient(), backfill=5)
    assert c1["emitted"] == 0
    assert c1["deduped"] == 0
    assert c1["failed"] == 1

    # Once onboarding recovers, the retained event is delivered.
    healthy = FakeClient()
    c2 = collector.run_once(db_path=db_path, state_dir=state_dir, client=healthy)
    assert c2["emitted"] == 1
    assert healthy.emitted[0][1].dedupe_key == "run:r-pending:completed"


def test_repeated_404_on_outcome_route_retains_pending_events(tmp_path: Path):
    import io

    db_path = tmp_path / "statev2.sqlite"
    state_dir = tmp_path / "state"
    conn = _init_fixture_db(db_path)
    _insert_event(conn, 1, "run.updated", {
        "id": "r-route-404", "threadId": "t1", "status": "completed", "providerInstanceId": "codex",
    })
    conn.close()

    class MissingRouteClient(FakeClient):
        def emit_external_outcome(self, agent_uuid: str, event) -> dict:
            raise collector.urllib.error.HTTPError(
                "http://127.0.0.1:8767/v1/harness/outcome",
                404, "Not Found", {}, io.BytesIO(b"no route"),
            )

    missing_client = MissingRouteClient()
    c1 = collector.run_once(db_path=db_path, state_dir=state_dir, client=missing_client, backfill=5)
    assert c1["emitted"] == 0
    assert c1["deduped"] == 0
    assert c1["failed"] == 1
    first_id = json.loads((state_dir / "identity.json").read_text(encoding="utf-8"))["agent_uuid"]
    # Second poll against the same missing route must NOT create a new orphan identity!
    c1b = collector.run_once(db_path=db_path, state_dir=state_dir, client=missing_client)
    assert c1b["failed"] == 1
    assert missing_client.onboard_calls == 1
    assert json.loads((state_dir / "identity.json").read_text(encoding="utf-8"))["agent_uuid"] == first_id

    # Once the route is back, the event is still pending and delivered.
    healthy = FakeClient()
    c2 = collector.run_once(db_path=db_path, state_dir=state_dir, client=healthy)
    assert c2["emitted"] == 1
    assert healthy.emitted[0][1].dedupe_key == "run:r-route-404:completed"


def test_restoring_older_db_backup_on_same_lineage_does_not_replay_skipped_history(tmp_path: Path):
    import shutil

    db_path = tmp_path / "statev2.sqlite"
    backup_path = tmp_path / "statev2_backup.sqlite"
    state_dir = tmp_path / "state"
    conn = _init_fixture_db(db_path)
    _insert_event(conn, 1, "run.updated", {
        "id": "r-old-1", "threadId": "t1", "status": "completed", "providerInstanceId": "codex",
    })
    _insert_event(conn, 2, "run.updated", {
        "id": "r-old-2", "threadId": "t2", "status": "completed", "providerInstanceId": "cursor",
    })
    conn.close()
    shutil.copy2(db_path, backup_path)

    # DB advances to seq 3, then collector cold-starts (skipping history 1..3).
    conn = sqlite3.connect(str(db_path))
    _insert_event(conn, 3, "run.updated", {
        "id": "r-old-3", "threadId": "t3", "status": "completed", "providerInstanceId": "antigravity",
    })
    conn.close()
    collector.run_once(db_path=db_path, state_dir=state_dir, client=FakeClient())

    # Restore older backup (ending at seq 2, same genesis row 1): must re-anchor at 2 without replaying!
    shutil.copy2(backup_path, db_path)
    for suffix in ("-wal", "-shm"):
        p = Path(str(db_path) + suffix)
        if p.exists():
            p.unlink()
    client = FakeClient()
    c = collector.run_once(db_path=db_path, state_dir=state_dir, client=client)
    assert c["emitted"] == 0
    assert client.emitted == []
    saved = json.loads((state_dir / "cursor.json").read_text(encoding="utf-8"))
    assert saved["last_sequence"] == 2

    # If a brand-new run completes on the restored backup BEFORE polling, it IS emitted (timestamp > prior watermark).
    shutil.copy2(backup_path, db_path)
    conn_b = sqlite3.connect(str(db_path))
    _insert_event(conn_b, 3, "run.updated", {
        "id": "r-post-restore", "threadId": "t4", "status": "completed", "providerInstanceId": "cursor",
    }, occurred_at="2026-12-27T13:00:00.000Z")
    conn_b.close()
    # Pretend prior cursor was at seq 500 with timestamp 11:00:00Z and same genesis row 1.
    cur_json = json.loads((state_dir / "cursor.json").read_text(encoding="utf-8"))
    cur_json["last_sequence"] = 500
    (state_dir / "cursor.json").write_text(json.dumps(cur_json), encoding="utf-8")

    client2 = FakeClient()
    c2 = collector.run_once(db_path=db_path, state_dir=state_dir, client=client2)
    assert c2["emitted"] == 1
    assert [ev.dedupe_key for _, ev in client2.emitted] == ["run:r-post-restore:completed"]


def test_dry_run_daemon_preserves_in_memory_watermark_without_writing_disk_cursor(tmp_path: Path, capsys):
    db_path = tmp_path / "statev2.sqlite"
    state_dir = tmp_path / "state"
    conn = _init_fixture_db(db_path)
    _insert_event(conn, 1, "run.updated", {
        "id": "r-before", "threadId": "t1", "status": "completed", "providerInstanceId": "codex",
    })

    mem_cursor: dict = {}
    c1 = collector.run_once(db_path=db_path, state_dir=state_dir, client=None, dry_run=True, cursor_state=mem_cursor)
    assert c1["emitted"] == 0
    assert not (state_dir / "cursor.json").exists()
    assert mem_cursor["last_sequence"] == 1

    # Event arriving after cold start is observed on the next dry-run daemon poll.
    _insert_event(conn, 2, "run.updated", {
        "id": "r-after", "threadId": "t2", "status": "completed", "providerInstanceId": "cursor",
    })
    conn.close()

    c2 = collector.run_once(db_path=db_path, state_dir=state_dir, client=None, dry_run=True, cursor_state=mem_cursor)
    assert c2["emitted"] == 1
    assert not (state_dir / "cursor.json").exists()
    assert mem_cursor["last_sequence"] == 2
    assert "r-after" in capsys.readouterr().out


def test_onboard_sends_bearer_token_and_falls_back_on_401(monkeypatch):
    import io

    expected_uuid = "33333333-3333-3333-3333-333333333333"
    seen_auth: list[tuple[str | None, str | None]] = []

    class FakeResp:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return json.dumps({"name": "start_session", "success": True, "result": {"uuid": expected_uuid}}).encode("utf-8")

    def fake_urlopen(req, timeout=10.0):
        hdrs = {k.lower(): v for k, v in req.header_items()}
        body = json.loads(req.data.decode("utf-8"))
        auth = hdrs.get("authorization")
        op = hdrs.get("x-unitares-operator")
        if body.get("name") == "start_session":
            seen_auth.append((auth, op))
        if auth == "Bearer http-tok":
            raise collector.urllib.error.HTTPError(
                req.full_url, 401, "Unauthorized", {}, io.BytesIO(b'{"error":"invalid bearer"}')
            )
        return FakeResp()

    monkeypatch.setenv("UNITARES_HTTP_API_TOKEN", "http-tok")
    monkeypatch.setenv("UNITARES_MCP_BEARER_TOKEN", "mcp-tok")
    monkeypatch.delenv("UNITARES_REST_STRICT", raising=False)
    monkeypatch.setattr(collector.urllib.request, "urlopen", fake_urlopen)

    # Loopback tries HTTP token first, falls back to MCP token on 401, and never sends X-Unitares-Operator.
    client = collector.GovernanceHttpClient("http://127.0.0.1:8767", operator_token="op-secret")
    assert client.onboard_harness() == expected_uuid
    assert seen_auth == [("Bearer http-tok", None), ("Bearer mcp-tok", None)]

    # Winning bearer token is promoted so the next onboard succeeds without another 401.
    seen_auth.clear()
    assert client.onboard_harness() == expected_uuid
    assert seen_auth == [("Bearer mcp-tok", None)]

    # Under UNITARES_REST_STRICT=1, MCP bearer is tried first directly.
    monkeypatch.setenv("UNITARES_REST_STRICT", "1")
    seen_auth.clear()
    strict_client = collector.GovernanceHttpClient("http://127.0.0.1:8767", operator_token="op-secret")
    assert strict_client.onboard_harness() == expected_uuid
    assert seen_auth == [("Bearer mcp-tok", None)]


def test_resolve_bearer_tokens_reads_single_or_both_tokens_from_private_secrets_file(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("UNITARES_HTTP_API_TOKEN", raising=False)
    monkeypatch.delenv("UNITARES_MCP_BEARER_TOKEN", raising=False)
    monkeypatch.delenv("UNITARES_REST_STRICT", raising=False)

    # Single HTTP bearer token configured in private 0600 secrets.env works without MCP token.
    sec = tmp_path / "secrets.env"
    sec.write_text("UNITARES_OPERATOR_TOKEN='op'\nUNITARES_HTTP_API_TOKEN='only-http'\n", encoding="utf-8")
    sec.chmod(0o600)
    assert collector._resolve_bearer_tokens("http://127.0.0.1:8767", secrets_file=sec) == ["only-http"]

    # Single MCP bearer token configured works without HTTP token.
    sec.write_text("export UNITARES_MCP_BEARER_TOKEN=\"only-mcp\"\n", encoding="utf-8")
    assert collector._resolve_bearer_tokens("http://127.0.0.1:8767", secrets_file=sec) == ["only-mcp"]

    # World-readable secrets file is ignored safely.
    sec.chmod(0o644)
    assert collector._resolve_bearer_tokens("http://127.0.0.1:8767", secrets_file=sec) == []


def test_deduped_rows_do_not_exhaust_batch_or_starve_healthy_event_after_leading_422(tmp_path: Path):
    import io

    db_path = tmp_path / "statev2.sqlite"
    state_dir = tmp_path / "state"
    conn = _init_fixture_db(db_path)

    # Seq 1: already-emitted event recorded in cursor.json.
    _insert_event(conn, 1, "run.updated", {
        "id": "r-dup", "threadId": "t0", "status": "completed", "providerInstanceId": "codex",
    })
    c0 = collector.run_once(db_path=db_path, state_dir=state_dir, client=FakeClient(), backfill=1)
    assert c0["emitted"] == 1

    # Seq 2: poison-pill event returning HTTP 422.
    _insert_event(conn, 2, "run.updated", {
        "id": "r-bad", "threadId": "t1", "status": "completed", "providerInstanceId": "codex",
    })
    # Seq 3..501: 499 already-emitted duplicate terminal updates.
    for seq in range(3, 502):
        _insert_event(conn, seq, "run.updated", {
            "id": "r-dup", "threadId": "t0", "status": "completed", "providerInstanceId": "codex",
        })
    # Seq 502: healthy fresh event past MAX_BATCH_EVENTS=500 total rows.
    _insert_event(conn, 502, "run.updated", {
        "id": "r-good", "threadId": "t2", "status": "completed", "providerInstanceId": "cursor",
    })
    conn.close()

    class RejectBadClient(FakeClient):
        def emit_external_outcome(self, agent_uuid: str, event) -> dict:
            if event.dedupe_key == "run:r-bad:completed":
                raise collector.urllib.error.HTTPError(
                    "http://127.0.0.1:8767/v1/harness/outcome",
                    422,
                    "Unprocessable Entity",
                    {},
                    io.BytesIO(b'{"error":"bad payload"}'),
                )
            return super().emit_external_outcome(agent_uuid, event)

    client = RejectBadClient()
    c1 = collector.run_once(db_path=db_path, state_dir=state_dir, client=client)
    assert c1["emitted"] == 1
    assert c1["deduped"] == 499
    assert c1["failed"] == 1
    assert [ev.dedupe_key for _, ev in client.emitted] == ["run:r-good:completed"]
    saved = json.loads((state_dir / "cursor.json").read_text(encoding="utf-8"))
    assert saved["last_sequence"] == 502
    dl_lines = (state_dir / "dead_letter.jsonl").read_text(encoding="utf-8").strip().splitlines()
    assert len(dl_lines) == 1
    assert json.loads(dl_lines[0])["dedupe_key"] == "run:r-bad:completed"


def test_repeated_fresh_duplicates_are_collapsed_and_bounded_in_memory(tmp_path: Path):
    db_path = tmp_path / "statev2.sqlite"
    state_dir = tmp_path / "state"
    conn = _init_fixture_db(db_path)
    for seq in range(1, 501):
        _insert_event(conn, seq, "run.updated", {
            "id": "r-spam", "threadId": "t1", "status": "completed", "providerInstanceId": "codex",
        })
    conn.close()

    start_seq, new_seq, _, events = collector.poll_t3_events(
        db_path, last_sequence=0, batch_limit=2
    )
    assert start_seq == 0
    assert new_seq == 500
    # 1 fresh event + 1 collapsed duplicate placeholder (never 500 objects in memory).
    assert len(events) == 2
    assert events[0].dedupe_only is False
    assert events[1].dedupe_only is True
    assert events[1].collapsed_dedupes == 498

    client = FakeClient()
    c1 = collector.run_once(db_path=db_path, state_dir=state_dir, client=client, backfill=500)
    assert c1["emitted"] == 1
    assert c1["deduped"] == 499
    assert c1["failed"] == 0
    saved = json.loads((state_dir / "cursor.json").read_text(encoding="utf-8"))
    assert saved["last_sequence"] == 500


def test_daemon_runtime_state_prevents_repost_on_cursor_write_error_and_orphan_identity(tmp_path: Path, monkeypatch):
    db_path = tmp_path / "statev2.sqlite"
    state_dir = tmp_path / "state"
    conn = _init_fixture_db(db_path)
    _insert_event(conn, 1, "run.updated", {
        "id": "r-once", "threadId": "t1", "status": "completed", "providerInstanceId": "codex",
    })
    conn.close()

    # Corrupt identity.json must raise RuntimeError rather than minting an orphan identity.
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / "identity.json").write_text("{corrupt", encoding="utf-8")
    client = FakeClient()
    with pytest.raises(RuntimeError, match="corrupt or unreadable harness identity"):
        collector.ensure_harness_identity(state_dir, client)
    assert client.onboard_calls == 0
    (state_dir / "identity.json").unlink()

    # If identity.json write fails after onboard_harness(), runtime_state caches the UUID
    # so the next poll retries persistence without calling onboard_harness() again.
    runtime_state: dict = {}
    real_write_id = collector._write_harness_identity
    monkeypatch.setattr(collector, "_write_harness_identity", lambda *a, **kw: (_ for _ in ()).throw(OSError("ENOSPC")))
    with pytest.raises(OSError):
        collector.ensure_harness_identity(state_dir, client, runtime_state=runtime_state)
    assert client.onboard_calls == 1
    monkeypatch.setattr(collector, "_write_harness_identity", real_write_id)
    assert collector.ensure_harness_identity(state_dir, client, runtime_state=runtime_state) == client.harness_uuid
    assert client.onboard_calls == 1

    # Seed cursor at seq 0, then fail cursor.json writes after POST succeeds:
    # daemon runtime_state remembers the emitted key so the next poll does NOT re-post!
    (state_dir / "cursor.json").write_text(json.dumps({"last_sequence": 0, "emitted_keys": []}), encoding="utf-8")
    real_atomic = collector._atomic_write_json
    monkeypatch.setattr(collector, "_atomic_write_json", lambda *a, **kw: (_ for _ in ()).throw(OSError("EROFS")))
    c1 = collector.run_once(db_path=db_path, state_dir=state_dir, client=client, runtime_state=runtime_state)
    assert c1["emitted"] == 1
    assert c1["failed"] == 1
    assert len(client.emitted) == 1

    # Second poll while disk is still read-only: deduped via runtime_state, zero duplicate POSTs.
    c2 = collector.run_once(db_path=db_path, state_dir=state_dir, client=client, runtime_state=runtime_state)
    assert c2["emitted"] == 0
    assert c2["deduped"] == 1
    assert len(client.emitted) == 1

    # Once disk recovers, cursor advances cleanly to 1 with the emitted key persisted.
    monkeypatch.setattr(collector, "_atomic_write_json", real_atomic)
    c3 = collector.run_once(db_path=db_path, state_dir=state_dir, client=client, runtime_state=runtime_state)
    assert c3["emitted"] == 0
    assert c3["failed"] == 0
    assert json.loads((state_dir / "cursor.json").read_text(encoding="utf-8"))["last_sequence"] == 1


def test_reonboard_preserves_candidate_identity_on_disk_write_failure_and_retry_timeout(tmp_path: Path, monkeypatch):
    import io

    db_path = tmp_path / "statev2.sqlite"
    state_dir = tmp_path / "state"
    conn = _init_fixture_db(db_path)
    _insert_event(conn, 1, "run.updated", {
        "id": "r-reonb", "threadId": "t1", "status": "completed", "providerInstanceId": "codex",
    })
    conn.close()

    old_uuid = str(uuid.uuid4())
    new_uuid = str(uuid.uuid4())
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / "identity.json").write_text(json.dumps({"agent_uuid": old_uuid}), encoding="utf-8")
    (state_dir / "cursor.json").write_text(json.dumps({"last_sequence": 0, "emitted_keys": []}), encoding="utf-8")

    class ReonboardClient(FakeClient):
        def __init__(self):
            super().__init__()
            self.fail_retry_timeout = True
            self.post_uuids: list[str] = []

        def onboard_harness(self, *, parent_agent_id=None, resume_session_id=None) -> str:
            self.onboard_calls += 1
            return new_uuid

        def emit_external_outcome(self, agent_uuid: str, event) -> dict:
            self.post_uuids.append(agent_uuid)
            if agent_uuid == old_uuid:
                raise collector.urllib.error.HTTPError(
                    "http://127.0.0.1:8767/v1/harness/outcome",
                    404,
                    "Not Found",
                    {},
                    io.BytesIO(b'{"error":"agent not found"}'),
                )
            if self.fail_retry_timeout:
                raise TimeoutError("simulated timeout after re-onboard")
            self.emitted.append((agent_uuid, event))
            return {"success": True}

    runtime_state: dict = {}
    client = ReonboardClient()
    real_atomic = collector._atomic_write_json
    # Both identity.json write AND cursor.json write fail while disk is read-only.
    monkeypatch.setattr(collector, "_atomic_write_json", lambda *a, **kw: (_ for _ in ()).throw(OSError("EROFS")))

    # Poll 1: old_uuid gets 404 agent-not-found -> onboards new_uuid -> identity write fails ->
    # retry POST times out. Candidate must be kept in runtime_state["pending_agent_uuid"].
    c1 = collector.run_once(db_path=db_path, state_dir=state_dir, client=client, runtime_state=runtime_state)
    assert c1["failed"] >= 1
    assert client.onboard_calls == 1
    assert runtime_state["pending_agent_uuid"] == new_uuid

    # Poll 2: disk recovers; ensure_harness_identity persists pending new_uuid (no 2nd onboard!)
    # and posts cleanly using new_uuid.
    monkeypatch.setattr(collector, "_atomic_write_json", real_atomic)
    client.fail_retry_timeout = False
    c2 = collector.run_once(db_path=db_path, state_dir=state_dir, client=client, runtime_state=runtime_state)
    assert c2["emitted"] == 1
    assert c2["failed"] == 0
    assert client.onboard_calls == 1
    assert client.post_uuids[-1] == new_uuid
    assert json.loads((state_dir / "identity.json").read_text(encoding="utf-8"))["agent_uuid"] == new_uuid
    assert "pending_agent_uuid" not in runtime_state


def test_ambiguous_onboard_resumes_without_force_new_and_dead_letter_unblock_survives_disk_failure(tmp_path: Path, monkeypatch):
    import io

    # 1) Ambiguous onboard timeout records session key and retries via resume (no force_new).
    calls: list[dict] = []
    expected_uuid = str(uuid.uuid4())

    class FakeResp:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return json.dumps({"name": "start_session", "success": True, "result": {"uuid": expected_uuid}}).encode("utf-8")

    def fake_urlopen(req, timeout=10.0):
        body = json.loads(req.data.decode("utf-8"))
        calls.append(body)
        if len(calls) == 1:
            raise TimeoutError("simulated server timeout after commit")
        return FakeResp()

    monkeypatch.setattr(collector.urllib.request, "urlopen", fake_urlopen)
    http_client = collector.GovernanceHttpClient("http://127.0.0.1:8767", operator_token="op", bearer_tokens=("tok",))
    runtime_state: dict = {}
    state_dir = tmp_path / "state"
    with pytest.raises(TimeoutError):
        collector.ensure_harness_identity(state_dir, http_client, runtime_state=runtime_state)
    assert calls[0]["arguments"].get("force_new") is True
    assert runtime_state["ambiguous_onboard_session"] == "t3-collector:harness"

    # Next poll resumes without force_new.
    assert collector.ensure_harness_identity(state_dir, http_client, runtime_state=runtime_state) == expected_uuid
    assert calls[1]["name"] == "start_session"
    assert "force_new" not in calls[1]["arguments"]
    assert "ambiguous_onboard_session" not in runtime_state

    # 1b) ConnectionRefusedError (boot-order before UNITARES listens) must NOT wedge into resume-only;
    # ECONNREFUSED or HTTP 503 during a resume probe must KEEP the ambiguous marker;
    # and a definitively refused resume clears the marker and falls back to force_new=True.
    state_dir_boot = tmp_path / "state_boot"
    boot_calls: list[dict] = []
    boot_uuid = str(uuid.uuid4())

    def boot_urlopen(req, timeout=10.0):
        body = json.loads(req.data.decode("utf-8"))
        boot_calls.append(body)
        if len(boot_calls) == 1:
            raise collector.urllib.error.URLError(ConnectionRefusedError(61, "Connection refused"))
        if len(boot_calls) == 2:
            raise TimeoutError("timeout after send")
        if len(boot_calls) == 3:
            raise collector.urllib.error.URLError(ConnectionRefusedError(61, "restarting"))
        if len(boot_calls) == 4:
            raise collector.urllib.error.HTTPError(
                req.full_url, 503, "Service Unavailable", {}, io.BytesIO(b'{"error":"busy"}')
            )
        if len(boot_calls) == 5:
            # Resume probe gets definitive lineage_declaration_required refusal!
            class RefusedResp:
                def __enter__(self): return self
                def __exit__(self, *a): return False
                def read(self): return json.dumps({"name": "start_session", "success": False, "error": "lineage_declaration_required"}).encode("utf-8")
            return RefusedResp()
        class OkResp:
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self): return json.dumps({"name": "start_session", "success": True, "result": {"uuid": boot_uuid}}).encode("utf-8")
        return OkResp()

    monkeypatch.setattr(collector.urllib.request, "urlopen", boot_urlopen)
    rt_boot: dict = {}
    # Call 1: ECONNREFUSED must NOT set ambiguous_onboard_session.
    with pytest.raises(collector.urllib.error.URLError):
        collector.ensure_harness_identity(state_dir_boot, http_client, runtime_state=rt_boot)
    assert "ambiguous_onboard_session" not in rt_boot
    # Call 2: Timeout sets ambiguous_onboard_session.
    with pytest.raises(TimeoutError):
        collector.ensure_harness_identity(state_dir_boot, http_client, runtime_state=rt_boot)
    assert rt_boot["ambiguous_onboard_session"] == "t3-collector:harness"
    # Call 3 (ECONNREFUSED on resume) and Call 4 (HTTP 503 on resume) MUST preserve the marker!
    with pytest.raises(collector.urllib.error.URLError):
        collector.ensure_harness_identity(state_dir_boot, http_client, runtime_state=rt_boot)
    assert rt_boot["ambiguous_onboard_session"] == "t3-collector:harness"
    with pytest.raises(collector.urllib.error.HTTPError):
        collector.ensure_harness_identity(state_dir_boot, http_client, runtime_state=rt_boot)
    assert rt_boot["ambiguous_onboard_session"] == "t3-collector:harness"
    # Call 5 (resume) definitively refused -> clears flag and immediately falls back to Call 6 (force_new=True)!
    assert collector.ensure_harness_identity(state_dir_boot, http_client, runtime_state=rt_boot) == boot_uuid
    assert boot_calls[5]["arguments"].get("force_new") is True
    assert "ambiguous_onboard_session" not in rt_boot

    # 2) Dead-letter write failure + cursor write failure preserves unblock key in runtime_state
    # so storage recovery flushes pending_4xx without re-posting the already-accepted event B.
    db_path = tmp_path / "statev2.sqlite"
    state_dir2 = tmp_path / "state2"
    conn = _init_fixture_db(db_path)
    _insert_event(conn, 1, "run.updated", {
        "id": "r-422", "threadId": "t1", "status": "completed", "providerInstanceId": "codex",
    })
    _insert_event(conn, 2, "run.updated", {
        "id": "r-ok", "threadId": "t2", "status": "completed", "providerInstanceId": "cursor",
    })
    conn.close()
    state_dir2.mkdir(parents=True, exist_ok=True)
    (state_dir2 / "identity.json").write_text(json.dumps({"agent_uuid": expected_uuid}), encoding="utf-8")
    (state_dir2 / "cursor.json").write_text(json.dumps({"last_sequence": 0, "emitted_keys": []}), encoding="utf-8")

    class One422Client(FakeClient):
        def emit_external_outcome(self, agent_uuid: str, event) -> dict:
            if event.dedupe_key == "run:r-422:completed":
                raise collector.urllib.error.HTTPError(
                    "http://127.0.0.1:8767/v1/harness/outcome",
                    422,
                    "Unprocessable Entity",
                    {},
                    io.BytesIO(b'{"error":"bad"}'),
                )
            return super().emit_external_outcome(agent_uuid, event)

    rt2: dict = {}
    client2 = One422Client()
    real_dl = collector._append_dead_letter
    real_atomic = collector._atomic_write_json
    monkeypatch.setattr(collector, "_append_dead_letter", lambda *a, **kw: (_ for _ in ()).throw(OSError("EROFS")))
    monkeypatch.setattr(collector, "_atomic_write_json", lambda *a, **kw: (_ for _ in ()).throw(OSError("EROFS")))
    c1 = collector.run_once(db_path=db_path, state_dir=state_dir2, client=client2, runtime_state=rt2)
    assert c1["emitted"] == 1
    assert "run:r-ok:completed" in rt2["dead_letter_unblock_keys"]

    # After disk recovers, poll 2 flushes r-422 to dead_letter.jsonl without re-emitting r-ok!
    monkeypatch.setattr(collector, "_append_dead_letter", real_dl)
    monkeypatch.setattr(collector, "_atomic_write_json", real_atomic)
    c2 = collector.run_once(db_path=db_path, state_dir=state_dir2, client=client2, runtime_state=rt2)
    assert c2["emitted"] == 0
    assert len(client2.emitted) == 1
    assert json.loads((state_dir2 / "cursor.json").read_text(encoding="utf-8"))["last_sequence"] == 2
    assert (state_dir2 / "dead_letter.jsonl").is_file()


def test_resolve_governance_url_requires_explicit_config_and_derives_from_mcp_url(monkeypatch, tmp_path: Path):
    monkeypatch.delenv("UNITARES_GOVERNANCE_URL", raising=False)
    monkeypatch.delenv("UNITARES_MCP_URL", raising=False)
    assert collector._resolve_governance_url(None) is None

    db_path = tmp_path / "statev2.sqlite"
    _init_fixture_db(db_path).close()
    monkeypatch.setenv("UNITARES_OPERATOR_TOKEN", "op-secret")
    assert collector.main(["--once", "--db", str(db_path), "--state-dir", str(tmp_path / "st")]) == 2

    monkeypatch.setenv("UNITARES_MCP_URL", "http://127.0.0.1:8767/mcp/")
    assert collector._resolve_governance_url(None) == "http://127.0.0.1:8767"

    monkeypatch.setenv("UNITARES_MCP_URL", "https://gov.example.test/prefix/mcp/full/")
    assert collector._resolve_governance_url(None) == "https://gov.example.test/prefix"

    assert collector._resolve_governance_url("http://10.0.0.5:8767/") == "http://10.0.0.5:8767"


def test_resolve_bearer_tokens_includes_unitares_bearer(monkeypatch):
    monkeypatch.delenv("UNITARES_REST_STRICT", raising=False)
    monkeypatch.delenv("UNITARES_HTTP_API_TOKEN", raising=False)
    monkeypatch.delenv("UNITARES_MCP_BEARER_TOKEN", raising=False)
    monkeypatch.setenv("UNITARES_BEARER", "adapter-shared-bearer")
    assert collector._resolve_bearer_tokens("http://127.0.0.1:8767") == ["adapter-shared-bearer"]
    assert collector._resolve_bearer_tokens("https://gov.example.test") == ["adapter-shared-bearer"]
