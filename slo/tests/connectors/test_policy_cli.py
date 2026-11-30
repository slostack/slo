"""Connector policy CLI exit-code contract for blocked and disabled connectors (A4)."""

from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

from src.cli.app import app as cli_app


@pytest.mark.parametrize("subcommand", [["set", "whatsapp_experimental", "read_value", "allow"]])
def test_policy_set_on_disabled_builtin_connector_exits_blocked_without_database(
    *, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, subcommand: list[str]
) -> None:
    """Refuse policy writes for a disabled built-in with exit code 4 and zero connector persistence."""
    connectors_dir: Path = tmp_path / "connectors"
    monkeypatch.setenv("SLO_CONNECTORS_DIR", str(connectors_dir))
    monkeypatch.delenv("SLO_CONNECTOR_WHATSAPP_EXPERIMENTAL", raising=False)

    result = CliRunner().invoke(app=cli_app, args=["connector", "policy", *subcommand])

    assert result.exit_code == 4, result.output
    assert "disabled_by_default" in result.output
    assert not (connectors_dir / "connectors.db").exists()
