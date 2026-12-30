"""Routing checks with synthetic callers. No network or real credentials."""

import asyncio
import os
import threading
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest

from unitares_host_adapter import OwnershipRequired, UnitaresAdapter
from unitares_host_adapter.bindings.hermes import register
from unitares_host_adapter.bindings.openai_proxy import GovernanceProxy


class Transport:
    def __init__(self, release="agent"):
        self.calls = []
        self.release = release

    async def list_tools(self):
        return {"onboard", "sync_state", "record_result", self.release}

    async def call_tool(self, name, arguments):
        self.calls.append((name, arguments))
        if name == "onboard":
            return {"agent_uuid": "test-id", "client_session_id": f"proof-{len(self.calls)}"}
        if name == "sync_state":
            return {"action": "proceed"}
        return {"released": True}


async def test_shared_worker_has_no_implicit_owner():
    transport = Transport()
    adapter = UnitaresAdapter(transport)
    with pytest.raises(OwnershipRequired):
        await adapter.on_session_start("same", exclusive_owner=True, parent_agent_id="parent")
    with pytest.raises(OwnershipRequired):
        await adapter.outcome_event("tool", success=True)
    assert transport.calls == []


@pytest.mark.parametrize("release", ["agent", "use_tool"])
async def test_indistinguishable_calls_require_trusted_dispatch(release):
    transport = Transport(release)
    parent, child = object(), object()
    current = parent
    adapter = UnitaresAdapter(transport, owns_execution=lambda: current is parent)
    await adapter.on_session_start("same")
    await adapter.outcome_event("tool", success=True)

    current = child
    assert adapter.client_session_id is None
    for operation in (
        lambda: adapter.on_session_start("same"),
        lambda: adapter.checkin("turn"),
        lambda: adapter.gate("tool", {}),
        lambda: adapter.annotate("tool", {}, "result"),
        lambda: adapter.outcome_event("tool", success=True),
        lambda: adapter.on_session_end("same"),
    ):
        with pytest.raises(OwnershipRequired):
            await operation()
    assert not await adapter.release_presence()
    assert [name for name, _ in transport.calls] == ["onboard", "record_result"]

    sibling = UnitaresAdapter(transport, owns_execution=lambda: current is child)
    await sibling.on_session_start("same", parent_agent_id="test-id", spawn_reason="subagent")
    await sibling.outcome_event("tool", success=True)
    current = parent
    await adapter.outcome_event("tool", success=True)
    assert await adapter.release_presence()
    assert [args["client_session_id"] for name, args in transport.calls if name != "onboard"] == [
        "proof-1", "proof-3", "proof-1", "proof-1",
    ]


async def test_child_during_parent_dispatch_is_not_the_owner():
    transport = Transport()
    parent = asyncio.current_task()
    adapter = UnitaresAdapter(transport, owns_execution=lambda: asyncio.current_task() is parent)
    await adapter.on_session_start("same")

    async def child():
        with pytest.raises(OwnershipRequired):
            await adapter.checkin("same")

    async def during_call(name, arguments):
        assert asyncio.current_task() is parent
        await asyncio.create_task(child())
        assert arguments["client_session_id"] == "proof-1"
        return {"action": "proceed"}

    transport.call_tool = during_call
    await adapter.checkin("same")


async def test_failing_and_nonboolean_host_checks_deny_without_leaking_errors():
    def failed():
        raise RuntimeError("private host detail")

    async def asynchronous():
        return True

    transport = Transport()
    for check in (failed, asynchronous, lambda: 1, lambda: None):
        adapter = UnitaresAdapter(transport, owns_execution=check)
        with pytest.raises(OwnershipRequired) as exc:
            await adapter.on_session_start("same")
        assert "private" not in str(exc.value)
    assert transport.calls == []


@pytest.mark.parametrize("stage", ["discovery", "mint", "close"])
async def test_owner_loss_during_onboarding(stage):
    authorized = True

    class Interleaved(Transport):
        async def list_tools(self):
            nonlocal authorized
            if stage == "discovery":
                authorized = False
            return await super().list_tools()

        async def call_tool(self, name, arguments):
            nonlocal authorized
            response = await super().call_tool(name, arguments)
            if stage == "mint":
                authorized = False
            else:
                await adapter.on_session_end("same")
            return response

    transport = Interleaved()
    adapter = UnitaresAdapter(transport, owns_execution=lambda: authorized)
    with pytest.raises(OwnershipRequired):
        await adapter.on_session_start("same")
    authorized = True
    assert adapter.client_session_id is None
    with pytest.raises(OwnershipRequired):
        await adapter.outcome_event("tool", success=True)
    if stage != "discovery":
        with pytest.raises((ValueError, OwnershipRequired)):
            await adapter.on_session_start("same")
    assert len(transport.calls) == (0 if stage == "discovery" else 1)


