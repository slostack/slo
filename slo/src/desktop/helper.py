"""``slo desktop-helper``: a JSON-lines router between Electron main and Slo's stores (113.a.2.1 §6.4).

stdin carries one request object per line. stdout carries only frames: one response per
request and one event per follow update. Anything a library prints goes to stderr, because
``FrameWriter.for_process_stdout`` moves the real stdout to a private descriptor first.

The helper holds no business rules. LiveSessionFinder, SessionHistoryReader and
DesktopPromptSender own them; this module parses, routes, bounds and reports errors.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Coroutine
from contextlib import aclosing
from pathlib import Path
from typing import Any, Optional, TypeVar, cast
from uuid import UUID, uuid4

from pydantic import BaseModel, ValidationError

from config.logger import log_error
from src.channels.dao import SessionSettingsChangeDAO
from src.channels.gateway import ChannelGateway
from src.agents.slo_agent.history.filesystem_store import FilesystemSessionHistoryStore
from src.desktop.auth.dao import SignInUpdateDAO
from src.desktop.auth.service import DesktopAuthenticationService
from src.desktop.history.dao import HistoryFollowUpdateDAO, HistoryPageDAO
from src.desktop.history.reader import SessionHistoryReader
from src.desktop.language_servers.catalog import LanguageServerCatalog
from src.desktop.project_folders.dao import (
    CheckProjectFolderPayloadDAO,
    CreateProjectFolderPayloadDAO,
    GetProjectFolderPayloadDAO,
    ListProjectFoldersPayloadDAO,
)
from src.desktop.project_folders.service import ProjectFolderService, default_desktop_home
from src.desktop.prompts.dao import PromptReceiptDAO
from src.desktop.prompts.sender import DesktopPromptSender
from src.desktop.protocol import (
    DESKTOP_PROTOCOL_VERSION,
    MAX_FRAME_BYTES,
    MAX_SUBSCRIPTIONS,
    CancelProviderSignInPayloadDAO,
    DesktopErrorDAO,
    DesktopEventFrameDAO,
    DesktopRequestDAO,
    DesktopRequestError,
    DesktopResponseDAO,
    FollowSessionHistoryPayloadDAO,
    FollowStartedDAO,
    GetPromptReceiptPayloadDAO,
    GetSessionSettingsPayloadDAO,
    GetSettingsReceiptPayloadDAO,
    JsonObject,
    LanguageServersStatusPayloadDAO,
    NodeFileReadPayloadDAO,
    ProjectFolderDeletePayloadDAO,
    ProjectFolderDeletePreviewPayloadDAO,
    ReadSessionHistoryPayloadDAO,
    RequestSessionSettingsPayloadDAO,
    SendPromptPayloadDAO,
    SessionDeletePayloadDAO,
    SessionHostShutdownPayloadDAO,
    SessionListDAO,
    StartProviderSignInPayloadDAO,
    StopFollowingPayloadDAO,
    SubmitAuthorizationResponsePayloadDAO,
    WorkspaceGitStatusPayloadDAO,
    WorkspaceHeadTextPayloadDAO,
    WorkspaceListFilesPayloadDAO,
    WorkspaceListPayloadDAO,
    WorkspaceCreateFolderPayloadDAO,
    WorkspaceDeletePayloadDAO,
    WorkspaceRenamePayloadDAO,
    WorkspaceReadPayloadDAO,
    WorkspaceStatPayloadDAO,
)
from src.desktop.sessions.dao import LocalSessionSummaryDAO
from src.desktop.sessions.deleter import SessionDeleter
from src.desktop.sessions.finder import LiveSessionFinder
from src.desktop.commands.catalog import DesktopSlashCommandCatalog
from src.desktop.settings.catalog import DesktopModelCatalog
from src.desktop.settings.dao import SessionSettingsViewDAO, SettingsReceiptDAO
from src.desktop.settings.sender import DesktopSettingsSender
from src.desktop.slo_instructions.dao import (
    SloInstructionsReadPayloadDAO,
    SloInstructionsStatPayloadDAO,
    SloInstructionsWritePayloadDAO,
)
from src.desktop.slo_instructions.folder import SloInstructionsFolder
from src.desktop.slo_settings.dao import SloSettingRevealPayloadDAO, SloSettingsWritePayloadDAO
from src.desktop.slo_settings.service import SloSettingsService
from src.desktop.stop_forwarder import SessionStopForwarder
from src.desktop.user_skills.catalog import UserSkillCatalog
from src.desktop.user_skills.dao import (
    UserSkillCreatePayloadDAO,
    UserSkillsListDirectoryPayloadDAO,
    UserSkillsListFilesPayloadDAO,
    UserSkillsReadPayloadDAO,
    UserSkillsStatPayloadDAO,
    UserSkillsWritePayloadDAO,
)
from src.desktop.user_skills.folder import UserSkillsFolder
from src.desktop.workspace.dao import WorkspaceCreateFilePayloadDAO
from src.desktop.workspace.dao import WorkspaceWritePayloadDAO
from src.desktop.workspace.node_file import NodeFileReader
from src.desktop.workspace.service import WorkspaceFileService
from src.utils.json_line_stdio import FrameLineReader, FrameWriter, JsonLineTooLargeError

__all__ = ["DesktopHelper"]

REPLY_SWEEP_INTERVAL_SECONDS: float = 2.0
"""How often the helper accepts the replies that runs wrote for the desktop user (113.a.2.2 §5.5)."""

PayloadT = TypeVar("PayloadT", bound=BaseModel)


class _FollowSubscriptions:
    """Owns the follow tasks of one helper: their capacity, stopping and shutdown."""

    def __init__(self) -> None:
        """Start with no subscriptions."""
        self._tasks: dict[UUID, asyncio.Task[None]] = {}

    def has_capacity(self) -> bool:
        """Return whether another subscription may start.

        Returns:
            bool: True while fewer than MAX_SUBSCRIPTIONS tasks are running.
        """
        return len(self._tasks) < MAX_SUBSCRIPTIONS

    def start(self, *, subscription_id: UUID, run: Coroutine[Any, Any, None]) -> None:
        """Run one follow as a task keyed by its subscription id.

        Args:
            subscription_id (UUID): Id carried by every event of the subscription.
            run (Coroutine[Any, Any, None]): The follow body to run as a task.
        """
        task: asyncio.Task[None] = asyncio.create_task(run)
        self._tasks[subscription_id] = task
        task.add_done_callback(lambda _: self._tasks.pop(subscription_id, None))

    def stop(self, *, subscription_id: UUID) -> None:
        """Cancel one subscription; an unknown id is a no-op.

        Args:
            subscription_id (UUID): Subscription to cancel.
        """
        task: Optional[asyncio.Task[None]] = self._tasks.pop(subscription_id, None)
        if task is not None:
            task.cancel()

    async def cancel_all(self) -> None:
        """Cancel every subscription and wait until each has finished."""
        tasks: list[asyncio.Task[None]] = list(self._tasks.values())
        self._tasks.clear()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


class DesktopHelper:
    """Routes each request line to the collaborator that owns its operation.

    WHAT: Parses the envelope, checks the protocol version, dispatches by operation with a
        ``match`` statement, and writes exactly one response per request line. Follow
        subscriptions write their events on their own tasks.
    WHO: Started by ``slo desktop-helper`` (src/cli/desktop_commands.py) with the Electron
        main process on the other end of the pipes.
    WHEN: From process start until stdin closes. Then every follow is cancelled, the reply
        sweep stops, the prompt sender closes its user, the gateway is closed and serve returns 0.
    """

    def __init__(
        self,
        *,
        finder: LiveSessionFinder,
        reader: SessionHistoryReader,
        gateway: ChannelGateway,
        prompts: DesktopPromptSender,
        settings: DesktopSettingsSender,
        models: DesktopModelCatalog,
        authentication: DesktopAuthenticationService,
        workspace: WorkspaceFileService,
        node_files: Optional[NodeFileReader] = None,
        language_servers: Optional[LanguageServerCatalog] = None,
        slash_commands: Optional[DesktopSlashCommandCatalog] = None,
        slo_settings: Optional[SloSettingsService] = None,
        user_skills: Optional[UserSkillCatalog] = None,
        user_skill_files: Optional[WorkspaceFileService] = None,
        slo_instructions: Optional[SloInstructionsFolder] = None,
        slo_instruction_files: Optional[WorkspaceFileService] = None,
        project_folders: Optional[ProjectFolderService] = None,
        stop_forwarder: Optional[SessionStopForwarder] = None,
        session_deleter: Optional[SessionDeleter] = None,
        history_store: Optional[FilesystemSessionHistoryStore] = None,
    ) -> None:
        """Compose the helper from its collaborators.

        Args:
            finder (LiveSessionFinder): Serves list_sessions.
            reader (SessionHistoryReader): Serves read and follow of history.
            gateway (ChannelGateway): Closed when the helper stops.
            prompts (DesktopPromptSender): Serves send_prompt and get_prompt_receipt, runs the
                reply sweep, and is closed when the helper stops.
            settings (DesktopSettingsSender): Serves get_session_settings, request_session_settings
                and get_settings_receipt.
            models (DesktopModelCatalog): Serves list_models. Required.
            language_servers (Optional[LanguageServerCatalog]): Serves language_servers_status.
                Defaults to the shipped catalog on the first status request.
            authentication (DesktopAuthenticationService): Serves the provider sign-in operations,
                and cancels its running attempt when the helper stops.
            workspace (WorkspaceFileService): Serves the workspace operations (114.a.4 reads, 114.a.5 writes,
                114.a.6 HEAD text).
            node_files (Optional[NodeFileReader]): Serves node_file_read. Defaults to a reader under
                the node account's OS permissions.
            slash_commands (Optional[DesktopSlashCommandCatalog]): Serves list_slash_commands (114.b.P).
                Defaults to the shipped registry.
            slo_settings (Optional[SloSettingsService]): Serves the saved Slo settings operations (114.b.S).
                Defaults to this process's settings file and environment.
            user_skills (Optional[UserSkillCatalog]): Serves ``user_skills_list`` and ``user_skill_create``.
                Defaults to the configured user skills folder.
            user_skill_files (Optional[WorkspaceFileService]): Serves the skill editor's file operations, confined
                to the user skills folder. Defaults to a workspace service over that folder.
            slo_instructions (Optional[SloInstructionsFolder]): Serves ``slo_instructions_list`` (114.b.S2).
                Defaults to the node's global instructions folder, ``~/.slo``.
            slo_instruction_files (Optional[WorkspaceFileService]): Serves the SLO.md tabs' file operations,
                confined to that folder; their payloads allow only the two instruction files. Defaults to a
                workspace service over ``slo_instructions``.
            stop_forwarder (Optional[SessionStopForwarder]): Forwards shutdown to detached hosts.
            project_folders (Optional[ProjectFolderService]): Serves the project folder operations,
                deletion included. Defaults to a service over the default desktop home, with this
                helper's session deleter when none is injected.
            session_deleter (Optional[SessionDeleter]): Serves ``session_delete`` and backs folder
                deletion. Defaults to a deleter over this helper's finder and history store.
            history_store (Optional[FilesystemSessionHistoryStore]): Store the default session deleter
                deletes from. Required when ``session_deleter`` is not injected.
        """
        self._finder: LiveSessionFinder = finder
        self._reader: SessionHistoryReader = reader
        self._gateway: ChannelGateway = gateway
        self._prompts: DesktopPromptSender = prompts
        self._settings: DesktopSettingsSender = settings
        self._models: DesktopModelCatalog = models
        self._language_servers: Optional[LanguageServerCatalog] = language_servers
        self._authentication: DesktopAuthenticationService = authentication
        self._workspace: WorkspaceFileService = workspace
        self._node_files: NodeFileReader = node_files if node_files is not None else NodeFileReader()
        self._slash_commands: DesktopSlashCommandCatalog = (
            slash_commands if slash_commands is not None else DesktopSlashCommandCatalog()
        )
        self._slo_settings: SloSettingsService = slo_settings or SloSettingsService.for_this_process()
        self._user_skills: UserSkillCatalog = user_skills or UserSkillCatalog(folder=UserSkillsFolder())
        self._user_skill_files: WorkspaceFileService = user_skill_files or WorkspaceFileService(
            workdirs=UserSkillsFolder()
        )
        self._slo_instructions: SloInstructionsFolder = slo_instructions or SloInstructionsFolder()
        self._slo_instruction_files: WorkspaceFileService = slo_instruction_files or WorkspaceFileService(
            workdirs=self._slo_instructions
        )
        if session_deleter is None and history_store is None:
            raise ValueError("DesktopHelper needs history_store when no session_deleter is injected")
        self._session_deleter: SessionDeleter = (
            session_deleter
            if session_deleter is not None
            else SessionDeleter(
                finder=finder.with_sidebar_lineage(),
                history_store=cast(FilesystemSessionHistoryStore, history_store),
            )
        )
        self._project_folders: ProjectFolderService = project_folders or ProjectFolderService.create(
            desktop_home=default_desktop_home(), session_deleter=self._session_deleter
        )
        self._stop_forwarder: SessionStopForwarder = stop_forwarder or SessionStopForwarder(
            finder=finder, launch_root=Path.home() / ".slo" / "session-hosts"
        )
        self._subscriptions: _FollowSubscriptions = _FollowSubscriptions()
        # Tasks that cancel an attempt whose event could not be written. Held so they are not collected early.
        self._sign_in_teardowns: set[asyncio.Task[None]] = set()

    async def serve(self, *, reader: asyncio.StreamReader, writer: FrameWriter) -> int:
        """Answer request lines until stdin closes, accepting replies in the background meanwhile.

        Args:
            reader (asyncio.StreamReader): Stream connected to stdin.
            writer (FrameWriter): Writer on the reserved stdout descriptor.

        Returns:
            int: 0 when stdin closes; the helper's exit code.
        """
        lines: FrameLineReader = FrameLineReader(reader=reader, max_line_bytes=MAX_FRAME_BYTES)
        reply_sweep: asyncio.Task[None] = asyncio.create_task(self._sweep_replies_until_cancelled())
        try:
            while True:
                line: Optional[bytes] = await self._next_line_or_report(lines=lines, writer=writer)
                if line is None:
                    return 0
                response: DesktopResponseDAO = await self._respond(line=line, writer=writer)
                await self._send_response(response=response, writer=writer)
        finally:
            await self._subscriptions.cancel_all()
            await self._project_folders.close()
            await self._authentication.close()
            await _cancel_and_join(task=reply_sweep)
            await self._prompts.close()
            await self._gateway.close()

    async def _next_line_or_report(self, *, lines: FrameLineReader, writer: FrameWriter) -> Optional[bytes]:
        """Return the next line, answering oversized lines with an error and reading on.

        Args:
            lines (FrameLineReader): Line splitter over stdin.
            writer (FrameWriter): Writer for the error response.

        Returns:
            Optional[bytes]: The next line, or None at end of input.
        """
        while True:
            try:
                return await lines.next_line()
            except JsonLineTooLargeError:
                await writer.write(frame=_error_response(request_id=None, error=_frame_too_large().error))

    async def _respond(self, *, line: bytes, writer: FrameWriter) -> DesktopResponseDAO:
        """Build the response for one request line. Never raises.

        Args:
            line (bytes): One request line without its newline.
            writer (FrameWriter): Writer that follow subscriptions started by this request use.

        Returns:
            DesktopResponseDAO: The response to write for this line.
        """
        envelope: Optional[JsonObject] = _parse_envelope(line=line)
        if envelope is None:
            return _error_response(
                request_id=None,
                error=DesktopErrorDAO(code="invalid_request", message="The request is not a JSON object."),
            )
        request_id: Optional[UUID] = _readable_request_id(envelope=envelope)
        try:
            request: DesktopRequestDAO = DesktopRequestDAO.model_validate(envelope)
        except ValidationError:
            return _error_response(
                request_id=request_id,
                error=DesktopErrorDAO(code="invalid_request", message="The request envelope is invalid."),
            )
        if request.protocol_version != DESKTOP_PROTOCOL_VERSION:
            return _error_response(
                request_id=request_id,
                error=DesktopErrorDAO(
                    code="unsupported_version", message="The protocol version is not supported."
                ),
            )
        try:
            payload: JsonObject = await self._dispatch(request=request, writer=writer)
        except DesktopRequestError as error:
            return _error_response(request_id=request_id, error=error.error)
        except Exception as error:  # noqa: BLE001 — every failure becomes one generic internal_error response
            log_error(msg="desktop helper request failed", e=error)
            return _error_response(
                request_id=request_id,
                error=DesktopErrorDAO(
                    code="internal_error", message="The helper could not complete the request."
                ),
            )
        return DesktopResponseDAO(request_id=request_id, outcome="ok", payload=payload)

    async def _dispatch(self, *, request: DesktopRequestDAO, writer: FrameWriter) -> JsonObject:
        """Route one valid request to its operation.

        To add an operation, add one case here and inject its collaborator in the constructor.

        Args:
            request (DesktopRequestDAO): A request with a supported protocol version.
            writer (FrameWriter): Writer that follow subscriptions use.

        Returns:
            JsonObject: The operation's response payload.

        Raises:
            DesktopRequestError: ``unknown_operation`` for operations this helper does not serve yet.
        """
        match request.operation:
            case "list_sessions":
                return await self._list_sessions()
            case "session_delete":
                return await self._session_delete(
                    payload=_payload_of(model=SessionDeletePayloadDAO, request=request)
                )
            case "read_session_history":
                return await self._read_session_history(
                    payload=_payload_of(model=ReadSessionHistoryPayloadDAO, request=request)
                )
            case "follow_session_history":
                return await self._follow_session_history(
                    payload=_payload_of(model=FollowSessionHistoryPayloadDAO, request=request),
                    writer=writer,
                )
            case "stop_following":
                return self._stop_following(
                    payload=_payload_of(model=StopFollowingPayloadDAO, request=request)
                )
            case "send_prompt":
                return await self._send_prompt(
                    payload=_payload_of(model=SendPromptPayloadDAO, request=request)
                )
            case "get_prompt_receipt":
                return await self._get_prompt_receipt(
                    payload=_payload_of(model=GetPromptReceiptPayloadDAO, request=request)
                )
            case "session_host_shutdown":
                await self._stop_forwarder.forward_shutdown(
                    payload=_payload_of(model=SessionHostShutdownPayloadDAO, request=request)
                )
                return {}
            case "project_folder_check":
                return (
                    await self._project_folders.check_folder(
                        payload=_payload_of(model=CheckProjectFolderPayloadDAO, request=request)
                    )
                ).model_dump(mode="json")
            case "project_folder_create":
                return (
                    await self._project_folders.create_folder(
                        payload=_payload_of(model=CreateProjectFolderPayloadDAO, request=request)
                    )
                ).model_dump(mode="json")
            case "project_folder_get":
                return (
                    await self._project_folders.get_folder(
                        payload=_payload_of(model=GetProjectFolderPayloadDAO, request=request)
                    )
                ).model_dump(mode="json")
            case "project_folder_get_startable":
                return (
                    await self._project_folders.get_startable_folder(
                        payload=_payload_of(model=GetProjectFolderPayloadDAO, request=request)
                    )
                ).model_dump(mode="json")
            case "project_folder_list":
                return (
                    await self._project_folders.list_page(
                        payload=_payload_of(model=ListProjectFoldersPayloadDAO, request=request)
                    )
                ).model_dump(mode="json")
            case "project_folder_delete_preview":
                return (
                    await self._project_folders.delete_folder_preview(
                        payload=GetProjectFolderPayloadDAO(
                            folder_id=_payload_of(
                                model=ProjectFolderDeletePreviewPayloadDAO, request=request
                            ).folder_id
                        )
                    )
                ).model_dump(mode="json")
            case "project_folder_delete":
                return await self._project_folder_delete(
                    payload=_payload_of(model=ProjectFolderDeletePayloadDAO, request=request)
                )
            case "list_models":
                return self._models.list_models().model_dump(mode="json")
            case "get_session_settings":
                return await self._get_session_settings(
                    payload=_payload_of(model=GetSessionSettingsPayloadDAO, request=request)
                )
            case "request_session_settings":
                return await self._request_session_settings(
                    payload=_payload_of(model=RequestSessionSettingsPayloadDAO, request=request)
                )
            case "get_settings_receipt":
                return await self._get_settings_receipt(
                    payload=_payload_of(model=GetSettingsReceiptPayloadDAO, request=request)
                )
            case "list_provider_authentications":
                return self._authentication.list_providers().model_dump(mode="json")
            case "start_provider_sign_in":
                return await self._start_provider_sign_in(
                    payload=_payload_of(model=StartProviderSignInPayloadDAO, request=request),
                    writer=writer,
                )
            case "submit_authorization_response":
                return await self._submit_authorization_response(
                    payload=_payload_of(model=SubmitAuthorizationResponsePayloadDAO, request=request)
                )
            case "cancel_provider_sign_in":
                return await self._cancel_provider_sign_in(
                    payload=_payload_of(model=CancelProviderSignInPayloadDAO, request=request)
                )
            case "workspace_stat":
                return (
                    await self._workspace.stat(
                        payload=_payload_of(model=WorkspaceStatPayloadDAO, request=request)
                    )
                ).model_dump(mode="json")
            case "workspace_list":
                return (
                    await self._workspace.list_directory(
                        payload=_payload_of(model=WorkspaceListPayloadDAO, request=request)
                    )
                ).model_dump(mode="json")
            case "workspace_list_files":
                return (
                    await self._workspace.list_files(
                        payload=_payload_of(model=WorkspaceListFilesPayloadDAO, request=request)
                    )
                ).model_dump(mode="json")
            case "workspace_read":
                return (
                    await self._workspace.read_chunk(
                        payload=_payload_of(model=WorkspaceReadPayloadDAO, request=request)
                    )
                ).model_dump(mode="json")
            case "node_file_read":
                return (
                    await self._node_files.read_chunk(
                        payload=_payload_of(model=NodeFileReadPayloadDAO, request=request)
                    )
                ).model_dump(mode="json")
            case "workspace_create_file":
                return (
                    await self._workspace.create_file(
                        payload=_payload_of(model=WorkspaceCreateFilePayloadDAO, request=request)
                    )
                ).model_dump(mode="json")
            case "workspace_create_folder":
                return (
                    await self._workspace.create_folder(
                        payload=_payload_of(model=WorkspaceCreateFolderPayloadDAO, request=request)
                    )
                ).model_dump(mode="json")
            case "workspace_rename":
                return (
                    await self._workspace.rename_entry(
                        payload=_payload_of(model=WorkspaceRenamePayloadDAO, request=request)
                    )
                ).model_dump(mode="json")
            case "workspace_delete":
                return (
                    await self._workspace.delete_entry(
                        payload=_payload_of(model=WorkspaceDeletePayloadDAO, request=request)
                    )
                ).model_dump(mode="json")
            case "workspace_write":
                return (
                    await self._workspace.write_file(
                        payload=_payload_of(model=WorkspaceWritePayloadDAO, request=request)
                    )
                ).model_dump(mode="json")
            case "workspace_head_text":
                return (
                    await self._workspace.head_text(
                        payload=_payload_of(model=WorkspaceHeadTextPayloadDAO, request=request)
                    )
                ).model_dump(mode="json")
            case "language_servers_status":
                _payload_of(model=LanguageServersStatusPayloadDAO, request=request)
                if self._language_servers is None:
                    self._language_servers = LanguageServerCatalog.for_this_process()
                return self._language_servers.status().model_dump(mode="json")
            case "list_slash_commands":
                return self._slash_commands.list_commands().model_dump(mode="json")
            case "workspace_git_status":
                return (
                    await self._workspace.git_status(
                        payload=_payload_of(model=WorkspaceGitStatusPayloadDAO, request=request)
                    )
                ).model_dump(mode="json")
            # 114.b.S
            case "slo_settings_read":
                return (await self._slo_settings.read()).model_dump(mode="json")
            case "slo_settings_write":
                return (
                    await self._slo_settings.write(
                        payload=_payload_of(model=SloSettingsWritePayloadDAO, request=request)
                    )
                ).model_dump(mode="json")
            case "slo_settings_reveal":
                return (
                    await self._slo_settings.reveal(
                        payload=_payload_of(model=SloSettingRevealPayloadDAO, request=request)
                    )
                ).model_dump(mode="json")
            case "user_skills_list":
                return (await self._user_skills.list_skills()).model_dump(mode="json")
            case "user_skill_create":
                return (
                    await self._user_skills.create_skill(
                        payload=_payload_of(model=UserSkillCreatePayloadDAO, request=request)
                    )
                ).model_dump(mode="json")
            case "user_skills_stat":
                return (
                    await self._user_skill_files.stat(
                        payload=_payload_of(model=UserSkillsStatPayloadDAO, request=request)
                    )
                ).model_dump(mode="json")
            case "user_skills_list_directory":
                return (
                    await self._user_skill_files.list_directory(
                        payload=_payload_of(model=UserSkillsListDirectoryPayloadDAO, request=request)
                    )
                ).model_dump(mode="json")
            case "user_skills_list_files":
                return (
                    await self._user_skill_files.list_files(
                        payload=_payload_of(model=UserSkillsListFilesPayloadDAO, request=request)
                    )
                ).model_dump(mode="json")
            case "user_skills_read":
                return (
                    await self._user_skill_files.read_chunk(
                        payload=_payload_of(model=UserSkillsReadPayloadDAO, request=request)
                    )
                ).model_dump(mode="json")
            case "user_skills_write":
                return (
                    await self._user_skill_files.write_file(
                        payload=_payload_of(model=UserSkillsWritePayloadDAO, request=request)
                    )
                ).model_dump(mode="json")
            # 114.b.S2
            case "slo_instructions_list":
                return (await self._slo_instructions.list_documents()).model_dump(mode="json")
            case "slo_instructions_stat":
                return (
                    await self._slo_instruction_files.stat(
                        payload=_payload_of(model=SloInstructionsStatPayloadDAO, request=request)
                    )
                ).model_dump(mode="json")
            case "slo_instructions_read":
                return (
                    await self._slo_instruction_files.read_chunk(
                        payload=_payload_of(model=SloInstructionsReadPayloadDAO, request=request)
                    )
                ).model_dump(mode="json")
            case "slo_instructions_write":
                return (
                    await self._slo_instruction_files.write_file(
                        payload=_payload_of(model=SloInstructionsWritePayloadDAO, request=request)
                    )
                ).model_dump(mode="json")
            case _:
                raise DesktopRequestError(
                    code="unknown_operation", message="This helper does not serve that operation."
                )

    async def _list_sessions(self) -> JsonObject:
        """Serve list_sessions with every local session and its state.

        Returns:
            JsonObject: ``{ sessions: [...] }`` with snake_case summary bodies.
        """
        sessions: list[LocalSessionSummaryDAO] = await self._finder.list_sessions()
        return SessionListDAO(sessions=[session.model_dump(mode="json") for session in sessions]).model_dump(
            mode="json"
        )

    async def _session_delete(self, *, payload: SessionDeletePayloadDAO) -> JsonObject:
        """Serve session_delete through the session deleter.

        Args:
            payload (SessionDeletePayloadDAO): Session to delete, descendants included.

        Returns:
            JsonObject: ``{ deleted_session_ids }`` with the root last.
        """
        deleted_ids: list[str] = await self._session_deleter.delete_session(session_id=payload.session_id)
        return {"deleted_session_ids": deleted_ids}

    async def _project_folder_delete(self, *, payload: ProjectFolderDeletePayloadDAO) -> JsonObject:
        """Serve project_folder_delete through the project folder service.

        Args:
            payload (ProjectFolderDeletePayloadDAO): Folder to delete and the sessions choice.

        Returns:
            JsonObject: The ProjectFolderDeletionDAO as JSON.
        """
        deletion = await self._project_folders.delete_folder(
            payload=GetProjectFolderPayloadDAO(folder_id=payload.folder_id),
            delete_sessions=payload.delete_sessions,
        )
        return deletion.model_dump(mode="json")

    async def _read_session_history(self, *, payload: ReadSessionHistoryPayloadDAO) -> JsonObject:
        """Serve read_session_history with one page.

        Args:
            payload (ReadSessionHistoryPayloadDAO): Session and cursor.

        Returns:
            JsonObject: HistoryPageDAO as JSON.
        """
        page: HistoryPageDAO = await self._reader.read_page(
            session_id=payload.session_id, after_sequence=payload.after_sequence
        )
        return page.model_dump(mode="json")

    async def _follow_session_history(
        self,
        *,
        payload: FollowSessionHistoryPayloadDAO,
        writer: FrameWriter,
    ) -> JsonObject:
        """Start one follow subscription after checking the session and the subscription limit.

        Args:
            payload (FollowSessionHistoryPayloadDAO): Session and cursor.
            writer (FrameWriter): Writer for the subscription's event frames.

        Returns:
            JsonObject: ``{ subscription_id }``.

        Raises:
            DesktopRequestError: ``too_many_subscriptions`` when MAX_SUBSCRIPTIONS are running.
        """
        await self._reader.ensure_readable(session_id=payload.session_id)
        if not self._subscriptions.has_capacity():
            raise DesktopRequestError(
                code="too_many_subscriptions", message="Too many history follows are open. Close one first."
            )
        subscription_id: UUID = uuid4()
        self._subscriptions.start(
            subscription_id=subscription_id,
            run=self._publish_follow(subscription_id=subscription_id, payload=payload, writer=writer),
        )
        return FollowStartedDAO(subscription_id=subscription_id).model_dump(mode="json")

    async def _publish_follow(
        self,
        *,
        subscription_id: UUID,
        payload: FollowSessionHistoryPayloadDAO,
        writer: FrameWriter,
    ) -> None:
        """Forward every follow update as an event frame until the follow ends.

        WHAT: Iterates the reader's follow and writes one event frame per update. An event
            too large to send becomes one follow_failed event instead.
        WHO: Started as a task by _follow_session_history, one per subscription.
        WHEN: Runs until the reader yields follow_failed, stop_following cancels it, or stdin
            closes and serve cancels every subscription. Its generator is closed on exit.

        Args:
            subscription_id (UUID): Id carried by every event frame.
            payload (FollowSessionHistoryPayloadDAO): Session and cursor.
            writer (FrameWriter): Shared writer for this helper's frames.
        """
        try:
            async with aclosing(
                self._reader.follow(
                    session_id=payload.session_id,
                    after_sequence=payload.after_sequence,
                    revision=payload.revision,
                )
            ) as updates:
                async for update in updates:
                    await self._send_event(subscription_id=subscription_id, update=update, writer=writer)
        except DesktopRequestError as error:
            failure: HistoryFollowUpdateDAO = HistoryFollowUpdateDAO.failed(error=error.error)
            await self._send_event(subscription_id=subscription_id, update=failure, writer=writer)
        except Exception as error:  # noqa: BLE001 — a failed write must not leak out of the subscription task
            log_error(msg="desktop history follow could not deliver a frame", e=error)

    async def _send_event(
        self,
        *,
        subscription_id: UUID,
        update: HistoryFollowUpdateDAO,
        writer: FrameWriter,
    ) -> None:
        """Write one follow update as an event frame.

        Args:
            subscription_id (UUID): Subscription the event belongs to.
            update (HistoryFollowUpdateDAO): The update to deliver.
            writer (FrameWriter): Shared writer.
        """
        frame: DesktopEventFrameDAO = DesktopEventFrameDAO(
            subscription_id=subscription_id,
            event=update.kind,
            payload=update.model_dump(mode="json"),
        )
        await _write_frame(writer=writer, frame=frame)

    def _stop_following(self, *, payload: StopFollowingPayloadDAO) -> JsonObject:
        """Cancel one follow subscription.

        Args:
            payload (StopFollowingPayloadDAO): Subscription to cancel.

        Returns:
            JsonObject: An empty payload; an unknown id is a no-op.
        """
        self._subscriptions.stop(subscription_id=payload.subscription_id)
        return {}

    async def _send_prompt(self, *, payload: SendPromptPayloadDAO) -> JsonObject:
        """Serve send_prompt by queuing the prompt through the prompt sender.

        Args:
            payload (SendPromptPayloadDAO): Session, client message id and text.

        Returns:
            JsonObject: The PromptReceiptDAO as JSON.
        """
        receipt: PromptReceiptDAO = await self._prompts.send_prompt(
            session_id=payload.session_id,
            client_message_id=payload.client_message_id,
            text=payload.text,
        )
        return receipt.model_dump(mode="json")

    async def _get_prompt_receipt(self, *, payload: GetPromptReceiptPayloadDAO) -> JsonObject:
        """Serve get_prompt_receipt by reading one prompt's receipt through the prompt sender.

        Args:
            payload (GetPromptReceiptPayloadDAO): Id of the prompt.

        Returns:
            JsonObject: The PromptReceiptDAO as JSON.
        """
        receipt: PromptReceiptDAO = await self._prompts.get_prompt_receipt(
            client_message_id=payload.client_message_id
        )
        return receipt.model_dump(mode="json")

    async def _get_session_settings(self, *, payload: GetSessionSettingsPayloadDAO) -> JsonObject:
        """Serve get_session_settings through the settings sender.

        Args:
            payload (GetSessionSettingsPayloadDAO): Session id.

        Returns:
            JsonObject: The SessionSettingsViewDAO as JSON.
        """
        view: SessionSettingsViewDAO = await self._settings.get_session_settings(
            session_id=payload.session_id
        )
        return view.model_dump(mode="json")

    async def _request_session_settings(self, *, payload: RequestSessionSettingsPayloadDAO) -> JsonObject:
        """Serve request_session_settings by queuing the change through the settings sender.

        Args:
            payload (RequestSessionSettingsPayloadDAO): Session, client request id and the change.

        Returns:
            JsonObject: The SettingsReceiptDAO as JSON.

        Raises:
            DesktopRequestError: ``invalid_request`` when the payload names neither a model nor a level.
        """
        try:
            change: SessionSettingsChangeDAO = SessionSettingsChangeDAO(
                model_name=payload.model_name, reasoning_level=payload.reasoning_level
            )
        except ValidationError as error:
            raise DesktopRequestError(
                code="invalid_request", message="A settings request needs a model, a reasoning level or both."
            ) from error
        receipt: SettingsReceiptDAO = await self._settings.request_settings(
            session_id=payload.session_id, client_request_id=payload.client_request_id, change=change
        )
        return receipt.model_dump(mode="json")

    async def _get_settings_receipt(self, *, payload: GetSettingsReceiptPayloadDAO) -> JsonObject:
        """Serve get_settings_receipt through the settings sender.

        Args:
            payload (GetSettingsReceiptPayloadDAO): Id of the settings request.

        Returns:
            JsonObject: The SettingsReceiptDAO as JSON.
        """
        receipt: SettingsReceiptDAO = await self._settings.get_settings_receipt(
            client_request_id=payload.client_request_id
        )
        return receipt.model_dump(mode="json")

    async def _start_provider_sign_in(
        self,
        *,
        payload: StartProviderSignInPayloadDAO,
        writer: FrameWriter,
    ) -> JsonObject:
        """Start one sign-in attempt. It answers at once; its updates follow as authentication_update events.

        Args:
            payload (StartProviderSignInPayloadDAO): Attempt id, provider, method and, for api_key, the key.
            writer (FrameWriter): Writer for the attempt's event frames.

        Returns:
            JsonObject: An empty payload.

        Raises:
            DesktopRequestError: sign_in_in_progress or sign_in_method_unsupported, from the service.
        """
        await self._authentication.start(
            attempt_id=payload.attempt_id,
            provider=payload.provider,
            method=payload.method,
            api_key=payload.api_key,
            publish=lambda update: self._send_sign_in_event(update=update, writer=writer),
        )
        return {}

    async def _submit_authorization_response(
        self,
        *,
        payload: SubmitAuthorizationResponsePayloadDAO,
    ) -> JsonObject:
        """Hand a pasted browser response to the running attempt.

        Args:
            payload (SubmitAuthorizationResponsePayloadDAO): Attempt id and the pasted response.

        Returns:
            JsonObject: An empty payload.

        Raises:
            DesktopRequestError: sign_in_not_found or authorization_response_already_submitted.
        """
        await self._authentication.submit_authorization_response(
            attempt_id=payload.attempt_id,
            authorization_response=payload.authorization_response,
        )
        return {}

    async def _cancel_provider_sign_in(self, *, payload: CancelProviderSignInPayloadDAO) -> JsonObject:
        """Cancel the running attempt when the id names it.

        Args:
            payload (CancelProviderSignInPayloadDAO): Attempt id to cancel.

        Returns:
            JsonObject: An empty payload; an unknown id is a no-op.
        """
        await self._authentication.cancel(attempt_id=payload.attempt_id)
        return {}

    async def _send_sign_in_event(self, *, update: SignInUpdateDAO, writer: FrameWriter) -> None:
        """Write one sign-in update as an authentication_update event frame.

        WHAT: Wraps the update in the event envelope, with the attempt id as the subscription id, which the
            desktop checks against the payload.
        WHO: The attempt's publisher task, through the publish callable that _start_provider_sign_in passes.
        WHEN: Once per update, in the order the attempt produced them.

        A failed write also cancels the attempt. Its publisher then ends, but its run task keeps waiting, and
        a browser attempt keeps its callback port bound until the deadline. The cancel runs as its own task
        because the attempt's cancel awaits this publisher, and the publisher cannot await its own end.

        Args:
            update (SignInUpdateDAO): The update to deliver.
            writer (FrameWriter): Shared writer for this helper's frames.

        Raises:
            DesktopRequestError: frame_too_large when the frame is over the limit.
            OSError: When stdout cannot be written.
        """
        frame: DesktopEventFrameDAO = DesktopEventFrameDAO(
            subscription_id=update.attempt_id,
            event="authentication_update",
            payload=update.model_dump(mode="json"),
        )
        try:
            await _write_frame(writer=writer, frame=frame)
        except Exception:  # noqa: BLE001 — the publisher logs the type; the attempt must end here
            teardown: asyncio.Task[None] = asyncio.create_task(
                self._authentication.cancel(attempt_id=update.attempt_id)
            )
            self._sign_in_teardowns.add(teardown)
            teardown.add_done_callback(self._sign_in_teardowns.discard)
            raise

    async def _sweep_replies_until_cancelled(self) -> None:
        """Accept pending replies to the desktop user every REPLY_SWEEP_INTERVAL_SECONDS.

        WHAT: Calls the prompt sender's accept_pending_replies on each tick. A failure is logged
            to stderr and never stops the sweep; the next tick retries it.
        WHO: Started as a task by serve() and cancelled by serve() when stdin closes.
        WHEN: From helper start until serve's finally cancels it, before the prompt sender closes.
        """
        while True:
            try:
                await self._prompts.accept_pending_replies()
            except Exception as error:  # noqa: BLE001 — a failed sweep is retried on the next tick
                log_error(msg="desktop reply sweep failed", e=error)
            await asyncio.sleep(REPLY_SWEEP_INTERVAL_SECONDS)

    async def _send_response(self, *, response: DesktopResponseDAO, writer: FrameWriter) -> None:
        """Write a response, replacing it with frame_too_large when it cannot be sent.

        Args:
            response (DesktopResponseDAO): The response for one request line.
            writer (FrameWriter): Writer for the response frame.
        """
        try:
            await _write_frame(writer=writer, frame=response)
        except DesktopRequestError as error:
            await writer.write(frame=_error_response(request_id=response.request_id, error=error.error))


async def _cancel_and_join(*, task: asyncio.Task[None]) -> None:
    """Cancel one background task and wait until it has finished.

    Args:
        task (asyncio.Task[None]): The task to stop; its cancellation error is swallowed.
    """
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


def _frame_too_large() -> DesktopRequestError:
    """Build the error raised for a request line over the frame limit.

    Returns:
        DesktopRequestError: ``frame_too_large`` with a UI-safe message.
    """
    return DesktopRequestError(code="frame_too_large", message="The request is larger than the 2 MiB limit.")


async def _write_frame(*, writer: FrameWriter, frame: BaseModel) -> None:
    """Write one outgoing frame, reporting an oversized frame as the helper's own error.

    The stdio writer knows only the byte limit. The desktop protocol owns the error code,
    so the conversion happens here, at the one boundary where frames leave the helper.

    Args:
        writer (FrameWriter): Shared writer for this helper's frames.
        frame (BaseModel): The response or event frame to write.

    Raises:
        DesktopRequestError: ``frame_too_large`` when the frame is over the limit; nothing is written.
    """
    try:
        await writer.write(frame=frame)
    except JsonLineTooLargeError as error:
        raise DesktopRequestError(
            code="frame_too_large", message="The helper's answer is too large to send."
        ) from error


def _error_response(*, request_id: Optional[UUID], error: DesktopErrorDAO) -> DesktopResponseDAO:
    """Build an error response for a request id that may be unreadable.

    Args:
        request_id (Optional[UUID]): The request's id, or None when it could not be read.
        error (DesktopErrorDAO): Stable code and UI-safe message.

    Returns:
        DesktopResponseDAO: An error response.
    """
    return DesktopResponseDAO(request_id=request_id, outcome="error", error=error)


def _parse_envelope(*, line: bytes) -> Optional[JsonObject]:
    """Decode one request line into a JSON object.

    Args:
        line (bytes): Request line without its newline.

    Returns:
        Optional[JsonObject]: The decoded object, or None for invalid JSON or a non-object.
    """
    try:
        decoded: Any = json.loads(line)
    except ValueError:
        return None
    return decoded if isinstance(decoded, dict) else None


def _readable_request_id(*, envelope: JsonObject) -> Optional[UUID]:
    """Return the request id of an envelope when it is a UUID, even if the rest is invalid.

    Args:
        envelope (JsonObject): Decoded request object.

    Returns:
        Optional[UUID]: The request id, or None.
    """
    try:
        return UUID(str(envelope.get("request_id")))
    except ValueError:
        return None


def _payload_of(*, model: type[PayloadT], request: DesktopRequestDAO) -> PayloadT:
    """Validate an operation payload against its DAO.

    Args:
        model (type[PayloadT]): The operation's payload DAO.
        request (DesktopRequestDAO): The request carrying the payload.

    Returns:
        PayloadT: The validated payload.

    Raises:
        DesktopRequestError: ``invalid_request`` when the payload does not match.
    """
    try:
        return model.model_validate(request.payload)
    except ValidationError as error:
        raise DesktopRequestError(
            code="invalid_request", message="The request payload is invalid."
        ) from error
