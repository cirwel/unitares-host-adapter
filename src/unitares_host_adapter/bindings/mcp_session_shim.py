"""MCP session-binding shim — injects explicit ``X-Session-ID`` for hookless MCP clients.

Hookless Streamable HTTP MCP clients (such as Cursor, Windsurf, or generic IDE
MCP integrations without ``PreToolUse`` hook engines) connect to a stateless
UNITARES ``/mcp/`` endpoint without sending a per-process ``X-Session-ID``
header. Under UNITARES's identity model, connection-level ``Mcp-Session-Id`` is
not write/read proof (subagents may share a connection), whereas an explicit
``X-Session-ID`` header from a controlling wrapper IS caller-asserted session
proof and bypasses shared IP:UA fingerprint collapsing.

This shim sits on loopback between one hookless MCP client and your UNITARES
server:

- Mints a stable per-process ``X-Session-ID`` (or uses ``--session-id`` /
  ``UNITARES_SESSION_ID``, or persists one across restarts with
  ``--session-file``).
- Injects ``X-Session-ID`` ONLY when the incoming request does not already
  carry one, so explicit caller/subagent headers always win.
- Optionally injects ``Authorization: Bearer <UNITARES_BEARER>`` when the
  incoming request carries no ``Authorization`` header.
- Forwards Streamable HTTP requests (``POST``, ``GET``, ``DELETE``) and
  streams ``text/event-stream`` responses transparently without reading or
  logging tool arguments or payloads.

Built on Starlette (needs the ``proxy`` extra: ``pip install
unitares-host-adapter[proxy]``). Run:

    UNITARES_MCP_URL=http://127.0.0.1:8767/mcp/ uhaa-mcp-shim
"""

from __future__ import annotations

import argparse
from contextlib import asynccontextmanager
import os
from pathlib import Path
import sys
import tempfile
from typing import Any, Optional, Sequence
from urllib.parse import urlsplit, urlunsplit
import uuid

import httpx

from unitares_host_adapter.transport import MCP_URL_ENV, mcp_url_from_env

# Hop-by-hop headers must not be forwarded across the proxy boundary.
_HOP_BY_HOP = frozenset({
    "host",
    "content-length",
    "transfer-encoding",
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "upgrade",
})

DEFAULT_BIND_HOST = "127.0.0.1"
DEFAULT_BIND_PORT = 8768
SESSION_ID_ENV = "UNITARES_SESSION_ID"
BEARER_ENV = "UNITARES_BEARER"


def _filter_headers(headers: Any) -> dict[str, str]:
    return {k: v for k, v in headers.items() if k.lower() not in _HOP_BY_HOP}


def _has_header(headers: dict[str, str], name: str) -> bool:
    target = name.lower()
    return any(k.lower() == target for k in headers)


def _split_upstream_url(upstream_url: str) -> tuple[str, str]:
    """Split a full MCP URL into `(origin_base_url, default_path)`.

    Example: ``http://127.0.0.1:8767/mcp/`` -> ``("http://127.0.0.1:8767", "/mcp/")``.
    """
    parts = urlsplit(upstream_url.strip())
    if not parts.scheme or not parts.netloc:
        raise ValueError(f"invalid upstream MCP URL: {upstream_url!r}")
    origin = urlunsplit((parts.scheme, parts.netloc, "", "", ""))
    default_path = parts.path or "/"
    return origin, default_path


def _resolve_forward_path(incoming_path: str, default_path: str) -> str:
    """Forward incoming path verbatim, mapping bare ``/`` to the configured MCP path."""
    if incoming_path in ("", "/") and default_path not in ("", "/"):
        return default_path
    return incoming_path or "/"


