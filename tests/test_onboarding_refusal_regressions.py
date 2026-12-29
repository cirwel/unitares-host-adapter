"""Mocked regressions for onboarding and inconsistent governance replies."""

import pytest

from unitares_host_adapter.bindings.hermes import SessionLinks, register
from unitares_host_adapter.core import UnitaresAdapter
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
    adapter = UnitaresAdapter(transport)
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
    adapter = UnitaresAdapter(transport)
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
    adapter = UnitaresAdapter(ScriptedTransport({}, response))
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
        await UnitaresAdapter(ScriptedTransport({}, response)).checkin("test")


def test_refusal_reaches_hermes_gate_with_a_bound_session():
    transport = ScriptedTransport(
        {"client_session_id": "proof"}, {"success": True, "refused": True, "action": "proceed"}
    )
    adapter = UnitaresAdapter(transport)
    ctx = Context()
    register(ctx, adapter=adapter, enable_gate=True, session_links=SessionLinks(None),
             session_lookup=lambda _: None)
    result = ctx.hooks["pre_tool_call"](session_id="host", tool_name="Read")
    assert result["action"] == "block"
    assert transport.calls[-1][1]["client_session_id"] == "proof"


def test_failed_onboarding_hermes_hooks_fail_open_without_unbound_calls_or_links():
    transport = ScriptedTransport({"success": True, "agent_uuid": "uuid"})
    adapter = UnitaresAdapter(transport)
    links = SessionLinks(None)
    ctx = Context()
    register(ctx, adapter=adapter, enable_gate=True, session_links=links, session_lookup=lambda _: None)
    for _ in range(3):
        assert ctx.hooks["pre_llm_call"](session_id="host") is None
        assert ctx.hooks["pre_tool_call"](session_id="host", tool_name="Read") is None
    assert adapter.session_id is None
    assert links.get("host") is None
    assert [name for name, _ in transport.calls] == ["onboard"]
