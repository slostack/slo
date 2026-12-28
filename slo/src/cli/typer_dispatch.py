"""Subcommand bodies for the Typer CLI (sub-spec 02.a.4).

Name mapping — CLI flag → Python attribute (headless run path):

  --resume <ref>                  → resume (str|None)        → resolved via history store
  --session-id <str>              → explicit_session_id      → SessionConfigDAO.session_id
  SLO_SESSION_ID env              → (resolve_session_id)     → SessionConfigDAO.session_id
  --workspace <path>              → workspace                → SessionConfigDAO.workspace_file
  --model <str>                   → model                    → SessionConfigDAO.model_name
  --reasoning <level>             → reasoning                → SessionConfigDAO.reasoning_level
  --cwd <path>                    → cwd                      → SessionConfigDAO.workdir
  --enable-history                → enable_history           → SessionConfigDAO.enable_history
  --system-prompt-file <path>     → system_prompt_file       → SessionConfigDAO.system_prompt
  --append-system-prompt-file <p> → append_system_prompt_file→ SessionConfigDAO.append_system_prompt
  --orchestrator                  → orchestrator_mode        → HeadlessRunner.orchestrator_mode
  --system-prompt-b64 <str>       → system_prompt_b64        → SessionConfigDAO.system_prompt
  --notify-session <id>           → notify_session_id        → HeadlessRunner.notify_session_id (workflow channel mode)

Resolution order for session id (first non-None wins):
  1. ``--resume`` reference resolved by the history store to a canonical UUID.
  2. ``--session-id`` explicit literal (validated as UUID4 or slug).
  3. ``SLO_SESSION_ID`` environment variable (validated on read).
  4. Fresh ``uuid4()`` generated inside ``SloAgentSession.build()``.
"""

from __future__ import annotations

import asyncio
import base64
from pathlib import Path
from typing import Optional

import typer

from config.cfg import SLO_HOME as _CFG_SLO_HOME
from config.logger import configure_app_file_logging, interactive_logging, log_info
from src.agents.reasoning_capabilities import ReasoningLevel
from src.agents.slo_agent.history.filesystem_store import FilesystemSessionHistoryStore
from src.agents.slo_agent.sessions.service import SloAgentSession
from src.agents.slo_agent.sessions.dao import SessionConfigDAO
from src.agents.slo_agent.plugins.installer import PluginInstallerService
from src.agents.slo_agent.sessions.identity import is_canonical_uuid_session_id
from src.agents.providers.model_pool import ModelPoolDAO, ModelPoolEntryDAO
from src.agents.slo_agent.herdr.dao import HerdrRestorePoolDAO
from src.agents.slo_agent.herdr.restore import (
    HerdrRestoreStore,
    HerdrRestoreUnavailableError,
    RESTORE_UNAVAILABLE_MESSAGE,
)
from src.cli.headless import HeadlessRunner
from src.cli.headless_logging import headless_logging
from uuid import uuid4

from src.cli.headless_request import resolve_session_id, validate_session_id
from src.cli.install_methods import InstallMethods
from src.cli.pipx_git_install import PrerequisiteMissingError
from src.cli.session_config import InteractiveSessionConfig
from src.cli.update import Updater
from src.cli.verifier_commands import InstallVerifierAppService, UpdateVerifiersAppService
from src.cli.verifier_registry import VerifierDistributionError
from src.tui.app import SloTUI

__all__ = ["TyperDispatch"]


