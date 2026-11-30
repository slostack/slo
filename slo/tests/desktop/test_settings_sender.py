"""Domain tests for DesktopSettingsSender (113.a.2.5 §4.4 and §5.7, acceptance A5 and A13).

Real ``channels.db``, real lease files, a real ``session.json`` and credentials from the real
environment variables, all through the conftest fixtures. The sender is composed as the helper
composes it; nothing is patched. Owner-side effects (apply, refuse) are produced by the real gateway methods.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from src.agents.model_catalog.dao import CANONICAL_REASONING_LEVEL_ORDER, ReasoningLevel
from src.agents.slo_agent.channel_delivery.poller import channel_participant_id_for_session
from src.agents.slo_agent.channel_delivery.reply_writer import ReplyWriter
from src.agents.slo_agent.history.filesystem_store import FilesystemSessionHistoryStore
from src.agents.slo_agent.sessions.ownership import SessionOwnershipLeaseStore
from src.channels.dao import (
    ChannelMessageDAO,
    NewMessageDAO,
    ParticipantDAO,
    SessionSettingsChangeDAO,
    SessionSettingsDAO,
)
from src.channels.gateway import ChannelGateway
from src.desktop.protocol import DesktopRequestError
from src.desktop.sessions.finder import LiveSessionFinder
from src.desktop.settings.catalog import DesktopModelCatalog
from src.desktop.settings.dao import ModelOptionDAO, SessionSettingsViewDAO, SettingsReceiptDAO
from src.desktop.settings.sender import DesktopSettingsSender
from tests.desktop.conftest import (
    HELPER_ARGV,
    JsonFrame,
    build_session_finder,
    desktop_helper_process,
    open_agent_participant,
    open_live_signals,
    register_session_metadata,
)

DESKTOP_HOST_NAME: str = "test-host"
DESKTOP_OS_USER: str = "sid"
SAVED_MODEL_NAME: str = "model-x"
"""The model ``register_session_metadata`` writes into session.json."""


@pytest.fixture(autouse=True)
def only_anthropic_signed_in(monkeypatch: pytest.MonkeyPatch) -> None:
    """Sign in one provider through the real environment the credential resolver reads.

    Args:
        monkeypatch (pytest.MonkeyPatch): Restores the environment after the test.
    """
    for name in ("OPENAI_API_KEY", "OPENROUTER_API_KEY", "KIMI_FOR_CODING_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(name="ANTHROPIC_API_KEY", value="sk-ant-test-key")


@pytest.fixture
def live_session_finder(
    session_history_store: FilesystemSessionHistoryStore,
    lease_store: SessionOwnershipLeaseStore,
    channel_gateway: ChannelGateway,
) -> LiveSessionFinder:
    """Return the real finder over the test's stores.

    Args:
        session_history_store (FilesystemSessionHistoryStore): Real history store.
        lease_store (SessionOwnershipLeaseStore): Real lease store.
        channel_gateway (ChannelGateway): Open gateway.

    Returns:
        LiveSessionFinder: The real finder.
    """
    return build_session_finder(
        history_store=session_history_store, lease_store=lease_store, gateway=channel_gateway
    )


@pytest.fixture
async def settings_sender(
    channel_gateway: ChannelGateway,
    live_session_finder: LiveSessionFinder,
    session_history_store: FilesystemSessionHistoryStore,
) -> AsyncIterator[DesktopSettingsSender]:
    """Create the real sender for this machine.

    Args:
        channel_gateway (ChannelGateway): Open gateway.
        live_session_finder (LiveSessionFinder): Real finder.
        session_history_store (FilesystemSessionHistoryStore): Real history store.

    Yields:
        DesktopSettingsSender: The sender registered for the test desktop identity.
    """
    yield await DesktopSettingsSender.create(
        gateway=channel_gateway,
        finder=live_session_finder,
        history_store=session_history_store,
        catalog=DesktopModelCatalog(),
        host_name=DESKTOP_HOST_NAME,
        os_user=DESKTOP_OS_USER,
    )


@pytest.fixture
def project_dir(tmp_path: Path) -> Path:
    """Return an existing project directory for session metadata.

    Args:
        tmp_path (Path): Per-test directory.

    Returns:
        Path: The project directory.
    """
    workdir: Path = tmp_path / "project"
    workdir.mkdir()
    return workdir


@pytest.fixture
async def live_session_id(
    project_dir: Path,
    session_history_store: FilesystemSessionHistoryStore,
    lease_store: SessionOwnershipLeaseStore,
    channel_gateway: ChannelGateway,
) -> str:
    """Return a session that looks like a running TUI: metadata, a lease and a fresh participant.

    Args:
        project_dir (Path): Project directory.
        session_history_store (FilesystemSessionHistoryStore): Real history store.
        lease_store (SessionOwnershipLeaseStore): Real lease store.
        channel_gateway (ChannelGateway): Open gateway.

    Returns:
        str: The canonical session id.
    """
    session_id: str = str(uuid4())
    await register_session_metadata(
        history_store=session_history_store, session_id=session_id, workdir=project_dir
    )
    await open_live_signals(lease_store=lease_store, gateway=channel_gateway, session_id=session_id)
    return session_id


def _models() -> list[ModelOptionDAO]:
    """Return the signed-in models of this test's environment.

    Returns:
        list[ModelOptionDAO]: The catalog's signed-in models.
    """
    return DesktopModelCatalog().list_models().models


def _model_with_levels() -> ModelOptionDAO:
    """Return a signed-in model that supports at least two levels and not every canonical level.

    Returns:
        ModelOptionDAO: A model that can both accept and refuse a level.
    """
    return next(
        option
        for option in _models()
        if len(option.reasoning_levels) >= 2
        and set(option.reasoning_levels) != set(CANONICAL_REASONING_LEVEL_ORDER)
    )


def _unsupported_level_of(*, model: ModelOptionDAO) -> ReasoningLevel:
    """Return a canonical level the model does not support.

    Args:
        model (ModelOptionDAO): The model.

    Returns:
        ReasoningLevel: A level outside the model's levels.
    """
    return next(level for level in CANONICAL_REASONING_LEVEL_ORDER if level not in model.reasoning_levels)


async def _record_settings(
    *, gateway: ChannelGateway, session_id: str, model_name: str, level: ReasoningLevel
) -> None:
    """Write a settings record as the session owner's applier does.

    Args:
        gateway (ChannelGateway): Open gateway.
        session_id (str): Session the record describes.
        model_name (str): Model in force.
        level (ReasoningLevel): Level in force.
    """
    await gateway.record_session_settings(
        session_id=channel_participant_id_for_session(session_id=session_id),
        settings=SessionSettingsDAO(model_name=model_name, reasoning_level=level),
    )


class TestGetSessionSettings:
    """The four rows of §4.4."""

    async def test_get_session_settings_by_state(
        self,
        settings_sender: DesktopSettingsSender,
        live_session_id: str,
        channel_gateway: ChannelGateway,
        project_dir: Path,
        session_history_store: FilesystemSessionHistoryStore,
    ) -> None:
        """WHEN the session is live with a record, live without, headless, stopped or unknown THEN each gets its §4.4 row."""
        model: ModelOptionDAO = _model_with_levels()
        level: ReasoningLevel = model.reasoning_levels[0]

        live_without_record: SessionSettingsViewDAO = await settings_sender.get_session_settings(
            session_id=live_session_id
        )
        await _record_settings(
            gateway=channel_gateway, session_id=live_session_id, model_name=model.model_name, level=level
        )
        live_with_record: SessionSettingsViewDAO = await settings_sender.get_session_settings(
            session_id=live_session_id
        )
        headless_id: str = str(uuid4())
        await register_session_metadata(
            history_store=session_history_store, session_id=headless_id, workdir=project_dir
        )
        await open_agent_participant(gateway=channel_gateway, session_id=headless_id)
        headless: SessionSettingsViewDAO = await settings_sender.get_session_settings(session_id=headless_id)
        stopped_id: str = str(uuid4())
        await register_session_metadata(
            history_store=session_history_store, session_id=stopped_id, workdir=project_dir
        )
        stopped: SessionSettingsViewDAO = await settings_sender.get_session_settings(session_id=stopped_id)

        assert live_with_record == SessionSettingsViewDAO(
            model_name=model.model_name, reasoning_level=level, source="live", can_change=True
        )
        assert live_without_record == SessionSettingsViewDAO(
            model_name=SAVED_MODEL_NAME, reasoning_level=None, source="saved", can_change=True
        )
        for view in (headless, stopped):
            assert view == SessionSettingsViewDAO(
                model_name=SAVED_MODEL_NAME, reasoning_level=None, source="saved", can_change=False
            )
        with pytest.raises(DesktopRequestError) as unknown:
            await settings_sender.get_session_settings(session_id=str(uuid4()))
        assert unknown.value.error.code == "session_not_found"

    async def test_a_stopped_session_ignores_an_old_record(
        self,
        settings_sender: DesktopSettingsSender,
        channel_gateway: ChannelGateway,
        project_dir: Path,
        session_history_store: FilesystemSessionHistoryStore,
    ) -> None:
        """WHEN a stopped session still has a record from its last run THEN the saved model answers, not the record."""
        stopped_id: str = str(uuid4())
        await register_session_metadata(
            history_store=session_history_store, session_id=stopped_id, workdir=project_dir
        )
        model: ModelOptionDAO = _model_with_levels()
        await open_agent_participant(gateway=channel_gateway, session_id=stopped_id)
        await _record_settings(
            gateway=channel_gateway,
            session_id=stopped_id,
            model_name=model.model_name,
            level=model.reasoning_levels[0],
        )
        await channel_gateway.close_agent(session_id=UUID(stopped_id), reason="session_closed")

        view: SessionSettingsViewDAO = await settings_sender.get_session_settings(session_id=stopped_id)

        assert view.source == "saved"
        assert view.model_name == SAVED_MODEL_NAME
        assert view.can_change is False


class TestRequestSettings:
    """Guards and admission of a settings request (§5.7)."""

    async def test_request_guards(
        self,
        settings_sender: DesktopSettingsSender,
        live_session_id: str,
        channel_gateway: ChannelGateway,
        project_dir: Path,
        session_history_store: FilesystemSessionHistoryStore,
    ) -> None:
        """WHEN an id repeats, differs, or the session, model or level is wrong THEN each gets its error or receipt."""
        model: ModelOptionDAO = _model_with_levels()
        request_id: UUID = uuid4()
        change: SessionSettingsChangeDAO = SessionSettingsChangeDAO(
            model_name=model.model_name, reasoning_level=model.reasoning_levels[0]
        )

        first: SettingsReceiptDAO = await settings_sender.request_settings(
            session_id=live_session_id, client_request_id=request_id, change=change
        )
        again: SettingsReceiptDAO = await settings_sender.request_settings(
            session_id=live_session_id, client_request_id=request_id, change=change
        )
        rows: list[ChannelMessageDAO] = await channel_gateway.list_conversation_messages(
            agent_session_id=UUID(live_session_id)
        )
        stopped_id: str = str(uuid4())
        await register_session_metadata(
            history_store=session_history_store, session_id=stopped_id, workdir=project_dir
        )

        assert first == SettingsReceiptDAO(
            client_request_id=request_id, session_id=live_session_id, state="pending", outcome_message=None
        )
        assert again == first
        assert [row.id for row in rows if row.message_type == "configure"] == [request_id]
        await self._expect_error(
            code="idempotency_conflict",
            awaitable=settings_sender.request_settings(
                session_id=live_session_id,
                client_request_id=request_id,
                change=SessionSettingsChangeDAO(model_name=model.model_name),
            ),
        )
        await self._expect_error(
            code="session_unavailable",
            awaitable=settings_sender.request_settings(
                session_id=stopped_id, client_request_id=uuid4(), change=change
            ),
        )
        await self._expect_error(
            code="session_unavailable",
            awaitable=settings_sender.request_settings(
                session_id=str(uuid4()), client_request_id=uuid4(), change=change
            ),
        )
        await self._expect_error(
            code="model_unavailable",
            awaitable=settings_sender.request_settings(
                session_id=live_session_id,
                client_request_id=uuid4(),
                change=SessionSettingsChangeDAO(model_name="gpt-5.4"),
            ),
        )
        await self._expect_error(
            code="reasoning_unsupported",
            awaitable=settings_sender.request_settings(
                session_id=live_session_id,
                client_request_id=uuid4(),
                change=SessionSettingsChangeDAO(
                    model_name=model.model_name, reasoning_level=_unsupported_level_of(model=model)
                ),
            ),
        )

    async def test_level_only_is_checked_against_the_recorded_model(
        self,
        settings_sender: DesktopSettingsSender,
        live_session_id: str,
        channel_gateway: ChannelGateway,
    ) -> None:
        """WHEN only a level is requested THEN it must fit the latest record's model; with no record it is refused."""
        model: ModelOptionDAO = _model_with_levels()
        supported: ReasoningLevel = model.reasoning_levels[0]

        await self._expect_error(
            code="reasoning_unsupported",
            awaitable=settings_sender.request_settings(
                session_id=live_session_id,
                client_request_id=uuid4(),
                change=SessionSettingsChangeDAO(reasoning_level=supported),
            ),
        )
        await _record_settings(
            gateway=channel_gateway, session_id=live_session_id, model_name=model.model_name, level=supported
        )
        await self._expect_error(
            code="reasoning_unsupported",
            awaitable=settings_sender.request_settings(
                session_id=live_session_id,
                client_request_id=uuid4(),
                change=SessionSettingsChangeDAO(reasoning_level=_unsupported_level_of(model=model)),
            ),
        )
        accepted: SettingsReceiptDAO = await settings_sender.request_settings(
            session_id=live_session_id,
            client_request_id=uuid4(),
            change=SessionSettingsChangeDAO(reasoning_level=supported),
        )

        assert accepted.state == "pending"

    async def test_retry_after_the_session_stopped_returns_the_original_receipt(
        self,
        settings_sender: DesktopSettingsSender,
        live_session_id: str,
        channel_gateway: ChannelGateway,
        lease_store: SessionOwnershipLeaseStore,
    ) -> None:
        """WHEN a sent request is retried after its session stopped THEN its receipt answers, not session_unavailable."""
        model: ModelOptionDAO = _model_with_levels()
        request_id: UUID = uuid4()
        change: SessionSettingsChangeDAO = SessionSettingsChangeDAO(model_name=model.model_name)
        await settings_sender.request_settings(
            session_id=live_session_id, client_request_id=request_id, change=change
        )
        await channel_gateway.close_agent(session_id=UUID(live_session_id), reason="session_closed")
        await lease_store.release(
            session_id=live_session_id, owner_id=SessionOwnershipLeaseStore.default_owner_id()
        )

        retried: SettingsReceiptDAO = await settings_sender.request_settings(
            session_id=live_session_id, client_request_id=request_id, change=change
        )

        assert retried == SettingsReceiptDAO(
            client_request_id=request_id, session_id=live_session_id, state="cancelled", outcome_message=None
        )

    async def test_recipient_closed_after_the_check_is_unavailable(
        self,
        settings_sender: DesktopSettingsSender,
        live_session_id: str,
        channel_gateway: ChannelGateway,
    ) -> None:
        """WHEN the session's participant closes THEN the request is session_unavailable and no row is stored."""
        model: ModelOptionDAO = _model_with_levels()
        await channel_gateway.close_agent(session_id=UUID(live_session_id), reason="session_closed")
        request_id: UUID = uuid4()

        await self._expect_error(
            code="session_unavailable",
            awaitable=settings_sender.request_settings(
                session_id=live_session_id,
                client_request_id=request_id,
                change=SessionSettingsChangeDAO(model_name=model.model_name),
            ),
        )

        assert await channel_gateway.find_message(message_id=request_id) is None

    @staticmethod
    async def _expect_error(*, code: str, awaitable: object) -> None:
        """Await a request that must fail with one wire error code.

        Args:
            code (str): The expected error code.
            awaitable (object): The sender call to await.
        """
        with pytest.raises(DesktopRequestError) as raised:
            await awaitable  # type: ignore[misc]
        assert raised.value.error.code == code


