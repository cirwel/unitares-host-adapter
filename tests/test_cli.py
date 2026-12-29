"""Tests for the `uhaa` CLI."""

from __future__ import annotations

from pathlib import Path

from unitares_host_adapter import __version__
from unitares_host_adapter.cli import main


def test_version(capsys):
    rc = main(["--version"])
    assert rc == 0
    captured = capsys.readouterr()
    assert __version__ in captured.out


def test_help_default(capsys):
    rc = main([])
    assert rc == 0
    captured = capsys.readouterr()
    assert "UNITARES host adapter" in captured.out


def test_spec_prints_existing_spec_path(capsys):
    rc = main(["spec"])
    assert rc == 0
    captured = capsys.readouterr()
    spec_path = Path(captured.out.strip())
    assert spec_path.name == "SPEC.md"
    assert spec_path.exists()


def test_unknown_command(capsys):
    rc = main(["nope"])
    assert rc == 2
    captured = capsys.readouterr()
    assert "unknown command" in captured.err


def test_help_lists_t3_collector_and_mcp_shim(capsys):
    rc = main(["--help"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "t3-collector" in out
    assert "mcp-shim" in out


def test_t3_collector_subcommand_help_routes(capsys):
    import pytest

    with pytest.raises(SystemExit) as exc:
        main(["t3-collector", "--help"])
    assert exc.value.code == 0
    assert "uhaa-t3-collector" in capsys.readouterr().out


def test_mcp_shim_subcommand_help_routes(capsys):
    import pytest

    with pytest.raises(SystemExit) as exc:
        main(["mcp-shim", "--help"])
    assert exc.value.code == 0
    assert "uhaa-mcp-shim" in capsys.readouterr().out