async def test_exclusive_owner_lifetime_and_pid(monkeypatch):
    transport = Transport()
    adapter = UnitaresAdapter.for_exclusive_owner(transport)
    await adapter.on_session_start("parent")
    with pytest.raises(OwnershipRequired):
        await adapter.on_session_start("child")
    with pytest.raises(OwnershipRequired):
        await adapter.on_session_end("child")
    pid = os.getpid()
    with monkeypatch.context() as child:
        child.setattr(os, "getpid", lambda: pid + 1)
        assert adapter.client_session_id is None
        with pytest.raises(OwnershipRequired):
            await adapter.outcome_event("tool", success=True)
    assert adapter.client_session_id == "proof-1"
    await adapter.on_session_end("parent")
    with pytest.raises(OwnershipRequired):
        await adapter.on_session_start("parent")
    with pytest.raises(OwnershipRequired):
        await adapter.checkin("late")
    assert len(transport.calls) == 1


class Hooks:
    def register_hook(self, name, handler):
        setattr(self, name, handler)


@pytest.mark.parametrize("turn", [None, "", " ", 42, "other", " owner "])
def test_hermes_tool_needs_a_matching_foreground_turn(turn):
    ctx = Hooks()
    transport = Transport()
    register(ctx, adapter_factory=lambda: UnitaresAdapter.for_exclusive_owner(transport),
             enable_outcomes=True, enable_gate=True, enable_ambient=True)
    owner = dict(session_id="same", turn_id="owner")
    ctx.pre_llm_call(**owner)
    tool = dict(session_id="same", turn_id=turn, tool_name="read")
    assert ctx.pre_tool_call(**tool) is None
    ctx.post_tool_call(**tool)
    assert ctx.transform_tool_result(**tool, result="raw") == "raw"
    ctx.post_llm_call(**owner)
    assert [name for name, _ in transport.calls] == ["onboard", "sync_state"]
    assert transport.calls[-1][1]["sensor_data"]["afferents"]["values"]["turn_tool_calls"] == 0


def test_hermes_task_cannot_select_same_named_parent_session():
    ctx = Hooks()
    transport = Transport()
    register(ctx, adapter=UnitaresAdapter.for_exclusive_owner(transport), enable_outcomes=True)
    ctx.pre_llm_call(session_id="same", turn_id="one")
    ctx.post_tool_call(task_id="same", turn_id="one", tool_name="tool", status="ok")
    ctx.post_tool_call(session_id="other", turn_id="one", tool_name="tool", status="ok")
    ctx.on_session_finalize(session_id="other")
    ctx.post_tool_call(session_id="same", turn_id="one", tool_name="tool", status="ok")
    assert [name for name, _ in transport.calls] == ["onboard", "record_result"]
    assert transport.calls[-1][1]["client_session_id"] == "proof-1"


def test_hermes_tools_never_open_or_reopen_a_turn():
    ctx = Hooks()
    transport = Transport()
    register(ctx, adapter_factory=lambda: UnitaresAdapter.for_exclusive_owner(transport),
             enable_outcomes=True, enable_turn_checkin=False)
    owner = dict(session_id="same", turn_id="one")
    ctx.post_tool_call(**owner, tool_name="early")
    assert transport.calls == []
    ctx.pre_llm_call(**owner)
    ctx.post_tool_call(**owner, tool_name="foreground")
    ctx.post_llm_call(**owner)
    ctx.post_tool_call(**owner, tool_name="after-turn")
    ctx.pre_llm_call(session_id="same")
    ctx.post_tool_call(session_id="same", tool_name="missing-id")
    ctx.post_tool_call(**owner, tool_name="stale")
    assert [name for name, _ in transport.calls] == ["onboard", "record_result"]


