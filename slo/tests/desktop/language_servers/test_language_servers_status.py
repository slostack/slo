"""Language-server discovery over the real version-1 helper wire."""

import json
from pathlib import Path

import pytest

from tests.desktop.conftest import HELPER_ARGV, desktop_helper_process


async def test_a20_status_tracks_manifest_and_path_without_running_servers(
    isolated_slo_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An incomplete or stale install is ignored, and a current managed install wins."""
    path_bin = tmp_path / "bin"
    path_bin.mkdir()
    monkeypatch.setenv("PATH", str(path_bin))
    install_dir = isolated_slo_home / "language-servers" / "basedpyright"
    managed = install_dir / "venv/bin/basedpyright-langserver"
    path_server = path_bin / "basedpyright-langserver"
    manifest = install_dir / "install.json"
    marker = tmp_path / "server-ran"
    for executable in (managed, path_server):
        executable.parent.mkdir(parents=True, exist_ok=True)
        executable.write_text(f'#!/bin/sh\necho ran > "{marker}"\n', encoding="utf-8")
    managed.chmod(0o755)

    async with desktop_helper_process(argv=HELPER_ARGV, stderr_path=tmp_path / "helper.stderr") as helper:
        missing = await helper.request(operation="language_servers_status")
        assert missing["outcome"] == "ok", missing
        assert missing["protocol_version"] == 1
        assert missing["payload"]["proxy_protocol"] == 1
        assert missing["payload"]["catalog_version"] == 1
        assert [server["server_id"] for server in missing["payload"]["servers"]] == ["basedpyright", "gopls"]
        assert missing["payload"]["servers"][0]["state"] == "missing"
        assert missing["payload"]["servers"][1]["missing_prerequisites"] == ["go"]

        def write_manifest(*, version: str) -> None:
            """Change the installed pin while the same helper is running."""
            manifest.write_text(
                json.dumps(
                    {"server_id": "basedpyright", "version": version, "installed_at": "2026-01-01T00:00:00Z"}
                ),
                encoding="utf-8",
            )

        write_manifest(version="1.0.0")
        stale = await helper.request(operation="language_servers_status")
        stale_python = stale["payload"]["servers"][0]
        assert (stale_python["state"], stale_python["source"], stale_python["installed_version"]) == (
            "missing",
            None,
            None,
        )

        path_server.chmod(0o755)
        fallback = await helper.request(operation="language_servers_status")
        path_python = fallback["payload"]["servers"][0]
        assert (path_python["state"], path_python["source"], path_python["installed_version"]) == (
            "installed",
            "path",
            None,
        )

        write_manifest(version="1.40.2")
        current = await helper.request(operation="language_servers_status")
        install_command = current["payload"]["servers"][0]["install_command"]
        assert "basedpyright==1.40.2" in install_command
        assert "~/language-servers/basedpyright/venv" in install_command
        assert current["payload"]["servers"][0] == {
            "server_id": "basedpyright",
            "languages": ["python"],
            "state": "installed",
            "source": "managed",
            "installed_version": "1.40.2",
            "pinned_version": "1.40.2",
            "install_command": install_command,
            "missing_prerequisites": [],
        }
        assert not marker.exists()


async def test_a20_status_rejects_extra_payload_fields(tmp_path: Path) -> None:
    """The operation accepts only an empty payload."""
    async with desktop_helper_process(argv=HELPER_ARGV, stderr_path=tmp_path / "helper.stderr") as helper:
        response = await helper.request(operation="language_servers_status", payload={"node_id": "local"})
    assert response["error"]["message"] == "The request payload is invalid."
    assert response["error"]["code"] == "invalid_request"
