"""Mocked regressions for onboarding and inconsistent governance replies."""

import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from unitares_host_adapter.bindings.hermes import SessionLinks, register
from unitares_host_adapter.core import OnboardingInProgress, UnitaresAdapter
from unitares_host_adapter.types import Verdict


class ScriptedTransport:
    """Transport with no network or real identity minting."""

    def __init__(self, onboard, sync=None):
        self.onboard = onboard
        self.sync = sync
        self.calls = []

    async def list_tools(self):
        return {"onboard", "sync_state"}

    async def call_tool(self, name, arguments):
        self.calls.append((name, arguments))
        return self.onboard if name == "onboard" else self.sync


class Context:
    """Collect Hermes callbacks for tests."""

    def __init__(self):
        self.hooks = {}

    def register_hook(self, name, callback):
        self.hooks[name] = callback


@pytest.mark.asyncio
@pytest.mark.parametrize("response", [
    {},
    {"success": True, "client_session_id": "  "},
    {"success": True, "client_session_id": 123},
    {"success": False, "client_session_id": "proof", "agent_uuid": "uuid"},
    {"error": "failed", "client_session_id": "proof"},
    {"refused": True, "client_session_id": "proof"},
    {"raw_governance": {"success": False, "client_session_id": "proof"}},
])
async def test_onboarding_failure_does_not_commit_or_remint(response):
    transport = ScriptedTransport(response)
    adapter = UnitaresAdapter.for_exclusive_owner(transport)
    for _ in range(2):
        with pytest.raises(ValueError):
            await adapter.on_session_start("host")
    assert adapter.session_id is None
    assert adapter.client_session_id is None
    assert adapter.agent_uuid is None
    assert len(transport.calls) == 1


@pytest.mark.asyncio
async def test_onboarding_nested_proof_is_bound_after_success():
    transport = ScriptedTransport({"success": True, "raw_governance": {
        "client_session_id": "proof", "agent_uuid": "uuid"
    }}, {"action": "proceed"})
    adapter = UnitaresAdapter.for_exclusive_owner(transport)
    await adapter.on_session_start("host")
    await adapter.checkin("test")
    assert adapter.session_id == "host"
    assert adapter.agent_uuid == "uuid"
    assert transport.calls[-1][1]["client_session_id"] == "proof"


@pytest.mark.asyncio
@pytest.mark.parametrize("response", [
    {"success": True, "assessor": "none", "checkpoint": {"status": "accepted"},
     "action": "pause", "raw_governance": {}},
    {"success": True, "checkpoint": {"status": "accepted", "idempotent_replay": True},
     "decision": {"action": "reject"}, "raw_governance": {}},
    {"success": True, "refused": True, "action": "proceed"},
    {"success": True, "refused": True, "assessor": "none", "checkpoint": {"status": "accepted"}},
    {"success": True, "raw_governance": {"refused": True}, "action_summary": {"action": "proceed"}},
    {"success": True, "assessor": "none", "checkpoint": {"status": "accepted"},
     "action": "pause", "raw_governance": {"verdict": "proceed"}},
    {"success": True, "assessor": "none", "checkpoint": {"status": "accepted"},
     "raw_governance": {"action_summary": {"action": "pause"}}},
])
async def test_explicit_policy_or_refusal_is_not_a_receipt_or_approval(response):
    adapter = UnitaresAdapter.for_exclusive_owner(ScriptedTransport({}, response))
    verdict = await adapter.checkin("test")
    assert isinstance(verdict, Verdict)
    assert verdict.blocks
    assert await adapter.gate("Read", {}) is not None
    assert (await adapter.annotate("Read", {}, "body")).annotation


@pytest.mark.asyncio
async def test_nested_error_cannot_become_an_unassessed_receipt():
    response = {"success": True, "assessor": "none", "checkpoint": {"status": "accepted"},
                "raw_governance": {"success": False, "error": "failed"}}
    with pytest.raises(ValueError):
        await UnitaresAdapter.for_exclusive_owner(ScriptedTransport({}, response)).checkin("test")


