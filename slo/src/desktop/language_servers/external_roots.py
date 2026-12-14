"""Derive library roots and serve read-only chunks from their held directory handles."""

from __future__ import annotations

import asyncio
import errno
import os
import re
import selectors
import shutil
import signal
import stat
import subprocess
import tempfile
import threading
import time
from collections.abc import Sequence
from contextlib import ExitStack, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Protocol

from pydantic import ValidationError

from config.logger import log_warning
from src.desktop.language_servers.catalog import LanguageServerCatalog
from src.desktop.language_servers.dao import (
    GoEnvDAO,
    LanguageServerLanguage,
    ReadExternalFileParamsDAO,
    RootCandidateDAO,
    RootKind,
)
from src.desktop.protocol import DesktopErrorCode, DesktopRequestError
from src.desktop.workspace.dao import WorkspaceReadResultDAO
from src.desktop.workspace.service import FileVersionCache, read_chunk_from_file
from src.utils.directory_handle import (
    DirectoryChangedError,
    DirectoryHandle,
    NotARegularFileError,
    OpenRegularFile,
)

PYVENV_CFG_MAX_BYTES = 4096
GO_ENV_PROBE_TIMEOUT_SECONDS = 3.0
GO_ENV_PROBE_MAX_OUTPUT_BYTES = 65_536


@dataclass(frozen=True)
class AuthorizedRoot:
    """A library path and its open directory, transferred to the read service."""

    kind: RootKind
    real_path: Path
    handle: DirectoryHandle


def _open_base(*, base: Path) -> DirectoryHandle:
    """Open a resolved base without following links during the walk."""
    return DirectoryHandle.open_walked(path=base)


RootRejectionReason = Literal[
    "missing",
    "not_contained",
    "not_managed",
    "changed",
    "not_owned",
    "shape",
    "interpreter_mismatch",
    "goroot_mismatch",
    "system_root",
    "home",
    "worktree",
    "slo_home",
    "git",
    "credentials",
]
_PYTHON_DIR = re.compile(r"python3\.([0-9]+)")
_PYTHON_VERSION = re.compile(r"3\.([0-9]+)(?:\.[0-9]+(?:[a-z]+[0-9]+)?)?(?:\.\w+)*")
_CREDENTIAL_FOLDERS = (
    ".ssh",
    ".gnupg",
    ".aws",
    ".azure",
    ".config/gcloud",
    ".kube",
    ".docker",
    ".password-store",
    "Library/Keychains",
)


class _Rejected(Exception):
    """Stop one provenance or authorization check with a path-free reason."""

    def __init__(self, *, reason: RootRejectionReason) -> None:
        super().__init__(reason)
        self.reason: RootRejectionReason = reason


class GoToolchainProbe(Protocol):
    """Report roots from a prechecked Go executable in a neutral directory."""

    def go_env(self, *, go_executable: Path, neutral_cwd: Path) -> GoEnvDAO | None: ...


class _GoOutputLimitError(Exception):
    """The probe produced more than its total stdout and stderr byte budget."""


