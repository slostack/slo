"""Exercise library reads through the real CLI and against held descriptors."""

import asyncio
import base64
import hashlib
import os
import shutil
from pathlib import Path
from typing import Any

import pytest

from src.desktop.workspace.limits import OPEN_MAX_BYTES, READ_CHUNK_MAX_BYTES
from tests.desktop.language_servers.conftest import (
    LSP_HANG_GUARD_SECONDS,
    go_search_path,
    lsp_command,
    make_python_base,
    make_venv,
    read_frame,
    send_frame,
)


@pytest.fixture
def python_library(tmp_path: Path, proxy_args: list[str]) -> Path:
    """Link the session worktree to a venv outside it."""
    executable: Path = make_python_base(base=tmp_path / "base")
    venv: Path = tmp_path / "outside-venv"
    packages: Path = make_venv(venv=venv, interpreter=executable)
    (tmp_path / "worktree/.venv").symlink_to(venv)
    return packages


async def request_local(
    *, process: asyncio.subprocess.Process, params: dict[str, object], method: str = "slo/readExternalFile"
) -> dict[str, Any]:
    """Issue one correlated main-to-proxy request."""
    await send_frame(
        process=process,
        frame={
            "frame": "lsp",
            "message": {
                "jsonrpc": "2.0",
                "id": "slo-main:1",
                "method": method,
                "params": params,
            },
        },
    )
    response = await read_frame(process=process)
    assert response["frame"] == "lsp"
    assert response["message"]["id"] == "slo-main:1"
    return response["message"]


async def test_a5_external_read_stays_in_the_proxy(
    tmp_path: Path, python_library: Path, proxy_args: list[str], fake_pid_dir: Path
) -> None:
    """07.a.4 §5.2 Step E (L447) / §8.4 A5: advertise roots; no slo/ reaches the server."""
    source: Path = python_library / "demo.py"
    source.write_bytes(b"x = 42\n")
    async with lsp_command(args=proxy_args) as proxy:
        ready = await read_frame(process=proxy)
        assert ready["frame"] == "ready"
        assert ready["external_source_roots"] == [
            str((tmp_path / "base/lib/python3.12").resolve()),
            str(python_library),
        ]
        response = await request_local(process=proxy, params={"path": str(source)})
        result = response["result"]
        assert result["path"] == "demo.py"
        assert result["is_last"] is True
        assert base64.b64decode(result["chunk_base64"]) == b"x = 42\n"
        unknown = await request_local(process=proxy, method="slo/unknown", params={})
        assert unknown["error"]["code"] == -32601
        assert proxy.stdin is not None
        proxy.stdin.close()
        assert await asyncio.wait_for(fut=proxy.communicate(), timeout=LSP_HANG_GUARD_SECONDS) == (b"", None)
        assert proxy.returncode == 0
    methods: str = (fake_pid_dir / "methods.jsonl").read_text()
    assert '"method": "shutdown"' in methods
    assert "slo/" not in methods


async def test_a4_read_validation_order(tmp_path: Path, python_library: Path, proxy_args: list[str]) -> None:
    """07.a.4 §5.3 (L490–509) / A4: first refusal wins; two chunks share one version."""
    (python_library / ".git").mkdir()
    (python_library / ".git/config.py").write_text("hidden")
    (python_library / "folder").mkdir()
    (python_library / "d.py").mkdir()
    os.mkfifo(python_library / "pipe.py")
    (python_library / "README.txt").touch()
    (python_library / "escape.py").symlink_to("/etc/hosts")
    (python_library / "other-root.py").symlink_to(tmp_path / "base/lib/python3.12/os.py")
    source: Path = python_library / "big.py"
    data: bytes = b"a" * 1_048_576
    source.write_bytes(data)
    cases: list[tuple[dict[str, object], str]] = [
        ({}, "invalid_request"),
        ({"path": "relative.py", "max_bytes": 0}, "invalid_request"),
        ({"path": str(source), "extra": True}, "invalid_request"),
        ({"path": "relative.py"}, "path_invalid"),
        ({"path": f"{python_library}/../x.py"}, "path_invalid"),
        ({"path": f"{python_library}/./x.py"}, "path_invalid"),
        ({"path": f"{python_library}//x.py"}, "path_invalid"),
        ({"path": f"{python_library}/bad\x00.py"}, "path_invalid"),
        ({"path": "/etc/hosts"}, "path_outside_worktree"),
        *[
            ({"path": str(python_library / name)}, code)
            for name, code in [
                (".git/config.py", "path_invalid"),
                (".Git/missing.py", "path_invalid"),
                ("folder", "not_a_file"),
                ("d.py", "not_a_file"),
                ("pipe.py", "not_a_file"),
                ("missing.txt", "file_not_found"),
                ("README.txt", "path_invalid"),
                ("escape.py", "path_outside_worktree"),
                ("other-root.py", "path_outside_worktree"),
            ]
        ],
    ]
    async with lsp_command(args=proxy_args) as proxy:
        assert (await read_frame(process=proxy))["frame"] == "ready"
        for params, code in cases:
            response = await request_local(process=proxy, params=params)
            error = response["error"]
            assert error["code"] == -32001
            assert error["data"] == {"code": code}, params
            assert str(tmp_path) not in error["message"]
        first = (await request_local(process=proxy, params={"path": str(source)}))["result"]
        second = (
            await request_local(
                process=proxy,
                params={
                    "path": str(source),
                    "offset_bytes": READ_CHUNK_MAX_BYTES,
                },
            )
        )["result"]
        assert first["version"] == second["version"]
        assert not first["is_last"] and second["is_last"]
        assert base64.b64decode(first["chunk_base64"]) + base64.b64decode(second["chunk_base64"]) == data