def test_refusal_reaches_hermes_gate_with_a_bound_session():
    transport = ScriptedTransport(
        {"client_session_id": "proof"}, {"success": True, "refused": True, "action": "proceed"}
    )
    adapter = UnitaresAdapter.for_exclusive_owner(transport)
    ctx = Context()
    register(ctx, adapter=adapter, enable_gate=True, session_links=SessionLinks(None),
             session_lookup=lambda _: None)
    result = ctx.hooks["pre_tool_call"](session_id="host", tool_name="Read")
    assert result["action"] == "block"
    assert transport.calls[-1][1]["client_session_id"] == "proof"


def test_failed_onboarding_hermes_hooks_fail_open_without_unbound_calls_or_links():
    transport = ScriptedTransport({"success": True, "agent_uuid": "uuid"})
    adapter = UnitaresAdapter.for_exclusive_owner(transport)
    links = SessionLinks(None)
    ctx = Context()
    register(ctx, adapter=adapter, enable_gate=True, session_links=links, session_lookup=lambda _: None)
    for _ in range(3):
        assert ctx.hooks["pre_llm_call"](session_id="host") is None
        assert ctx.hooks["pre_tool_call"](session_id="host", tool_name="Read") is None
    assert adapter.session_id is None
    assert links.get("host") is None
    assert [name for name, _ in transport.calls] == ["onboard"]


@pytest.mark.parametrize("response", [
    {"action_summary": {"action": "pause", "reason": "hold"},
     "raw_governance": {"success": False, "error": "failed"}},
    {"success": False, "decision": {"action": "reject", "reason": "hold"}},
    {"success": False, "raw_governance": {"action_summary": {"action": "pause"}}},
    {"raw_governance": {"success": False, "action": "block"}},
])
def test_explicit_block_survives_error_at_actual_hermes_gate(response):
    transport = ScriptedTransport({"client_session_id": "proof"}, response)
    ctx = Context()
    register(ctx, adapter=UnitaresAdapter.for_exclusive_owner(transport), enable_gate=True,
             session_links=SessionLinks(None), session_lookup=lambda _: None)
    result = ctx.hooks["pre_tool_call"](session_id="host", tool_name="Read")
    assert result["action"] == "block"
    assert transport.calls[-1][1]["client_session_id"] == "proof"


@pytest.mark.parametrize("response", [
    {"success": False},
    {"action_summary": {"action": "proceed"}, "raw_governance": {"success": False}},
    {"success": False, "raw_governance": {"action": "proceed"}},
    {"success": False, "action": "unknown"},
    {"success": False, "state_summary": {"value": "pause"}},
])
def test_indeterminate_error_still_fails_open_at_hermes_gate(response):
    ctx = Context()
    register(ctx, adapter=UnitaresAdapter.for_exclusive_owner(ScriptedTransport({"client_session_id": "proof"}, response)),
             enable_gate=True, session_links=SessionLinks(None), session_lookup=lambda _: None)
    assert ctx.hooks["pre_tool_call"](session_id="host", tool_name="Read") is None


@pytest.mark.asyncio
async def test_interleaved_discovery_mints_same_session_only_once():
    class InterleavedTransport(ScriptedTransport):
        def __init__(self):
            super().__init__({"client_session_id": "proof", "agent_uuid": "uuid"})
            self.discoveries = 0
            self.both_discovering = asyncio.Event()
            self.continue_discovery = asyncio.Event()
            self.dispatched = asyncio.Event()
            self.continue_mint = asyncio.Event()

        async def list_tools(self):
            self.discoveries += 1
            if self.discoveries == 2:
                self.both_discovering.set()
            await self.continue_discovery.wait()
            return await super().list_tools()

        async def call_tool(self, name, arguments):
            self.calls.append((name, arguments))
            self.dispatched.set()
            await self.continue_mint.wait()
            return self.onboard

    transport = InterleavedTransport()
    adapter = UnitaresAdapter.for_exclusive_owner(transport)
    tasks = [asyncio.create_task(adapter.on_session_start("host")) for _ in range(2)]
    await asyncio.wait_for(transport.both_discovering.wait(), 1)
    transport.continue_discovery.set()
    await asyncio.wait_for(transport.dispatched.wait(), 1)
    await asyncio.sleep(0)
    assert len(transport.calls) == 1
    transport.continue_mint.set()
    results = await asyncio.gather(*tasks, return_exceptions=True)
    assert all(result is None or isinstance(result, ValueError) for result in results)
    assert adapter.session_id == "host"
    assert adapter.client_session_id == "proof"
    await adapter.on_session_start("host")
    assert len(transport.calls) == 1


