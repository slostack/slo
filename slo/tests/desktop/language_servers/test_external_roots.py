"""Authorized library layouts, provenance and bounded real toolchain discovery."""

import json
import os
import shutil
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from src.desktop.language_servers.catalog import LanguageServerCatalog
from src.desktop.language_servers.external_roots import AuthorizedRoot, ExternalSourceRoots
from tests.desktop.language_servers.conftest import (
    go_search_path,
    lsp_command,
    make_python_base,
    make_venv,
    read_frame,
)
from tests.desktop.language_servers.test_lsp_proxy_external_read import request_local


@pytest.fixture
def worktree(tmp_path: Path) -> Path:
    """Create a worktree separate from the test's simulated installations."""
    path: Path = tmp_path / "project"
    path.mkdir()
    return path.resolve()


def discover(*, search_path: str = "", node_uid: int | None = None) -> ExternalSourceRoots:
    """Bind discovery to the test HOME, SLO_HOME and explicit PATH."""
    return ExternalSourceRoots(
        home=Path.home(),
        slo_home=Path(os.environ["SLO_HOME"]),
        catalog=LanguageServerCatalog.for_this_process(),
        search_path=search_path,
        **({"node_uid": node_uid} if node_uid is not None else {}),
    )


def paths_of(*, roots: list[AuthorizedRoot]) -> list[Path]:
    """Check that every advertised path is still bound to its open directory."""
    try:
        for root in roots:
            assert os.path.samestat(root.real_path.stat(), root.handle.status())
        return [root.real_path for root in roots]
    finally:
        for root in roots:
            root.handle.close()


def managed_stubs(*, install: Path, version: str = "1.40.2") -> Path:
    """Materialize a pinned install manifest, binary and typeshed marker."""
    binary: Path = install / "venv/bin/basedpyright-langserver"
    binary.parent.mkdir(parents=True)
    binary.touch(mode=0o755)
    (install / "install.json").write_text(
        json.dumps(
            {
                "server_id": "basedpyright",
                "version": version,
                "installed_at": datetime.now(tz=timezone.utc).isoformat(),
            }
        )
    )
    stubs: Path = install / "venv/lib/python3.12/site-packages/basedpyright/dist/typeshed-fallback"
    (stubs / "stdlib").mkdir(parents=True)
    (stubs / "stdlib/builtins.pyi").touch()
    return stubs.resolve()


def test_a1_accepts_legitimate_library_roots(
    tmp_path: Path, worktree: Path, go_toolchain: tuple[Path, Path, Path]
) -> None:
    """07.a.4 §5.2 steps A–D / §8.4 A1 (L774): authorize shaped roots; pin, sort and collapse."""
    interpreter: Path = make_python_base(base=tmp_path / "base")
    library: Path = (interpreter.parent.parent / "lib/python3.12").resolve()
    (interpreter.parent / "python3").symlink_to(interpreter)
    install: Path = LanguageServerCatalog.for_this_process().install_dir(server_id="basedpyright")
    stubs: Path = managed_stubs(install=install)
    discovery: ExternalSourceRoots = discover(search_path=str(interpreter.parent))
    assert paths_of(roots=discovery.compute(worktree=worktree, language="python")) == sorted([library, stubs])
    venv: Path = tmp_path / "outside"
    packages: Path = make_venv(venv=venv, interpreter=interpreter)
    (worktree / ".venv").symlink_to(venv)
    assert paths_of(roots=discovery.compute(worktree=worktree, language="python")) == sorted(
        [library, packages, stubs]
    )
    (worktree / ".venv").unlink()
    runner: Path = Path(sys.prefix)
    real_library: Path = Path(os.__file__).parent.resolve()
    assert (real_library / "os.py").is_file()
    if not (runner / "pyvenv.cfg").is_file():
        # This Poetry runner uses base Python directly. Use its real interpreter
        # in a temp venv rather than treating a missing pyvenv.cfg as trusted.
        runner = tmp_path / "runner-venv"
        executable: Path = Path(sys.executable).resolve()
        (runner / "bin").mkdir(parents=True)
        (runner / "bin/python").symlink_to(executable)
        (runner / "pyvenv.cfg").write_text(
            f"home = {executable.parent}\nversion = {sys.version_info.major}.{sys.version_info.minor}\n"
        )
        (runner / f"lib/python3.{sys.version_info.minor}/site-packages").mkdir(parents=True)
    (worktree / ".venv").symlink_to(runner)
    runner_roots: list[Path] = paths_of(roots=discovery.compute(worktree=worktree, language="python"))
    assert real_library in runner_roots and stubs in runner_roots
    (worktree / ".venv").unlink()
    make_venv(venv=library / "nested", interpreter=interpreter)
    (worktree / ".venv").symlink_to(library / "nested")
    assert paths_of(roots=discovery.compute(worktree=worktree, language="python")) == sorted([library, stubs])

    goroot, modules, _ = go_toolchain
    assert paths_of(
        roots=discover(search_path=go_search_path(goroot=goroot)).compute(
            worktree=worktree,
            language="go",
        )
    ) == sorted([goroot / "src", modules])