def test_hermes_replacement_turn_discards_old_counts_and_ignores_late_events():
    ctx = Hooks()
    transport = Transport()
    register(ctx, adapter=UnitaresAdapter.for_exclusive_owner(transport))
    first = dict(session_id="same", turn_id="old")
    second = dict(session_id="same", turn_id="new")
    ctx.pre_llm_call(**first)
    ctx.post_tool_call(**first, status="error")
    ctx.pre_llm_call(**second)
    ctx.post_llm_call(**first)
    ctx.on_session_end(**first)
    ctx.post_tool_call(**first, status="error")
    ctx.post_tool_call(session_id="same", turn_id="review", status="error")
    ctx.post_tool_call(**second, status="ok")
    ctx.post_llm_call(**second)
    assert [name for name, _ in transport.calls] == ["onboard", "sync_state"]
    counts = transport.calls[-1][1]["sensor_data"]["afferents"]["values"]
    assert counts["turn_tool_calls"] == 1 and counts["turn_tool_errors"] == 0


@pytest.mark.parametrize("terminal", ["on_session_end", "post_llm_call"])
@pytest.mark.parametrize("metadata", [{}, {"turn_id": "fork", "platform": "subagent", "parent_session_id": "same"}])
def test_hermes_foreign_terminal_cannot_retire_the_foreground_turn(terminal, metadata):
    ctx = Hooks()
    transport = Transport()
    register(ctx, adapter=UnitaresAdapter.for_exclusive_owner(transport), enable_outcomes=True)
    owner = dict(session_id="same", turn_id="owner")
    ctx.pre_llm_call(**owner, platform="cli")
    getattr(ctx, terminal)(session_id="same", **metadata)
    ctx.post_tool_call(**owner, tool_name="foreground")
    ctx.post_llm_call(**owner)
    assert [name for name, _ in transport.calls] == ["onboard", "record_result", "sync_state"]
    getattr(ctx, terminal)(session_id="same", turn_id="stale", platform="subagent")
    ctx.pre_llm_call(session_id="same", turn_id="next")
    ctx.post_tool_call(session_id="same", turn_id="next", tool_name="foreground")
    assert transport.calls[-1][0] == "record_result"


def test_hermes_skipped_starts_preserve_checkins_without_reopening_tools():
    ctx = Hooks()
    transport = Transport()
    register(ctx, adapter=UnitaresAdapter.for_exclusive_owner(transport), enable_outcomes=True)
    owner = dict(session_id="same", turn_id="observed")
    ctx.pre_llm_call(**owner)
    ctx.post_llm_call(**owner)
    # Hermes may suppress pre_llm_call across sessions after a callback timeout.
    for turn_id in ("missed-1", "missed-2"):
        turn = dict(session_id="same", turn_id=turn_id)
        ctx.post_tool_call(**turn, tool_name="uncorrelated")
        ctx.post_llm_call(**turn)
        ctx.on_session_end(**turn)
        ctx.post_llm_call(**turn)
    ctx.post_llm_call(**owner)
    assert [name for name, _ in transport.calls] == ["onboard", "sync_state", "sync_state", "sync_state"]
    for _, arguments in transport.calls[2:]:
        assert "sensor_data" not in arguments
        assert arguments["client_session_id"] == "proof-1"


def test_hermes_interrupted_and_replaced_turns_cannot_replay_after_completion():
    ctx = Hooks()
    transport = Transport()
    register(ctx, adapter=UnitaresAdapter.for_exclusive_owner(transport), enable_outcomes=True)
    ctx.pre_llm_call(session_id="same", turn_id="old")
    ctx.pre_llm_call(session_id="same", turn_id="interrupted")
    ctx.on_session_end(session_id="same", turn_id="interrupted", interrupted=True)
    for turn_id in ("old", "interrupted"):
        ctx.post_llm_call(session_id="same", turn_id=turn_id)
        ctx.pre_llm_call(session_id="same", turn_id=turn_id)
        ctx.post_tool_call(session_id="same", turn_id=turn_id, tool_name="late")
    assert [name for name, _ in transport.calls] == ["onboard"]


