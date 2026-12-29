"""Tests for the MCP session-binding shim (`uhaa-mcp-shim`)."""

from __future__ import annotations

from pathlib import Path
import stat

import httpx
import pytest

pytest.importorskip("starlette")

from starlette.testclient import TestClient  # noqa: E402

from unitares_host_adapter.bindings.mcp_session_shim import (  # noqa: E402
    McpSessionShim,
    _load_or_create_session_id,
    _resolve_forward_path,
    _split_upstream_url,
    build_app,
    main,
)


def _make_shim(
    *,
    session_id: str = "uhaa-shim:test-1234",
    bearer: str | None = None,
    default_path: str = "/mcp/",
    handler=None,
):
    recorded: list[httpx.Request] = []

    def default_handler(request: httpx.Request) -> httpx.Response:
        recorded.append(request)
        if request.headers.get("x-test-stream") == "1":
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream", "cache-control": "no-cache"},
                stream=httpx.ByteStream(
                    b'event: message\ndata: {"jsonrpc":"2.0","id":1,"result":{"ok":true}}\n\n'
                ),
            )
        return httpx.Response(
            200,
            json={"jsonrpc": "2.0", "id": 1, "result": {"path": request.url.path}},
        )

    upstream = httpx.AsyncClient(
        transport=httpx.MockTransport(handler or default_handler),
        base_url="http://upstream",
    )
    shim = McpSessionShim(
        upstream,
        session_id=session_id,
        default_path=default_path,
        bearer=bearer,
    )
    return build_app(shim), recorded


def test_injects_x_session_id_and_preserves_body():
    app, recorded = _make_shim(session_id="uhaa-shim:abc")
    payload = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
    with TestClient(app) as client:
        resp = client.post("/mcp/", json=payload)
    assert resp.status_code == 200
    assert resp.json()["result"]["path"] == "/mcp/"
    assert len(recorded) == 1
    assert recorded[0].headers["x-session-id"] == "uhaa-shim:abc"
    assert b'"method": "tools/list"' in recorded[0].content or b'"method":"tools/list"' in recorded[0].content


def test_never_overrides_explicit_caller_session_header():
    app, recorded = _make_shim(session_id="uhaa-shim:default")
    with TestClient(app) as client:
        resp = client.post(
            "/mcp/",
            json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
            headers={"X-Session-ID": "subagent:explicit-99"},
        )
    assert resp.status_code == 200
    assert recorded[0].headers["x-session-id"] == "subagent:explicit-99"


def test_bearer_injection_and_non_override():
    app, recorded = _make_shim(bearer="shim-token")
    with TestClient(app) as client:
        r1 = client.post("/mcp/", json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
        r2 = client.post(
            "/mcp/",
            json={"jsonrpc": "2.0", "id": 2, "method": "ping"},
            headers={"Authorization": "Bearer caller-token"},
        )
    assert r1.status_code == 200
    assert r2.status_code == 200
    assert recorded[0].headers["authorization"] == "Bearer shim-token"
    assert recorded[1].headers["authorization"] == "Bearer caller-token"


def test_streams_sse_responses_and_maps_root_path():
    app, recorded = _make_shim(default_path="/mcp/full/")
    with TestClient(app) as client:
        resp = client.post(
            "/",
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize"},
            headers={"x-test-stream": "1"},
        )
    assert resp.status_code == 200
    assert "text/event-stream" in resp.headers["content-type"]
    assert '"ok":true' in resp.text
    assert recorded[0].url.path == "/mcp/full/"


def test_forwards_get_and_delete_methods_with_query_params():
    app, recorded = _make_shim()
    with TestClient(app) as client:
        r_get = client.get("/mcp/?foo=bar")
        r_del = client.delete("/mcp/")
    assert r_get.status_code == 200
    assert r_del.status_code == 200
    assert recorded[0].method == "GET"
    assert recorded[0].url.params["foo"] == "bar"
    assert recorded[1].method == "DELETE"


def test_session_file_persists_mode_0600(tmp_path: Path):
    sf = tmp_path / "shim" / "session-id"
    first = _load_or_create_session_id(session_file=sf)
    second = _load_or_create_session_id(session_file=sf)
    assert first.startswith("uhaa-shim:")
    assert first == second
    assert stat.S_IMODE(sf.stat().st_mode) == 0o600


def test_url_helpers_and_missing_env_refusal(monkeypatch, capsys):
    assert _split_upstream_url("http://127.0.0.1:8767/mcp/") == ("http://127.0.0.1:8767", "/mcp/")
    assert _resolve_forward_path("/", "/mcp/") == "/mcp/"
    assert _resolve_forward_path("/mcp/full/", "/mcp/") == "/mcp/full/"

    monkeypatch.delenv("UNITARES_MCP_URL", raising=False)
    rc = main([])
    assert rc == 2
    assert "UNITARES_MCP_URL" in capsys.readouterr().err