def _load_or_create_session_id(
    *,
    session_id: Optional[str] = None,
    session_file: Optional[Path] = None,
) -> str:
    """Resolve explicit session ID, persisted session file, or fresh process UUID."""
    explicit = (session_id or "").strip()
    if explicit:
        return explicit

    if session_file is not None:
        if session_file.exists():
            stored = session_file.read_text(encoding="utf-8").strip()
            if stored:
                return stored
        generated = f"uhaa-shim:{uuid.uuid4()}"
        session_file.parent.mkdir(parents=True, exist_ok=True)
        try:
            session_file.parent.chmod(0o700)
        except OSError:
            pass
        fd, tmp_path = tempfile.mkstemp(
            dir=str(session_file.parent),
            prefix=f".{session_file.name}.",
            suffix=".tmp",
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(generated + "\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(tmp_path, 0o600)
            os.replace(tmp_path, session_file)
        except BaseException:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise
        return generated

    return f"uhaa-shim:{uuid.uuid4()}"


class McpSessionShim:
    """Holds upstream client + per-instance session ID for the MCP shim."""

    def __init__(
        self,
        upstream: httpx.AsyncClient,
        *,
        session_id: str,
        default_path: str = "/mcp/",
        bearer: Optional[str] = None,
    ) -> None:
        cleaned_id = session_id.strip()
        if not cleaned_id:
            raise ValueError("session_id must be a non-empty string")
        self.upstream = upstream
        self.session_id = cleaned_id
        self.default_path = default_path
        self.bearer = (bearer or "").strip() or None

    def build_forward_headers(self, incoming_headers: Any) -> dict[str, str]:
        headers = _filter_headers(incoming_headers)
        if not _has_header(headers, "x-session-id"):
            headers["X-Session-ID"] = self.session_id
        if self.bearer and not _has_header(headers, "authorization"):
            headers["Authorization"] = f"Bearer {self.bearer}"
        return headers

    async def aclose(self) -> None:
        await self.upstream.aclose()


def build_app(
    shim: Optional[McpSessionShim] = None,
    *,
    upstream_url: Optional[str] = None,
    session_id: Optional[str] = None,
    session_file: Optional[Path] = None,
    bearer: Optional[str] = None,
):
    """Build the Starlette ASGI app for the MCP session-binding shim."""
    from starlette.applications import Starlette
    from starlette.requests import Request
    from starlette.responses import Response, StreamingResponse
    from starlette.routing import Route

    if shim is None:
        resolved_url = (upstream_url or "").strip() or mcp_url_from_env()
        origin, default_path = _split_upstream_url(resolved_url)
        resolved_sid = _load_or_create_session_id(
            session_id=session_id or os.environ.get(SESSION_ID_ENV),
            session_file=session_file,
        )
        resolved_bearer = bearer if bearer is not None else os.environ.get(BEARER_ENV)
        shim = McpSessionShim(
            httpx.AsyncClient(base_url=origin, timeout=None),
            session_id=resolved_sid,
            default_path=default_path,
            bearer=resolved_bearer,
        )

    @asynccontextmanager
    async def lifespan(_app):
        yield
        await shim.aclose()

    async def forward_mcp(request: Request) -> Response:
        body_bytes = await request.body()
        fwd_headers = shim.build_forward_headers(request.headers)
        target_path = _resolve_forward_path(request.url.path, shim.default_path)
        params = dict(request.query_params)

        cm = shim.upstream.stream(
            request.method,
            target_path,
            params=params,
            headers=fwd_headers,
            content=body_bytes if body_bytes else None,
        )
        upstream_resp = await cm.__aenter__()
        content_type = (upstream_resp.headers.get("content-type") or "").lower()
        resp_headers = _filter_headers(upstream_resp.headers)

        if "text/event-stream" in content_type:
            async def stream_iter():
                try:
                    async for chunk in upstream_resp.aiter_raw():
                        yield chunk
                finally:
                    await cm.__aexit__(None, None, None)

            return StreamingResponse(
                stream_iter(),
                status_code=upstream_resp.status_code,
                headers=resp_headers,
            )

        try:
            content = await upstream_resp.aread()
        finally:
            await cm.__aexit__(None, None, None)
        return Response(
            content=content,
            status_code=upstream_resp.status_code,
            headers=resp_headers,
        )

    app = Starlette(
        lifespan=lifespan,
        routes=[
            Route("/{path:path}", forward_mcp, methods=["GET", "POST", "DELETE", "OPTIONS"]),
        ],
    )
    app.state.shim = shim
    return app


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="uhaa-mcp-shim",
        description="Local MCP HTTP shim that injects an explicit X-Session-ID header for hookless clients.",
    )
    p.add_argument(
        "--upstream",
        default=None,
        help=f"Upstream UNITARES MCP URL (default: ${MCP_URL_ENV}; required).",
    )
    p.add_argument(
        "--host",
        default=os.environ.get("UNITARES_SHIM_HOST", DEFAULT_BIND_HOST),
        help=f"Bind host (default: {DEFAULT_BIND_HOST}).",
    )
    p.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("UNITARES_SHIM_PORT", str(DEFAULT_BIND_PORT))),
        help=f"Bind port (default: {DEFAULT_BIND_PORT}).",
    )
    p.add_argument(
        "--session-id",
        default=None,
        help=f"Explicit X-Session-ID value (default: ${SESSION_ID_ENV} or generated UUID).",
    )
    p.add_argument(
        "--session-file",
        type=Path,
        default=None,
        help="Optional mode-0600 file to persist the generated X-Session-ID across restarts.",
    )
    return p


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        upstream_url = (args.upstream or "").strip() or mcp_url_from_env()
        origin, default_path = _split_upstream_url(upstream_url)
    except (RuntimeError, ValueError) as exc:
        print(f"uhaa-mcp-shim: {exc}", file=sys.stderr)
        return 2

    try:
        import uvicorn
    except ImportError:
        print(
            "uhaa-mcp-shim requires the proxy extra: pip install 'unitares-host-adapter[proxy]'",
            file=sys.stderr,
        )
        return 2

    session_id = _load_or_create_session_id(
        session_id=args.session_id or os.environ.get(SESSION_ID_ENV),
        session_file=args.session_file,
    )
    app = build_app(
        upstream_url=upstream_url,
        session_id=session_id,
        bearer=os.environ.get(BEARER_ENV),
    )
    print("UNITARES MCP session-binding shim")
    print(f"  listening  : http://{args.host}:{args.port}{default_path}")
    print(f"  upstream   : {origin}{default_path}")
    print(f"  session_id : {session_id}")
    uvicorn.run(app, host=args.host, port=args.port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
