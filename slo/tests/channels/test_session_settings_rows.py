"""Storage-layer behavior for session settings rows (113.a.2.5 §5.2, §5.6, §7; acceptance A1-A3).

Real SQLite files under ``tmp_path``; no mocks.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError

from src.agents.slo_agent.channel_delivery.reply_writer import ReplyWriter
from src.channels.dao import (
    SETTINGS_COALESCE_KEY,
    ChannelMessageDAO,
    NewMessageDAO,
    ParticipantDAO,
    SessionSettingsChangeDAO,
    SessionSettingsDAO,
)
from src.channels.gateway import ChannelGateway
from src.channels.repository import ChannelRepository
from src.channels.schema import SCHEMA_V1, SCHEMA_V2, SCHEMA_V3

_OLD_STAMP: str = datetime(2000, 1, 1, tzinfo=timezone.utc).isoformat()
_SETTINGS: SessionSettingsDAO = SessionSettingsDAO(model_name="gpt-5.5", reasoning_level="high")


class _Scene:
    """One open gateway with a desktop user and an interactive agent session."""

    def __init__(
        self, *, gateway: ChannelGateway, user: ParticipantDAO, agent: ParticipantDAO, channel_id: UUID
    ) -> None:
        self.gateway: ChannelGateway = gateway
        self.user: ParticipantDAO = user
        self.agent: ParticipantDAO = agent
        self.channel_id: UUID = channel_id

    async def request(self, *, change: SessionSettingsChangeDAO) -> ChannelMessageDAO:
        """Send one settings request from the user to the agent."""
        return await self.gateway.send(
            new=change.to_new_message(
                request_id=uuid4(),
                sender_id=self.user.id,
                recipient_id=self.agent.id,
                channel_id=self.channel_id,
            )
        )


async def _scene(*, tmp_path: Path) -> _Scene:
    gateway: ChannelGateway = ChannelGateway(repository=ChannelRepository(db_path=tmp_path / "channels.db"))
    await gateway.open()
    channel = await gateway.register_channel(kind="desktop", name="desktop@testhost")
    user: ParticipantDAO = await gateway.register_user(channel_id=channel.id, name="tester (desktop)")
    agent: ParticipantDAO = await gateway.register_agent(
        session_id=uuid4(), name="slo abc12345", durable_inbox=True
    )
    return _Scene(gateway=gateway, user=user, agent=agent, channel_id=channel.id)


def _age_rows(*, db_path: Path, row_ids: list[UUID]) -> None:
    connection: sqlite3.Connection = sqlite3.connect(database=str(db_path))
    try:
        for row_id in row_ids:
            connection.execute("UPDATE messages SET created_at = ? WHERE id = ?", (_OLD_STAMP, str(row_id)))
        connection.commit()
    finally:
        connection.close()


def _messages_table_shape(*, connection: sqlite3.Connection) -> tuple[list, list, list, list]:
    """Return what defines ``messages`` apart from its CHECK: columns, foreign keys and indexes.

    Index DDL is whitespace-normalised; automatic (PRIMARY KEY / UNIQUE) indexes are
    compared by kind, since SQLite names them after the table they were created on.
    """
    columns: list = [tuple(row) for row in connection.execute("PRAGMA table_info(messages)")]
    foreign_keys: list = sorted(
        (row[2], row[3], row[4]) for row in connection.execute("PRAGMA foreign_key_list(messages)")
    )
    declared_indexes: list = sorted(
        " ".join(str(row[0]).split())
        for row in connection.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'index' AND tbl_name = 'messages' AND sql IS NOT NULL"
        )
    )
    index_kinds: list = sorted(
        (row[2], row[3], row[4]) for row in connection.execute("PRAGMA index_list(messages)")
    )
    return columns, foreign_keys, declared_indexes, index_kinds


class TestSettingsDaos:
    def test_change_with_no_field_is_rejected(self) -> None:
        """WHEN a change sets neither field THEN construction fails."""
        with pytest.raises(ValidationError):
            SessionSettingsChangeDAO()

    def test_change_row_carries_only_the_set_fields(self) -> None:
        """WHEN a model-only change becomes a row THEN it is a non-forced coalesced configure row."""
        new: NewMessageDAO = SessionSettingsChangeDAO(model_name="gpt-5.5").to_new_message(
            request_id=uuid4(), sender_id=uuid4(), recipient_id=uuid4(), channel_id=uuid4()
        )
        assert new.message_type == "configure"
        assert new.force is False
        assert new.coalesce_key == SETTINGS_COALESCE_KEY
        assert json.loads(new.message_contents) == {"model_name": "gpt-5.5"}


class TestSchemaV4:
    async def test_v4_rebuild_keeps_rows_and_allows_settings_rows(self, tmp_path: Path) -> None:
        """WHEN a V3 database with every old row type is opened THEN it is V4, intact, and takes settings rows."""
        db_path: Path = tmp_path / "channels.db"
        user_id, agent_id, channel_id = str(uuid4()), str(uuid4()), str(uuid4())
        connection: sqlite3.Connection = sqlite3.connect(database=str(db_path))
        connection.executescript(SCHEMA_V1)
        connection.executescript(SCHEMA_V2)
        connection.executescript(SCHEMA_V3)
        connection.execute("PRAGMA user_version = 3")
        stamp: str = datetime.now(timezone.utc).isoformat()
        connection.execute(
            "INSERT INTO channels VALUES (?, 'tui', 'tui@h', ?, ?)", (channel_id, stamp, stamp)
        )
        for participant_id, kind in ((user_id, "user"), (agent_id, "agent")):
            connection.execute(
                "INSERT INTO participants(id, kind, name, channel_id, external_ref, status, last_seen_at, "
                "created_at, durable_inbox) VALUES (?, ?, ?, ?, NULL, 'open', ?, ?, 1)",
                (participant_id, kind, kind, channel_id if kind == "user" else None, stamp, stamp),
            )
        row_ids: list[str] = []
        layout = [
            ("prompt", None, None),
            ("reply", 0, None),
            ("note", None, None),
            ("notice", None, "status"),
            ("notice", None, "status"),
        ]
        for index, (message_type, reply_to, coalesce_key) in enumerate(layout, start=1):
            row_id: str = str(uuid4())
            row_ids.append(row_id)
            connection.execute(
                "INSERT INTO messages(id, agent_session_id, sender_id, sender_name, recipient_id, "
                "recipient_name, sent_at, accepted_at, message_contents, created_at, message_index, "
                "message_type, in_reply_to_id, coalesce_key) "
                "VALUES (?, ?, ?, 'a', ?, 'b', ?, NULL, 'x', ?, ?, ?, ?, ?)",
                (
                    row_id,
                    agent_id,
                    user_id,
                    agent_id,
                    stamp,
                    stamp,
                    index,
                    message_type,
                    row_ids[reply_to] if reply_to is not None else None,
                    coalesce_key,
                ),
            )
        connection.commit()
        connection.close()

        repository: ChannelRepository = ChannelRepository(db_path=db_path)
        await repository.open()
        gateway: ChannelGateway = ChannelGateway(repository=repository)
        try:
            assert await repository.user_version() == 4
            assert {"inbound_pending", "outbound_pending", "conversation", "coalesce_pending"} <= (
                await repository.index_names()
            )
            rows: list[ChannelMessageDAO] = await repository.list_conversation_messages(
                agent_session_id=UUID(agent_id)
            )
            assert [str(row.id) for row in rows] == row_ids
            assert rows[1].in_reply_to_id == UUID(row_ids[0])
            assert rows[4].coalesce_key == "status"

            recorded: ChannelMessageDAO = await gateway.record_session_settings(
                session_id=UUID(agent_id), settings=_SETTINGS
            )
            assert recorded.message_type == "configured"
            sent: ChannelMessageDAO = await gateway.send(
                new=SessionSettingsChangeDAO(model_name="x").to_new_message(
                    request_id=uuid4(),
                    sender_id=UUID(user_id),
                    recipient_id=UUID(agent_id),
                    channel_id=UUID(channel_id),
                )
            )
            assert sent.message_type == "configure"
        finally:
            await repository.close()

        reference: sqlite3.Connection = sqlite3.connect(database=":memory:")
        migrated: sqlite3.Connection = sqlite3.connect(database=str(db_path))
        try:
            for ddl in (SCHEMA_V1, SCHEMA_V2, SCHEMA_V3):
                reference.executescript(ddl)
            assert _messages_table_shape(connection=migrated) == _messages_table_shape(connection=reference)
            assert migrated.execute("PRAGMA foreign_key_check").fetchall() == []
        finally:
            reference.close()
            migrated.close()

    async def test_reopening_a_v4_database_keeps_its_rows(self, tmp_path: Path) -> None:
        """WHEN a V4 database is opened again THEN no migration runs and every row stays."""
        scene: _Scene = await _scene(tmp_path=tmp_path)
        await scene.gateway.record_session_settings(session_id=scene.agent.id, settings=_SETTINGS)
        request: ChannelMessageDAO = await scene.request(
            change=SessionSettingsChangeDAO(model_name="gpt-5.5")
        )
        await scene.gateway.close()

        reopened: ChannelGateway = ChannelGateway(
            repository=ChannelRepository(db_path=tmp_path / "channels.db")
        )
        await reopened.open()
        try:
            assert await reopened.repository.user_version() == 4
            assert await reopened.latest_session_settings(session_id=scene.agent.id) == _SETTINGS
            pending = await reopened.list_pending_inbound_messages(recipient_id=scene.agent.id)
            assert [row.id for row in pending] == [request.id]
        finally:
            await reopened.close()

    async def test_unknown_message_type_is_skipped(self, tmp_path: Path) -> None:
        """WHEN a stored row has a type this build does not know THEN lists skip it and find returns None."""
        scene: _Scene = await _scene(tmp_path=tmp_path)
        try:
            known: ChannelMessageDAO = await scene.gateway.send(
                new=NewMessageDAO(sender_id=scene.user.id, recipient_id=scene.agent.id, message_contents="hi")
            )
            unknown: ChannelMessageDAO = await scene.gateway.send(
                new=NewMessageDAO(sender_id=scene.user.id, recipient_id=scene.agent.id, message_contents="?")
            )
            connection: sqlite3.Connection = sqlite3.connect(database=str(tmp_path / "channels.db"))
            connection.execute("PRAGMA ignore_check_constraints = ON")
            connection.execute("UPDATE messages SET message_type = 'future' WHERE id = ?", (str(unknown.id),))
            connection.commit()
            connection.close()

            pending = await scene.gateway.list_pending_inbound_messages(recipient_id=scene.agent.id)
            assert [row.id for row in pending] == [known.id]
            assert await scene.gateway.find_message(message_id=unknown.id) is None
        finally:
            await scene.gateway.close()

    async def test_prune_keeps_latest_settings_record(self, tmp_path: Path) -> None:
        """WHEN prune runs on old rows THEN the newest configured row and its request stay; older ones go."""
        scene: _Scene = await _scene(tmp_path=tmp_path)
        gateway: ChannelGateway = scene.gateway
        first_request = await scene.request(change=SessionSettingsChangeDAO(model_name="a"))
        await gateway.apply_settings_request(request_id=first_request.id, settings=_SETTINGS)
        second_request = await scene.request(change=SessionSettingsChangeDAO(model_name="b"))
        await gateway.apply_settings_request(
            request_id=second_request.id,
            settings=SessionSettingsDAO(model_name="b", reasoning_level="low"),
        )
        records = [
            row
            for row in await gateway.list_conversation_messages(agent_session_id=scene.agent.id)
            if row.message_type == "configured"
        ]
        assert len(records) == 2
        await gateway.close()
        _age_rows(
            db_path=tmp_path / "channels.db",
            row_ids=[first_request.id, second_request.id, records[0].id, records[1].id],
        )

        repository: ChannelRepository = ChannelRepository(db_path=tmp_path / "channels.db")
        await repository.open()
        try:
            assert await repository.find_message(message_id=records[0].id) is None
            assert await repository.find_message(message_id=first_request.id) is None
            assert await repository.find_message(message_id=records[1].id) is not None
            assert await repository.find_message(message_id=second_request.id) is not None
        finally:
            await repository.close()


class TestSettingsGateway:
    async def test_record_and_latest_round_trip(self, tmp_path: Path) -> None:
        """WHEN two records are written THEN the latest one is the session's settings."""
        scene: _Scene = await _scene(tmp_path=tmp_path)
        try:
            assert await scene.gateway.latest_session_settings(session_id=scene.agent.id) is None
            record: ChannelMessageDAO = await scene.gateway.record_session_settings(
                session_id=scene.agent.id, settings=_SETTINGS
            )
            assert record.accepted_at is not None
            assert (record.sender_id, record.recipient_id) == (scene.agent.id, scene.agent.id)
            assert record.channel_id is None and record.in_reply_to_id is None
            newer: SessionSettingsDAO = SessionSettingsDAO(
                model_name="claude-opus-5-5", reasoning_level="low"
            )
            await scene.gateway.record_session_settings(session_id=scene.agent.id, settings=newer)
            assert await scene.gateway.latest_session_settings(session_id=scene.agent.id) == newer
        finally:
            await scene.gateway.close()

    async def test_apply_accepts_the_request_and_records_an_answer_once(self, tmp_path: Path) -> None:
        """WHEN a pending request is applied THEN it is accepted and a record answers it; a repeat is a no-op."""
        scene: _Scene = await _scene(tmp_path=tmp_path)
        try:
            request = await scene.request(change=SessionSettingsChangeDAO(model_name="gpt-5.5"))
            await scene.gateway.apply_settings_request(request_id=request.id, settings=_SETTINGS)
            await scene.gateway.apply_settings_request(request_id=request.id, settings=_SETTINGS)

            stored = await scene.gateway.find_message(message_id=request.id)
            assert stored is not None and stored.accepted_at is not None
            records = [
                row
                for row in await scene.gateway.list_conversation_messages(agent_session_id=scene.agent.id)
                if row.message_type == "configured"
            ]
            assert [row.in_reply_to_id for row in records] == [request.id]
            assert await scene.gateway.latest_session_settings(session_id=scene.agent.id) == _SETTINGS
        finally:
            await scene.gateway.close()

    async def test_refuse_cancels_and_replies_with_a_stable_id(self, tmp_path: Path) -> None:
        """WHEN a pending request is refused THEN it is cancelled 'refused' and one reply answers it."""
        scene: _Scene = await _scene(tmp_path=tmp_path)
        try:
            request = await scene.request(change=SessionSettingsChangeDAO(model_name="gpt-5.5"))
            refusal: NewMessageDAO = ReplyWriter.refusal_for(request=request, outcome_message="no credential")
            assert refusal.id == ReplyWriter.reply_id_for(request_id=request.id)
            assert refusal.sender_id == scene.agent.id and refusal.recipient_id == scene.user.id
            assert refusal.in_reply_to_id == request.id and refusal.channel_id == request.channel_id

            await scene.gateway.refuse_settings_request(request_id=request.id, refusal=refusal)
            await scene.gateway.refuse_settings_request(request_id=request.id, refusal=refusal)
            stored = await scene.gateway.find_message(message_id=request.id)
            assert stored is not None
            assert stored.cancelled_at is not None and stored.cancel_reason == "refused"
            reply = await scene.gateway.find_reply(message_id=request.id)
            assert reply is not None and reply.id == refusal.id
            assert reply.message_contents == "no credential"
            assert await scene.gateway.latest_session_settings(session_id=scene.agent.id) is None
        finally:
            await scene.gateway.close()

    async def test_settling_a_settled_request_is_a_no_op(self, tmp_path: Path) -> None:
        """WHEN the request is already cancelled or accepted THEN apply and refuse write nothing."""
        scene: _Scene = await _scene(tmp_path=tmp_path)
        try:
            cancelled = await scene.request(change=SessionSettingsChangeDAO(model_name="a"))
            assert await scene.gateway.cancel(message_id=cancelled.id, reason="operator") is True
            await scene.gateway.apply_settings_request(request_id=cancelled.id, settings=_SETTINGS)

            accepted = await scene.request(change=SessionSettingsChangeDAO(model_name="b"))
            await scene.gateway.accept(message_id=accepted.id)
            await scene.gateway.refuse_settings_request(
                request_id=accepted.id,
                refusal=ReplyWriter.refusal_for(request=accepted, outcome_message="late"),
            )

            rows = await scene.gateway.list_conversation_messages(agent_session_id=scene.agent.id)
            assert [row.message_type for row in rows] == ["configure", "configure"]
            assert await scene.gateway.latest_session_settings(session_id=scene.agent.id) is None
        finally:
            await scene.gateway.close()

    async def test_second_request_supersedes_the_first(self, tmp_path: Path) -> None:
        """WHEN the same sender sends a second configure THEN the first is cancelled 'superseded'."""
        scene: _Scene = await _scene(tmp_path=tmp_path)
        try:
            first = await scene.request(change=SessionSettingsChangeDAO(model_name="a"))
            second = await scene.request(change=SessionSettingsChangeDAO(reasoning_level="low"))
            stored_first = await scene.gateway.find_message(message_id=first.id)
            assert stored_first is not None and stored_first.cancel_reason == "superseded"
            pending = await scene.gateway.list_pending_inbound_messages(recipient_id=scene.agent.id)
            assert [row.id for row in pending] == [second.id]
        finally:
            await scene.gateway.close()