class SubprocessGoToolchainProbe:
    """Run only go env, with a total output budget and a wall-clock deadline."""

    def __init__(
        self, *, timeout_seconds: float = GO_ENV_PROBE_TIMEOUT_SECONDS, trusted_path: str = ""
    ) -> None:
        self._timeout_seconds: float = timeout_seconds
        self._trusted_path: str = trusted_path

    def go_env(self, *, go_executable: Path, neutral_cwd: Path) -> GoEnvDAO | None:
        """Return two absolute paths or log exactly one path-free failure reason."""
        try:
            output: bytes = self._probe(go_executable=go_executable, neutral_cwd=neutral_cwd)
            goroot, gomodcache = output.decode("utf-8").removesuffix("\n").split("\n")
            return GoEnvDAO(goroot=goroot, gomodcache=gomodcache)
        except _GoOutputLimitError:
            reason = "output_limit"
        except TimeoutError:
            reason = "timeout"
        except (OSError, subprocess.CalledProcessError):
            reason = "process_failure"
        except ValueError:
            reason = "invalid_output"
        log_warning(msg="desktop_external_root_probe_failed", reason=reason)
        return None

    def _probe(self, *, go_executable: Path, neutral_cwd: Path) -> bytes:
        """Own and reap the probe leader; kill its group if it keeps pipes open."""
        environment: dict[str, str] = dict(
            os.environ, PATH=self._trusted_path, GOTOOLCHAIN="local", GOWORK="off"
        )
        environment.pop("GOFLAGS", None)
        deadline: float = time.monotonic() + self._timeout_seconds
        argv: list[str] = [str(go_executable), "env", "GOROOT", "GOMODCACHE"]
        with subprocess.Popen(
            args=argv,
            cwd=neutral_cwd,
            env=environment,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        ) as process:
            try:
                output = self._collect_output(process=process, deadline=deadline)
                status: int = process.wait(timeout=self._remaining(deadline=deadline))
                if status != 0:
                    raise subprocess.CalledProcessError(returncode=status, cmd="go env")
                return output
            except subprocess.TimeoutExpired:
                raise TimeoutError from None
            finally:
                with suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)

    @classmethod
    def _collect_output(cls, *, process: subprocess.Popen[bytes], deadline: float) -> bytes:
        """Drain both streams without retaining stderr or exceeding the shared byte limit."""
        assert process.stdout is not None and process.stderr is not None
        stdout: bytearray = bytearray()
        received: int = 0
        with selectors.DefaultSelector() as pipes:
            pipes.register(process.stdout, selectors.EVENT_READ)
            pipes.register(process.stderr, selectors.EVENT_READ)
            while pipes.get_map():
                for key, _ in pipes.select(timeout=cls._remaining(deadline=deadline)):
                    data: bytes = os.read(key.fd, min(8192, GO_ENV_PROBE_MAX_OUTPUT_BYTES + 1 - received))
                    if not data:
                        pipes.unregister(key.fileobj)
                        continue
                    received += len(data)
                    if received > GO_ENV_PROBE_MAX_OUTPUT_BYTES:
                        raise _GoOutputLimitError
                    if key.fileobj is process.stdout:
                        stdout.extend(data)
        return bytes(stdout)

    @staticmethod
    def _remaining(*, deadline: float) -> float:
        """Use the same deadline for reads and process exit."""
        seconds: float = deadline - time.monotonic()
        if seconds <= 0:
            raise TimeoutError
        return seconds