class TestSettingsReceipt:
    """Receipt state for each outcome of a request (§5.3, §5.7)."""

    async def test_receipts_follow_the_row(
        self,
        settings_sender: DesktopSettingsSender,
        live_session_id: str,
        channel_gateway: ChannelGateway,
    ) -> None:
        """WHEN a request is pending, applied, refused, superseded or cancelled THEN its receipt says so."""
        model: ModelOptionDAO = _model_with_levels()
        applied_id, refused_id, superseded_id, cancelled_id, latest_id = (uuid4() for _ in range(5))

        async def request(*, request_id: UUID) -> SettingsReceiptDAO:
            return await settings_sender.request_settings(
                session_id=live_session_id,
                client_request_id=request_id,
                change=SessionSettingsChangeDAO(model_name=model.model_name),
            )

        await request(request_id=applied_id)
        await channel_gateway.apply_settings_request(
            request_id=applied_id,
            settings=SessionSettingsDAO(
                model_name=model.model_name, reasoning_level=model.reasoning_levels[0]
            ),
        )
        refused_request: SettingsReceiptDAO = await request(request_id=refused_id)
        row: ChannelMessageDAO | None = await channel_gateway.find_message(message_id=refused_id)
        assert row is not None
        await channel_gateway.refuse_settings_request(
            request_id=refused_id,
            refusal=ReplyWriter.refusal_for(request=row, outcome_message="No credentials for that model."),
        )
        await request(request_id=superseded_id)
        await request(request_id=latest_id)
        await request(request_id=cancelled_id)
        await channel_gateway.cancel(message_id=cancelled_id, reason="session_closed")

        receipts: dict[str, SettingsReceiptDAO] = {
            name: await settings_sender.get_settings_receipt(client_request_id=request_id)
            for name, request_id in {
                "applied": applied_id,
                "refused": refused_id,
                "superseded": superseded_id,
                "cancelled": cancelled_id,
                "latest": latest_id,
            }.items()
        }

        assert refused_request.state == "pending"
        assert receipts["applied"].state == "applied"
        assert receipts["refused"] == SettingsReceiptDAO(
            client_request_id=refused_id,
            session_id=live_session_id,
            state="refused",
            outcome_message="No credentials for that model.",
        )
        assert receipts["superseded"].state == "superseded"
        assert receipts["cancelled"].state == "cancelled"
        assert receipts["latest"].state == "superseded", "the cancelled_id request superseded it"
        assert all(
            receipts[name].outcome_message is None
            for name in ("applied", "superseded", "cancelled", "latest")
        )

    async def test_unknown_or_foreign_id_is_not_found(
        self,
        settings_sender: DesktopSettingsSender,
        live_session_id: str,
        channel_gateway: ChannelGateway,
    ) -> None:
        """WHEN the id is unknown or names a row that is not a settings request THEN settings_request_not_found."""
        prompt_id: UUID = uuid4()
        channel_id: UUID = ChannelGateway.stable_channel_id(
            kind="desktop", name=f"desktop@{DESKTOP_HOST_NAME}"
        )
        user: ParticipantDAO = (await channel_gateway.channel_users(channel_id=channel_id))[0]
        await channel_gateway.send(
            new=NewMessageDAO(
                id=prompt_id,
                sender_id=user.id,
                recipient_id=channel_participant_id_for_session(session_id=live_session_id),
                message_contents="hello",
                message_type="prompt",
                channel_id=user.channel_id,
                force=False,
            )
        )

        for unknown_id in (uuid4(), prompt_id):
            with pytest.raises(DesktopRequestError) as raised:
                await settings_sender.get_settings_receipt(client_request_id=unknown_id)
            assert raised.value.error.code == "settings_request_not_found"


