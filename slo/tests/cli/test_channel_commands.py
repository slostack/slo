"""``slo channel agents / send / follow / run`` (108.5 §5 CLI table, X1 CLI half, X5 CLI).

Level: the real Typer app (``CliRunner``) → ``ChannelDispatch`` → real
``ChannelGateway`` on ``$SLO_HOME/channels/channels.db`` (the per-test
``SLO_HOME`` from the suite conftest). The agent side is a second process-like
actor: ``AgentResponder`` runs its own event loop and SQLite connection in a
thread and answers prompts with the real ``ReplyWriter``. The X5 CLI journey
runs ``python -m src.cli channel run`` as a real subprocess.
"""

from __future__ import annotations

import asyncio
import getpass
import json
import os
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Optional, TypeVar
from uuid import UUID, uuid4

import pytest
from typer.testing import CliRunner, Result

from src.agents.slo_agent.channel_delivery.reply_writer import ReplyWriter
from src.agents.slo_agent.history.dao import (
    HistoryEventKind,
    SessionHistoryEventDAO,
    SessionHistoryEventPayloadDAO,
)
from src.agents.slo_agent.history.filesystem_store import FilesystemSessionHistoryStore
from src.agents.slo_agent.channel_delivery.poller import channel_participant_id_for_session
from src.agents.slo_agent.channel_delivery.turn_runner import TurnOutcomeDAO
from src.channels.dao import ChannelMessageDAO, NewMessageDAO, ParticipantDAO
from src.channels.gateway import ChannelGateway
from src.channels.repository import ChannelRepository
from src.channels.errors import UnknownMessageError
from src.cli.channel_dispatch import ChannelDispatch
from src.cli.app import app
from tests.channel_responder import AgentResponder

_T = TypeVar("_T")
_REPO_ROOT: Path = Path(__file__).resolve().parents[2]


def _db(operation: Callable[[ChannelGateway], Awaitable[_T]]) -> _T:
    """Run one operation against the default queue on a fresh connection."""

    async def _run() -> _T:
        gateway: ChannelGateway = await ChannelGateway.default()
        try:
            return await operation(gateway)
        finally:
            await gateway.close()

    return asyncio.run(_run())


def _register_agent(*, name: str, session_id: Optional[UUID] = None) -> ParticipantDAO:
    return _db(lambda gateway: gateway.register_agent(session_id=session_id or uuid4(), name=name))


def _close_agent(*, agent_id: UUID) -> None:
    _db(lambda gateway: gateway.close_agent(session_id=agent_id, reason="recipient_closed"))


def _conversation(*, agent_id: UUID) -> list[ChannelMessageDAO]:
    return _db(lambda gateway: gateway.list_conversation_messages(agent_session_id=agent_id))


def _cli_users() -> list[ParticipantDAO]:
    """Read the shell user registered on this host's CLI channel, if any."""
    name = f"cli@{socket.gethostname()}"
    return _db(
        lambda gateway: gateway.channel_users(
            channel_id=ChannelGateway.stable_channel_id(kind="cli", name=name)
        )
    )


def _invoke(*args: str) -> Result:
    return CliRunner().invoke(app, ["channel", *args])


async def _append_turn(
    *,
    session_id: str,
    tmp_path: Path,
    turn_id: str,
    message_id: Optional[UUID],
    tool_name: Optional[str] = None,
    terminal: HistoryEventKind = "run_completed",
    steering_id: Optional[UUID] = None,
    unanchored_steering: bool = False,
    anchor_kind: HistoryEventKind = "user_message",
) -> None:
    """Write one complete turn using the real default history store."""
    store = FilesystemSessionHistoryStore()
    await store.ensure_session(session_id=session_id, workdir=tmp_path, model_name=None)
    entries: list[tuple[HistoryEventKind, dict[str, str]]] = [
        ("run_started", {}),
        (anchor_kind, {"channel_message_id": str(message_id)} if message_id else {}),
    ]
    if tool_name:
        entries.append(("tool_call", {}))
    if steering_id is not None or unanchored_steering:
        entries.append(("steering_message", {"channel_message_id": str(steering_id)} if steering_id else {}))
    if tool_name:
        entries.append(("tool_result", {}))
    entries.append((terminal, {}))
    for kind, metadata in entries:
        await store.append_event(
            event=SessionHistoryEventDAO(
                session_id=session_id,
                turn_id=turn_id,
                kind=kind,
                payload=SessionHistoryEventPayloadDAO(
                    metadata=metadata,
                    tool_name=tool_name if kind.startswith("tool_") else None,
                    tool_call_id="call" if kind.startswith("tool_") else None,
                    tool_input={"secret": "input"} if kind == "tool_call" else None,
                    tool_output="secret output" if kind == "tool_result" else None,
                ),
            )
        )


def _send_and_accept(*, agent_id: UUID, text: str, force: bool = False) -> UUID:
    """Accept one CLI prompt through the real queue without a responder."""
    args = ["send", "--json", "--to", str(agent_id)]
    if force:
        args.append("--force")
    result = _invoke(*args, text)
    assert result.exit_code == 0, result.output
    message_id = UUID(json.loads(result.stdout)["message"]["message_id"])
    assert _db(lambda gateway: gateway.accept(message_id=message_id)) is True
    return message_id


