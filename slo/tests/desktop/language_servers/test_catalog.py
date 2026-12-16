"""Catalog validation and filesystem-only language-server discovery (07.a.3)."""

import json
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from pydantic import JsonValue, ValidationError

from src.desktop.language_servers import catalog as catalog_module
from src.desktop.language_servers.catalog import LanguageServerCatalog, LanguageServerNotInstalledError
from src.desktop.language_servers.dao import CatalogFileDAO, LanguageServerId, LanguageServerStatusDAO

_SHIPPED_CATALOG = Path(catalog_module.__file__).with_name("language_server_catalog.json")


def test_a19_shipped_catalog_pins_python_and_go_in_order(isolated_slo_home: Path) -> None:
    """07.a.3 §4.1, lines 283–305: the bundled catalog supports Python and Go only."""
    catalog: LanguageServerCatalog = LanguageServerCatalog.for_this_process()
    assert catalog.status().catalog_version == 1
    assert [(server.server_id, server.pinned_version) for server in catalog.status().servers] == [
        ("basedpyright", "1.40.2"),
        ("gopls", "v0.24.0"),
    ]
    assert catalog.server_for(language="python").server_id == "basedpyright"
    assert catalog.server_for(language="go").server_id == "gopls"
    assert catalog.install_dir(server_id="gopls") == isolated_slo_home / "language-servers/gopls"


@pytest.mark.parametrize(
    "defect",
    ["placeholder", "duplicate_language", "version", "duplicate_id", "missing_language", "extra"],
)
def test_a19_catalog_refuses_invalid_data(defect: str) -> None:
    """Invalid templates, ownership and schemas cannot become accepted catalog data."""
    data: dict[str, Any] = json.loads(_SHIPPED_CATALOG.read_text(encoding="utf-8"))
    match defect:
        case "placeholder":
            data["servers"][1]["install_steps"][0]["environment"]["GOBIN"] = "{unexpected}/bin"
        case "duplicate_language":
            data["servers"][1]["languages"].append("python")
        case "version":
            data["catalog_version"] = 2
        case "duplicate_id":
            data["servers"][1]["server_id"] = "basedpyright"
        case "missing_language":
            data["servers"].pop()
        case "extra":
            data["servers"][0]["launch"]["extra"] = 1

    with pytest.raises(ValidationError):
        CatalogFileDAO.model_validate_json(json.dumps(data))


@pytest.mark.parametrize(argnames="catalog_version", argvalues=[True, 1.0], ids=["boolean", "float"])
def test_a19_catalog_requires_integer_version_one(catalog_version: bool | float) -> None:
    """JSON values that compare equal to 1 are not necessarily schema version 1."""
    catalog_json: dict[str, JsonValue] = json.loads(_SHIPPED_CATALOG.read_bytes())
    catalog_json["catalog_version"] = catalog_version

    with pytest.raises(expected_exception=ValidationError, match="catalog_version"):
        CatalogFileDAO.model_validate_json(json_data=json.dumps(catalog_json))