def test_hermes_invalid_duration_cannot_break_turn_reporting():
    ctx = Hooks()
    transport = Transport()
    register(ctx, adapter=UnitaresAdapter.for_exclusive_owner(transport))
    owner = dict(session_id="same", turn_id="owner")
    ctx.pre_llm_call(**owner)
    for duration in (float("inf"), float("nan"), 10**400, True, -1, 13):
        ctx.post_tool_call(**owner, duration_ms=duration)
    ctx.post_llm_call(**owner)
    counts = transport.calls[-1][1]["sensor_data"]["afferents"]["values"]
    assert counts["turn_tool_calls"] == 6 and counts["turn_tool_ms"] == 13


@pytest.mark.parametrize("parent_metadata", [{}, {"parent_session_id": "same"}])
def test_hermes_disables_an_ambiguous_route(parent_metadata):
    transport = Transport()
    ctx = Hooks()
    adapter = UnitaresAdapter.for_exclusive_owner(transport)
    register(ctx, adapter=adapter, enable_outcomes=True)
    ctx.pre_llm_call(session_id="same", platform="cli")
    ambiguous = dict(session_id="same", platform="subagent", **parent_metadata)
    ctx.post_llm_call(**ambiguous)
    ctx.post_tool_call(session_id="same", tool_name="unlabelled")
    ctx.on_session_finalize(**ambiguous)
    ctx.post_llm_call(session_id="same")
    assert [name for name, _ in transport.calls] == ["onboard"]
    assert adapter.client_session_id is None


def test_hermes_cannot_adopt_an_already_bound_adapter():
    transport = Transport()
    adapter = UnitaresAdapter.for_exclusive_owner(transport)
    first, second = Hooks(), Hooks()
    register(first, adapter=adapter)
    first.pre_llm_call(session_id="same")
    register(second, adapter=adapter)
    second.post_llm_call(session_id="same")
    second.on_session_finalize(session_id="same")
    assert [name for name, _ in transport.calls] == ["onboard"]
    assert adapter.client_session_id == "proof-1"


def test_hermes_registrations_do_not_share_live_adapters():
    transport = Transport()
    first, second = Hooks(), Hooks()
    for ctx in (first, second):
        register(ctx, adapter_factory=lambda: UnitaresAdapter.for_exclusive_owner(transport))
    first.pre_llm_call(session_id="same")
    second.pre_llm_call(session_id="same")
    first.post_llm_call(session_id="same")
    second.post_llm_call(session_id="same")
    assert [args["client_session_id"] for name, args in transport.calls if name == "sync_state"] == [
        "proof-1", "proof-2",
    ]


class PausedTransport(Transport):
    def __init__(self, pause_at):
        super().__init__()
        self.pause_at = pause_at
        self.entered = threading.Event()
        self.resume = threading.Event()

    async def call_tool(self, name, arguments):
        result = await super().call_tool(name, arguments)
        if name == self.pause_at:
            self.entered.set()
            assert self.resume.wait(5)
        return result


@pytest.mark.parametrize("retry_start", [False, True])
def test_hermes_late_discovery_recovery_omits_unmeasured_tool_counts(retry_start):
    class RetryDiscovery(Transport):
        failed = False

        async def list_tools(self):
            if not self.failed:
                self.failed = True
                raise RuntimeError("discovery unavailable")
            return await super().list_tools()

    ctx = Hooks()
    transport = RetryDiscovery()
    register(ctx, adapter=UnitaresAdapter.for_exclusive_owner(transport), enable_outcomes=True)
    turn = dict(session_id="same", turn_id="late")
    ctx.pre_llm_call(**turn)
    ctx.post_tool_call(**turn, status="error")
    if retry_start:
        ctx.pre_llm_call(**turn)
    ctx.post_llm_call(**turn)
    assert [name for name, _ in transport.calls] == ["onboard", "sync_state"]
    values = transport.calls[-1][1].get("sensor_data", {}).get("afferents", {}).get("values", {})
    assert not any(key.startswith("turn_tool_") for key in values)


def test_hermes_tools_during_onboarding_mark_counts_incomplete():
    ctx = Hooks()
    transport = PausedTransport("onboard")
    register(ctx, adapter=UnitaresAdapter.for_exclusive_owner(transport), enable_outcomes=True)
    turn = dict(session_id="same", turn_id="slow")
    with ThreadPoolExecutor(max_workers=1) as pool:
        mint = pool.submit(ctx.pre_llm_call, **turn)
        try:
            assert transport.entered.wait(3)
            ctx.post_tool_call(**turn, status="error")
        finally:
            transport.resume.set()
        mint.result(timeout=5)
    ctx.post_tool_call(**turn, status="ok")
    ctx.post_llm_call(**turn)
    assert [name for name, _ in transport.calls] == ["onboard", "record_result", "sync_state"]
    values = transport.calls[-1][1].get("sensor_data", {}).get("afferents", {}).get("values", {})
    assert not any(key.startswith("turn_tool_") for key in values)