def _follow_views(*, agent_id: UUID) -> list[dict]:
    result = _invoke("follow", "--json", "--to", str(agent_id), "--history", "20")
    assert result.exit_code == 0, result.output
    lines = [json.loads(line) for line in result.stdout.splitlines()]
    assert lines[-1]["kind"] == "agent_closed"
    return [line["message"] for line in lines[:-1]]


class TestChannelJsonIntermediate:
    def test_send_wait_json_includes_the_anchored_turns_tools(self, tmp_path: Path) -> None:
        agent = _register_agent(name="observed")

        async def write(*, message: ChannelMessageDAO) -> None:
            await _append_turn(
                session_id=str(agent.id),
                tmp_path=tmp_path,
                turn_id="t1",
                message_id=message.id,
                tool_name="bash",
            )

        with AgentResponder(agent_id=agent.id, history_writer=write):
            result = _invoke(
                "send", "--json", "--to", str(agent.id), "--wait", "--timeout", "10", "private prompt"
            )
        assert result.exit_code == 0, result.output
        body = json.loads(result.stdout)
        intermediate = body["message"]["intermediate"]
        assert intermediate["availability"] == "available" and intermediate["reason"] is None
        assert [item["kind"] for item in intermediate["events"]] == ["tool_call", "tool_result"]
        assert [item["tool_name"] for item in intermediate["events"]] == ["bash", "bash"]
        assert body["reply"]["intermediate"] is None
        assert not any(
            key in json.dumps(intermediate)
            for key in ("tool_input", "tool_output", "tool_calls", "private prompt")
        )

    def test_follow_json_never_attributes_another_turns_tools(self, tmp_path: Path) -> None:
        agent_a = _register_agent(name="A")
        agent_b = _register_agent(name="B")
        p1 = _send_and_accept(agent_id=agent_a.id, text="P1")
        p2 = _send_and_accept(agent_id=agent_a.id, text="P2")
        p3 = _send_and_accept(agent_id=agent_a.id, text="P3")
        p4 = _send_and_accept(agent_id=agent_a.id, text="P4", force=True)
        q1 = _send_and_accept(agent_id=agent_b.id, text="Q1")
        peer = _register_agent(name="peer")
        note = _db(
            lambda gateway: gateway.send(
                new=NewMessageDAO(
                    sender_id=peer.id,
                    recipient_id=agent_a.id,
                    message_type="note",
                    message_contents="N1",
                )
            )
        )
        assert _db(lambda gateway: gateway.accept(message_id=note.id))
        asyncio.run(
            _append_turn(
                session_id=str(agent_a.id),
                tmp_path=tmp_path,
                turn_id="t1",
                message_id=p1,
                tool_name="read_file",
            )
        )
        asyncio.run(
            _append_turn(
                session_id=str(agent_a.id),
                tmp_path=tmp_path,
                turn_id="t2",
                message_id=p2,
                tool_name="bash",
                steering_id=note.id,
            )
        )
        asyncio.run(
            _append_turn(
                session_id=str(agent_a.id),
                tmp_path=tmp_path,
                turn_id="t3",
                message_id=p3,
                tool_name="grep",
                steering_id=p4,
            )
        )
        asyncio.run(
            _append_turn(
                session_id=str(agent_b.id), tmp_path=tmp_path, turn_id="u1", message_id=q1, tool_name="write"
            )
        )
        _close_agent(agent_id=agent_a.id)
        _close_agent(agent_id=agent_b.id)
        a = {row["message_id"]: row["intermediate"] for row in _follow_views(agent_id=agent_a.id)}
        b = {row["message_id"]: row["intermediate"] for row in _follow_views(agent_id=agent_b.id)}
        assert [item["tool_name"] for item in a[str(p1)]["events"]] == ["read_file", "read_file"]
        for prompt in (p2, p3):
            assert a[str(prompt)]["reason"] == "steering_turn_shared"
            assert a[str(prompt)]["anchor_kind"] == "user_message"
            assert a[str(prompt)]["events"] == []
        assert a[str(p4)]["reason"] == "steering_turn_shared"
        assert a[str(p4)]["anchor_kind"] == "steering_message"
        assert a[str(note.id)] is None
        assert [item["tool_name"] for item in b[str(q1)]["events"]] == ["write", "write"]

    def test_follow_json_marks_unprovable_prompts_unavailable(self, tmp_path: Path) -> None:
        agent_c = _db(
            lambda gateway: gateway.register_agent(
                session_id=uuid4(),
                name="commands",
                durable_inbox=True,
            )
        )
        agent_d = _register_agent(name="no-history")
        mapped = channel_participant_id_for_session(session_id="legacy-session")
        agent_e = _register_agent(name="mapped", session_id=mapped)
        r1 = _send_and_accept(agent_id=agent_c.id, text="command")
        r3 = _send_and_accept(agent_id=agent_d.id, text="missing")
        r4 = _send_and_accept(agent_id=agent_e.id, text="mapped")

        async def send_system(gateway: ChannelGateway) -> ChannelMessageDAO:
            channel = await gateway.register_channel(kind="scheduler", name="test-scheduler")
            system = await gateway.register_system(
                channel_id=channel.id,
                name="scheduler Test",
                external_ref="test",
            )
            return await gateway.send(
                new=NewMessageDAO(
                    sender_id=system.id,
                    recipient_id=agent_c.id,
                    message_type="prompt",
                    message_contents="pending",
                    channel_id=channel.id,
                )
            )

        r2 = _db(send_system)
        asyncio.run(
            _append_turn(
                session_id=str(agent_c.id),
                tmp_path=tmp_path,
                turn_id="t1",
                message_id=r1,
                anchor_kind="slash_command",
            )
        )
        asyncio.run(_append_turn(session_id="legacy-session", tmp_path=tmp_path, turn_id="t2", message_id=r4))
        for agent in (agent_c, agent_d, agent_e):
            _close_agent(agent_id=agent.id)
        pending = _db(lambda gateway: gateway.find_message(message_id=r2.id))
        assert pending is not None and pending.accepted_at is None and pending.cancelled_at is None
        c = {row["message_id"]: row["intermediate"] for row in _follow_views(agent_id=agent_c.id)}
        d = {row["message_id"]: row["intermediate"] for row in _follow_views(agent_id=agent_d.id)}
        e = {row["message_id"]: row["intermediate"] for row in _follow_views(agent_id=agent_e.id)}
        assert c[str(r1)]["reason"] == "slash_command" and c[str(r1)]["anchor_kind"] is None
        assert c[str(r2.id)]["reason"] == "not_accepted"
        assert d[str(r3)]["reason"] == "history_unavailable"
        assert e[str(r4)]["reason"] == "history_unavailable"
        assert all(value["events"] == [] for value in (c[str(r1)], c[str(r2.id)], d[str(r3)], e[str(r4)]))

    def test_failed_turn_retry_is_never_attributed(self, tmp_path: Path) -> None:
        agent = _register_agent(name="retry")
        p1 = _send_and_accept(agent_id=agent.id, text="first")
        p2 = _send_and_accept(agent_id=agent.id, text="second")
        asyncio.run(
            _append_turn(
                session_id=str(agent.id),
                tmp_path=tmp_path,
                turn_id="t1",
                message_id=p1,
                tool_name="bash",
                terminal="run_failed",
            )
        )
        asyncio.run(
            _append_turn(
                session_id=str(agent.id), tmp_path=tmp_path, turn_id="t2", message_id=None, tool_name="edit"
            )
        )
        asyncio.run(
            _append_turn(
                session_id=str(agent.id),
                tmp_path=tmp_path,
                turn_id="t3",
                message_id=p2,
                terminal="run_failed",
            )
        )
        asyncio.run(
            _append_turn(
                session_id=str(agent.id), tmp_path=tmp_path, turn_id="t4", message_id=None, tool_name="write"
            )
        )
        _close_agent(agent_id=agent.id)
        views = _follow_views(agent_id=agent.id)
        assert [row["intermediate"]["reason"] for row in views] == ["retry_link_unproven"] * 2
        assert all(row["intermediate"]["events"] == [] for row in views)

    def test_text_mode_ignores_history(self, tmp_path: Path) -> None:
        agent = _register_agent(name="text")

        async def write(*, message: ChannelMessageDAO) -> None:
            await _append_turn(
                session_id=str(agent.id),
                tmp_path=tmp_path,
                turn_id="t1",
                message_id=message.id,
                tool_name="bash",
            )

        with AgentResponder(agent_id=agent.id, history_writer=write):
            sent = _invoke("send", "--to", str(agent.id), "--wait", "--timeout", "10", "hi")
        _close_agent(agent_id=agent.id)
        followed = _invoke("follow", "--to", str(agent.id), "--history", "10")
        assert sent.exit_code == followed.exit_code == 0
        request, reply = _conversation(agent_id=agent.id)
        assert sent.stdout == (
            f"sent  {str(request.id)[:8]}  (queued, index {request.message_index})\n"
            f"reply {str(reply.id)[:8]}  {reply.message_contents}\n"
        )
        assert followed.stdout == "".join(
            f"#{row.message_index} {row.created_at.strftime('%H:%M:%S')} {row.sender_name} → "
            f"{row.recipient_name} [{row.message_type}] {row.message_contents}\n"
            for row in (request, reply)
        ) + "— text finished —\n"
        assert sent.stderr == followed.stderr == ""
        assert all(
            "intermediate" not in output and "{" not in output for output in (sent.stdout, followed.stdout)
        )