@pytest.fixture
def no_subprocess(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Fail if any subprocess is attempted during in-process discovery."""
    observed: list[str] = []

    def reject_spawn(*args: Any, **kwargs: Any) -> None:
        """Record an attempted spawn even if the caller swallows the exception."""
        observed.append("spawn")
        pytest.fail("Catalog discovery must not start a subprocess")

    monkeypatch.setattr(subprocess, "Popen", reject_spawn)
    yield
    assert observed == []


def test_a20_catalog_prefers_current_executable_managed_install_then_path(
    isolated_slo_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_subprocess: None
) -> None:
    """Status and launch share precedence, ignoring old manifests and non-executables."""
    path_bin = tmp_path / "bin"
    path_bin.mkdir()
    monkeypatch.setenv("PATH", str(path_bin))
    catalog = LanguageServerCatalog.for_this_process()
    status_by_id = {server.server_id: server for server in catalog.status().servers}
    assert {server_id: server.state for server_id, server in status_by_id.items()} == {
        "basedpyright": "missing",
        "gopls": "missing",
    }
    assert status_by_id["gopls"].missing_prerequisites == ["go"]
    with pytest.raises(LanguageServerNotInstalledError):
        catalog.launch_argv(server_id="basedpyright")

    managed = isolated_slo_home / "language-servers/basedpyright/venv/bin/basedpyright-langserver"
    managed.parent.mkdir(parents=True)
    managed.touch()
    path_server = path_bin / "basedpyright-langserver"
    path_server.touch(mode=0o755)
    manifest = isolated_slo_home / "language-servers/basedpyright/install.json"
    for version, mode, expected in [
        ("1.0.0", 0o755, "path"),
        ("1.40.2", 0o644, "path"),
        ("1.40.2", 0o755, "managed"),
    ]:
        managed.chmod(mode)
        manifest.write_text(
            json.dumps(
                {"server_id": "basedpyright", "version": version, "installed_at": "2026-01-01T00:00:00Z"}
            ),
            encoding="utf-8",
        )
        basedpyright = next(
            server for server in catalog.status().servers if server.server_id == "basedpyright"
        )
        expected_executable = managed if expected == "managed" else path_server
        assert basedpyright.state == "installed"
        assert basedpyright.source == expected
        assert basedpyright.installed_version == (version if expected == "managed" else None)
        assert catalog.launch_argv(server_id="basedpyright") == [str(expected_executable), "--stdio"]
        assert catalog.is_managed_ready(server_id="basedpyright") is (expected == "managed")


def test_a20_install_plan_expands_paths_and_status_displays_every_step(
    isolated_slo_home: Path, language_server_home: Path
) -> None:
    """Expand argv/env for execution independently of human-readable shell quoting."""
    catalog = LanguageServerCatalog.for_this_process()
    servers = {server.server_id: server for server in catalog.status().servers}
    python_dir = isolated_slo_home / "language-servers/basedpyright"
    python_plan = catalog.install_plan(server_id="basedpyright")
    assert python_plan.steps[0].argv == [sys.executable, "-m", "venv", str(python_dir / "venv")]
    assert python_plan.steps[1].argv[-1] == "basedpyright==1.40.2"
    assert servers["basedpyright"].install_command.endswith(
        " -m venv ~/language-servers/basedpyright/venv && "
        "~/language-servers/basedpyright/venv/bin/python -m pip install "
        "--disable-pip-version-check basedpyright==1.40.2"
    )
    assert str(language_server_home) not in servers["basedpyright"].install_command
    assert catalog.install_plan(server_id="gopls").steps[0].environment == {
        "GOBIN": str(isolated_slo_home / "language-servers/gopls/bin")
    }
    assert servers["gopls"].install_command == (
        "GOBIN=~/language-servers/gopls/bin go install golang.org/x/tools/gopls@v0.24.0"
    )


def test_a20_status_preserves_tilde_expansion_for_quoted_install_paths(
    language_server_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keep the home prefix shell-expandable when the install directory needs quoting."""
    slo_home: Path = language_server_home / "Slo data"
    monkeypatch.setenv(name="SLO_HOME", value=str(slo_home))
    catalog: LanguageServerCatalog = LanguageServerCatalog.for_this_process()
    status_by_id: dict[LanguageServerId, LanguageServerStatusDAO] = {
        status.server_id: status for status in catalog.status().servers
    }

    assert " -m venv ~/'Slo data/language-servers/basedpyright/venv' && " in (
        status_by_id["basedpyright"].install_command
    )
    assert status_by_id["gopls"].install_command == (
        "GOBIN=~/'Slo data/language-servers/gopls/bin' go install golang.org/x/tools/gopls@v0.24.0"
    )


def test_a20_basedpyright_settings_prefer_dot_venv_and_preserve_catalog_defaults(tmp_path: Path) -> None:
    """Interpreter discovery is per worktree; catalog defaults are not mutated."""
    catalog = LanguageServerCatalog.for_this_process()
    default = {"basedpyright": {"analysis": {"diagnosticMode": "openFilesOnly"}}}
    assert catalog.server_settings(server_id="basedpyright", worktree=tmp_path) == default
    for venv in ("venv", ".venv"):
        python = tmp_path / venv / "bin/python"
        python.parent.mkdir(parents=True)
        python.touch()
        assert catalog.server_settings(server_id="basedpyright", worktree=tmp_path) == {
            **default,
            "python": {"pythonPath": str(python)},
        }
    malformed: Path = tmp_path / ".venv/bin/python"
    malformed.unlink()
    malformed.symlink_to(malformed.with_name("missing"))
    assert catalog.server_settings(server_id="basedpyright", worktree=tmp_path) == {
        **default,
        "python": {"pythonPath": str(tmp_path / "venv/bin/python")},
    }
    assert catalog.server_settings(server_id="gopls", worktree=tmp_path) == {}
    assert catalog.server_settings(server_id="basedpyright", worktree=tmp_path / "other") == default