def test_hermes_interrupted_during_onboarding_cannot_reactivate_tool_hooks():
    ctx = Hooks()
    transport = PausedTransport("onboard")
    register(ctx, adapter=UnitaresAdapter.for_exclusive_owner(transport), enable_outcomes=True)
    first = dict(session_id="same", turn_id="interrupted")
    with ThreadPoolExecutor(max_workers=1) as pool:
        mint = pool.submit(ctx.pre_llm_call, **first)
        try:
            assert transport.entered.wait(3)
            ctx.on_session_end(**first, interrupted=True)
        finally:
            transport.resume.set()
        mint.result(timeout=5)
    ctx.post_tool_call(**first, tool_name="late")
    assert [name for name, _ in transport.calls] == ["onboard"]
    # Turn cleanup keeps the foreground session ready for the next turn.
    second = dict(session_id="same", turn_id="next")
    ctx.pre_llm_call(**second)
    ctx.post_tool_call(**second, tool_name="foreground")
    ctx.on_session_end(**second, failed=True)
    ctx.post_tool_call(**second, tool_name="after-failure")
    assert [name for name, _ in transport.calls] == ["onboard", "record_result"]


@pytest.mark.parametrize("next_id", ["first", "second"])
def test_hermes_overlapping_starts_keep_only_the_current_turn(next_id):
    ctx = Hooks()
    transport = Transport()
    entered, resume = threading.Event(), threading.Event()

    def factory():
        entered.set()
        assert resume.wait(5)
        return UnitaresAdapter.for_exclusive_owner(transport)

    register(ctx, adapter_factory=factory, enable_outcomes=True)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(ctx.pre_llm_call, session_id="same", turn_id="first")
        assert entered.wait(3)
        second = pool.submit(ctx.pre_llm_call, session_id="same", turn_id=next_id)
        try:
            # Exercise a duplicate or replacement while the first factory is paused.
            second_done = threading.Event()
            second.add_done_callback(lambda _: second_done.set())
            second_done.wait(0.2)
        finally:
            resume.set()
        first.result(timeout=5)
        second.result(timeout=5)
    if next_id != "first":
        ctx.post_tool_call(session_id="same", turn_id="first", tool_name="late")
    ctx.post_tool_call(session_id="same", turn_id=next_id, tool_name="current")
    assert [name for name, _ in transport.calls] == ["onboard", "record_result"]


def test_hermes_reserves_injected_adapter_before_first_mint():
    transport = PausedTransport("onboard")
    adapter = UnitaresAdapter.for_exclusive_owner(transport)
    first, second = Hooks(), Hooks()
    register(first, adapter=adapter)
    register(second, adapter=adapter)
    with ThreadPoolExecutor(max_workers=1) as pool:
        mint = pool.submit(first.pre_llm_call, session_id="same")
        try:
            assert transport.entered.wait(3)
            second.pre_llm_call(session_id="same")
        finally:
            transport.resume.set()
        mint.result(timeout=5)
    second.post_llm_call(session_id="same")
    second.on_session_finalize(session_id="same")
    assert [name for name, _ in transport.calls] == ["onboard"]
    assert adapter.client_session_id == "proof-1"


def test_hermes_failed_discovery_keeps_reservation_for_first_registration():
    class RetryDiscovery(Transport):
        failed = False

        async def list_tools(self):
            if not self.failed:
                self.failed = True
                raise RuntimeError("synthetic discovery failure")
            return await super().list_tools()

    transport = RetryDiscovery()
    adapter = UnitaresAdapter.for_exclusive_owner(transport)
    first, second = Hooks(), Hooks()
    register(first, adapter=adapter)
    register(second, adapter=adapter)
    first.pre_llm_call(session_id="same")
    second.pre_llm_call(session_id="same")
    assert transport.calls == []
    first.pre_llm_call(session_id="same")
    second.on_session_finalize(session_id="same")
    assert [name for name, _ in transport.calls] == ["onboard"]
    assert adapter.client_session_id == "proof-1"


