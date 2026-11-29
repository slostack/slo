"""DesktopSettingsSender: reads a session's settings and queues requests to change them (113.a.2.5 §4.4, §5.7).

The desktop never changes a session. This sender only queues a ``configure`` row; the session
owner's poller applies or refuses it and writes the record that answers it.
"""

from __future__ import annotations

from typing import Optional
from uuid import UUID

from src.agents.slo_agent.channel_delivery.poller import channel_participant_id_for_session
from src.agents.slo_agent.channel_delivery.reply_writer import ReplyWriter
from src.agents.slo_agent.history.dao import SessionHistoryMetadataDAO
from src.agents.slo_agent.history.filesystem_store import FilesystemSessionHistoryStore
from src.channels.dao import (
    ChannelDAO,
    ChannelMessageDAO,
    ParticipantDAO,
    SessionSettingsChangeDAO,
    SessionSettingsDAO,
)
from src.channels.errors import RecipientClosedError, UnknownParticipantError
from src.channels.gateway import ChannelGateway
from src.desktop.protocol import DesktopRequestError
from src.desktop.sessions.dao import LocalSessionSummaryDAO, is_canonical_session_id
from src.desktop.sessions.finder import LiveSessionFinder
from src.desktop.settings.catalog import DesktopModelCatalog
from src.desktop.settings.dao import ModelOptionDAO, SessionSettingsViewDAO, SettingsReceiptDAO

__all__ = ["DesktopSettingsSender"]

_CONFIGURE_MESSAGE_TYPE: str = "configure"