async def test_a19_rejects_a_well_shaped_unrelated_library(
    tmp_path: Path, proxy_args: list[str], caplog: pytest.LogCaptureFixture
) -> None:
    """07.a.4 §5.2 Step C #2 (L416) / A19: redirection cannot authorize an unrelated library."""
    interpreter: Path = make_python_base(base=tmp_path / "base")
    packages: Path = make_venv(venv=tmp_path / "outside", interpreter=interpreter)
    (tmp_path / "worktree/.venv").symlink_to(tmp_path / "outside")
    unrelated: Path = tmp_path / "unrelated/lib/python3.12/site-packages"
    unrelated.mkdir(parents=True)
    (unrelated / "private.py").touch()
    packages.rmdir()
    packages.symlink_to(unrelated)
    assert paths_of(roots=discover().compute(worktree=tmp_path / "worktree", language="python")) == [
        (tmp_path / "base/lib/python3.12").resolve()
    ]
    assert reasons_of(caplog=caplog) == ["not_contained"]
    async with lsp_command(args=proxy_args) as proxy:
        assert (await read_frame(process=proxy))["frame"] == "ready"
        response = await request_local(
            process=proxy, params={"path": str((unrelated / "private.py").resolve())}
        )
        assert response["error"]["data"] == {"code": "path_outside_worktree"}


def reasons_of(*, caplog: pytest.LogCaptureFixture) -> list[str]:
    """Extract reason fields from structured external-root logs."""
    return [record.reason for record in caplog.records if record.msg == "desktop_external_root_rejected"]