class TestChannelJson:
    def test_agents_json_lists_only_open_agents(self) -> None:
        live = _register_agent(name="live")
        closed = _register_agent(name="closed")
        _close_agent(agent_id=closed.id)
        result = _invoke("agents", "--json")
        assert result.exit_code == 0
        body = json.loads(result.stdout)
        assert body["schema_version"] == 1 and body["error"] is None
        assert [agent["session_id"] for agent in body["agents"]] == [str(live.id)]
        assert body["agents"][0]["last_seen_at"].endswith("Z")
        _close_agent(agent_id=live.id)
        assert json.loads(_invoke("agents", "--json").stdout)["agents"] == []

    def test_send_json_reports_the_committed_queued_row(self) -> None:
        agent = _register_agent(name="target")
        for forced in (False, True):
            args = ["send", "--json", "--to", str(agent.id)]
            if forced:
                args.append("--force")
            result = _invoke(*args, "hello")
            assert result.exit_code == 0, result.output
            body = json.loads(result.stdout)
            row = _conversation(agent_id=agent.id)[-1]
            assert body["status"] == "queued" and body["message"]["message_id"] == str(row.id)
            assert body["message"]["session_id"] == str(agent.id)
            assert (
                body["message"]["forced_at"] is not None if forced else body["message"]["forced_at"] is None
            )
            assert body["message"]["accepted_at"] is None
            assert body["reply"] is None and body["error"] is None
        assert len(_conversation(agent_id=agent.id)) == 2

    def test_send_json_distinguishes_reply_from_forced_acceptance(self) -> None:
        agent = _register_agent(name="target")
        with AgentResponder(agent_id=agent.id):
            replied = _invoke("send", "--json", "--to", str(agent.id), "--wait", "--timeout", "10", "one")
            accepted = _invoke(
                "send", "--json", "--to", str(agent.id), "--force", "--wait", "--timeout", "10", "two"
            )
        assert replied.exit_code == accepted.exit_code == 0
        answer = json.loads(replied.stdout)
        forced = json.loads(accepted.stdout)
        assert answer["status"] == "replied"
        assert answer["reply"]["in_reply_to_id"] == answer["message"]["message_id"]
        assert answer["reply"]["accepted_at"] is not None
        assert forced["status"] == "accepted" and forced["reply"] is None
        assert forced["message"]["accepted_at"] is not None
        assert [row.message_type for row in _conversation(agent_id=agent.id)] == ["prompt", "reply", "prompt"]

    def test_send_json_wait_failures_keep_the_saved_message(self) -> None:
        agent = _register_agent(name="silent")
        timed = _invoke("send", "--json", "--to", str(agent.id), "--wait", "--timeout", "0.5", "one")
        assert timed.exit_code == 124
        body = json.loads(timed.stdout)
        assert body["status"] == "timeout" and body["error"]["code"] == "timeout"
        assert body["message"]["message_id"] == str(_conversation(agent_id=agent.id)[0].id)
        closing = _register_agent(name="closing")
        with AgentResponder(agent_id=closing.id, close_instead=True):
            cancelled = _invoke("send", "--json", "--to", str(closing.id), "--wait", "--timeout", "10", "two")
        assert cancelled.exit_code == 3
        body = json.loads(cancelled.stdout)
        assert body["status"] == "cancelled" and body["message"]["cancel_reason"] == "recipient_closed"
        assert len(_conversation(agent_id=agent.id)) == len(_conversation(agent_id=closing.id)) == 1

    def test_send_json_guards_write_no_message(self) -> None:
        agent = _register_agent(name="target")
        usage = _invoke("send", "--json", "--to", str(agent.id), "--timeout", "1", "hello")
        assert usage.exit_code == 2 and usage.stdout == ""
        for prefix in ("ffffffff", "not-hex!"):
            result = _invoke("send", "--json", "--to", prefix, "hello")
            assert result.exit_code == 5 and json.loads(result.stdout)["error"]["code"] == "unknown_agent"
        _register_agent(name="a", session_id=UUID("abab0000-0000-4000-8000-000000000001"))
        _register_agent(name="b", session_id=UUID("abab0000-0000-4000-8000-000000000002"))
        ambiguous = _invoke("send", "--json", "--to", "abab", "hello")
        assert ambiguous.exit_code == 5 and json.loads(ambiguous.stdout)["message"] is None
        assert _cli_users() == []
        for text in ("", "x" * 70_000):
            invalid = _invoke("send", "--json", "--to", str(agent.id), text)
            assert invalid.exit_code == 2 and invalid.stdout == ""
        assert [user.external_ref for user in _cli_users()] == [getpass.getuser()]
        assert _conversation(agent_id=agent.id) == []
        _close_agent(agent_id=agent.id)
        closed = _invoke("send", "--json", "--to", str(agent.id), "hello")
        assert closed.exit_code == 3 and json.loads(closed.stdout)["error"]["code"] == "recipient_closed"
        assert _conversation(agent_id=agent.id) == []

    def test_follow_json_orders_rows_and_ends_once(self, capsys: pytest.CaptureFixture[str]) -> None:
        agent = _register_agent(name="followed")
        _invoke("send", "--to", str(agent.id), "before")
        cursor_taken = threading.Event()
        failures: list[BaseException] = []

        class CursorBarrierGateway(ChannelGateway):
            async def last_message_index(self, *, agent_session_id: UUID) -> int:
                index = await super().last_message_index(agent_session_id=agent_session_id)
                cursor_taken.set()
                return index

        async def barrier_factory() -> ChannelGateway:
            gateway = CursorBarrierGateway(
                repository=ChannelRepository(db_path=ChannelGateway.default_channels_dir() / "channels.db")
            )
            await gateway.open()
            return gateway

        def drive() -> None:
            try:
                assert cursor_taken.wait(timeout=10)

                async def act(gateway: ChannelGateway) -> None:
                    channel = await gateway.register_channel(kind="cli", name="test-driver")
                    user = await gateway.register_user(channel_id=channel.id, name="driver")
                    first = await gateway.send(
                        new=NewMessageDAO(
                            sender_id=user.id,
                            recipient_id=agent.id,
                            message_contents="one",
                            channel_id=channel.id,
                        )
                    )
                    await gateway.send(
                        new=NewMessageDAO(
                            sender_id=user.id,
                            recipient_id=agent.id,
                            message_contents="two",
                            channel_id=channel.id,
                        )
                    )
                    await gateway.accept(message_id=first.id)
                    await ReplyWriter(gateway=gateway).write(
                        request=first, outcome=TurnOutcomeDAO(status="completed", final_text="answer one")
                    )
                    await gateway.close_agent(session_id=agent.id, reason="session_closed")

                _db(act)
            except BaseException as exc:
                failures.append(exc)

        driver = threading.Thread(target=drive, daemon=True)
        driver.start()
        assert (
            ChannelDispatch.follow(to=str(agent.id), history=0, as_json=True, gateway_factory=barrier_factory)
            == 0
        )
        driver.join(timeout=10)
        assert not driver.is_alive() and not failures
        lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
        assert [line["kind"] for line in lines] == ["message"] * 3 + ["agent_closed"]
        assert [line["message"]["message_contents"] for line in lines[:3]] == ["one", "two", "answer one"]
        assert [line["message"]["message_index"] for line in lines[:3]] == [2, 3, 4]
        assert lines[2]["message"]["in_reply_to_id"] == lines[0]["message"]["message_id"]
        assert _conversation(agent_id=agent.id)[-1].accepted_at is None
        assert lines[-1]["session_id"] == str(agent.id)
        history = _invoke("follow", "--json", "--to", str(agent.id), "--history", "2")
        assert history.exit_code == 0
        replay = [json.loads(line) for line in history.stdout.splitlines()]
        assert [line["message"]["message_contents"] for line in replay[:2]] == ["two", "answer one"]
        assert replay[-1]["kind"] == "agent_closed"

        class InterruptingGateway(ChannelGateway):
            calls = 0

            async def list_conversation_messages(
                self, *, agent_session_id: UUID, after_index: int = 0, limit: int = 200
            ) -> list[ChannelMessageDAO]:
                self.calls += 1
                if self.calls == 2:
                    raise KeyboardInterrupt()
                return await super().list_conversation_messages(
                    agent_session_id=agent_session_id, after_index=after_index, limit=limit
                )

        async def interrupt_factory() -> ChannelGateway:
            gateway = InterruptingGateway(
                repository=ChannelRepository(db_path=ChannelGateway.default_channels_dir() / "channels.db")
            )
            await gateway.open()
            return gateway

        assert (
            ChannelDispatch.follow(
                to=str(agent.id), history=2, as_json=True, gateway_factory=interrupt_factory
            )
            == 0
        )
        assert "agent_closed" not in capsys.readouterr().out

    def test_json_maps_internal_errors_without_changing_text(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        agent = _register_agent(name="target")

        class MessageVanishingGateway(ChannelGateway):
            async def wait_for_reply(self, *, message_id: UUID, timeout: float) -> ChannelMessageDAO:
                raise UnknownMessageError(message_id=message_id)

        class SendFailingGateway(ChannelGateway):
            async def send(self, *, new: NewMessageDAO) -> ChannelMessageDAO:
                raise sqlite3.OperationalError("injected")

        class IndexFailingGateway(ChannelGateway):
            async def last_message_index(self, *, agent_session_id: UUID) -> int:
                raise sqlite3.OperationalError("injected")

        async def factory(kind: type[ChannelGateway]) -> ChannelGateway:
            gateway = kind(
                repository=ChannelRepository(db_path=ChannelGateway.default_channels_dir() / "channels.db")
            )
            await gateway.open()
            return gateway

        async def vanishing() -> ChannelGateway:
            return await factory(MessageVanishingGateway)

        async def failing_send() -> ChannelGateway:
            return await factory(SendFailingGateway)

        async def failing_index() -> ChannelGateway:
            return await factory(IndexFailingGateway)

        assert (
            ChannelDispatch.send(
                to=str(agent.id),
                text="one",
                force=False,
                wait=True,
                timeout=0.1,
                as_json=True,
                gateway_factory=vanishing,
            )
            == 1
        )
        captured = capsys.readouterr()
        assert len(captured.out.splitlines()) == 1
        body = json.loads(captured.out)
        assert body["status"] == "error" and body["error"]["code"] == "internal_error"
        assert body["message"]["message_id"] == str(_conversation(agent_id=agent.id)[0].id)
        assert len(_conversation(agent_id=agent.id)) == 1
        assert "channel command failed: UnknownMessageError" in captured.err
        with pytest.raises(UnknownMessageError):
            ChannelDispatch.send(
                to=str(agent.id),
                text="one",
                force=False,
                wait=True,
                timeout=0.1,
                as_json=False,
                gateway_factory=vanishing,
            )
        capsys.readouterr()
        stored_before_s8 = len(_conversation(agent_id=agent.id))
        assert (
            ChannelDispatch.send(
                to=str(agent.id),
                text="one",
                force=False,
                wait=False,
                timeout=None,
                as_json=True,
                gateway_factory=failing_send,
            )
            == 1
        )
        s8_lines = capsys.readouterr().out.splitlines()
        assert len(s8_lines) == 1
        body = json.loads(s8_lines[0])
        assert body["status"] == "error" and body["message"] is None
        assert body["error"]["code"] == "internal_error"
        assert len(_conversation(agent_id=agent.id)) == stored_before_s8
        assert (
            ChannelDispatch.follow(to=str(agent.id), history=0, as_json=True, gateway_factory=failing_index)
            == 1
        )
        captured = capsys.readouterr()
        assert len(captured.out.splitlines()) == 1
        follow_error = json.loads(captured.out)
        assert follow_error["kind"] == "error" and follow_error["error"]["code"] == "internal_error"
        assert "channel command failed: OperationalError" in captured.err
        with pytest.raises(sqlite3.OperationalError):
            ChannelDispatch.follow(to=str(agent.id), history=0, as_json=False, gateway_factory=failing_index)

    def test_json_stdout_failure_is_not_reported_as_a_channel_error(self) -> None:
        """115.a.1 §5.3: the internal_error handler wraps gateway calls only, never stdout."""
        agent = _register_agent(name="followed")
        _invoke("send", "--to", str(agent.id), "before")
        with AgentResponder(agent_id=agent.id):
            accepted = _run_with_closed_stdout(
                "send", "--json", "--to", str(agent.id), "--force", "--wait", "--timeout", "10", "two"
            )
        _close_agent(agent_id=agent.id)
        followed = _run_with_closed_stdout("follow", "--json", "--history", "5", "--to", str(agent.id))
        for result in (accepted, followed):
            # The pipe error keeps the CLI framework's default EPIPE exit (115.a.1 §5.4).
            assert result.returncode == 1
            assert "channel command failed" not in result.stderr, result.stderr
        assert [row.message_contents for row in _conversation(agent_id=agent.id)].count("two") == 1

    def test_json_reports_an_unopenable_queue(self) -> None:
        channels = ChannelGateway.default_channels_dir()
        channels.parent.mkdir(parents=True, exist_ok=True)
        channels.write_text("blocked", encoding="utf-8")
        for command in (
            ("agents", "--json"),
            ("send", "--json", "--to", "ffffffff", "hi"),
            ("follow", "--json", "--to", "ffffffff"),
        ):
            result = _invoke(*command)
            assert result.exit_code == 1 and "channel queue unavailable:" in result.stderr
            body = json.loads(result.stdout)
            error = body["error"]
            assert error["code"] == "queue_unavailable"


class TestAgentsCommand:
    def test_lists_open_agents_with_id_prefix_name_and_last_seen(self) -> None:
        live: ParticipantDAO = _register_agent(name="slo live one")
        done: ParticipantDAO = _register_agent(name="slo finished")
        _close_agent(agent_id=done.id)

        result: Result = _invoke("agents")

        assert result.exit_code == 0, result.output
        assert str(live.id)[:8] in result.stdout
        assert "slo live one" in result.stdout and "last seen" in result.stdout
        assert "slo finished" not in result.stdout

    def test_no_agents(self) -> None:
        result: Result = _invoke("agents")

        assert result.exit_code == 0
        assert "No open agents" in result.stdout


class TestSendCommand:
    def test_send_queues_a_prompt_as_the_cli_user(self) -> None:
        agent: ParticipantDAO = _register_agent(name="slo target")

        result: Result = _invoke("send", "--to", str(agent.id)[:6], "summarise today's changes")

        assert result.exit_code == 0, result.output
        rows: list[ChannelMessageDAO] = _conversation(agent_id=agent.id)
        assert len(rows) == 1
        row: ChannelMessageDAO = rows[0]
        assert row.message_contents == "summarise today's changes"
        assert row.sender_name == f"{getpass.getuser()} (cli)"
        assert row.forced_at is None
        assert row.channel_id is not None
        assert f"sent  {str(row.id)[:8]}  (queued, index 1)" in result.stdout

    def test_force_marks_the_row_forced(self) -> None:
        agent: ParticipantDAO = _register_agent(name="slo target")

        result: Result = _invoke("send", "--to", str(agent.id), "--force", "stop now")

        assert result.exit_code == 0, result.output
        assert _conversation(agent_id=agent.id)[0].forced_at is not None
        assert "(forced, index 1)" in result.stdout

    def test_x1_wait_prints_the_reply_and_accepts_it(self) -> None:
        """X1 (CLI half): ``send --wait`` returns the agent's reply; exit 0."""
        agent: ParticipantDAO = _register_agent(name="slo target")

        with AgentResponder(agent_id=agent.id, answer="Today: 3 commits on worktree/channels"):
            result: Result = _invoke(
                "send", "--to", str(agent.id)[:8], "--wait", "--timeout", "20", "summarise"
            )

        assert result.exit_code == 0, result.output
        rows: list[ChannelMessageDAO] = _conversation(agent_id=agent.id)
        request, reply = rows
        assert reply.in_reply_to_id == request.id
        assert reply.accepted_at is not None  # delivered to the CLI user
        assert f"reply {str(reply.id)[:8]}  Today: 3 commits on worktree/channels" in result.stdout

    def test_forced_wait_returns_on_acceptance(self) -> None:
        agent: ParticipantDAO = _register_agent(name="slo target")

        with AgentResponder(agent_id=agent.id):
            result: Result = _invoke(
                "send", "--to", str(agent.id), "--force", "--wait", "--timeout", "20", "now"
            )

        assert result.exit_code == 0, result.output
        row: ChannelMessageDAO = _conversation(agent_id=agent.id)[0]
        assert f"accepted {str(row.id)[:8]}" in result.stdout

    def test_wait_times_out_with_124_and_leaves_the_row_queued(self) -> None:
        agent: ParticipantDAO = _register_agent(name="slo silent")

        result: Result = _invoke("send", "--to", str(agent.id), "--wait", "--timeout", "0.5", "anyone?")

        assert result.exit_code == 124
        assert "no reply within 0.5 s" in result.stderr
        row: ChannelMessageDAO = _conversation(agent_id=agent.id)[0]
        assert row.accepted_at is None and row.cancelled_at is None

    def test_agent_closing_during_the_wait_exits_3(self) -> None:
        agent: ParticipantDAO = _register_agent(name="slo closing")

        with AgentResponder(agent_id=agent.id, close_instead=True):
            result: Result = _invoke("send", "--to", str(agent.id), "--wait", "--timeout", "20", "hello")

        assert result.exit_code == 3, result.output
        assert "recipient_closed" in result.stderr

    def test_closed_agent_exits_3_without_a_row(self) -> None:
        agent: ParticipantDAO = _register_agent(name="slo finished")
        _close_agent(agent_id=agent.id)

        result: Result = _invoke("send", "--to", str(agent.id)[:8], "hello")

        assert result.exit_code == 3
        assert "finished" in result.stderr
        assert _conversation(agent_id=agent.id) == []

    @pytest.mark.parametrize("prefix", ["ffffffff", "not-hex!"])
    def test_unknown_agent_exits_5(self, prefix: str) -> None:
        _register_agent(name="slo other", session_id=UUID("11111111-0000-4000-8000-000000000000"))

        result: Result = _invoke("send", "--to", prefix, "hello")

        assert result.exit_code == 5
        assert "No agent matches" in result.stderr

    def test_ambiguous_prefix_exits_5(self) -> None:
        _register_agent(name="slo a", session_id=UUID("abab0000-0000-4000-8000-000000000001"))
        _register_agent(name="slo b", session_id=UUID("abab0000-0000-4000-8000-000000000002"))

        result: Result = _invoke("send", "--to", "abab", "hello")

        assert result.exit_code == 5
        assert "2 agents match" in result.stderr

    def test_timeout_without_wait_is_a_usage_error(self) -> None:
        agent: ParticipantDAO = _register_agent(name="slo target")

        result: Result = _invoke("send", "--to", str(agent.id), "--timeout", "5", "hello")

        assert result.exit_code == 2
        assert _conversation(agent_id=agent.id) == []

    def test_oversized_text_is_a_usage_error(self) -> None:
        agent: ParticipantDAO = _register_agent(name="slo target")

        result: Result = _invoke("send", "--to", str(agent.id), "x" * 70_000)

        assert result.exit_code == 2
        assert _conversation(agent_id=agent.id) == []


class TestFollowCommand:
    def test_prints_the_conversation_and_ends_when_the_agent_closes(self) -> None:
        agent: ParticipantDAO = _register_agent(name="slo followed")
        _invoke("send", "--to", str(agent.id), "first question")

        def _late_activity() -> None:
            time.sleep(0.8)

            async def _act(gateway: ChannelGateway) -> None:
                request: ChannelMessageDAO = (
                    await gateway.list_pending_inbound_messages(recipient_id=agent.id)
                )[0]
                await gateway.accept(message_id=request.id)
                await ReplyWriter(gateway=gateway).write(
                    request=request, outcome=TurnOutcomeDAO(status="completed", final_text="late answer")
                )
                await gateway.close_agent(session_id=agent.id, reason="recipient_closed")

            _db(_act)

        actor: threading.Thread = threading.Thread(target=_late_activity, daemon=True)
        actor.start()
        result: Result = _invoke("follow", "--to", str(agent.id)[:8])
        actor.join(timeout=10.0)

        assert result.exit_code == 0, result.output
        lines: list[str] = result.stdout.splitlines()
        assert any("first question" in line and "[prompt]" in line for line in lines)
        assert any("late answer" in line and "[reply]" in line and "slo followed" in line for line in lines)
        assert "finished" in result.stdout.splitlines()[-1]

    def test_history_limits_the_backlog(self) -> None:
        agent: ParticipantDAO = _register_agent(name="slo chatty")
        for index in range(5):
            _invoke("send", "--to", str(agent.id), f"message {index}")
        _close_agent(agent_id=agent.id)

        result: Result = _invoke("follow", "--to", str(agent.id), "--history", "2")

        assert result.exit_code == 0
        assert "message 2" not in result.stdout
        assert "message 3" in result.stdout and "message 4" in result.stdout

    def test_unknown_agent_exits_5(self) -> None:
        assert _invoke("follow", "--to", "ffffffff").exit_code == 5


class TestRunCommand:
    def test_run_with_an_unopenable_queue_keeps_its_diagnostic(self, tmp_path: Path) -> None:
        channels: Path = ChannelGateway.default_channels_dir()
        channels.parent.mkdir(parents=True, exist_ok=True)
        channels.write_text("not a directory", encoding="utf-8")
        result: Result = _invoke("run", "--adapter", "tests.fixtures:EchoAdapter")
        assert result.exit_code == 1
        assert result.stdout == ""
        assert "channel queue unavailable:" in result.stderr
        assert "{" not in result.stdout

    def test_neither_name_nor_adapter_is_a_config_error(self) -> None:
        result: Result = _invoke("run")

        assert result.exit_code == 1
        assert "choose exactly one adapter" in result.stderr

    def test_both_name_and_adapter_is_a_config_error(self) -> None:
        assert _invoke("run", "telegram", "--adapter", "tests.fixtures:EchoAdapter").exit_code == 1

    def test_telegram_without_config_exits_1_naming_the_file(self) -> None:
        result: Result = _invoke("run", "telegram")

        assert result.exit_code == 1
        assert "telegram.json" in result.stderr

    def test_telegram_without_token_exits_1_naming_the_variable(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.delenv("SLO_TELEGRAM_BOT_TOKEN", raising=False)
        config: Path = tmp_path / "telegram.json"
        config.write_text(json.dumps({"allowed_user_ids": [1]}), encoding="utf-8")
        os.chmod(config, 0o600)

        result: Result = _invoke("run", "telegram", "--config", str(config))

        assert result.exit_code == 1
        assert "SLO_TELEGRAM_BOT_TOKEN" in result.stderr

    def test_unloadable_adapter_reference_exits_1(self) -> None:
        result: Result = _invoke("run", "--adapter", "no_such_module_for_slo:Thing")

        assert result.exit_code == 1
        assert "cannot import" in result.stderr

    def test_x5_custom_adapter_subprocess_round_trips_and_stops_on_sigterm(self, tmp_path: Path) -> None:
        """X5 (CLI): ``slo channel run --adapter tests.fixtures:EchoAdapter`` in its own process."""
        agent: ParticipantDAO = _register_agent(name="slo echo target")
        outbox: Path = tmp_path / "outbox.jsonl"
        env: dict[str, str] = dict(os.environ)
        env["SLO_ECHO_ADAPTER_SCRIPT"] = json.dumps(
            {"user_ref": "u-9", "texts": [f"/attach {agent.id}", "ping"]}
        )
        env["SLO_ECHO_ADAPTER_OUTBOX"] = str(outbox)
        env["PYTHONPATH"] = str(_REPO_ROOT)
        process: subprocess.Popen[str] = subprocess.Popen(
            [sys.executable, "-m", "src.cli", "channel", "run", "--adapter", "tests.fixtures:EchoAdapter"],
            cwd=str(_REPO_ROOT),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            with AgentResponder(agent_id=agent.id, answer="pong"):
                deadline: float = time.monotonic() + 60.0
                while not _delivered_records(path=outbox):
                    assert process.poll() is None, process.communicate()[1]
                    assert time.monotonic() < deadline, "no delivery from the adapter subprocess"
                    time.sleep(0.1)
            process.send_signal(signal.SIGTERM)
            _stdout, stderr = process.communicate(timeout=30.0)
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate()

        assert process.returncode == 0, stderr
        assert "[channel echo] stopped" in stderr
        delivered: list[dict[str, object]] = _delivered_records(path=outbox)
        assert [record["text"] for record in delivered] == ["pong"]
        rows: list[ChannelMessageDAO] = _conversation(agent_id=agent.id)
        assert [row.message_type for row in rows] == ["prompt", "reply"]
        assert rows[1].accepted_at is not None


def _run_with_closed_stdout(*args: str) -> subprocess.CompletedProcess[str]:
    """Run the real CLI with a stdout pipe whose reader is already gone."""
    reader, writer = os.pipe()
    os.close(reader)
    try:
        return subprocess.run(
            [sys.executable, "-m", "src.cli", "channel", *args],
            cwd=str(_REPO_ROOT),
            env={**os.environ, "PYTHONPATH": str(_REPO_ROOT)},
            stdout=writer,
            stderr=subprocess.PIPE,
            text=True,
            timeout=60,
            check=False,
        )
    finally:
        os.close(writer)


def _delivered_records(*, path: Path) -> list[dict[str, object]]:
    if not path.exists():
        return []
    records: list[dict[str, object]] = [
        json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()
    ]
    return [record for record in records if record["kind"] == "delivered"]


class TestChannelHelp:
    def test_channel_group_is_a_root_subcommand(self) -> None:
        result: Result = CliRunner().invoke(app, ["channel", "--help"])

        assert result.exit_code == 0
        for command in ("agents", "send", "follow", "run"):
            assert command in result.stdout