async def test_a23_reads_walk_from_the_held_root_handle(python_library: Path, proxy_args: list[str]) -> None:
    """07.a.4 §5.3 steps 5–9 (L500–509) / A23: replacement spellings cannot redirect a held read."""
    original: bytes = b"original source"
    source: Path = python_library / "nested/module.py"
    source.parent.mkdir()
    source.write_bytes(original)
    (python_library / "other.py").write_bytes(b"wrong file in the original root")
    async with lsp_command(args=proxy_args) as proxy:
        assert str(python_library) in (await read_frame(process=proxy))["external_source_roots"]
        moved: Path = python_library.with_name("moved-packages")
        python_library.rename(moved)
        source.parent.mkdir(parents=True)
        source.write_bytes(b"sentinel in the replacement root")
        first = (await request_local(process=proxy, params={"path": str(source)}))["result"]
        assert base64.b64decode(first["chunk_base64"]) == original
        source.unlink()
        source.symlink_to(python_library / "other.py")
        second = (await request_local(process=proxy, params={"path": str(source)}))["result"]
        assert base64.b64decode(second["chunk_base64"]) == original
        shutil.rmtree(moved)
        response = await request_local(process=proxy, params={"path": str(source)})
        assert response["error"]["data"] == {"code": "file_not_found"}