def test_a20_contains_roots_derived_through_a_venv_link(
    tmp_path: Path, worktree: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """07.a.4 §5.2 Steps A/C/D (L343,407,432) / A20: check links before admitting packages."""
    home: Path = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv(name="HOME", value=str(home))
    interpreter: Path = make_python_base(base=tmp_path / "base")
    marker: Path = tmp_path / "ran"
    interpreter.write_text(f"#!/bin/sh\n: > '{marker}'\n")
    library: Path = (tmp_path / "base/lib/python3.12").resolve()
    venv: Path = tmp_path / "outside"
    packages: Path = make_venv(venv=venv, interpreter=interpreter)
    link: Path = worktree / ".venv"
    link.symlink_to(venv)
    discovery: ExternalSourceRoots = discover()
    assert paths_of(roots=discovery.compute(worktree=worktree, language="python")) == sorted(
        [library, packages]
    )

    unrelated_lib: Path = tmp_path / "another-env/lib"
    (unrelated_lib / "python3.12/site-packages").mkdir(parents=True)
    (venv / "lib").rename(venv / "lib.saved")
    (venv / "lib").symlink_to(unrelated_lib)
    assert paths_of(roots=discovery.compute(worktree=worktree, language="python")) == [library]
    (venv / "lib").unlink()
    (venv / "lib.saved").rename(venv / "lib")
    credential_folder: Path = Path.home() / ".ssh"
    credential_folder.mkdir()
    packages.rmdir()
    packages.symlink_to(credential_folder)
    assert paths_of(roots=discovery.compute(worktree=worktree, language="python")) == [library]

    link.unlink()
    private_venv: Path = Path.home() / ".aws/venv"
    make_venv(venv=private_venv, interpreter=interpreter)
    link.symlink_to(private_venv)
    assert paths_of(roots=discovery.compute(worktree=worktree, language="python")) == [library]
    link.unlink()
    make_venv(venv=link, interpreter=interpreter)
    assert paths_of(roots=discovery.compute(worktree=worktree, language="python")) == [library]
    assert reasons_of(caplog=caplog) == ["not_contained", "not_contained", "credentials", "worktree"]
    assert not marker.exists()


def test_a21_rejects_a_redirected_managed_library(
    tmp_path: Path, worktree: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """07.a.4 §4.6/§5.2 Steps B,C (L238,381,407) / A21: pin and contain managed stubs."""
    install: Path = LanguageServerCatalog.for_this_process().install_dir(server_id="basedpyright")
    stubs: Path = managed_stubs(install=install)
    assert paths_of(roots=discover().compute(worktree=worktree, language="python")) == [stubs]
    unrelated: Path = tmp_path / "outside-stubs"
    stubs.rename(unrelated)
    stubs.symlink_to(unrelated)
    assert paths_of(roots=discover().compute(worktree=worktree, language="python")) == []
    stubs.unlink()
    unrelated.rename(stubs)
    outside_install: Path = tmp_path / "outside-install"
    install.rename(outside_install)
    install.symlink_to(outside_install)
    assert paths_of(roots=discover().compute(worktree=worktree, language="python")) == []
    install.unlink()
    outside_install.rename(install)
    # A different node uid can be injected for a real directory; no chown needed here.
    assert (
        paths_of(roots=discover(node_uid=os.getuid() + 1).compute(worktree=worktree, language="python")) == []
    )
    assert reasons_of(caplog=caplog) == ["not_contained", "not_managed", "not_managed"]
    shutil.rmtree(install)
    managed_stubs(install=install, version="1.0.0")
    caplog.clear()
    assert paths_of(roots=discover().compute(worktree=worktree, language="python")) == []
    assert reasons_of(caplog=caplog) == []


def test_a26_rejects_a_venv_whose_interpreter_is_not_its_home(
    tmp_path: Path, worktree: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """07.a.4 §5.2 Step A (L367–375) / A26: stat regular target, verify home, never execute."""
    base: Path = make_python_base(base=tmp_path / "base")
    unrelated: Path = make_python_base(base=tmp_path / "unrelated")
    project_copy: Path = make_python_base(base=worktree / "other-base")
    marker: Path = tmp_path / "ran"
    for executable in (base, unrelated, project_copy):
        executable.write_text(f"#!/bin/sh\n: > '{marker}'\n")
    fifo: Path = base.with_name("fifo")
    os.mkfifo(fifo)
    venv: Path = worktree / ".venv"
    make_venv(venv=venv, interpreter=base)
    link: Path = venv / "bin/python"
    for target in (unrelated, base.with_name("missing"), base.parent, fifo, project_copy):
        caplog.clear()
        link.unlink()
        link.symlink_to(target)
        start: float = time.monotonic()
        assert paths_of(roots=discover().compute(worktree=worktree, language="python")) == []
        assert time.monotonic() - start < 1
        assert reasons_of(caplog=caplog) == ["interpreter_mismatch"]
        assert str(tmp_path) not in repr([vars(record) for record in caplog.records])
        assert not marker.exists()


def test_a27_python_bases_need_provenance_ownership_and_shape(
    tmp_path: Path, worktree: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """07.a.4 §5.2 steps A/C (L343,407) / A27: refuse project and unshaped Python bases."""
    marker: Path = tmp_path / "ran"
    project_python: Path = make_python_base(base=worktree / "base")
    project_python.write_text(f"#!/bin/sh\n: > '{marker}'\n")
    (project_python.parent / "python3").symlink_to(project_python)
    assert (
        paths_of(
            roots=discover(search_path=str(project_python.parent)).compute(
                worktree=worktree, language="python"
            )
        )
        == []
    )
    path_bin: Path = tmp_path / "path"
    path_bin.mkdir()
    (path_bin / "python3").symlink_to(project_python)
    assert (
        paths_of(roots=discover(search_path=str(path_bin)).compute(worktree=worktree, language="python"))
        == []
    )
    assert reasons_of(caplog=caplog) == ["worktree"]
    caplog.clear()
    interpreter: Path = make_python_base(base=tmp_path / "base")
    (path_bin / "python3").unlink()
    (path_bin / "python3").symlink_to(interpreter)
    library: Path = (tmp_path / "base/lib/python3.12").resolve()
    assert paths_of(
        roots=discover(search_path=str(path_bin)).compute(worktree=worktree, language="python")
    ) == [library]
    (library / "os.py").unlink()
    assert (
        paths_of(roots=discover(search_path=str(path_bin)).compute(worktree=worktree, language="python"))
        == []
    )
    assert reasons_of(caplog=caplog) == ["shape"]
    assert not marker.exists()
    # uid 0 is always trusted for stdlib; only a non-root directory can model a foreign base via node_uid.
    if os.getuid() != 0:
        (library / "os.py").touch()
        venv: Path = tmp_path / "venv"
        make_venv(venv=venv, interpreter=interpreter)
        (worktree / ".venv").symlink_to(venv)
        caplog.clear()
        assert (
            paths_of(roots=discover(node_uid=os.getuid() + 1).compute(worktree=worktree, language="python"))
            == []
        )
        assert reasons_of(caplog=caplog) == ["not_owned", "not_owned"]


def test_a2_rejects_excluded_and_malformed_candidates(
    tmp_path: Path,
    worktree: Path,
    go_toolchain: tuple[Path, Path, Path],
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """07.a.4 §4.7 and §5.2 Steps A–D (L257,343,381,432) / A2: bounded, path-free refusals."""
    home: Path = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv(name="HOME", value=str(home))
    interpreter: Path = make_python_base(base=tmp_path / "base")
    venv: Path = tmp_path / "venv"
    make_venv(venv=venv, interpreter=interpreter)
    (worktree / ".venv").symlink_to(venv)
    config: Path = venv / "pyvenv.cfg"
    original: bytes = config.read_bytes()
    for raw in (
        b"version_info = 3.12.0\n",
        b"version = 3.12garbage\n",
        original + b"x" * 5000,
        b"\xff",
        None,
    ):
        caplog.clear()
        config.unlink()
        if raw is None:
            os.mkfifo(config)
        else:
            config.write_bytes(raw)
        start: float = time.monotonic()
        assert paths_of(roots=discover().compute(worktree=worktree, language="python")) == []
        assert time.monotonic() - start < 1
        assert [r.msg for r in caplog.records] == ["desktop_external_root_underivable"]
        assert str(tmp_path) not in repr([vars(record) for record in caplog.records])

    config.unlink()
    (worktree / ".venv").unlink()
    for base, reason in (
        (home, "home"),
        (home / ".ssh/embedded", "credentials"),
        (Path(os.environ["SLO_HOME"]) / "sessions/embedded", "slo_home"),
        (worktree / "embedded", "worktree"),
        (tmp_path / ".Git/embedded", "git"),
    ):
        caplog.clear()
        embedded: Path = make_python_base(base=base)
        (venv / "bin/python").unlink()
        (venv / "bin/python").symlink_to(embedded)
        config.write_text(f"home = {embedded.parent}\nversion = 3.12.0\n")
        (worktree / ".venv").symlink_to(venv)
        expected: list[Path] = (
            [] if reason == "worktree" else [(venv / "lib/python3.12/site-packages").resolve()]
        )
        assert paths_of(roots=discover().compute(worktree=worktree, language="python")) == expected
        assert reasons_of(caplog=caplog) == [reason]
        (worktree / ".venv").unlink()

    goroot, modules, _ = go_toolchain
    go: ExternalSourceRoots = discover(search_path=go_search_path(goroot=goroot))
    monkeypatch.setenv(name="GOROOT", value="/")
    caplog.clear()
    # §5.2 Step B refuses GOROOT=/ before Step D's X1 can classify it as system_root.
    assert paths_of(roots=go.compute(worktree=worktree, language="go")) == []
    assert reasons_of(caplog=caplog) == ["goroot_mismatch"]
    monkeypatch.setenv(name="GOROOT", value=str(goroot))
    monkeypatch.setenv(name="GOMODCACHE", value=str(home))
    caplog.clear()
    assert paths_of(roots=go.compute(worktree=worktree, language="go")) == [goroot / "src"]
    assert reasons_of(caplog=caplog) == ["home"]
    monkeypatch.setenv(name="GOMODCACHE", value=str(modules))
    for mode in ("fail", "flood", "stderr-flood", "timeout", "extra-line", "relative", "non-utf8"):
        caplog.clear()
        monkeypatch.setenv(name="FAKE_GO_MODE", value=mode)
        start = time.monotonic()
        assert paths_of(roots=go.compute(worktree=worktree, language="go")) == []
        assert time.monotonic() - start < (4 if mode == "timeout" else 2)
        assert [r.msg for r in caplog.records] == ["desktop_external_root_probe_failed"]
        assert str(tmp_path) not in repr([vars(record) for record in caplog.records])


def test_a3_never_runs_project_code_to_find_roots(
    tmp_path: Path,
    worktree: Path,
    go_toolchain: tuple[Path, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """07.a.4 §5.2 Steps A/B (L341–405) / A3: only the shaped probe runs with trusted PATH."""
    marker: Path = tmp_path / "ran-project-code"
    project_bin: Path = worktree / ".venv/bin"
    project_bin.mkdir(parents=True)
    for name in ("python", "go"):
        executable: Path = project_bin / name
        executable.write_text(f"#!/bin/sh\n: > '{marker}'\n")
        executable.chmod(0o755)
    (worktree / ".venv/pyvenv.cfg").write_text(f"home = {project_bin}\nversion = 3.12.0\n")
    (worktree / "go.mod").write_text("module example.test/project\ngo 1.24\ntoolchain go1.25.0\n")
    alias: Path = tmp_path / "project-bin-link"
    alias.symlink_to(project_bin)
    goroot, modules, observed = go_toolchain
    trusted: str = go_search_path(goroot=goroot)
    monkeypatch.setenv(name="GOFLAGS", value="-mod=vendor")
    monkeypatch.setenv(name="GOWORK", value=str(worktree / "go.work"))
    monkeypatch.setenv(name="GOTOOLCHAIN", value="auto")
    discovery: ExternalSourceRoots = discover(search_path=f":relative:{project_bin}:{alias}:{trusted}")
    assert paths_of(roots=discovery.compute(worktree=worktree, language="python")) == []
    assert paths_of(roots=discovery.compute(worktree=worktree, language="go")) == sorted(
        [goroot / "src", modules]
    )
    assert not marker.exists()
    [call] = [json.loads(line) for line in observed.read_text().splitlines()]
    assert call == {
        "argv": ["env", "GOROOT", "GOMODCACHE"],
        "cwd": call["cwd"],
        "cwd_entries": [],
        "PATH": trusted,
        "GOTOOLCHAIN": "local",
        "GOWORK": "off",
        "GOFLAGS": None,
        "stdin_eof": True,
    }
    assert not Path(call["cwd"]).is_relative_to(worktree)
    assert not Path(call["cwd"]).exists()


def test_a28_checks_the_go_toolchain_before_running_it(
    tmp_path: Path,
    worktree: Path,
    go_toolchain: tuple[Path, Path, Path],
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """07.a.4 §5.2 Step B (L381–405) / A28: check go provenance, shape, owner before exec and match GOROOT."""
    goroot, modules, observed = go_toolchain
    project_bin: Path = worktree / "toolchain/bin"
    project_bin.mkdir(parents=True)
    shutil.copy2(goroot / "bin/go", project_bin / "go")
    shutil.copy2(goroot / "fake_install_step.py", project_bin.parent / "fake_install_step.py")
    outside_bin: Path = tmp_path / "shim"
    outside_bin.mkdir()
    (outside_bin / "go").symlink_to(project_bin / "go")
    shim_path: str = os.pathsep.join((str(outside_bin), str(Path(sys.executable).parent)))
    assert paths_of(roots=discover(search_path=shim_path).compute(worktree=worktree, language="go")) == []
    assert reasons_of(caplog=caplog) == ["worktree"]
    (outside_bin / "go").unlink()
    shutil.copy2(goroot / "bin/go", outside_bin / "go")
    shutil.copy2(goroot / "fake_install_step.py", outside_bin.parent / "fake_install_step.py")
    assert paths_of(roots=discover(search_path=shim_path).compute(worktree=worktree, language="go")) == []
    (goroot / "src/runtime").rmdir()
    search_path: str = go_search_path(goroot=goroot)
    assert paths_of(roots=discover(search_path=search_path).compute(worktree=worktree, language="go")) == []
    assert reasons_of(caplog=caplog) == ["worktree", "shape", "shape"]
    (goroot / "src/runtime").mkdir()
    if (
        os.getuid() != 0
    ):  # The tmp installation is foreign to this injected node uid, but uid 0 is always trusted.
        assert (
            paths_of(
                roots=discover(search_path=search_path, node_uid=os.getuid() + 1).compute(
                    worktree=worktree, language="go"
                )
            )
            == []
        )
        assert reasons_of(caplog=caplog)[-1] == "not_owned"
    assert not observed.exists()
    discovery: ExternalSourceRoots = discover(search_path=search_path)
    monkeypatch.setenv(name="GOROOT", value=str(tmp_path / "other-sdk"))
    assert paths_of(roots=discovery.compute(worktree=worktree, language="go")) == []
    assert reasons_of(caplog=caplog)[-1] == "goroot_mismatch"
    assert len(observed.read_text().splitlines()) == 1
    monkeypatch.setenv(name="GOROOT", value=str(goroot))
    assert paths_of(roots=discovery.compute(worktree=worktree, language="go")) == sorted(
        [goroot / "src", modules]
    )
    assert len(observed.read_text().splitlines()) == 2
