"""ChannelCommandRunner — runs a ``/`` prompt row as a slash command (113.a.2.6 §4).

A prompt row whose text starts with ``/`` is a command line, never model input. The session
owner (the TUI or the session host) hands such a row to this runner instead of the
``TurnRunner``. The runner dispatches the line through ``SlashRouter``, applies the result's
session-side effects, records one ``slash_command`` history event and reports the outcome the
poller turns into a reply row.
"""

from __future__ import annotations

import asyncio
import difflib
from typing import TYPE_CHECKING, Optional, Protocol
from uuid import UUID

from pydantic import BaseModel, Field

from config.logger import log_error
from src.agents.slo_agent.channel_delivery.turn_runner import TurnOutcomeDAO, format_turn_error
from src.agents.slo_agent.history.dao import SlashCommandStatus
from src.agents.slo_agent.history.tree_builder import SessionTreeNode
from src.channels.dao import ChannelMessageDAO, NewMessageDAO, ParticipantDAO
from src.channels.gateway import ChannelGateway
from src.tui.editor_launcher import EditorLauncher
from src.tui.git_diff_content_service import GitDiffContentDAO, GitDiffContentError, GitDiffContentService
from src.tui.slash_command_registry import SlashCommandRegistry, SlashCommandSpecDAO, build_default_registry
from src.tui.slash_router import SlashCommandAdmissionDAO, SlashCommandResultDAO, SlashRouter
from src.tui.widgets.tree_markdown_exporter import TreeMarkdownExporter

if TYPE_CHECKING:
    from src.agents.slo_agent.channel_delivery.settings_applier import SessionSettingsApplier
    from src.agents.slo_agent.sessions.service import SloAgentSession

__all__ = ["ChannelCommandRunner", "PollerControls", "QUEUED_COMMANDS"]

QUEUED_COMMANDS: frozenset[str] = frozenset({"compact", "model", "plugins", "reasoning"})
"""Commands that wait for the run slot like a prompt.

``compact``, ``model`` and ``reasoning`` take the session lock. ``plugins`` swaps the plugin
registry and dispatcher a running turn's tool hooks read, so it waits for the turn to end.
Every other command is immediate: it reads state, edits the queue, or touches nothing a
running turn uses. Extend this set when a new command takes the lock or replaces run state.
"""

_ABORT_HARD_CANCEL_GRACE_SECONDS: float = 2.0
"""Grace the cooperative abort gets before the run task is cancelled (mirrors the TUI)."""

_REFUSED_BEFORE_READY_TEXT: str = "Model preparation required."
_NOTHING_TO_SHOW_TEXT: str = "(done)"
_QUEUE_ROW_GONE_TEXT: str = "(row {position} is already running or no longer pending)"
_CANCELLED_TEXT: str = "Stopped before it finished."
_WINDOW_COMMAND_TEXT: str = "/{name} works in the desktop window"
_TUI_ONLY_TEXT: str = "This command is available only in the terminal UI."


class PollerControls(Protocol):
    """The queue surface of the poller that command effects need."""

    def cancel_current_after(self, *, grace_seconds: float) -> None:
        """Cancel the run in flight after ``grace_seconds`` unless it ended by itself."""
        ...

    async def pending_prompts(self) -> list[ChannelMessageDAO]:
        """Return the queued prompt rows in display order."""
        ...

    async def cancel_queued(self, *, message_id: UUID) -> bool:
        """Cancel one queued prompt; ``True`` only when it was still queued."""
        ...


class CommandResultDAO(BaseModel):
    """What one command line produced, before it is recorded."""

    text: str = Field(description="Result text shown in the chat.")
    status: SlashCommandStatus = Field(default="completed", description="How the command ended.")
    restore_draft: Optional[str] = Field(
        default=None, description="Text the composer is refilled with (``/queue edit``)."
    )