@pytest.mark.parametrize("end", ["on_session_finalize", "on_session_reset"])
def test_hermes_no_replacement_during_retirement_or_on_late_completion(end):
    transport = PausedTransport("agent")
    ctx = Hooks()
    adapters = []

    def factory():
        adapters.append(UnitaresAdapter.for_exclusive_owner(transport))
        return adapters[-1]

    register(ctx, adapter_factory=factory, enable_outcomes=True)
    ctx.pre_llm_call(session_id="same")
    with ThreadPoolExecutor(max_workers=1) as pool:
        close = pool.submit(getattr(ctx, end), session_id="same")
        try:
            assert transport.entered.wait(3)
            assert adapters[0].client_session_id is None
            with pytest.raises(OwnershipRequired):
                asyncio.run(adapters[0].checkin("already scheduled"))
            ctx.pre_llm_call(session_id="same")
            ctx.post_llm_call(session_id="same")
        finally:
            transport.resume.set()
        close.result(timeout=5)
    ctx.post_tool_call(session_id="same", tool_name="late")
    ctx.post_llm_call(session_id="same")
    assert [name for name, _ in transport.calls] == ["onboard", "agent"]
    ctx.pre_llm_call(session_id="same")
    ctx.post_llm_call(session_id="same")
    assert [name for name, _ in transport.calls] == ["onboard", "agent", "onboard", "sync_state"]
    assert transport.calls[-1][1]["client_session_id"] == "proof-3"


def test_denied_hermes_finalization_keeps_the_original_registration():
    transport = Transport()
    ctx = Hooks()
    authorized = True
    register(ctx, adapter_factory=lambda: UnitaresAdapter(transport, owns_execution=lambda: authorized))
    owner = dict(session_id="same", turn_id="one")
    ctx.pre_llm_call(**owner)
    ctx.post_tool_call(**owner, tool_name="counted")
    authorized = False
    ctx.on_session_start(session_id="same", parent_session_id="same", platform="subagent")
    ctx.post_tool_call(**owner, tool_name="foreign")
    for _ in range(4):
        ctx.post_llm_call(session_id="same")
    ctx.on_session_finalize(session_id="same")
    authorized = True
    ctx.pre_llm_call(**owner)
    ctx.post_llm_call(**owner)
    assert [name for name, _ in transport.calls] == ["onboard", "sync_state"]
    assert transport.calls[-1][1]["client_session_id"] == "proof-1"
    assert transport.calls[-1][1]["sensor_data"]["afferents"]["values"]["turn_tool_calls"] == 1


def test_hermes_startup_role_conflict_prevents_unlabelled_followup():
    transport = Transport()
    ctx = Hooks()
    register(ctx, adapter_factory=lambda: UnitaresAdapter.for_exclusive_owner(transport))
    ctx.pre_llm_call(session_id="parent", platform="cli")
    ctx.on_session_start(session_id="parent", platform="subagent")
    ctx.post_llm_call(session_id="parent")
    assert [name for name, _ in transport.calls] == ["onboard"]


def test_hermes_retains_startup_lineage_without_minting():
    transport = Transport()
    ctx = Hooks()
    register(ctx, adapter_factory=lambda: UnitaresAdapter.for_exclusive_owner(transport))
    ctx.pre_llm_call(session_id="parent", platform="cli")
    ctx.on_session_start(session_id="child", platform="subagent", parent_session_id="parent")
    assert len(transport.calls) == 1
    ctx.pre_llm_call(session_id="child")
    assert transport.calls[-1][1]["spawn_reason"] == "subagent"
    assert transport.calls[-1][1]["parent_agent_id"] == "test-id"
    ctx.post_llm_call(session_id="child", platform="subagent")
    assert transport.calls[-1][1]["client_session_id"] == "proof-2"


def test_denied_new_turn_cannot_reopen_a_retired_label_for_late_hooks():
    transport = Transport()
    ctx = Hooks()
    authorized = True
    register(ctx, adapter_factory=lambda: UnitaresAdapter(transport, owns_execution=lambda: authorized))
    ctx.pre_llm_call(session_id="same")
    ctx.on_session_reset(session_id="same")
    authorized = False
    ctx.pre_llm_call(session_id="same")
    authorized = True
    ctx.post_llm_call(session_id="same")
    assert [name for name, _ in transport.calls] == ["onboard", "agent"]


