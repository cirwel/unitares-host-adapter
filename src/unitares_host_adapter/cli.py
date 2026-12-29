"""`uhaa` — CLI entry point for the UNITARES host adapter.

    uhaa --version                 # print adapter version
    uhaa spec                      # print path to the delivery-surface spec
    uhaa t3-collector [args...]    # run the passive T3 Code outcome collector
    uhaa mcp-shim [args...]        # run the local MCP X-Session-ID shim

Host wiring lives in ``unitares_host_adapter.bindings`` and in ``uhaa-proxy``,
``uhaa-mcp-shim``, and ``uhaa-t3-collector``.
"""

from __future__ import annotations

import sys
from pathlib import Path

from unitares_host_adapter import __version__


def main(argv: list[str] | None = None) -> int:
    args = argv if argv is not None else sys.argv[1:]

    if not args or args[0] in ("-h", "--help", "help"):
        print(_help_text())
        return 0

    if args[0] in ("-V", "--version", "version"):
        print(f"unitares-host-adapter {__version__}")
        return 0

    if args[0] == "spec":
        spec_path = Path(__file__).resolve().parents[2] / "SPEC.md"
        print(spec_path if spec_path.exists() else "spec bundled with source distribution only")
        return 0

    if args[0] == "t3-collector":
        from unitares_host_adapter.bindings.t3_collector import main as collector_main

        return collector_main(args[1:])

    if args[0] == "mcp-shim":
        from unitares_host_adapter.bindings.mcp_session_shim import main as shim_main

        return shim_main(args[1:])

    print(f"unknown command: {args[0]}", file=sys.stderr)
    print(_help_text(), file=sys.stderr)
    return 2


def _help_text() -> str:
    return (
        "uhaa — UNITARES host adapter\n"
        "\n"
        "usage:\n"
        "  uhaa --version               print adapter version\n"
        "  uhaa spec                    show path to the delivery-surface spec\n"
        "  uhaa t3-collector [args...]  passive T3 Code external-signal collector\n"
        "  uhaa mcp-shim [args...]      local MCP X-Session-ID binding shim\n"
        "\n"
        "See the README for Hermes, OpenAI proxy, MCP shim, and T3 collector wiring.\n"
    )


if __name__ == "__main__":
    raise SystemExit(main())