class ExternalSourceRoots:
    """Derive library folders and transfer only authorized handles to the proxy."""

    def __init__(
        self,
        *,
        home: Path,
        slo_home: Path,
        catalog: LanguageServerCatalog,
        search_path: str,
        go_probe: GoToolchainProbe | None = None,
        node_uid: int | None = None,
    ) -> None:
        self._home: Path = Path(os.path.realpath(home))
        self._slo_home: Path = Path(os.path.realpath(slo_home))
        self._catalog: LanguageServerCatalog = catalog
        self._search_path: str = search_path
        self._go_probe: GoToolchainProbe | None = go_probe
        self._node_uid: int = os.getuid() if node_uid is None else node_uid

    def compute(self, *, worktree: Path, language: LanguageServerLanguage) -> list[AuthorizedRoot]:
        """Derive, verify and open roots in order; the caller owns the returned handles."""
        worktree_real = Path(os.path.realpath(worktree))
        trusted_path: str = self._trusted_path(worktree=worktree_real)
        candidates: list[RootCandidateDAO] = (
            self._python_candidates(worktree=worktree_real, trusted_path=trusted_path)
            if language == "python"
            else self._go_candidates(worktree=worktree_real, trusted_path=trusted_path)
        )
        if language == "python":
            managed = self._catalog.managed_library_candidate(server_id="basedpyright")
            if managed is not None:
                candidates.append(managed)
        roots: list[AuthorizedRoot] = []
        with ExitStack() as opened:
            for candidate in candidates:
                root = self._authorize(candidate=candidate, worktree=worktree_real, language=language)
                if root is not None:
                    opened.enter_context(root.handle)
                    roots.append(root)
            outermost: list[AuthorizedRoot] = []
            for root in sorted(roots, key=lambda accepted: accepted.real_path):
                if any(root.real_path.is_relative_to(parent.real_path) for parent in outermost):
                    root.handle.close()
                else:
                    outermost.append(root)
            opened.pop_all()
        return outermost

    def _trusted_path(self, *, worktree: Path) -> str:
        """Keep absolute PATH entries whose real directories are outside the project."""
        return os.pathsep.join(
            entry
            for entry in self._search_path.split(os.pathsep)
            if os.path.isabs(entry) and not Path(os.path.realpath(entry)).is_relative_to(worktree)
        )

    def _python_candidates(self, *, worktree: Path, trusted_path: str) -> list[RootCandidateDAO]:
        """Derive Python roots without running an interpreter, logging just the first failure."""
        interpreter = self._catalog.python_interpreter(worktree=worktree, include_unusable=True)
        try:
            if interpreter is not None:
                return self._venv_candidates(interpreter=interpreter, worktree=worktree)
            executable: str | None = shutil.which("python3", path=trusted_path)
            if executable is None:
                return []
            path = Path(os.path.realpath(executable))
            version = _PYTHON_DIR.fullmatch(path.name)
            if version is None:
                raise _Rejected(reason="shape")
            return [self._stdlib_candidate(interpreter=path, worktree=worktree, minor=version[1])]
        except _Rejected as failure:
            self._log_rejection(language="python", kind="python_stdlib", reason=failure.reason)
        except (OSError, ValueError):
            log_warning(msg="desktop_external_root_underivable", language="python", kind="python_stdlib")
        return []

    def _venv_candidates(self, *, interpreter: Path, worktree: Path) -> list[RootCandidateDAO]:
        """Bind venv claims to a regular interpreter inside the claimed home prefix."""
        venv = Path(os.path.realpath(interpreter.parent.parent))
        home, minor = self._read_venv_config(venv=venv)
        home_prefix = Path(os.path.realpath(home)).parent
        executable: Path = venv / "bin/python"
        try:
            status = executable.stat()
        except OSError:
            raise _Rejected(reason="interpreter_mismatch") from None
        real_executable = Path(os.path.realpath(executable))
        if not stat.S_ISREG(status.st_mode) or home_prefix not in real_executable.parents:
            raise _Rejected(reason="interpreter_mismatch")
        return [
            self._stdlib_candidate(interpreter=real_executable, worktree=worktree, minor=minor),
            RootCandidateDAO(
                kind="python_packages", path=str(venv / f"lib/python3.{minor}/site-packages"), base=str(venv)
            ),
        ]

    @staticmethod
    def _read_venv_config(*, venv: Path) -> tuple[Path, str]:
        """Read and parse only a bounded, regular UTF-8 pyvenv.cfg."""
        with _open_base(base=venv) as base, base.open_regular_file(name="pyvenv.cfg") as config:
            raw: bytes = config.read(offset=0, size=PYVENV_CFG_MAX_BYTES + 1)
        if len(raw) > PYVENV_CFG_MAX_BYTES:
            raise ValueError("Oversized Python venv config.")
        entries: dict[str, str] = {}
        for line in raw.decode("utf-8").splitlines():
            name, _, value = line.partition("=")
            name, value = name.strip(), value.strip()
            if name in {"home", "version", "version_info"}:
                if name in entries or _has_control(value):
                    raise ValueError("Invalid Python venv config.")
                entries[name] = value
        home = Path(entries.get("home", ""))
        version = _PYTHON_VERSION.fullmatch(entries.get("version", entries.get("version_info", "")))
        if not home.is_absolute() or version is None:
            raise ValueError("Missing Python venv home or version.")
        return home, version[1]

    @staticmethod
    def _stdlib_candidate(*, interpreter: Path, worktree: Path, minor: str) -> RootCandidateDAO:
        """Derive the stock library layout only from a non-project interpreter."""
        if interpreter.is_relative_to(worktree):
            raise _Rejected(reason="worktree")
        base: Path = interpreter.parent.parent
        return RootCandidateDAO(kind="python_stdlib", path=str(base / f"lib/python3.{minor}"), base=str(base))

    def _go_candidates(self, *, worktree: Path, trusted_path: str) -> list[RootCandidateDAO]:
        """Confirm the shaped toolchain before trusting either reported Go root."""
        executable: str | None = shutil.which(cmd="go", path=trusted_path)
        if executable is None:
            return []
        go = Path(os.path.realpath(executable))
        try:
            goroot: Path = self._checked_goroot(go=go, worktree=worktree)
            probe: GoToolchainProbe = self._go_probe or SubprocessGoToolchainProbe(trusted_path=trusted_path)
            with tempfile.TemporaryDirectory(prefix="slo-go-env-") as neutral_cwd:
                env = probe.go_env(go_executable=go, neutral_cwd=Path(neutral_cwd))
            if env is None:
                return []
            if Path(os.path.realpath(env.goroot)) != goroot:
                raise _Rejected(reason="goroot_mismatch")
        except _Rejected as failure:
            self._log_rejection(language="go", kind="go_stdlib", reason=failure.reason)
            return []
        except OSError:
            log_warning(msg="desktop_external_root_probe_failed", reason="process_failure")
            return []
        modules = Path(env.gomodcache)
        return [
            RootCandidateDAO(kind="go_stdlib", path=str(goroot / "src"), base=str(goroot)),
            RootCandidateDAO(kind="go_modules", path=str(modules), base=str(modules.parent)),
        ]

    def _checked_goroot(self, *, go: Path, worktree: Path) -> Path:
        """Verify the executable, base uid and runtime layout before executing Go."""
        self._ensure_not_excluded(path=go, worktree=worktree)
        if go.name != "go" or go.parent.name != "bin":
            raise _Rejected(reason="shape")
        goroot: Path = go.parent.parent
        self._ensure_not_excluded(path=goroot, worktree=worktree)
        try:
            base = _open_base(base=goroot)
        except OSError:
            raise _Rejected(reason="changed") from None
        with base:
            if not self._is_owned(status=base.status(), allow_root=True):
                raise _Rejected(reason="not_owned")
            try:
                with base.open_directory(parts=("bin",)) as bin_folder:
                    status = bin_folder.entry_status(name="go")
                if status is None or not stat.S_ISREG(status.st_mode):
                    raise _Rejected(reason="shape")
                if not self._is_owned(status=status, allow_root=True):
                    raise _Rejected(reason="not_owned")
                with base.open_directory(parts=("src", "runtime")):
                    return goroot
            except OSError:
                raise _Rejected(reason="shape") from None

    def _authorize(
        self,
        *,
        candidate: RootCandidateDAO,
        worktree: Path,
        language: LanguageServerLanguage,
    ) -> AuthorizedRoot | None:
        """Drop one rejected candidate without retaining any of its descriptors."""
        try:
            return self._open_authorized(candidate=candidate, worktree=worktree)
        except _Rejected as failure:
            self._log_rejection(language=language, kind=candidate.kind, reason=failure.reason)
        except (OSError, ValueError):
            self._log_rejection(language=language, kind=candidate.kind, reason="changed")
        return None

    def _open_authorized(self, *, candidate: RootCandidateDAO, worktree: Path) -> AuthorizedRoot:
        """Check names first, then verify owner and shape on the directories actually opened."""
        real = Path(os.path.realpath(candidate.path))
        base = Path(os.path.realpath(candidate.base))
        managed: bool = candidate.kind == "basedpyright_stubs"
        if not real.exists() or not base.exists():
            raise _Rejected(reason="missing")
        if base not in real.parents:
            raise _Rejected(reason="not_contained")
        if managed and self._slo_home not in base.parents:
            raise _Rejected(reason="not_managed")
        self._ensure_not_excluded(path=real, worktree=worktree, managed=managed)
        if candidate.kind in {"python_stdlib", "python_packages", "go_stdlib"}:
            self._ensure_not_excluded(path=base, worktree=worktree)
        parts: tuple[str, ...] = real.relative_to(base).parts
        with ExitStack() as opened:
            with _open_base(base=base) as base_handle:
                root_handle = opened.enter_context(base_handle.open_directory(parts=parts))
                allow_root: bool = candidate.kind in {"python_stdlib", "go_stdlib"}
                if not self._is_owned(status=base_handle.status(), allow_root=allow_root):
                    raise _Rejected(reason="not_managed" if managed else "not_owned")
                self._ensure_shape(candidate=candidate, real_path=real, parts=parts, handle=root_handle)
            authorized = AuthorizedRoot(kind=candidate.kind, real_path=real, handle=root_handle)
            opened.pop_all()
        return authorized

    def _ensure_not_excluded(self, *, path: Path, worktree: Path, managed: bool = False) -> None:
        """Apply X1–X6 in order against a resolved candidate or its base."""
        if path == Path("/"):
            raise _Rejected(reason="system_root")
        if self._home.is_relative_to(path):
            raise _Rejected(reason="home")
        if path.is_relative_to(worktree) or worktree.is_relative_to(path):
            raise _Rejected(reason="worktree")
        if not managed and (path.is_relative_to(self._slo_home) or self._slo_home.is_relative_to(path)):
            raise _Rejected(reason="slo_home")
        if any(part.casefold() == ".git" for part in path.parts):
            raise _Rejected(reason="git")
        if any(path.is_relative_to(self._home / folder) for folder in _CREDENTIAL_FOLDERS):
            raise _Rejected(reason="credentials")

    def _is_owned(self, *, status: os.stat_result, allow_root: bool) -> bool:
        """Allow the node uid, and root only for system toolchains."""
        return status.st_uid == self._node_uid or (allow_root and status.st_uid == 0)

    @staticmethod
    def _ensure_shape(
        *,
        candidate: RootCandidateDAO,
        real_path: Path,
        parts: tuple[str, ...],
        handle: DirectoryHandle,
    ) -> None:
        """Verify the layout and any marker on the held candidate, never via a pathname."""
        derived = Path(candidate.path)
        if candidate.kind == "python_stdlib":
            if parts != ("lib", derived.name) or not _is_regular(handle=handle, name="os.py"):
                raise _Rejected(reason="shape")
        if candidate.kind == "python_packages":
            if parts != ("lib", derived.parent.name, "site-packages"):
                raise _Rejected(reason="shape")
        if candidate.kind == "basedpyright_stubs":
            try:
                with handle.open_directory(parts=("stdlib",)) as stdlib:
                    if not _is_regular(handle=stdlib, name="builtins.pyi"):
                        raise _Rejected(reason="shape")
            except DirectoryChangedError:
                raise _Rejected(reason="shape") from None

        if candidate.kind == "go_stdlib":
            if parts[-1] != "src":
                raise _Rejected(reason="shape")
            try:
                with handle.open_directory(parts=("runtime",)):
                    return
            except DirectoryChangedError:
                raise _Rejected(reason="shape") from None
        if candidate.kind == "go_modules" and real_path.parts[-2:] != ("pkg", "mod"):
            raise _Rejected(reason="shape")

    @staticmethod
    def _log_rejection(
        *, language: LanguageServerLanguage, kind: RootKind, reason: RootRejectionReason
    ) -> None:
        """Describe a refused root without exposing properties of its path."""
        log_warning(msg="desktop_external_root_rejected", language=language, kind=kind, reason=reason)


