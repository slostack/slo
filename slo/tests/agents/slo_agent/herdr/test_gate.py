"""Pure disabled construction never creates the later reporter scheduler."""

from pathlib import Path
from typing import Optional

import pytest

from src.agents.slo_agent.herdr.service import HerdrEnvironmentGate, NullHerdrReporter
from src.agents.slo_agent.herdr.dao import HerdrReporterConfigDAO


@pytest.mark.parametrize(argnames="value", argvalues=["1", "true", " YES ", "on", "invalid"])
async def test_disabled_build_is_inert(tmp_path: Path, value: str) -> None:
    """Disabled/invalid switches require no executable lookup or store construction."""
    reporter = HerdrEnvironmentGate.build(
        environment={"SLO_HERDR_DISABLED": value, "HERDR_ENV": "1"}, state_root=tmp_path / "absent"
    )
    assert isinstance(reporter, NullHerdrReporter)
    assert reporter.destination == ("unavailable" if value == "invalid" else "platform")
    await reporter.start()
    assert (await reporter.close()).replacement == "safe"
    assert (await reporter.close_transport()).resources == "drained"
    assert (await reporter.drain_retained_external_resources()).resources == "drained"
    assert not reporter.retains_external_resources and not reporter.allows_viewer_admission()
    assert not (tmp_path / "absent").exists()


@pytest.mark.parametrize(argnames="value", argvalues=["", "0", "false", "no", "off"])
def test_enabled_gate_only_captures_config(tmp_path: Path, value: str) -> None:
    """Valid lexical configuration is captured without probing its nonexistent binary."""
    result = HerdrEnvironmentGate.build(
        environment={
            "SLO_HERDR_DISABLED": value,
            "HERDR_ENV": "1",
            "HERDR_PANE_ID": "pane-1",
            "HERDR_BIN_PATH": str(tmp_path / "absent"),
        },
        state_root=tmp_path,
    )
    assert isinstance(result, HerdrReporterConfigDAO)
    assert result.metadata_profile == "compact"
    assert not result.binary_path.exists()


@pytest.mark.parametrize(
    argnames="value,expected", argvalues=[(None, 1.0), ("", 1.0), ("1", 1.0), ("10", 10.0), ("12.0", 12.0)]
)
def test_enabled_gate_captures_command_deadline(
    tmp_path: Path, value: Optional[str], expected: float
) -> None:
    """An unset or empty deadline keeps the 1.0 s default; a valid one is captured."""
    environment: dict[str, str] = {
        "HERDR_ENV": "1",
        "HERDR_PANE_ID": "pane-1",
        "HERDR_BIN_PATH": str(tmp_path / "absent"),
    }
    if value is not None:
        environment["SLO_HERDR_COMMAND_TIMEOUT_SECONDS"] = value
    result = HerdrEnvironmentGate.build(environment=environment, state_root=tmp_path)
    assert isinstance(result, HerdrReporterConfigDAO)
    assert result.command_timeout_seconds == expected


@pytest.mark.parametrize(argnames="value", argvalues=["0.99", "12.01", "slow", "nan", "inf"])
def test_enabled_gate_refuses_invalid_command_deadline(tmp_path: Path, value: str) -> None:
    """A deadline outside 1.0-12.0 s is invalid configuration, never a silent default."""
    result = HerdrEnvironmentGate.build(
        environment={
            "HERDR_ENV": "1",
            "HERDR_PANE_ID": "pane-1",
            "HERDR_BIN_PATH": str(tmp_path / "absent"),
            "SLO_HERDR_COMMAND_TIMEOUT_SECONDS": value,
        },
        state_root=tmp_path,
    )
    assert isinstance(result, NullHerdrReporter)
    assert result.destination == "unavailable"