class TestHelperDispatch:
    """The four operations through the real ``slo desktop-helper`` stdio entry."""

    async def test_settings_operations_cross_the_wire(
        self,
        live_session_id: str,
        tmp_path: Path,
    ) -> None:
        """WHEN the helper is asked to list models, read, request and receipt THEN each answers its JSON shape."""
        request_id: str = str(uuid4())

        async with desktop_helper_process(argv=HELPER_ARGV, stderr_path=tmp_path / "helper.stderr") as helper:
            listed: JsonFrame = await helper.request(operation="list_models")
            model: JsonFrame = next(
                option for option in listed["payload"]["models"] if len(option["reasoning_levels"]) >= 2
            )
            viewed: JsonFrame = await helper.request(
                operation="get_session_settings", payload={"session_id": live_session_id}
            )
            requested: JsonFrame = await helper.request(
                operation="request_session_settings",
                payload={
                    "session_id": live_session_id,
                    "client_request_id": request_id,
                    "model_name": model["model_name"],
                },
            )
            receipt: JsonFrame = await helper.request(
                operation="get_settings_receipt", payload={"client_request_id": request_id}
            )
            empty_change: JsonFrame = await helper.request(
                operation="request_session_settings",
                payload={"session_id": live_session_id, "client_request_id": str(uuid4())},
            )
            missing: JsonFrame = await helper.request(
                operation="get_settings_receipt", payload={"client_request_id": str(uuid4())}
            )

        assert set(model) == {
            "model_name",
            "display_name",
            "provider",
            "reasoning_levels",
            "default_reasoning_level",
        }
        assert viewed["payload"] == {
            "model_name": SAVED_MODEL_NAME,
            "reasoning_level": None,
            "source": "saved",
            "can_change": True,
        }
        expected_receipt: dict[str, object] = {
            "client_request_id": request_id,
            "session_id": live_session_id,
            "state": "pending",
            "outcome_message": None,
        }
        assert requested["payload"] == expected_receipt
        assert receipt["payload"] == expected_receipt
        assert empty_change["error"]["code"] == "invalid_request"
        assert missing["error"]["code"] == "settings_request_not_found"