def test_hermes_compaction_retires_predecessor_even_without_lineage_uuid():
    class NoUUID(Transport):
        async def call_tool(self, name, arguments):
            result = await super().call_tool(name, arguments)
            result.pop("agent_uuid", None)
            return result

    ctx = Hooks()
    transport = NoUUID()
    rows = {"new": {"parent_session_id": "old", "parent_end_reason": "compression"}}
    register(ctx, adapter_factory=lambda: UnitaresAdapter.for_exclusive_owner(transport),
             session_lookup=rows.get, enable_gate=True, enable_outcomes=True, enable_ambient=True)
    old = dict(session_id="old", turn_id="one")
    ctx.pre_llm_call(**old)
    ctx.post_llm_call(session_id="new", turn_id="one")
    assert ctx.pre_tool_call(**old, tool_name="late") is None
    ctx.post_tool_call(**old, tool_name="late")
    assert ctx.transform_tool_result(**old, tool_name="late", result="raw") == "raw"
    assert [name for name, _ in transport.calls] == ["onboard", "agent", "onboard", "sync_state"]
    assert transport.calls[1][1]["client_session_id"] == "proof-1"
    assert "parent_agent_id" not in transport.calls[2][1]
    assert transport.calls[3][1]["client_session_id"] == "proof-3"


def test_failed_compaction_mint_still_retires_the_ended_predecessor():
    class FailedSuccessor(Transport):
        async def call_tool(self, name, arguments):
            if name == "onboard" and arguments.get("spawn_reason") == "compaction":
                return {"refused": True}
            return await super().call_tool(name, arguments)

    transport = FailedSuccessor()
    ctx = Hooks()
    register(ctx, adapter_factory=lambda: UnitaresAdapter.for_exclusive_owner(transport),
             session_lookup=lambda sid: {"parent_session_id": "parent", "parent_end_reason": "compression"}
             if sid == "successor" else {})
    ctx.pre_llm_call(session_id="parent")
    ctx.pre_llm_call(session_id="successor")
    ctx.post_llm_call(session_id="parent")
    assert [name for name, _ in transport.calls] == ["onboard", "agent"]
    assert transport.calls[-1][1]["client_session_id"] == "proof-1"


async def test_proxy_worker_retires_its_private_binding():
    transport = Transport()
    adapter = UnitaresAdapter.for_exclusive_owner(transport)
    proxy = GovernanceProxy(adapter, httpx.AsyncClient())
    await proxy.start()
    try:
        await proxy.checkin({})
        assert adapter.client_session_id == "proof-1"
    finally:
        await proxy.stop()
    assert adapter.client_session_id is None
    with pytest.raises(OwnershipRequired):
        await adapter.on_session_start("openai-proxy")


async def test_proxy_checkin_stays_on_the_owning_task():
    transport = Transport()
    adapter = UnitaresAdapter(transport, owns_execution=lambda: asyncio.current_task() is proxy._worker)
    proxy = GovernanceProxy(adapter, httpx.AsyncClient())
    await proxy.start()
    try:
        await proxy.checkin({})
    finally:
        await proxy.stop()
    assert [name for name, _ in transport.calls] == ["onboard", "sync_state"]
    assert transport.calls[-1][1]["client_session_id"] == "proof-1"
    assert adapter.session_id is None


async def test_proxy_cannot_adopt_or_close_a_preexisting_owner():
    transport = Transport()
    adapter = UnitaresAdapter.for_exclusive_owner(transport)
    await adapter.on_session_start("openai-proxy")
    proxy = GovernanceProxy(adapter, httpx.AsyncClient())
    await proxy.start()
    try:
        await proxy.checkin({})
    finally:
        await proxy.stop()
    assert [name for name, _ in transport.calls] == ["onboard"]
    assert adapter.client_session_id == "proof-1"


async def test_proxy_closes_upstream_even_if_worker_loses_ownership():
    authorized = True
    adapter = UnitaresAdapter(Transport(), owns_execution=lambda: authorized)
    proxy = GovernanceProxy(adapter, httpx.AsyncClient())
    await proxy.start()
    await proxy.checkin({})
    authorized = False
    with pytest.raises(OwnershipRequired):
        await proxy.stop()
    assert proxy.upstream.is_closed
    assert adapter.client_session_id is None