def _is_regular(*, handle: DirectoryHandle, name: str) -> bool:
    """Only an actual regular entry is a library marker; links don't count."""
    status = handle.entry_status(name=name)
    return status is not None and stat.S_ISREG(status.st_mode)


def _refuse(*, code: DesktopErrorCode, message: str) -> DesktopRequestError:
    """Construct a fixed refusal and log its code without a target path."""
    log_warning(msg="desktop_external_source_refused", code=code)
    return DesktopRequestError(code=code, message=message)


class ExternalSourceConfinement:
    """Own accepted roots and serve positional reads below them until closed."""

    def __init__(
        self,
        *,
        roots: Sequence[AuthorizedRoot],
        language: LanguageServerLanguage,
        catalog: LanguageServerCatalog,
    ) -> None:
        self._roots: tuple[AuthorizedRoot, ...] = tuple(roots)
        self._language: LanguageServerLanguage = language
        self._catalog: LanguageServerCatalog = catalog
        self._versions: FileVersionCache = FileVersionCache()
        self._read_lock = threading.Lock()
        self._closed: bool = False

    def close(self) -> None:
        """Close every owned root, without racing a descriptor's use in a worker."""
        with self._read_lock:
            self._closed = True
            for root in self._roots:
                root.handle.close()

    async def read_chunk(self, *, payload: ReadExternalFileParamsDAO) -> WorkspaceReadResultDAO:
        """Read one chunk without blocking the proxy's event loop."""
        return await asyncio.to_thread(self._read_chunk_sync, payload=payload)

    def _read_chunk_sync(self, *, payload: ReadExternalFileParamsDAO) -> WorkspaceReadResultDAO:
        """Check the requested name before opening the target from its held root."""
        with self._read_lock, ExitStack() as reads:
            root, resolved = self._resolve_target(raw_path=payload.path)
            parts: tuple[str, ...] = resolved.relative_to(root.real_path).parts
            if self._closed:
                raise _refuse(code="file_not_found", message="The library file was not found.")
            try:
                folder = (
                    reads.enter_context(root.handle.open_directory(parts=parts[:-1]))
                    if len(parts) > 1
                    else root.handle
                )
            except OSError:
                raise _refuse(code="file_not_found", message="The library file was not found.") from None
            opened = reads.enter_context(self._open_source(folder=folder, name=parts[-1]))
            try:
                return read_chunk_from_file(
                    file=opened,
                    relative_path="/".join(parts),
                    cache_key=resolved,
                    versions=self._versions,
                    offset_bytes=payload.offset_bytes,
                    max_bytes=payload.max_bytes,
                    include_binary=False,
                )
            except OSError:
                raise _refuse(code="file_not_found", message="The library file could not be read.") from None

    def _resolve_target(self, *, raw_path: str) -> tuple[AuthorizedRoot, Path]:
        """Validate spelling and ensure links stay inside the originally matched root."""
        if (
            not raw_path.startswith("/")
            or any(part in {"", ".", ".."} for part in raw_path.split("/")[1:])
            or _has_control(raw_path)
        ):
            raise _refuse(code="path_invalid", message="Invalid library path.")
        path = Path(raw_path)
        root = next((root for root in self._roots if root.real_path in path.parents), None)
        if root is None:
            raise _refuse(code="path_outside_worktree", message="That path is outside the library roots.")
        resolved: Path = path if self._closed else self._resolve_through_root(path=path, root=root)
        if root.real_path not in resolved.parents:
            raise _refuse(code="path_outside_worktree", message="That path is outside the library roots.")
        if any(
            part.casefold() == ".git"
            for target in (path, resolved)
            for part in target.relative_to(root.real_path).parts
        ):
            raise _refuse(code="path_invalid", message="Invalid library path.")
        return root, resolved

    @staticmethod
    def _resolve_through_root(*, path: Path, root: AuthorizedRoot) -> Path:
        """Resolve aliases only while the advertised name still points at the held root.

        After a rename the lexical parts still lead into the held tree, but
        links under the replacement spelling must never choose the file there.
        """
        try:
            held: os.stat_result = root.handle.status()
            if os.path.samestat(held, root.real_path.lstat()):
                resolved = Path(os.path.realpath(path))
                if os.path.samestat(held, root.real_path.lstat()):
                    return resolved
        except OSError:
            pass  # The name went away; walk the lexical parts from the held descriptor.
        return path

    def _open_source(self, *, folder: DirectoryHandle, name: str) -> OpenRegularFile:
        """Check entry kind before suffix and trust only the regular-file open for reads."""
        try:
            status = folder.entry_status(name=name)
            if status is None:
                raise _refuse(code="file_not_found", message="The library file was not found.")
            if not stat.S_ISREG(status.st_mode):
                raise _refuse(code="not_a_file", message="That library entry is not a regular file.")
            if not self._catalog.is_library_source_name(language=self._language, name=name):
                raise _refuse(code="path_invalid", message="That library source suffix is not allowed.")
            return folder.open_regular_file(name=name)
        except NotARegularFileError:
            raise _refuse(code="not_a_file", message="That library entry is not a regular file.") from None
        except OSError as error:
            if error.errno == errno.ELOOP:
                raise _refuse(
                    code="path_outside_worktree", message="That path is outside the library roots."
                ) from None
            raise _refuse(code="file_not_found", message="The library file was not found.") from None


def _has_control(value: str) -> bool:
    """Reject ASCII controls and DEL; neither is a source path character."""
    return any(ord(character) < 32 or ord(character) == 127 for character in value)


class ReadExternalFileMethod:
    """Decode the proxy-local read request and serialize the workspace chunk shape."""

    def __init__(self, *, confinement: ExternalSourceConfinement) -> None:
        self._confinement: ExternalSourceConfinement = confinement

    async def __call__(self, *, params: dict[str, Any]) -> dict[str, Any]:
        """Return one library chunk or raise a desktop request error for the proxy."""
        try:
            payload = ReadExternalFileParamsDAO.model_validate(params)
        except ValidationError:
            raise _refuse(code="invalid_request", message="Invalid external file request.") from None
        result = await self._confinement.read_chunk(payload=payload)
        return result.model_dump(mode="json")