@pytest.mark.asyncio
async def test_discovery_failure_does_not_reserve_onboarding():
    class FlakyDiscovery(ScriptedTransport):
        def __init__(self):
            super().__init__({"client_session_id": "proof"})
            self.attempts = 0

        async def list_tools(self):
            self.attempts += 1
            if self.attempts == 1:
                raise RuntimeError("offline")
            return await super().list_tools()

    transport = FlakyDiscovery()
    adapter = UnitaresAdapter.for_exclusive_owner(transport)
    with pytest.raises(RuntimeError, match="offline"):
        await adapter.on_session_start("host")
    await adapter.on_session_start("host")
    assert adapter.client_session_id == "proof"
    assert len(transport.calls) == 1


def test_concurrent_hermes_hooks_share_one_adapter_and_mint():
    transport = ScriptedTransport({"client_session_id": "proof", "agent_uuid": "uuid"})
    first_factory = threading.Event()
    second_factory = threading.Event()
    release_factory = threading.Event()
    second_hook_started = threading.Event()
    adapters = []

    def factory():
        adapters.append(UnitaresAdapter.for_exclusive_owner(transport))
        if len(adapters) == 1:
            first_factory.set()
            assert release_factory.wait(2)
        else:
            second_factory.set()
        return adapters[-1]

    ctx = Context()
    register(ctx, adapter_factory=factory, session_links=SessionLinks(None),
             session_lookup=lambda _: None)

    def second_hook():
        second_hook_started.set()
        return ctx.hooks["pre_llm_call"](session_id="host")

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(ctx.hooks["pre_llm_call"], session_id="host")
        assert first_factory.wait(2)
        second = pool.submit(second_hook)
        assert second_hook_started.wait(2)
        try:
            assert not second_factory.wait(0.2)
        finally:
            release_factory.set()
        first.result(timeout=2)
        second.result(timeout=2)
    assert len(adapters) == 1
    assert [name for name, _ in transport.calls] == ["onboard"]


def test_hermes_inflight_contention_does_not_trip_failure_circuit():
    class WaitingTransport(ScriptedTransport):
        def __init__(self):
            super().__init__({"client_session_id": "proof"}, {"action": "proceed"})
            self.dispatched = threading.Event()
            self.release = threading.Event()

        async def call_tool(self, name, arguments):
            self.calls.append((name, arguments))
            if name == "onboard":
                self.dispatched.set()
                assert self.release.wait(3)
                return self.onboard
            return self.sync

    transport = WaitingTransport()
    ctx = Context()
    register(ctx, adapter=UnitaresAdapter.for_exclusive_owner(transport), session_links=SessionLinks(None),
             session_lookup=lambda _: None)
    with ThreadPoolExecutor(max_workers=4) as pool:
        first = pool.submit(ctx.hooks["pre_llm_call"], session_id="host")
        assert transport.dispatched.wait(2)
        try:
            concurrent = [pool.submit(ctx.hooks["pre_llm_call"], session_id="host")
                          for _ in range(3)]
            for future in concurrent:
                assert future.result(timeout=2) is None
        finally:
            transport.release.set()
        assert first.result(timeout=2) is None
    assert ctx.hooks["post_llm_call"](session_id="host") is None
    assert [name for name, _ in transport.calls] == ["onboard", "sync_state"]
    assert transport.calls[-1][1]["client_session_id"] == "proof"