async def test_a24_external_and_worktree_reads_build_identical_chunks(
    tmp_path: Path, python_library: Path, proxy_args: list[str]
) -> None:
    """07.a.4 §5.3 positional extraction (L484–489) / A24: both callers return the same workspace result."""
    from src.agents.slo_agent.history.filesystem_store import FilesystemSessionHistoryStore
    from src.desktop.protocol import WorkspaceReadPayloadDAO
    from src.desktop.workspace.service import WorkspaceFileService
    from src.desktop.workspace.session_workdir import SessionWorkdirResolver

    service = WorkspaceFileService(
        workdirs=SessionWorkdirResolver(history_store=FilesystemSessionHistoryStore())
    )
    worktree: Path = tmp_path / "worktree"
    async with lsp_command(args=proxy_args) as proxy:
        assert str(python_library) in (await read_frame(process=proxy))["external_source_roots"]
        for name, data, line_ending, reason in (
            ("text.py", b"x\r\ny\nz\n", "mixed", None),
            ("binary.py", b"data\x00binary", "none", "binary"),
            ("large.py", b"x\n" * (OPEN_MAX_BYTES // 2 + 1), "lf", "truncated_at_open_limit"),
        ):
            source: Path = python_library / name
            source.write_bytes(data)
            os.link(source, worktree / name)
            for offset in (0, 2, max(0, min(len(data), OPEN_MAX_BYTES) - 1), len(data) + 1):
                workspace_result = await service.read_chunk(
                    payload=WorkspaceReadPayloadDAO(
                        session_id=proxy_args[2],
                        path=name,
                        offset_bytes=offset,
                        max_bytes=7,
                    )
                )
                external = (
                    await request_local(
                        process=proxy,
                        params={
                            "path": str(source),
                            "offset_bytes": offset,
                            "max_bytes": 7,
                        },
                    )
                )["result"]
                assert external == workspace_result.model_dump(mode="json")
                assert external["line_ending"] == line_ending
                assert external["read_only_reason"] == reason
                prefix: bytes = data[:OPEN_MAX_BYTES]
                assert external["version"]["sha256"] == hashlib.sha256(prefix).hexdigest()
                expected: bytes = b"" if reason == "binary" else prefix[offset : offset + 7]
                assert base64.b64decode(external["chunk_base64"]) == expected


async def test_a30_every_read_closes_its_descriptors(
    python_library: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """07.a.4 §5.2 Step C and §5.3 (L430,509–511) / A30: own only accepted roots and close every read."""
    from src.desktop.language_servers.catalog import LanguageServerCatalog
    from src.desktop.language_servers.dao import ReadExternalFileParamsDAO
    from src.desktop.language_servers.external_roots import ExternalSourceConfinement, ExternalSourceRoots
    from src.desktop.protocol import DesktopRequestError

    (python_library / "nested").mkdir()
    (python_library / "nested/good.py").touch()
    (python_library / "entry.py").touch()
    (python_library / "bad.txt").touch()
    os.mkfifo(python_library / "fifo.py")
    (python_library / "broken.py").symlink_to(python_library / "missing.py")
    catalog = LanguageServerCatalog.for_this_process()
    fd_directory = Path("/dev/fd")
    before: int = len(list(fd_directory.iterdir()))
    roots = ExternalSourceRoots(
        home=Path.home(),
        slo_home=Path(os.environ["SLO_HOME"]),
        catalog=catalog,
        search_path="",
    ).compute(worktree=tmp_path / "worktree", language="python")
    confinement = ExternalSourceConfinement(roots=roots, language="python", catalog=catalog)
    try:
        assert len(roots) == 2
        assert len(list(fd_directory.iterdir())) == before + len(roots)
        for name, expected in (
            ("entry.py", None),
            ("nested/good.py", None),
            ("no-folder/x.py", "file_not_found"),
            ("missing.py", "file_not_found"),
            ("fifo.py", "not_a_file"),
            ("bad.txt", "path_invalid"),
            ("broken.py", "file_not_found"),
        ):
            payload = ReadExternalFileParamsDAO(path=str(python_library / name))
            if expected is None:
                assert (await confinement.read_chunk(payload=payload)).path == name
            else:
                caplog.clear()
                with pytest.raises(DesktopRequestError) as error:
                    await confinement.read_chunk(payload=payload)
                assert error.value.error.code == expected
                [record] = caplog.records
                assert record.msg == "desktop_external_source_refused"
                assert record.code == expected
                assert str(python_library) not in repr(vars(record))
            assert len(list(fd_directory.iterdir())) == before + len(roots)
    finally:
        confinement.close()
    confinement.close()
    assert len(list(fd_directory.iterdir())) == before
    with pytest.raises(DesktopRequestError) as error:
        await confinement.read_chunk(payload=ReadExternalFileParamsDAO(path=str(python_library / "entry.py")))
    assert error.value.error.code == "file_not_found"
    assert len(list(fd_directory.iterdir())) == before


async def test_a32_only_catalog_listed_source_names_are_read(
    tmp_path: Path,
    python_library: Path,
    proxy_args: list[str],
    monkeypatch: pytest.MonkeyPatch,
    go_toolchain: tuple[Path, Path, Path],
) -> None:
    """07.a.4 §4.6 and §5.3 step 7 (L250,502) / A32: suffix is language-specific and applies to link targets."""
    for name in ("package.json", "data.json", "mod.pyi", "mod.py", "mod.pyc", "upper.PY", "foreign.go"):
        (python_library / name).write_text(name)
    (python_library / "types.pyi").symlink_to("data.json")
    (python_library / "alias.py").symlink_to("mod.py")
    async with lsp_command(args=proxy_args) as proxy:
        assert (await read_frame(process=proxy))["frame"] == "ready"
        for name in ("package.json", "data.json", "mod.pyc", "upper.PY", "foreign.go", "types.pyi"):
            assert (await request_local(process=proxy, params={"path": str(python_library / name)}))["error"][
                "data"
            ] == {"code": "path_invalid"}
        for name, expected in (("mod.py", "mod.py"), ("mod.pyi", "mod.pyi"), ("alias.py", "mod.py")):
            chunk = (await request_local(process=proxy, params={"path": str(python_library / name)}))[
                "result"
            ]
            assert base64.b64decode(chunk["chunk_base64"]).decode() == expected

    goroot, modules, _ = go_toolchain
    server_bin: Path = tmp_path / "fake-server-bin"
    server_bin.mkdir()
    (server_bin / "gopls").symlink_to(Path(__file__).with_name("bin") / "basedpyright-langserver")
    monkeypatch.setenv(name="PATH", value=f"{server_bin}:{go_search_path(goroot=goroot)}")
    (modules / "asm_amd64.s").touch()
    (modules / "valid.go").write_text("package library\n")
    async with lsp_command(args=[*proxy_args[:-1], "go"]) as proxy:
        assert str(modules) in (await read_frame(process=proxy))["external_source_roots"]
        assert (await request_local(process=proxy, params={"path": str(modules / "asm_amd64.s")}))["error"][
            "data"
        ] == {"code": "path_invalid"}
        chunk = (await request_local(process=proxy, params={"path": str(modules / "valid.go")}))["result"]
        assert base64.b64decode(chunk["chunk_base64"]) == b"package library\n"