class DesktopSettingsSender:
    """Shows a session's settings and queues the desktop's requests to change them.

    WHAT: Owns the settings view of a session, the guards a request passes before it is queued,
        the idempotent admission of a request, and the receipt of each request. It uses the same
        desktop channel and user as the prompt sender, so both appear as one desktop identity.
    WHO: The desktop helper routes get_session_settings, request_session_settings and
        get_settings_receipt here.
    WHEN: Built once when the helper starts. It holds no state beyond its collaborators.
    """

    def __init__(
        self,
        *,
        gateway: ChannelGateway,
        finder: LiveSessionFinder,
        history_store: FilesystemSessionHistoryStore,
        catalog: DesktopModelCatalog,
        desktop_channel: ChannelDAO,
        desktop_user: ParticipantDAO,
    ) -> None:
        """Bind the sender to the queue, the liveness authority, saved metadata and the desktop identity.

        Args:
            gateway (ChannelGateway): Open queue gateway.
            finder (LiveSessionFinder): Decides whether a session is live.
            history_store (FilesystemSessionHistoryStore): Source of the saved model in session.json.
            catalog (DesktopModelCatalog): Says which models are signed in and what levels they support.
            desktop_channel (ChannelDAO): The registered desktop channel of this machine.
            desktop_user (ParticipantDAO): The registered desktop user of this OS login.
        """
        self._gateway: ChannelGateway = gateway
        self._finder: LiveSessionFinder = finder
        self._history_store: FilesystemSessionHistoryStore = history_store
        self._catalog: DesktopModelCatalog = catalog
        self._desktop_channel: ChannelDAO = desktop_channel
        self._desktop_user: ParticipantDAO = desktop_user

    @classmethod
    async def create(
        cls,
        *,
        gateway: ChannelGateway,
        finder: LiveSessionFinder,
        history_store: FilesystemSessionHistoryStore,
        catalog: DesktopModelCatalog,
        host_name: str,
        os_user: str,
    ) -> "DesktopSettingsSender":
        """Register this machine's desktop channel and this OS login's desktop user, then build the sender.

        WHAT: Registers the same channel and user as DesktopPromptSender.create, under the same
            stable ids, so registering twice yields one identity. This sender never closes the user;
            DesktopPromptSender owns the user's presence.
        WHO: run_default_helper (src/cli/desktop_commands.py), once per helper start.
        WHEN: Before the helper serves its first request.

        Args:
            gateway (ChannelGateway): Open queue gateway.
            finder (LiveSessionFinder): Liveness authority.
            history_store (FilesystemSessionHistoryStore): Source of saved models.
            catalog (DesktopModelCatalog): Signed-in model catalog.
            host_name (str): Name of this machine, as ``socket.gethostname()`` reports it.
            os_user (str): Login of the OS user running the helper.

        Returns:
            DesktopSettingsSender: The sender with its identity registered.
        """
        channel_name: str = f"desktop@{host_name}"
        desktop_channel: ChannelDAO = await gateway.register_channel(
            kind="desktop",
            name=channel_name,
            channel_id=ChannelGateway.stable_channel_id(kind="desktop", name=channel_name),
        )
        desktop_user: ParticipantDAO = await gateway.register_user(
            channel_id=desktop_channel.id,
            name=f"{os_user} (desktop)",
            external_ref=os_user,
        )
        return cls(
            gateway=gateway,
            finder=finder,
            history_store=history_store,
            catalog=catalog,
            desktop_channel=desktop_channel,
            desktop_user=desktop_user,
        )

    async def get_session_settings(self, *, session_id: str) -> SessionSettingsViewDAO:
        """Return the model and reasoning level to show for a session, and whether they can change.

        WHAT: A live session with a settings record answers from the record. Every other case
            answers from session.json with no level; only a live session can change.
        WHO: The helper's get_session_settings route.
        WHEN: Whenever the desktop opens a session or refreshes its chips.

        Args:
            session_id (str): Canonical session id.

        Returns:
            SessionSettingsViewDAO: The view for the session's current state.

        Raises:
            DesktopRequestError: ``invalid_request`` for a non-canonical id;
                ``session_not_found`` when the session has no session.json;
                ``history_unavailable`` when it cannot be read.
        """
        metadata: SessionHistoryMetadataDAO = await self._read_metadata(session_id=session_id)
        is_live: bool = await self._finder.find_live_session(session_id=session_id) is not None
        recorded: Optional[SessionSettingsDAO] = (
            await self._gateway.latest_session_settings(session_id=UUID(session_id)) if is_live else None
        )
        if recorded is not None:
            return SessionSettingsViewDAO(
                model_name=recorded.model_name,
                reasoning_level=recorded.reasoning_level,
                source="live",
                can_change=True,
            )
        return SessionSettingsViewDAO(
            model_name=metadata.model_name, reasoning_level=None, source="saved", can_change=is_live
        )

    async def request_settings(
        self, *, session_id: str, client_request_id: UUID, change: SessionSettingsChangeDAO
    ) -> SettingsReceiptDAO:
        """Queue one settings request for a live session, once per client_request_id, and return its receipt.

        WHAT: First answers a retry: a row already stored under the id returns its receipt when
            it is the same request, else ``idempotency_conflict``. Idempotency comes before the
            other guards (the DesktopPromptSender rule), so a retry after the session stopped or
            the provider signed out still returns the original receipt. A new id then passes, in
            order: the session is live, the model is signed in, the level fits the model; then
            the row is queued. The checks only fail fast; the owner's session methods still decide.
            When only the level changes, the model it must fit is the latest settings record's.
            With no record the model is unknown, so the request is refused as
            ``reasoning_unsupported`` ("Choose a model first").
        WHO: The helper's request_session_settings route.
        WHEN: Each time the user picks a model or level, and again on each retry of the same id.

        Args:
            session_id (str): Recipient session id.
            client_request_id (UUID): Renderer id of the request; becomes the channel row id.
            change (SessionSettingsChangeDAO): The model and/or level to switch to.

        Returns:
            SettingsReceiptDAO: The receipt of the stored request.

        Raises:
            DesktopRequestError: ``session_unavailable``, ``model_unavailable``,
                ``reasoning_unsupported`` or ``idempotency_conflict``, as described above.
        """
        recipient_id: UUID = channel_participant_id_for_session(session_id=session_id)
        existing_row: Optional[ChannelMessageDAO] = await self._gateway.find_message(
            message_id=client_request_id
        )
        if existing_row is not None:
            self._ensure_same_request(request=existing_row, recipient_id=recipient_id, change=change)
            return await self._build_receipt(request=existing_row)
        await self._ensure_session_live(session_id=session_id)
        target_model: Optional[ModelOptionDAO] = await self._ensure_target_model(
            session_id=session_id, change=change
        )
        self._ensure_level_supported(change=change, target_model=target_model)
        queued_row: ChannelMessageDAO = await self._queue_request(
            client_request_id=client_request_id, recipient_id=recipient_id, change=change
        )
        self._ensure_same_request(request=queued_row, recipient_id=recipient_id, change=change)
        return await self._build_receipt(request=queued_row)

    async def get_settings_receipt(self, *, client_request_id: UUID) -> SettingsReceiptDAO:
        """Return the receipt of a settings request this desktop sent.

        Args:
            client_request_id (UUID): Id of a settings request this desktop sent.

        Returns:
            SettingsReceiptDAO: The receipt derived from the row's current state.

        Raises:
            DesktopRequestError: ``settings_request_not_found`` when no such request was sent from
                this desktop; a prompt row or another sender's row looks the same as a missing one.
        """
        request: Optional[ChannelMessageDAO] = await self._gateway.find_message(message_id=client_request_id)
        is_desktop_settings_request: bool = (
            request is not None
            and request.message_type == _CONFIGURE_MESSAGE_TYPE
            and request.sender_id == self._desktop_user.id
        )
        if request is None or not is_desktop_settings_request:
            raise DesktopRequestError(
                code="settings_request_not_found",
                message="No settings request with that id was sent from this desktop.",
            )
        return await self._build_receipt(request=request)

    async def _read_metadata(self, *, session_id: str) -> SessionHistoryMetadataDAO:
        """Read session.json, naming each failure with a wire error code.

        Args:
            session_id (str): Requested session id.

        Returns:
            SessionHistoryMetadataDAO: The saved metadata.

        Raises:
            DesktopRequestError: ``invalid_request``, ``session_not_found`` or ``history_unavailable``.
        """
        if not is_canonical_session_id(session_id=session_id):
            raise DesktopRequestError(code="invalid_request", message="session_id must be a canonical UUID.")
        try:
            return await self._history_store.read_metadata(session_id=session_id)
        except FileNotFoundError as error:
            raise DesktopRequestError(code="session_not_found", message="No session has that id.") from error
        except (OSError, ValueError) as error:
            raise DesktopRequestError(
                code="history_unavailable", message="The session's metadata cannot be read."
            ) from error

    async def _ensure_session_live(self, *, session_id: str) -> None:
        """Raise session_unavailable unless the session is live now.

        Args:
            session_id (str): Recipient session id.

        Raises:
            DesktopRequestError: ``session_unavailable`` when the id is not canonical or the finder reports no live session.
        """
        live_summary: Optional[LocalSessionSummaryDAO] = (
            await self._finder.find_live_session(session_id=session_id)
            if is_canonical_session_id(session_id=session_id)
            else None
        )
        if live_summary is None:
            raise _session_unavailable()

    async def _ensure_target_model(
        self, *, session_id: str, change: SessionSettingsChangeDAO
    ) -> Optional[ModelOptionDAO]:
        """Return the model a level must fit, checking that a requested model is signed in.

        Args:
            session_id (str): Recipient session id.
            change (SessionSettingsChangeDAO): The requested change.

        Returns:
            Optional[ModelOptionDAO]: The requested model; for a level-only change the session's
                current model; None when the change names no level to check and no model to find.

        Raises:
            DesktopRequestError: ``model_unavailable`` when the requested model is not signed in;
                ``reasoning_unsupported`` when only a level is requested and no record names the
                current model.
        """
        if change.model_name is not None:
            requested_model: Optional[ModelOptionDAO] = self._catalog.find_model(model_name=change.model_name)
            if requested_model is None:
                raise DesktopRequestError(
                    code="model_unavailable",
                    message="That model is not available. Sign in to its provider first.",
                )
            return requested_model
        recorded: Optional[SessionSettingsDAO] = await self._gateway.latest_session_settings(
            session_id=UUID(session_id)
        )
        if recorded is None:
            raise DesktopRequestError(
                code="reasoning_unsupported",
                message="Choose a model first; this session has not reported its model yet.",
            )
        return self._catalog.find_model(model_name=recorded.model_name)

    @staticmethod
    def _ensure_level_supported(
        *, change: SessionSettingsChangeDAO, target_model: Optional[ModelOptionDAO]
    ) -> None:
        """Raise reasoning_unsupported when the requested level is not one the target model supports.

        A current model that is no longer signed in (``target_model`` None) cannot be checked here;
        the owner's session decides.

        Args:
            change (SessionSettingsChangeDAO): The requested change.
            target_model (Optional[ModelOptionDAO]): The model the level must fit.

        Raises:
            DesktopRequestError: ``reasoning_unsupported`` when the level is not in the model's levels.
        """
        if change.reasoning_level is None or target_model is None:
            return
        if change.reasoning_level not in target_model.reasoning_levels:
            raise DesktopRequestError(
                code="reasoning_unsupported",
                message=f"{target_model.display_name} does not support that reasoning level.",
            )

    async def _queue_request(
        self, *, client_request_id: UUID, recipient_id: UUID, change: SessionSettingsChangeDAO
    ) -> ChannelMessageDAO:
        """Insert the request row; a recipient that closed after the liveness check is unavailable.

        Args:
            client_request_id (UUID): Id of the new row.
            recipient_id (UUID): The session's agent participant id.
            change (SessionSettingsChangeDAO): The requested change.

        Returns:
            ChannelMessageDAO: The stored row (the existing one when a concurrent send won the race).

        Raises:
            DesktopRequestError: ``session_unavailable`` when the recipient is closed or unknown.
        """
        try:
            return await self._gateway.send(
                new=change.to_new_message(
                    request_id=client_request_id,
                    sender_id=self._desktop_user.id,
                    recipient_id=recipient_id,
                    channel_id=self._desktop_channel.id,
                )
            )
        except (RecipientClosedError, UnknownParticipantError) as error:
            raise _session_unavailable() from error

    def _ensure_same_request(
        self, *, request: ChannelMessageDAO, recipient_id: UUID, change: SessionSettingsChangeDAO
    ) -> None:
        """Raise idempotency_conflict unless the row is this desktop's request to this recipient with this change.

        Args:
            request (ChannelMessageDAO): The stored row under the client request id.
            recipient_id (UUID): The session's agent participant id the caller asked for.
            change (SessionSettingsChangeDAO): The change the caller asked for.

        Raises:
            DesktopRequestError: ``idempotency_conflict`` when the type, sender, recipient or change differs.
        """
        is_same_request: bool = (
            request.message_type == _CONFIGURE_MESSAGE_TYPE
            and request.sender_id == self._desktop_user.id
            and request.recipient_id == recipient_id
            and SessionSettingsChangeDAO.from_message(message=request) == change
        )
        if not is_same_request:
            raise DesktopRequestError(
                code="idempotency_conflict",
                message="This request id was already used for a different settings request.",
            )

    async def _build_receipt(self, *, request: ChannelMessageDAO) -> SettingsReceiptDAO:
        """Look up the request's refusal reply and build its receipt.

        Args:
            request (ChannelMessageDAO): The ``configure`` row.

        Returns:
            SettingsReceiptDAO: The receipt for the row's current state.
        """
        refusal: Optional[ChannelMessageDAO] = await self._gateway.find_message(
            message_id=ReplyWriter.reply_id_for(request_id=request.id)
        )
        return SettingsReceiptDAO.from_row(request=request, refusal=refusal)


def _session_unavailable() -> DesktopRequestError:
    """Build the error for a session that cannot take a settings request right now.

    Returns:
        DesktopRequestError: ``session_unavailable`` with a UI-safe message.
    """
    return DesktopRequestError(
        code="session_unavailable",
        message="This session is not running, so its settings cannot be changed.",
    )