class TyperDispatch:
    """Namespace for Typer subcommand bodies.

    Each classmethod is the body of one subcommand. The Typer-decorated
    wrappers in ``app.py`` do nothing but parse args and delegate here.
    """

    @classmethod
    def tui(
        cls,
        *,
        workdir: Optional[Path],
        workspace_file: Optional[Path] = None,
        resume_session_reference: Optional[str] = None,
        plugin_paths: Optional[list[Path]] = None,
        herdr_restore_reference: Optional[str] = None,
    ) -> None:
        """Open the Textual TUI scoped to ``workdir`` (or the cwd).

        Interactive runs temporarily swap the root logger away from
        terminal streams so Textual owns the screen without stdout/stderr
        log lines punching through the layout.

        Args:
            workdir (Optional[Path]): Directory to scope the TUI to.
                ``None`` means use ``Path.cwd()``.
            workspace_file (Optional[Path]): Optional VSCode workspace file
                whose declared folders contribute additive context.
            resume_session_reference (Optional[str]): Session reference to
                reopen (session id or unique session name). ``None`` allocates
                a new UUID4.
            herdr_restore_reference (Optional[str]): Exact private integration revision.
                Requires literal UUID resume and forbids explicit path overrides.
        """
        if herdr_restore_reference is not None:
            cls._require_herdr_restore_arguments(
                resume=resume_session_reference,
                workdir=workdir,
                workspace_file=workspace_file,
                plugin_paths=plugin_paths,
            )
            restored_config = cls._load_herdr_session_config(
                reference=herdr_restore_reference,
                session_id=resume_session_reference,
            )
            with interactive_logging(slo_home=_CFG_SLO_HOME):
                restored_session = SloAgentSession.build(
                    config=restored_config, allow_pending_preparation=True
                )
                SloTUI(session=restored_session).run(mouse=True)
            return
        resolved_workdir: Path = (workdir or Path.cwd()).resolve()
        resolved_workspace_file: Optional[Path] = cls._resolve_workspace_file(
            workspace_file=workspace_file,
        )
        resolved_session_id: Optional[str] = cls._resolve_resume_reference(
            resume_session_reference=resume_session_reference,
        )
        slo_home: Path = _CFG_SLO_HOME
        with interactive_logging(slo_home=slo_home):
            config: SessionConfigDAO = InteractiveSessionConfig.build(
                workdir=resolved_workdir,
                workspace_file=resolved_workspace_file,
                resume_session_id=resolved_session_id,
                resumed_model_name=InteractiveSessionConfig.resolve_resumed_model_name(
                    session_id=resolved_session_id
                ),
                plugin_paths=plugin_paths,
            )
            session: SloAgentSession = SloAgentSession.build(config=config, allow_pending_preparation=True)
            SloTUI(session=session).run(mouse=True)

    @classmethod
    def _load_herdr_session_config(cls, *, reference: str, session_id: Optional[str]) -> SessionConfigDAO:
        """Load an exact revision and existing history before constructing any runtime.

        Raises:
            typer.BadParameter: Saved policy or history is unavailable; private details are suppressed.
        """
        try:
            assert session_id is not None
            store = FilesystemSessionHistoryStore()
            metadata = asyncio.run(store.read_metadata(session_id=session_id))
            if metadata.session_id != session_id:
                raise ValueError("History identity mismatch")
            resolved = cls._resolve_resume_reference(resume_session_reference=session_id)
            if resolved != session_id:
                raise HerdrRestoreUnavailableError()
            saved = HerdrRestoreStore(state_root=_CFG_SLO_HOME / "integrations" / "herdr").load(
                restore_reference=reference,
                session_id=session_id,
            )
            if saved.workspace_file is not None and not saved.workspace_file.is_file():
                raise HerdrRestoreUnavailableError()
            return SessionConfigDAO(
                session_id=saved.session_id,
                model_name=saved.model_name,
                model_pool_dao=cls._restore_model_pool(pool=saved.model_pool_dao),
                reasoning_level=saved.reasoning_level,
                workdir=saved.workdir,
                workspace_file=saved.workspace_file,
                plugin_paths=list(saved.plugin_paths),
                enable_history=True,
            )
        except (OSError, ValueError, HerdrRestoreUnavailableError):
            raise typer.BadParameter(message=RESTORE_UNAVAILABLE_MESSAGE) from None

    @classmethod
    def _restore_model_pool(cls, *, pool: Optional[HerdrRestorePoolDAO]) -> Optional[ModelPoolDAO]:
        """Revalidate copied scalar policy without aliasing the immutable stored revision."""
        if pool is None:
            return None
        return ModelPoolDAO(
            entries=[
                ModelPoolEntryDAO(
                    model_name=entry.model_name,
                    provider=entry.provider,
                    priority=entry.priority,
                    cooldown_seconds=entry.cooldown_seconds,
                    rate_limit_cooldown_seconds=entry.rate_limit_cooldown_seconds,
                )
                for entry in pool.entries
            ]
        )

    @classmethod
    def _require_herdr_restore_arguments(
        cls,
        *,
        resume: Optional[str],
        workdir: Optional[Path],
        workspace_file: Optional[Path],
        plugin_paths: Optional[list[Path]],
    ) -> None:
        """Reject ambiguous restore inputs before path or history resolution."""
        if resume is None or not is_canonical_uuid_session_id(value=resume):
            raise typer.BadParameter(message="Herdr restore requires a literal canonical UUID --resume.")
        if workdir is not None or workspace_file is not None or plugin_paths:
            raise typer.BadParameter(
                message="Herdr restore cannot be combined with workdir, workspace or plugins."
            )

    @classmethod
    def run_headless(
        cls,
        *,
        prompt: str,
        as_json: bool = True,
        model: Optional[str] = None,
        reasoning: Optional[str] = None,
        cwd: Optional[str] = None,
        enable_history: bool = False,
        resume: Optional[str] = None,
        workspace: Optional[Path] = None,
        explicit_session_id: Optional[str] = None,
        system_prompt_file: Optional[Path] = None,
        append_system_prompt_file: Optional[Path] = None,
        orchestrator_mode: bool = False,
        system_prompt_b64: Optional[str] = None,
        notify_session_id: Optional[str] = None,
        plugin_paths: Optional[list[Path]] = None,
    ) -> int:
        """Run one agent loop headlessly, stream JSONL to stdout, return exit code.

        Builds a ``SessionConfigDAO`` through the same path as ``tui()`` so
        model resolution, preference loading, and credential lookup are
        identical. Wraps execution in ``headless_logging()`` to prevent log
        lines from contaminating the JSONL stdout channel.

        Session-id resolution order (first non-None wins):
          1. ``resume`` reference resolved by the history store to a UUID.
          2. ``explicit_session_id`` from ``--session-id``.
          3. ``SLO_SESSION_ID`` environment variable.
          4. Fresh UUID4 generated inside ``SloAgentSession.build()``.

        Args:
            prompt (str): The task prompt to execute headlessly.
            as_json (bool, optional): Emit JSONL when ``True``. Defaults to ``True``.
            model (Optional[str]): Model override; ``None`` falls back to
                preferences then ``cfg("DEFAULT_MODEL_NAME")``.
            reasoning (Optional[str]): Reasoning level override
                (``off``/``minimal``/``low``/``medium``/``high``/``xhigh``/``max``).
                ``None`` preserves the saved preference; the model's seeded
                default applies only when no preference is configured.
            cwd (Optional[str]): Working directory for the run; ``None``
                uses ``Path.cwd()``.
            enable_history (bool, optional): Persist history to disk.
                ``--resume`` always forces this to ``True``. Defaults to ``False``.
            resume (Optional[str]): Resume a known Slo session reference
                (session id or unique session name). ``None`` allocates a
                fresh session. Implies ``enable_history=True``.
            workspace (Optional[Path]): Optional VSCode workspace file.
            explicit_session_id (Optional[str]): Pre-validated explicit
                session id from ``--session-id``. ``None`` falls through to
                the env-var and fresh-UUID resolution chain.
            system_prompt_file (Optional[Path]): Path to a file whose
                content replaces the default system prompt.
            append_system_prompt_file (Optional[Path]): Path to a file
                whose content is appended to the base system prompt.
            orchestrator_mode (bool, optional): When ``True`` attach a
                ``SubAgentPool`` before running so the agent can spawn
                sub-agents. Defaults to ``False``.
            system_prompt_b64 (Optional[str]): Base64-encoded system prompt string.
                When non-None, decoded and applied as ``SessionConfigDAO.system_prompt``.
                Takes precedence over ``system_prompt_file``.
            notify_session_id (Optional[str]): Owning session id this detached
                orchestrator reports to over the channel queue (108.3).
                ``None`` keeps headless behaviour byte-identical to today's
                (no notifier, no channel participant).

        Returns:
            int: POSIX exit code: ``0`` completed, ``2`` aborted, ``1`` failed.
        """
        slo_home: Path = _CFG_SLO_HOME
        resolved_workdir: Path = (Path(cwd) if cwd else Path.cwd()).resolve()
        resolved_workspace_file: Optional[Path] = cls._resolve_workspace_file(
            workspace_file=workspace,
        )
        resume_session_id: Optional[str] = cls._resolve_resume_reference(
            resume_session_reference=resume,
        )
        validated_explicit_id: Optional[str] = (
            validate_session_id(value=explicit_session_id) if explicit_session_id else None
        )
        canonical_session_id: str = resolve_session_id(
            resume_session_id=resume_session_id,
            explicit_session_id=validated_explicit_id,
        ) or str(uuid4())
        effective_enable_history: bool = enable_history or (resume is not None)
        resumed_model_name: Optional[str] = InteractiveSessionConfig.resolve_resumed_model_name(
            session_id=canonical_session_id if resume is not None else None,
        )
        config: SessionConfigDAO = InteractiveSessionConfig.build(
            workdir=resolved_workdir,
            workspace_file=resolved_workspace_file,
            resume_session_id=canonical_session_id,
            resumed_model_name=resumed_model_name,
            plugin_paths=plugin_paths,
            model=model,
        )
        config = cls._apply_reasoning_override(config=config, reasoning=reasoning)
        config = cls._apply_history_override(
            config=config,
            enable_history=effective_enable_history,
        )
        config = cls._apply_system_prompt_overrides(
            config=config,
            system_prompt_file=system_prompt_file,
            append_system_prompt_file=append_system_prompt_file,
        )
        config = cls._apply_system_prompt_b64_override(
            config=config,
            system_prompt_b64=system_prompt_b64,
        )
        runner: HeadlessRunner = HeadlessRunner(
            config=config,
            orchestrator_mode=orchestrator_mode,
            notify_session_id=notify_session_id,
        )
        with headless_logging(slo_home=slo_home):
            return asyncio.run(runner.invoke(prompt=prompt))

    @classmethod
    def visualize(
        cls,
        *,
        session_reference: str,
        theme_name: str,
        follow: bool = True,
        refresh_seconds: float = 1.0,
        detail_format: str = "textual",
    ) -> None:
        """Open the read-only workflow visualizer TUI for a completed or running session.

        Validates the options, builds the visualizer config, and launches the Textual
        ``WorkflowVisualizerApp`` in the same process — no sub-process or network call
        required. The app resolves the session reference.

        Args:
            session_reference (str): Session id or unique session name to inspect.
            theme_name (str): Slo theme the app opens in; one of ``SLO_THEME_NAMES``.
            follow (bool, optional): Poll for live updates. Defaults to ``True``.
            refresh_seconds (float, optional): Polling cadence. Defaults to ``1.0``.
            detail_format (str, optional): ``textual``, ``markdown`` or ``html``, in any case. Kept
                for old scripts: it changes nothing, and a value other than ``textual`` prints
                a line that says so. Defaults to ``"textual"``.

        Raises:
            typer.Exit: With code 1, after one line on stderr, when ``theme_name`` or
                ``detail_format`` is not a known value.
        """
        from src.tui.theme import SLO_THEME_NAMES  # noqa: PLC0415
        from src.tui.tree_export_format import TreeExportFormat  # noqa: PLC0415
        from src.tui.workflow_visualizer.app import WorkflowVisualizerApp  # noqa: PLC0415
        from src.tui.workflow_visualizer_loader import (  # noqa: PLC0415
            HeadlessWorkflowVisualizerConfigDAO,
        )

        if theme_name not in SLO_THEME_NAMES:
            typer.echo(
                message=f"Unknown --theme '{theme_name}'. Valid values: {', '.join(SLO_THEME_NAMES)}.",
                err=True,
            )
            raise typer.Exit(code=1)

        try:
            detail_format_value: TreeExportFormat = TreeExportFormat(detail_format.lower())
        except ValueError:
            typer.echo(
                message=f"Unknown --detail-format '{detail_format}'. "
                f"Valid values: textual, markdown, html.",
                err=True,
            )
            raise typer.Exit(code=1)
        if detail_format_value is not TreeExportFormat.TEXTUAL:
            typer.echo(message="--detail-format no longer has an effect.", err=True)

        slo_home: Path = _CFG_SLO_HOME
        config: HeadlessWorkflowVisualizerConfigDAO = HeadlessWorkflowVisualizerConfigDAO(
            session_reference=session_reference,
            follow=follow,
            refresh_seconds=refresh_seconds,
        )
        with interactive_logging(slo_home=slo_home):
            WorkflowVisualizerApp(config=config, theme_name=theme_name).run(mouse=True)

    @classmethod
    def plugin(
        cls,
        *,
        action: str,
        source_url: Optional[str] = None,
        plugin_id: Optional[str] = None,
        confirmed: bool = False,
    ) -> str:
        """Run one managed plugin lifecycle action at the CLI async boundary.

        WHAT: Delegates parse-surface plugin verbs to the installer service.
        WHO: ``src.cli.plugin`` calls this gateway for every ``slo plugin`` command.
        WHEN: An operator installs, lists, removes, or upgrades a plugin.
        """
        return asyncio.run(
            cls._plugin_action(
                action=action,
                source_url=source_url,
                plugin_id=plugin_id,
                confirmed=confirmed,
            )
        )

    @classmethod
    async def _plugin_action(
        cls,
        *,
        action: str,
        source_url: Optional[str],
        plugin_id: Optional[str],
        confirmed: bool,
    ) -> str:
        """Delegate one plugin action to its single managed-state owner.

        WHAT: Selects exactly one installer operation from the CLI verb.
        WHO: ``plugin`` owns the synchronous Typer-to-async transition above.
        WHEN: Once for each user-issued plugin lifecycle command.
        """
        if action == "install":
            if source_url is None:
                raise ValueError("plugin install requires a source URL")
            record = await PluginInstallerService.install(source_url=source_url, confirmed=confirmed)
            return f"installed {record.plugin_id} {record.pinned_revision} {record.source_url}"
        if action == "install_bundled_bash_live_output":
            record = await PluginInstallerService.install_bundled_bash_live_output()
            return f"installed bundled {record.plugin_id} {record.pinned_revision}"
        if action == "list":
            records = await PluginInstallerService.list_installed()
            return (
                "\n".join(
                    f"{record.plugin_id} {record.pinned_revision} {record.source_url}" for record in records
                )
                or "no managed plugins installed"
            )
        if action == "uninstall":
            if plugin_id is None:
                raise ValueError("plugin uninstall requires a plugin id")
            await PluginInstallerService.uninstall(plugin_id=plugin_id)
            return f"uninstalled {plugin_id}"
        if action == "upgrade":
            if plugin_id is None:
                raise ValueError("plugin upgrade requires a plugin id")
            record = await PluginInstallerService.upgrade(plugin_id=plugin_id)
            return f"upgraded {record.plugin_id} {record.pinned_revision}"
        raise ValueError(f"unknown plugin action: {action}")

    @classmethod
    def update(cls, *, development: bool, ref: Optional[str] = None) -> None:
        """Reinstall slo via pipx from the repo (delegates to :class:`Updater`).

        Args:
            development (bool): When ``True``, track ``main``; otherwise pin to
                the latest release. Ignored when ``ref`` is given.
            ref (Optional[str]): Explicit branch / tag / commit to install.
        """
        Updater.invoke(development=development, ref=ref)

    @classmethod
    def install_verifier(cls, *, name: str, methods: Optional[InstallMethods] = None) -> int:
        """Run ``slo install NAME`` and print the result.

        Args:
            name (str): Registered verifier name.
            methods (Optional[InstallMethods]): ``None`` uses real subprocesses and ``~/.local``.

        Returns:
            int: Exit code (0 or 1).
        """
        service: InstallVerifierAppService = InstallVerifierAppService(
            name=name, methods=methods or InstallMethods.for_this_process()
        )
        try:
            line: str = service.invoke()
        except (VerifierDistributionError, PrerequisiteMissingError) as error:
            typer.echo(f"slo install: {error}", err=True)
            return 1
        typer.echo(line)
        return 0

    @classmethod
    def update_verifiers(cls, *, name: Optional[str], methods: Optional[InstallMethods] = None) -> int:
        """Run ``slo verifier update [NAME]`` and print one line per verifier.

        Args:
            name (Optional[str]): One verifier, or ``None`` for every registered one.
            methods (Optional[InstallMethods]): ``None`` uses real subprocesses and ``~/.local``.

        Returns:
            int: Exit code (0 or 1).
        """
        service: UpdateVerifiersAppService = UpdateVerifiersAppService(
            name=name, methods=methods or InstallMethods.for_this_process()
        )
        try:
            lines: list[str] = service.invoke()
        except (VerifierDistributionError, PrerequisiteMissingError) as error:
            typer.echo(f"slo verifier update: {error}", err=True)
            return 1
        for line in lines:
            typer.echo(line)
        return 0

    @classmethod
    def _resolve_resume_reference(
        cls,
        *,
        resume_session_reference: Optional[str],
    ) -> Optional[str]:
        """Resolve the CLI resume reference to a canonical session id.

        Args:
            resume_session_reference (Optional[str]): Raw CLI resume input.

        Returns:
            Optional[str]: Canonical session id, or ``None`` for a fresh session.
        """
        if resume_session_reference is None:
            return None
        store: FilesystemSessionHistoryStore = FilesystemSessionHistoryStore()
        resolved_session_id: str = asyncio.run(
            store.resolve_session_reference(reference=resume_session_reference),
        )
        cls._refuse_sidebar_session(store=store, session_id=resolved_session_id)
        return resolved_session_id

    @classmethod
    def _refuse_sidebar_session(cls, *, store: FilesystemSessionHistoryStore, session_id: str) -> None:
        """Exit 2 when the resolved session is a sidebar discussion (118.a.2 §4 Change 8).

        Args:
            store (FilesystemSessionHistoryStore): History store that resolved the reference.
            session_id (str): Resolved canonical session id.

        Raises:
            typer.Exit: With code 2 for a sidebar session.
        """
        try:
            metadata = asyncio.run(store.read_metadata(session_id=session_id))
        except (OSError, ValueError):
            return
        if metadata.sidebar is None:
            return
        typer.echo(
            f"{session_id} is a sidebar discussion and cannot be opened as a session.",
            err=True,
        )
        raise typer.Exit(code=2)

    @classmethod
    def _resolve_workspace_file(
        cls,
        *,
        workspace_file: Optional[Path],
    ) -> Optional[Path]:
        """Validate and resolve an optional workspace file path.

        Args:
            workspace_file (Optional[Path]): Raw CLI workspace path.

        Returns:
            Optional[Path]: Resolved workspace file path, or ``None``.

        Raises:
            typer.BadParameter: When the file does not exist.
        """
        if workspace_file is None:
            return None
        resolved_workspace_file: Path = workspace_file.expanduser().resolve()
        if not resolved_workspace_file.is_file():
            raise typer.BadParameter(
                message=f"Workspace file not found: {resolved_workspace_file}",
                param_hint="--workspace",
            )
        if resolved_workspace_file.suffix != ".code-workspace":
            log_info(
                msg="workspace_file_unexpected_suffix",
                workspace_file=str(resolved_workspace_file),
                suffix=resolved_workspace_file.suffix,
            )
        return resolved_workspace_file

    @classmethod
    def _apply_reasoning_override(
        cls,
        *,
        config: SessionConfigDAO,
        reasoning: Optional[str],
    ) -> SessionConfigDAO:
        """Return a copy of *config* with ``reasoning_level`` set if *reasoning* supplied.

        The value is passed as-is; ``SloAgentSession.build()`` validates it
        against the model's supported levels at run time.

        Args:
            config (SessionConfigDAO): Existing config to copy.
            reasoning (Optional[str]): Raw reasoning level string from the CLI
                (``off``/``minimal``/``low``/``medium``/``high``/``xhigh``/``max``).
                ``None`` returns *config* unchanged.

        Returns:
            SessionConfigDAO: Updated config, or the original when *reasoning* is ``None``.
        """
        if reasoning is None:
            return config
        return config.model_copy(update={"reasoning_level": reasoning})

    @classmethod
    def _apply_history_override(
        cls,
        *,
        config: SessionConfigDAO,
        enable_history: bool,
    ) -> SessionConfigDAO:
        """Return a copy of *config* with ``enable_history`` forced to *enable_history*.

        Args:
            config (SessionConfigDAO): Existing config to copy.
            enable_history (bool): Resolved history flag (already accounts for
                ``--resume`` implying ``True``).

        Returns:
            SessionConfigDAO: Updated config with the resolved history flag.
        """
        return config.model_copy(update={"enable_history": enable_history})

    @classmethod
    def _apply_system_prompt_overrides(
        cls,
        *,
        config: SessionConfigDAO,
        system_prompt_file: Optional[Path],
        append_system_prompt_file: Optional[Path],
    ) -> SessionConfigDAO:
        """Load optional prompt files and return a copy of *config* with them applied.

        Both files are read as UTF-8 text.  When neither file is supplied the
        original *config* is returned unchanged.

        Args:
            config (SessionConfigDAO): Existing config to copy.
            system_prompt_file (Optional[Path]): Path to a file that fully
                replaces the base system prompt.  ``None`` leaves the prompt
                as-is.
            append_system_prompt_file (Optional[Path]): Path to a file whose
                content is appended after the base system prompt.  ``None``
                leaves ``append_system_prompt`` unchanged.

        Returns:
            SessionConfigDAO: Updated config with any prompt overrides applied.
        """
        updates: dict = {}
        if system_prompt_file is not None:
            if not system_prompt_file.is_file():
                raise typer.BadParameter(
                    message=f"File not found: {system_prompt_file}",
                    param_hint="--system-prompt-file",
                )
            updates["system_prompt"] = system_prompt_file.read_text(encoding="utf-8")
        if append_system_prompt_file is not None:
            if not append_system_prompt_file.is_file():
                raise typer.BadParameter(
                    message=f"File not found: {append_system_prompt_file}",
                    param_hint="--append-system-prompt-file",
                )
            updates["append_system_prompt"] = append_system_prompt_file.read_text(encoding="utf-8")
        if not updates:
            return config
        return config.model_copy(update=updates)

    @classmethod
    def _apply_system_prompt_b64_override(
        cls,
        *,
        config: SessionConfigDAO,
        system_prompt_b64: Optional[str],
    ) -> SessionConfigDAO:
        """Decode a base64 system prompt and apply it to *config*.

        Base64 is used instead of a raw string flag to avoid shell-quoting
        issues with multi-line prompt text.

        Args:
            config (SessionConfigDAO): Existing config to copy.
            system_prompt_b64 (Optional[str]): Base64-encoded prompt string.
                ``None`` returns *config* unchanged.

        Returns:
            SessionConfigDAO: Updated config with decoded system prompt, or the
                original when *system_prompt_b64* is ``None``.
        """
        if system_prompt_b64 is None:
            return config
        try:
            decoded: str = base64.b64decode(system_prompt_b64.encode()).decode("utf-8")
        except Exception as exc:
            raise typer.BadParameter(
                f"could not decode --system-prompt-b64: {exc}",
                param_hint="--system-prompt-b64",
            ) from exc
        return config.model_copy(update={"system_prompt": decoded})