@pytest.mark.parametrize("response", [
    {"success": False, "action": "proceed",
     "raw_governance": {"action_summary": {"action": "pause", "reason": "hold"}}},
    {"action_summary": {"action": "proceed"}, "decision": {"action": "reject"},
     "raw_governance": {"success": False}},
    {"action": "unknown", "raw_governance": {"success": False,
     "verdict": {"decision_action": "reject"}}},
    {"success": False, "action": "pause", "raw_governance": {"action": "reject"}},
])
def test_hermes_gate_blocks_most_restrictive_action_in_error_envelope(response):
    adapter = UnitaresAdapter.for_exclusive_owner(ScriptedTransport({"client_session_id": "proof"}, response))
    ctx = Context()
    register(ctx, adapter=adapter, enable_gate=True, session_links=SessionLinks(None),
             session_lookup=lambda _: None)
    assert ctx.hooks["pre_tool_call"](session_id="host", tool_name="Read")["action"] == "block"
    if response.get("action") == "pause":
        assert adapter._verdict_from_raw(response).action == "reject"


def test_successful_final_proceed_still_outranks_nested_advisory_pause():
    response = {"success": True, "action_summary": {"action": "proceed"},
                "raw_governance": {"verdict": "pause"}}
    ctx = Context()
    register(ctx, adapter=UnitaresAdapter.for_exclusive_owner(ScriptedTransport({"client_session_id": "proof"}, response)),
             enable_gate=True, session_links=SessionLinks(None), session_lookup=lambda _: None)
    assert ctx.hooks["pre_tool_call"](session_id="host", tool_name="Read") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_during_dispatch", [False, True])
async def test_cancellation_before_or_after_dispatch_preserves_mint_safety(cancel_during_dispatch):
    class CancelTransport(ScriptedTransport):
        def __init__(self):
            super().__init__({"client_session_id": "proof"})
            self.entered = asyncio.Event()
            self.wait_forever = asyncio.Event()
            self.block = True

        async def list_tools(self):
            if self.block and not cancel_during_dispatch:
                self.entered.set()
                await self.wait_forever.wait()
            return await super().list_tools()

        async def call_tool(self, name, arguments):
            self.calls.append((name, arguments))
            if self.block and cancel_during_dispatch:
                self.entered.set()
                await self.wait_forever.wait()
            return self.onboard

    transport = CancelTransport()
    adapter = UnitaresAdapter.for_exclusive_owner(transport)
    task = asyncio.create_task(adapter.on_session_start("host"))
    await asyncio.wait_for(transport.entered.wait(), 1)
    if cancel_during_dispatch:
        with pytest.raises(OnboardingInProgress):
            await adapter.on_session_start("host")
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    transport.block = False
    if cancel_during_dispatch:
        with pytest.raises(ValueError, match="not confirmed") as exc:
            await adapter.on_session_start("host")
        assert not isinstance(exc.value, OnboardingInProgress)
        assert adapter.client_session_id is None
    else:
        await adapter.on_session_start("host")
        assert adapter.client_session_id == "proof"
    assert len(transport.calls) == 1


def test_hermes_true_discovery_failures_still_open_the_circuit(caplog):
    class BrokenDiscovery(ScriptedTransport):
        def __init__(self):
            super().__init__({})
            self.attempts = 0

        async def list_tools(self):
            self.attempts += 1
            raise RuntimeError("discovery unavailable")

    transport = BrokenDiscovery()
    ctx = Context()
    register(ctx, adapter=UnitaresAdapter.for_exclusive_owner(transport), session_links=SessionLinks(None),
             session_lookup=lambda _: None)
    for _ in range(4):
        assert ctx.hooks["pre_llm_call"](session_id="host") is None
    assert transport.attempts == 3
    assert "consecutive_failures=3; circuit_open=True" in caplog.text


def test_hermes_ambiguous_dispatch_is_a_failure_and_never_remints(caplog):
    class DisconnectedTransport(ScriptedTransport):
        async def call_tool(self, name, arguments):
            self.calls.append((name, arguments))
            raise ConnectionError("response lost after dispatch")

    transport = DisconnectedTransport({})
    adapter = UnitaresAdapter.for_exclusive_owner(transport)
    ctx = Context()
    register(ctx, adapter=adapter, enable_gate=True, session_links=SessionLinks(None),
             session_lookup=lambda _: None)
    for _ in range(4):
        assert ctx.hooks["pre_tool_call"](session_id="host", tool_name="Read") is None
    assert [name for name, _ in transport.calls] == ["onboard"]
    assert adapter.session_id is None
    assert "consecutive_failures=3; circuit_open=True" in caplog.text