class ChannelCommandRunner:
    """Runs one command row and applies its session-side effects.

    WHAT: dispatches the row's line through ``SlashRouter``, applies the typed result
        (queue edits, forced prompt, abort, tree, diff, editor, rename, refreshes), records
        the ``slash_command`` event and returns the outcome the poller replies with.
    WHO: ``ChannelPoller`` calls ``run`` for every command row; the session wiring builds one
        runner per poller.
    WHEN: an immediate command runs on any poll tick, a queued one when it takes the run slot.
    """

    def __init__(
        self,
        *,
        session: "SloAgentSession",
        gateway: ChannelGateway,
        poller_controls: PollerControls,
        editor_launcher: EditorLauncher,
        settings_applier: Optional["SessionSettingsApplier"],
    ) -> None:
        """Bind the runner to one session and its queue.

        Args:
            session (SloAgentSession): The session commands act on.
            gateway (ChannelGateway): Inserts the forced prompt row ``/steer`` asks for.
            poller_controls (PollerControls): The poller's queue surface.
            editor_launcher (EditorLauncher): Launches ``/code`` targets.
            settings_applier (Optional[SessionSettingsApplier]): Publishes settings a command
                changed so desktop chips update; ``None`` publishes nothing.
        """
        self._session: "SloAgentSession" = session
        self._gateway: ChannelGateway = gateway
        self._poller_controls: PollerControls = poller_controls
        self._editor_launcher: EditorLauncher = editor_launcher
        self._settings_applier: Optional["SessionSettingsApplier"] = settings_applier
        self._registry: SlashCommandRegistry = build_default_registry()

    async def is_command(self, *, row: ChannelMessageDAO) -> bool:
        """Return whether a row is a command line: an operator's prompt that starts with ``/``.

        Only an operator types commands. A ``/`` prompt from an agent or the scheduler is model
        input and goes to the turn runner. An unknown sender counts as an operator, as in the
        poller's recovery.

        Args:
            row (ChannelMessageDAO): Any pending row.

        Returns:
            bool: ``True`` for an operator's ``prompt`` row that begins with ``/``.
        """
        if row.message_type != "prompt" or not row.message_contents.lstrip().startswith("/"):
            return False
        sender: Optional[ParticipantDAO] = await self._gateway.find_participant(participant_id=row.sender_id)
        return sender is None or sender.is_operator

    def is_immediate(self, *, row: ChannelMessageDAO) -> bool:
        """Return whether a command row runs at once instead of waiting for the run slot.

        Aliases resolve first (``/quit`` is ``exit``). Unknown commands are immediate: they
        only produce a refusal.

        Args:
            row (ChannelMessageDAO): A row ``is_command`` accepted.

        Returns:
            bool: ``False`` only for the commands in ``QUEUED_COMMANDS``.
        """
        spec: Optional[SlashCommandSpecDAO] = self._spec_for(line=row.message_contents)
        return spec is None or spec.name not in QUEUED_COMMANDS

    async def run(self, *, row: ChannelMessageDAO) -> TurnOutcomeDAO:
        """Run one command row, record it, and report its outcome.

        A ``slash_command_started`` event is written first (113.a.2.7 §3) so the desktop can show
        the command as running; only the ``slash_command`` record means done. An exception inside
        the command becomes a ``failed`` record. Cancellation (host shutdown, ``/abort``
        escalation) also writes a ``failed`` record, so a start never stays without one, and
        then propagates to the poller.

        Args:
            row (ChannelMessageDAO): The command row.

        Returns:
            TurnOutcomeDAO: ``completed`` for completed and refused commands, ``failed``
                (with the text as its error) for failed ones. A ``tui_only`` command is refused
                with ``This command is available only in the terminal UI.`` before anything is recorded.
        """
        line: str = row.message_contents.strip()
        refused_spec: Optional[SlashCommandSpecDAO] = self._spec_for(line=line)
        if refused_spec is not None and refused_spec.tui_only:
            return TurnOutcomeDAO(status="completed", final_text=_TUI_ONLY_TEXT)
        await self._record_started(row=row, line=line)
        try:
            result: CommandResultDAO = await self._result_of(row=row, line=line)
        except asyncio.CancelledError:
            await self._record(
                row=row, line=line, result=CommandResultDAO(text=_CANCELLED_TEXT, status="failed")
            )
            raise
        await self._record(row=row, line=line, result=result)
        if result.status == "failed":
            return TurnOutcomeDAO(status="failed", error=result.text)
        return TurnOutcomeDAO(status="completed", final_text=result.text)

    # ------------------------------------------------------------------ dispatch

    async def _result_of(self, *, row: ChannelMessageDAO, line: str) -> CommandResultDAO:
        """Dispatch the line and apply its effects, turning errors into a failed result.

        Args:
            row (ChannelMessageDAO): The command row.
            line (str): The row's stripped command line.

        Returns:
            CommandResultDAO: The command's result; ``failed`` when the command raised.
        """
        try:
            return await self._dispatch_and_apply(row=row, line=line)
        except asyncio.CancelledError:
            raise
        except Exception as error:  # noqa: BLE001 -- a command must never stop the poller
            log_error(msg=f"slash command {line.split(maxsplit=1)[0]} failed: {error!r}")
            return CommandResultDAO(text=format_turn_error(error=error), status="failed")

    async def _dispatch_and_apply(self, *, row: ChannelMessageDAO, line: str) -> CommandResultDAO:
        """Admit, dispatch and apply one command line, then publish any settings it changed.

        Args:
            row (ChannelMessageDAO): The command row.
            line (str): The row's stripped command line.

        Returns:
            CommandResultDAO: ``refused`` before the model is ready or for an unknown command,
                otherwise the applied result.
        """
        admission: SlashCommandAdmissionDAO = SlashRouter.admit(
            line=line, preparation_status=self._session.preparation_status
        )
        if admission.action != "dispatch":
            return CommandResultDAO(text=_REFUSED_BEFORE_READY_TEXT, status="refused")
        spec: Optional[SlashCommandSpecDAO] = self._spec_for(line=line)
        if self._settings_applier is not None and spec is not None and spec.name in {"model", "reasoning"}:
            async with self._settings_applier.command_change(request_id=str(row.id)):
                return await self._dispatch_effects(row=row, line=line, spec=spec)
        applied: CommandResultDAO = await self._dispatch_effects(row=row, line=line, spec=spec)
        if self._settings_applier is not None:
            await self._settings_applier.record_if_changed(change_request_id=str(row.id))
        return applied

    async def _dispatch_effects(
        self, *, row: ChannelMessageDAO, line: str, spec: Optional[SlashCommandSpecDAO]
    ) -> CommandResultDAO:
        """Dispatch one admitted command and apply its session effects."""
        result: SlashCommandResultDAO = await SlashRouter.dispatch(line=line, session=self._session)
        if spec is None:
            return CommandResultDAO(text=result.rendered or _NOTHING_TO_SHOW_TEXT, status="refused")
        return await self._apply(row=row, spec=spec, result=result)

    def _spec_for(self, *, line: str) -> Optional[SlashCommandSpecDAO]:
        """Resolve the command a line names, aliases included.

        Args:
            line (str): A command line starting with ``/``.

        Returns:
            Optional[SlashCommandSpecDAO]: The registered command, or ``None`` when unknown.
        """
        token: str
        token, _rest = self._registry.split_command_token(line=line.strip())
        return self._registry.resolve(token=token) if token else None

    # ------------------------------------------------------------------ effects

    async def _apply(
        self, *, row: ChannelMessageDAO, spec: SlashCommandSpecDAO, result: SlashCommandResultDAO
    ) -> CommandResultDAO:
        """Apply the router result's session-side effects and return the text to show.

        Args:
            row (ChannelMessageDAO): The command row.
            spec (SlashCommandSpecDAO): The command the row names.
            result (SlashCommandResultDAO): What the router decided.

        Returns:
            CommandResultDAO: The text (and status) the chat shows for the command.
        """
        if self._is_window_command_result(result=result):
            return CommandResultDAO(text=_WINDOW_COMMAND_TEXT.format(name=spec.name), status="refused")
        if isinstance(result.code_path, str):
            return CommandResultDAO(
                text=await self._editor_launcher.invoke(argument=result.code_path, session=self._session)
            )
        if result.rename_current_session_to is not None:
            await self._session.rename_session(session_name=result.rename_current_session_to)
            return CommandResultDAO(text=f"session renamed to {result.rename_current_session_to}")
        if result.abort_run:
            self._poller_controls.cancel_current_after(grace_seconds=_ABORT_HARD_CANCEL_GRACE_SECONDS)
        if result.forced_prompt_text is not None:
            await self._send_forced_prompt(row=row, text=result.forced_prompt_text)
        if result.render_tree is not None:
            return CommandResultDAO(text=self._tree_markdown(tree=result.render_tree))
        if isinstance(result.git_diff_path, str):
            return await self._diff_of(path=result.git_diff_path)
        await self._refresh_session(result=result)
        return await self._queue_or_rendered(result=result)

    @staticmethod
    def _is_window_command_result(*, result: SlashCommandResultDAO) -> bool:
        """Return whether the result asks the window (not the session) to act.

        Args:
            result (SlashCommandResultDAO): What the router decided.

        Returns:
            bool: ``True`` for clear, exit, session replace, theme, auth and visibility results.
        """
        return (
            result.should_clear
            or result.should_exit
            or result.replace_session
            or result.toggle_theme
            or result.open_auth_modal
            or result.tui_visibility is not None
        )

    async def _queue_or_rendered(self, *, result: SlashCommandResultDAO) -> CommandResultDAO:
        """Apply queue intent when asked, otherwise return the router's text.

        Args:
            result (SlashCommandResultDAO): What the router decided.

        Returns:
            CommandResultDAO: The queue edit's outcome, or the router's rendered text.
        """
        if result.queue_cancel_all:
            return await self._cancel_all_pending()
        if result.queue_edit_position is not None:
            return await self._cancel_pending_at(position=result.queue_edit_position, editing=True)
        if result.queue_cancel_position is not None:
            return await self._cancel_pending_at(position=result.queue_cancel_position, editing=False)
        return CommandResultDAO(text=result.rendered or _NOTHING_TO_SHOW_TEXT)

    async def _cancel_all_pending(self) -> CommandResultDAO:
        """Cancel every queued prompt that is still queued (``/queue cancel all``).

        Returns:
            CommandResultDAO: How many prompts were cancelled.
        """
        pending: list[ChannelMessageDAO] = await self._poller_controls.pending_prompts()
        cancelled: int = 0
        for queued in pending:
            if await self._poller_controls.cancel_queued(message_id=queued.id):
                cancelled += 1
        return CommandResultDAO(text=f"(cancelled {cancelled} queued prompt(s))")

    async def _cancel_pending_at(self, *, position: int, editing: bool) -> CommandResultDAO:
        """Cancel the queued prompt at a 1-based position; ``/queue edit`` returns it as the draft.

        Args:
            position (int): 1-based position in the queue listing.
            editing (bool): ``True`` for ``/queue edit``, which refills the composer.

        Returns:
            CommandResultDAO: The cancellation (with the draft when editing), or a notice that
                the row is already running or gone.
        """
        pending: list[ChannelMessageDAO] = await self._poller_controls.pending_prompts()
        gone: CommandResultDAO = CommandResultDAO(text=_QUEUE_ROW_GONE_TEXT.format(position=position))
        if position < 1 or position > len(pending):
            return gone
        queued_row: ChannelMessageDAO = pending[position - 1]
        if not await self._poller_controls.cancel_queued(message_id=queued_row.id):
            return gone
        if editing:
            return CommandResultDAO(
                text=f"(row {position} restored for editing)", restore_draft=queued_row.message_contents
            )
        return CommandResultDAO(text=f"(row {position} cancelled)")

    async def _send_forced_prompt(self, *, row: ChannelMessageDAO, text: str) -> None:
        """Insert the forced row ``/steer`` asks for, from the command row's own sender.

        Args:
            row (ChannelMessageDAO): The command row; its sender, recipient and channel are reused.
            text (str): The forced prompt's text.
        """
        await self._gateway.send(
            new=NewMessageDAO(
                sender_id=row.sender_id,
                recipient_id=row.recipient_id,
                message_contents=text,
                channel_id=row.channel_id,
                force=True,
            )
        )

    @staticmethod
    def _tree_markdown(*, tree: object) -> str:
        """Render the session tree as Markdown, the one format a chat shows.

        Args:
            tree (object): The router's ``render_tree`` value.

        Returns:
            str: The tree as Markdown, or the nothing-to-show text for a non-tree value.
        """
        if not isinstance(tree, SessionTreeNode):
            return _NOTHING_TO_SHOW_TEXT
        return TreeMarkdownExporter.export(tree=tree)

    async def _diff_of(self, *, path: str) -> CommandResultDAO:
        """Return the HEAD-versus-worktree diff of one file as a fenced ``diff`` block.

        Args:
            path (str): The file ``/diff`` names, relative to the session's workdir.

        Returns:
            CommandResultDAO: The fenced diff, or ``failed`` with the operator message.
        """
        try:
            content: GitDiffContentDAO = await GitDiffContentService.invoke(
                requested_path=path, workdir=self._session.workdir
            )
        except GitDiffContentError as error:
            return CommandResultDAO(text=error.operator_message, status="failed")
        unified: str = "".join(
            difflib.unified_diff(
                content.base_content.splitlines(keepends=True),
                content.changed_content.splitlines(keepends=True),
                fromfile=f"a/{content.repository_relative_path}",
                tofile=f"b/{content.repository_relative_path}",
            )
        )
        body: str = unified if unified.endswith("\n") or not unified else f"{unified}\n"
        return CommandResultDAO(text=f"```diff\n{body}```")

    async def _refresh_session(self, *, result: SlashCommandResultDAO) -> None:
        """Refresh the session snapshots the result asks for; nothing is shown.

        Args:
            result (SlashCommandResultDAO): What the router decided.
        """
        if result.refresh_title:
            self._session.refresh_usage_snapshot()
            await self._session.refresh_context_window_snapshot()
        if result.refresh_context_window:
            await self._session.refresh_context_window_snapshot()

    # ------------------------------------------------------------------ record

    async def _record_started(self, *, row: ChannelMessageDAO, line: str) -> None:
        """Write the command start; a failed write is logged and never stops the command.

        Args:
            row (ChannelMessageDAO): The command row.
            line (str): The row's stripped command line.
        """
        try:
            await self._session.record_slash_command_started(
                command_line=line, channel_message_id=str(row.id)
            )
        except Exception as error:  # noqa: BLE001 -- progress is display-only; the command must still run
            log_error(msg=f"slash command start record failed: {error!r}")

    async def _record(self, *, row: ChannelMessageDAO, line: str, result: CommandResultDAO) -> None:
        """Write the command record; a failed write is logged and never hides the reply.

        Args:
            row (ChannelMessageDAO): The command row.
            line (str): The row's stripped command line.
            result (CommandResultDAO): What the command produced.
        """
        try:
            await self._session.record_slash_command(
                command_line=line,
                result_text=result.text,
                status=result.status,
                channel_message_id=str(row.id),
                restore_draft=result.restore_draft,
            )
        except Exception as error:  # noqa: BLE001 -- the reply must still reach the sender
            log_error(msg=f"slash command record failed: {error!r}")
