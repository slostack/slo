"""Journey tests for ``slo desktop-helper`` (113.a.2.1 §9, acceptance A1 and A3-A8).

Each test starts the real helper as ``python -m src.cli desktop-helper`` with the
per-test SLO_HOME, sends JSON-line requests over pipes and reads the frames back.
Seeded state is written through the real history store and lease store.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from uuid import uuid4

from src.agents.slo_agent.compaction.compacter import CompactionResult
from src.agents.slo_agent.history.dao import SessionHistoryEventDAO, SessionHistoryEventPayloadDAO
from src.agents.slo_agent.history.filesystem_store import FilesystemSessionHistoryStore
from src.agents.slo_agent.sessions.ownership import SessionOwnershipLeaseStore
from src.channels.gateway import ChannelGateway
from src.desktop.protocol import MAX_FRAME_BYTES, MAX_SUBSCRIPTIONS
from tests.desktop.conftest import (
    HELPER_ARGV,
    DesktopHelperProcess,
    JsonFrame,
    append_history_event,
    desktop_helper_process,
    open_agent_participant,
    open_live_signals,
    register_session_metadata,
)
from tests.desktop.noisy_helper import NOISY_HELPER_ARGV


async def test_1_a37_an_unserved_operation_answers_the_legacy_frame(
    *, desktop_helper: DesktopHelperProcess
) -> None:
    """An unserved operation still returns the full frame recorded at 26a58496."""
    request_id = "00000000-0000-4000-8000-000000000036"
    await desktop_helper.send_request(operation="teleport_session", request_id=request_id)
    assert await desktop_helper.read_frame() == {
        "protocol_version": 1,
        "request_id": request_id,
        "outcome": "error",
        "payload": None,
        "error": {"code": "unknown_operation", "message": "This helper does not serve that operation."},
    }


_WORKDIR_NAME: str = "parser-project"
_FOLLOW_SETTLE_SECONDS: float = 1.0
"""About four follow poll ticks: a follow that was not stopped would have written an appended event by now."""


class TestListsLiveSessions:
    """A1: a live TUI session is listed with its label, project and activity."""

    async def test_lists_live_tui_session(
        self,
        desktop_helper: DesktopHelperProcess,
        session_history_store: FilesystemSessionHistoryStore,
        lease_store: SessionOwnershipLeaseStore,
        channel_gateway: ChannelGateway,
        tmp_path: Path,
    ) -> None:
        """One live lease, a fresh open participant and metadata yield one live summary."""
        session_id: str = str(uuid4())
        workdir: Path = tmp_path / _WORKDIR_NAME
        workdir.mkdir()
        await register_session_metadata(
            history_store=session_history_store,
            session_id=session_id,
            workdir=workdir,
            session_name="Refactor parser",
        )
        await open_live_signals(lease_store=lease_store, gateway=channel_gateway, session_id=session_id)
        await append_history_event(
            history_store=session_history_store,
            session_id=session_id,
            kind="run_started",
            payload=SessionHistoryEventPayloadDAO(content="Refactor the parser"),
        )

        response: JsonFrame = await desktop_helper.request(operation="list_sessions")

        assert response["outcome"] == "ok"
        sessions: list[JsonFrame] = response["payload"]["sessions"]
        assert len(sessions) == 1
        summary: JsonFrame = sessions[0]
        assert summary["session_id"] == session_id
        assert summary["label"] == "Refactor parser"
        assert summary["project_path"] == str(workdir.resolve())
        assert summary["project_name"] == _WORKDIR_NAME
        assert summary["availability"] == "live"
        assert summary["activity"] == "working"
        assert summary["owner_kind"] == "tui"

    async def test_slug_session_id_does_not_empty_the_sidebar(
        self,
        desktop_helper: DesktopHelperProcess,
        session_history_store: FilesystemSessionHistoryStore,
        lease_store: SessionOwnershipLeaseStore,
        channel_gateway: ChannelGateway,
        tmp_path: Path,
    ) -> None:
        """A session started with a slug id (slo run --session-id my-run) is skipped; the canonical one is listed."""
        canonical_id: str = str(uuid4())
        await register_session_metadata(
            history_store=session_history_store, session_id=canonical_id, workdir=tmp_path
        )
        await open_live_signals(lease_store=lease_store, gateway=channel_gateway, session_id=canonical_id)
        await register_session_metadata(
            history_store=session_history_store, session_id="my-run", workdir=tmp_path
        )

        response: JsonFrame = await desktop_helper.request(operation="list_sessions")

        assert response["outcome"] == "ok"
        assert [summary["session_id"] for summary in response["payload"]["sessions"]] == [canonical_id]


class TestListsAllSessionStates:
    """A3: one list_sessions response carries the live, headless and stopped sessions."""

    async def test_lists_all_session_states(
        self,
        desktop_helper: DesktopHelperProcess,
        session_history_store: FilesystemSessionHistoryStore,
        lease_store: SessionOwnershipLeaseStore,
        channel_gateway: ChannelGateway,
        tmp_path: Path,
    ) -> None:
        """Each session comes back with its state, owner kind and activity, as A1 defines them."""
        live_session_id: str = str(uuid4())
        headless_session_id: str = str(uuid4())
        stopped_session_id: str = str(uuid4())
        for session_id in (live_session_id, headless_session_id, stopped_session_id):
            await register_session_metadata(
                history_store=session_history_store, session_id=session_id, workdir=tmp_path
            )
            await append_history_event(
                history_store=session_history_store,
                session_id=session_id,
                kind="run_started",
                payload=SessionHistoryEventPayloadDAO(content="Refactor the parser"),
            )
        await open_live_signals(lease_store=lease_store, gateway=channel_gateway, session_id=live_session_id)
        await open_agent_participant(gateway=channel_gateway, session_id=headless_session_id)

        response: JsonFrame = await desktop_helper.request(operation="list_sessions")

        assert response["outcome"] == "ok"
        states: dict[str, tuple[str, str | None, str]] = {
            summary["session_id"]: (summary["availability"], summary["owner_kind"], summary["activity"])
            for summary in response["payload"]["sessions"]
        }
        assert states == {
            live_session_id: ("live", "tui", "working"),
            headless_session_id: ("headless", None, "working"),
            stopped_session_id: ("stopped", None, "idle"),
        }


class TestReadsHistory:
    """A3: a page holds ordered, allowlisted views and never raw metadata."""

    async def test_reads_history_page(
        self,
        desktop_helper: DesktopHelperProcess,
        session_history_store: FilesystemSessionHistoryStore,
        tmp_path: Path,
    ) -> None:
        """Deltas, a tool call and result, and run completion come back in sequence order."""
        session_id: str = str(uuid4())
        workdir: Path = tmp_path / _WORKDIR_NAME
        workdir.mkdir()
        await register_session_metadata(
            history_store=session_history_store, session_id=session_id, workdir=workdir
        )
        seeded: list[SessionHistoryEventDAO] = [
            await append_history_event(
                history_store=session_history_store,
                session_id=session_id,
                kind="run_started",
                payload=SessionHistoryEventPayloadDAO(content="Refactor the parser", model_name="model-x"),
            ),
            await append_history_event(
                history_store=session_history_store,
                session_id=session_id,
                kind="user_message",
                payload=SessionHistoryEventPayloadDAO(
                    role="user",
                    content="Refactor the parser",
                    metadata={"channel_message_id": "msg-1", "private_note": "keep-out"},
                ),
            ),
            await append_history_event(
                history_store=session_history_store,
                session_id=session_id,
                kind="assistant_delta",
                payload=SessionHistoryEventPayloadDAO(delta_kind="thinking_start", block_id="think-1"),
            ),
            await append_history_event(
                history_store=session_history_store,
                session_id=session_id,
                kind="assistant_delta",
                payload=SessionHistoryEventPayloadDAO(
                    delta_kind="thinking_delta", block_id="think-1", delta="Let me look."
                ),
            ),
            await append_history_event(
                history_store=session_history_store,
                session_id=session_id,
                kind="assistant_delta",
                payload=SessionHistoryEventPayloadDAO(
                    delta_kind="thinking_end", block_id="think-1", content="Let me look."
                ),
            ),
            await append_history_event(
                history_store=session_history_store,
                session_id=session_id,
                kind="assistant_delta",
                payload=SessionHistoryEventPayloadDAO(delta_kind="text_start", block_id="text-1"),
            ),
            await append_history_event(
                history_store=session_history_store,
                session_id=session_id,
                kind="assistant_delta",
                payload=SessionHistoryEventPayloadDAO(
                    delta_kind="text_delta", block_id="text-1", delta="I will read the file."
                ),
            ),
            await append_history_event(
                history_store=session_history_store,
                session_id=session_id,
                kind="assistant_message",
                payload=SessionHistoryEventPayloadDAO(role="assistant", content="I will read the file."),
            ),
            await append_history_event(
                history_store=session_history_store,
                session_id=session_id,
                kind="tool_call",
                payload=SessionHistoryEventPayloadDAO(
                    tool_name="read", tool_call_id="call-1", tool_input={"path": "parser.py"}
                ),
            ),
            await append_history_event(
                history_store=session_history_store,
                session_id=session_id,
                kind="tool_result",
                payload=SessionHistoryEventPayloadDAO(
                    tool_name="read", tool_call_id="call-1", tool_output="def parse(): ..."
                ),
            ),
            await append_history_event(
                history_store=session_history_store,
                session_id=session_id,
                kind="run_retrying",
                payload=SessionHistoryEventPayloadDAO(),
            ),
            await append_history_event(
                history_store=session_history_store,
                session_id=session_id,
                kind="run_completed",
                payload=SessionHistoryEventPayloadDAO(),
            ),
        ]

        response: JsonFrame = await desktop_helper.request(
            operation="read_session_history",
            payload={"session_id": session_id, "after_sequence": 0},
        )

        assert response["outcome"] == "ok"
        body: str = json.dumps(response["payload"])
        page: JsonFrame = response["payload"]
        events: list[JsonFrame] = page["events"]
        assert [event["kind"] for event in events] == [
            "run_started",
            "user_message",
            "assistant_delta",
            "assistant_delta",
            "assistant_delta",
            "assistant_delta",
            "assistant_delta",
            "assistant_message",
            "tool_call",
            "tool_result",
            "run_completed",
        ]
        sequences: list[int] = [event["sequence"] for event in events]
        assert sequences == sorted(sequences)
        assert page["last_sequence"] == seeded[-1].sequence
        assert page["earlier_omitted"] is False
        assert page["revision"]
        user_view: JsonFrame = events[1]
        assert user_view["channel_message_id"] == "msg-1"
        thinking_delta_view: JsonFrame = events[3]
        assert thinking_delta_view["delta_kind"] == "thinking_delta"
        assert thinking_delta_view["text"] == "Let me look."
        thinking_end_view: JsonFrame = events[4]
        assert thinking_end_view["text"] is None
        tool_call_view: JsonFrame = events[8]
        assert tool_call_view["tool_input_preview"] == '{"path": "parser.py"}'
        tool_result_view: JsonFrame = events[9]
        assert tool_result_view["tool_output"] == "def parse(): ..."
        for leaked in (
            "model-x",
            "keep-out",
            str(workdir.resolve()),
            "workdir",
            "metadata",
            "provider_message",
        ):
            assert leaked not in body


class TestFollowsHistory:
    """A4 and A5: a follow emits new events only, and a rewritten log is announced as a reset."""

    async def test_follow_emits_only_new_events(
        self,
        desktop_helper: DesktopHelperProcess,
        session_history_store: FilesystemSessionHistoryStore,
        tmp_path: Path,
    ) -> None:
        """Events appended after the subscription arrive once each, with no reset."""
        session_id: str = str(uuid4())
        await register_session_metadata(
            history_store=session_history_store, session_id=session_id, workdir=tmp_path
        )
        for text in ("before one", "before two"):
            await append_history_event(
                history_store=session_history_store,
                session_id=session_id,
                kind="user_message",
                payload=SessionHistoryEventPayloadDAO(role="user", content=text),
            )
        subscribed: JsonFrame = await desktop_helper.request(
            operation="follow_session_history",
            payload={"session_id": session_id, "after_sequence": 2},
        )
        assert subscribed["outcome"] == "ok"
        subscription_id: str = subscribed["payload"]["subscription_id"]

        await append_history_event(
            history_store=session_history_store,
            session_id=session_id,
            kind="user_message",
            payload=SessionHistoryEventPayloadDAO(role="user", content="after one"),
        )
        await append_history_event(
            history_store=session_history_store,
            session_id=session_id,
            kind="assistant_message",
            payload=SessionHistoryEventPayloadDAO(role="assistant", content="after two"),
        )
        received: list[JsonFrame] = []
        while len(received) < 2:
            frame: JsonFrame = await desktop_helper.read_frame()
            assert frame["subscription_id"] == subscription_id
            assert frame["event"] == "history_events"
            page: JsonFrame = frame["payload"]["page"]
            received.extend(page["events"])

        assert [event["sequence"] for event in received] == [3, 4]
        assert [event["text"] for event in received] == ["after one", "after two"]

    async def test_follow_resets_after_log_rewrite(
        self,
        desktop_helper: DesktopHelperProcess,
        session_history_store: FilesystemSessionHistoryStore,
        tmp_path: Path,
    ) -> None:
        """A compaction that rewrites events.jsonl yields one history_reset, then only new events."""
        session_id: str = str(uuid4())
        await register_session_metadata(
            history_store=session_history_store, session_id=session_id, workdir=tmp_path
        )
        for text in ("first", "second", "third"):
            await append_history_event(
                history_store=session_history_store,
                session_id=session_id,
                kind="user_message",
                payload=SessionHistoryEventPayloadDAO(role="user", content=text),
            )
        subscribed: JsonFrame = await desktop_helper.request(
            operation="follow_session_history",
            payload={"session_id": session_id, "after_sequence": 0},
        )
        subscription_id: str = subscribed["payload"]["subscription_id"]
        catch_up: list[JsonFrame] = []
        while len(catch_up) < 3:
            frame: JsonFrame = await desktop_helper.read_frame()
            assert frame["event"] == "history_events"
            catch_up.extend(frame["payload"]["page"]["events"])
        assert [event["sequence"] for event in catch_up] == [1, 2, 3]

        events: list[SessionHistoryEventDAO] = await session_history_store.load_events(session_id=session_id)
        await session_history_store.compact_to_boundary(
            session_id=session_id,
            events=events,
            result=CompactionResult(
                summary_text="Earlier turns summarised.",
                first_kept_entry_id=events[1].event_id,
                cut_point_entry_id=events[0].event_id,
                tokens_before=40,
                tokens_after=12,
            ),
            turn_id="turn-compact",
        )
        reset: JsonFrame = await desktop_helper.read_frame()
        assert reset["subscription_id"] == subscription_id
        assert reset["event"] == "history_reset"
        reset_page: JsonFrame = reset["payload"]["page"]
        assert [event["sequence"] for event in reset_page["events"]] == [2, 3]
        assert reset_page["last_sequence"] == 4

        await append_history_event(
            history_store=session_history_store,
            session_id=session_id,
            kind="user_message",
            payload=SessionHistoryEventPayloadDAO(role="user", content="fourth"),
        )
        next_frame: JsonFrame = await desktop_helper.read_frame()
        assert next_frame["event"] == "history_events"
        assert [event["sequence"] for event in next_frame["payload"]["page"]["events"]] == [5]

    async def test_follow_with_a_read_revision_resets_when_compaction_happened_before_the_follow(
        self,
        desktop_helper: DesktopHelperProcess,
        session_history_store: FilesystemSessionHistoryStore,
        tmp_path: Path,
    ) -> None:
        """A compaction between a page read and the follow that carries the read's revision is announced as a reset."""
        session_id: str = str(uuid4())
        await register_session_metadata(
            history_store=session_history_store, session_id=session_id, workdir=tmp_path
        )
        for text in ("first", "second", "third"):
            await append_history_event(
                history_store=session_history_store,
                session_id=session_id,
                kind="user_message",
                payload=SessionHistoryEventPayloadDAO(role="user", content=text),
            )
        read: JsonFrame = await desktop_helper.request(
            operation="read_session_history",
            payload={"session_id": session_id, "after_sequence": 0},
        )
        read_page: JsonFrame = read["payload"]
        events: list[SessionHistoryEventDAO] = await session_history_store.load_events(session_id=session_id)
        await session_history_store.compact_to_boundary(
            session_id=session_id,
            events=events,
            result=CompactionResult(
                summary_text="Earlier turns summarised.",
                first_kept_entry_id=events[1].event_id,
                cut_point_entry_id=events[0].event_id,
                tokens_before=40,
                tokens_after=12,
            ),
            turn_id="turn-compact",
        )

        subscribed: JsonFrame = await desktop_helper.request(
            operation="follow_session_history",
            payload={
                "session_id": session_id,
                "after_sequence": read_page["last_sequence"],
                "revision": read_page["revision"],
            },
        )

        assert subscribed["outcome"] == "ok"
        reset: JsonFrame = await desktop_helper.read_frame()
        assert reset["subscription_id"] == subscribed["payload"]["subscription_id"]
        assert reset["event"] == "history_reset"
        assert [event["sequence"] for event in reset["payload"]["page"]["events"]] == [2, 3]
        assert reset["payload"]["page"]["last_sequence"] == 4

    async def test_stop_following_ends_the_events_of_that_subscription(
        self,
        desktop_helper: DesktopHelperProcess,
        session_history_store: FilesystemSessionHistoryStore,
        tmp_path: Path,
    ) -> None:
        """After stop_following succeeds, an event appended later is not written to stdout."""
        session_id: str = str(uuid4())
        await register_session_metadata(
            history_store=session_history_store, session_id=session_id, workdir=tmp_path
        )
        subscribed: JsonFrame = await desktop_helper.request(
            operation="follow_session_history",
            payload={"session_id": session_id, "after_sequence": 0},
        )
        subscription_id: str = subscribed["payload"]["subscription_id"]
        await append_history_event(
            history_store=session_history_store,
            session_id=session_id,
            kind="user_message",
            payload=SessionHistoryEventPayloadDAO(role="user", content="before stop"),
        )
        live_frame: JsonFrame = await desktop_helper.read_frame()
        assert live_frame["subscription_id"] == subscription_id
        assert live_frame["event"] == "history_events"

        stopped: JsonFrame = await desktop_helper.request(
            operation="stop_following",
            payload={"subscription_id": subscription_id},
        )
        assert stopped["outcome"] == "ok"
        await append_history_event(
            history_store=session_history_store,
            session_id=session_id,
            kind="user_message",
            payload=SessionHistoryEventPayloadDAO(role="user", content="after stop"),
        )
        await asyncio.sleep(_FOLLOW_SETTLE_SECONDS)
        listing_request_id: str = await desktop_helper.send_request(operation="list_sessions")

        next_frame: JsonFrame = await desktop_helper.read_frame()
        assert next_frame["request_id"] == listing_request_id

    async def test_six_concurrent_follows_on_one_helper_each_deliver_their_own_events(
        self,
        desktop_helper: DesktopHelperProcess,
        session_history_store: FilesystemSessionHistoryStore,
        tmp_path: Path,
    ) -> None:
        """114.a.3: one window follows up to six sessions on one helper (budget 6 under the cap of 8)."""
        follow_budget: int = 6
        subscription_by_session: dict[str, str] = {}
        for _ in range(follow_budget):
            session_id: str = str(uuid4())
            await register_session_metadata(
                history_store=session_history_store, session_id=session_id, workdir=tmp_path
            )
            subscribed: JsonFrame = await desktop_helper.request(
                operation="follow_session_history",
                payload={"session_id": session_id, "after_sequence": 0},
            )
            assert subscribed["outcome"] == "ok"
            subscription_by_session[session_id] = subscribed["payload"]["subscription_id"]

        for session_id in subscription_by_session:
            await append_history_event(
                history_store=session_history_store,
                session_id=session_id,
                kind="user_message",
                payload=SessionHistoryEventPayloadDAO(role="user", content=f"hello {session_id}"),
            )
        text_by_subscription: dict[str, str] = {}
        while len(text_by_subscription) < follow_budget:
            frame: JsonFrame = await desktop_helper.read_frame()
            assert frame["event"] == "history_events"
            (event,) = frame["payload"]["page"]["events"]
            text_by_subscription[frame["subscription_id"]] = event["text"]

        assert text_by_subscription == {
            subscription_id: f"hello {session_id}"
            for session_id, subscription_id in subscription_by_session.items()
        }

    async def test_ninth_follow_is_refused_while_eight_are_running(
        self,
        desktop_helper: DesktopHelperProcess,
        session_history_store: FilesystemSessionHistoryStore,
        tmp_path: Path,
    ) -> None:
        """A helper runs at most MAX_SUBSCRIPTIONS follows; the next request is refused, not queued."""
        session_id: str = str(uuid4())
        await register_session_metadata(
            history_store=session_history_store, session_id=session_id, workdir=tmp_path
        )
        for _ in range(MAX_SUBSCRIPTIONS):
            started: JsonFrame = await desktop_helper.request(
                operation="follow_session_history",
                payload={"session_id": session_id, "after_sequence": 0},
            )
            assert started["outcome"] == "ok"

        refused: JsonFrame = await desktop_helper.request(
            operation="follow_session_history",
            payload={"session_id": session_id, "after_sequence": 0},
        )

        assert refused["outcome"] == "error"
        assert refused["error"]["code"] == "too_many_subscriptions"
        await _assert_still_serving(desktop_helper=desktop_helper)


class TestToolFileChange:
    """114.a.2: an edit or write call carries its whole change beside the unchanged preview."""

    async def test_edit_call_carries_its_whole_change_and_the_unchanged_preview(
        self,
        desktop_helper: DesktopHelperProcess,
        session_history_store: FilesystemSessionHistoryStore,
        tmp_path: Path,
    ) -> None:
        """A 5,000-character edit comes back whole; the 2,000-character preview is as before."""
        session_id: str = str(uuid4())
        await register_session_metadata(
            history_store=session_history_store, session_id=session_id, workdir=tmp_path
        )
        old_text: str = "/* old block\n" + "o" * 2_500 + "\n*/"
        new_text: str = "/* new block\n" + "n" * 2_500 + "\n*/"
        tool_input: dict[str, object] = {
            "path": "src/auth/session.ts",
            "edits": [{"oldText": old_text, "newText": new_text}],
        }
        await append_history_event(
            history_store=session_history_store,
            session_id=session_id,
            kind="tool_call",
            payload=SessionHistoryEventPayloadDAO(
                tool_name="edit", tool_call_id="call-1", tool_input=tool_input
            ),
        )
        await append_history_event(
            history_store=session_history_store,
            session_id=session_id,
            kind="tool_call",
            payload=SessionHistoryEventPayloadDAO(tool_name="write", tool_call_id="call-2"),
        )

        response: JsonFrame = await desktop_helper.request(
            operation="read_session_history", payload={"session_id": session_id, "after_sequence": 0}
        )

        assert response["outcome"] == "ok"
        edit_view, older_view = response["payload"]["events"]
        assert edit_view["tool_file_change"] == {
            "operation": "edit",
            "path": "src/auth/session.ts",
            "edits": [{"old_text": old_text, "new_text": new_text}],
            "content": None,
        }
        assert edit_view["tool_input_preview"] == json.dumps(tool_input, ensure_ascii=False)[:2_000]
        assert older_view["tool_file_change"] is None

    async def test_window_full_of_large_edits_stays_under_the_frame_cap_and_spends_the_page_budget(
        self,
        desktop_helper: DesktopHelperProcess,
        session_history_store: FilesystemSessionHistoryStore,
        tmp_path: Path,
    ) -> None:
        """Eight 120 KiB edits: the first three keep their change, the rest arrive without it, in one frame."""
        session_id: str = str(uuid4())
        await register_session_metadata(
            history_store=session_history_store, session_id=session_id, workdir=tmp_path
        )
        half_bytes: int = 60 * 1024
        for index in range(8):
            await append_history_event(
                history_store=session_history_store,
                session_id=session_id,
                kind="tool_call",
                payload=SessionHistoryEventPayloadDAO(
                    tool_name="edit",
                    tool_call_id=f"call-{index}",
                    tool_input={
                        "path": f"f{index}.py",
                        "edits": [{"oldText": '"' * half_bytes, "newText": "\\" * half_bytes}],
                    },
                ),
            )

        response: JsonFrame = await desktop_helper.request(
            operation="read_session_history", payload={"session_id": session_id, "after_sequence": 0}
        )

        assert response["outcome"] == "ok"
        events: list[JsonFrame] = response["payload"]["events"]
        assert len(events) >= 4
        assert [event["tool_file_change"] is not None for event in events[:4]] == [True, True, True, False]
        assert all(event["tool_input_preview"] for event in events)
        assert len(json.dumps(response, ensure_ascii=False).encode("utf-8")) < MAX_FRAME_BYTES

    async def test_follow_tick_carries_the_change_of_a_new_write(
        self,
        desktop_helper: DesktopHelperProcess,
        session_history_store: FilesystemSessionHistoryStore,
        tmp_path: Path,
    ) -> None:
        """A write appended after the subscription arrives with its content."""
        session_id: str = str(uuid4())
        await register_session_metadata(
            history_store=session_history_store, session_id=session_id, workdir=tmp_path
        )
        subscribed: JsonFrame = await desktop_helper.request(
            operation="follow_session_history", payload={"session_id": session_id, "after_sequence": 0}
        )
        assert subscribed["outcome"] == "ok"

        await append_history_event(
            history_store=session_history_store,
            session_id=session_id,
            kind="tool_call",
            payload=SessionHistoryEventPayloadDAO(
                tool_name="write",
                tool_call_id="call-1",
                tool_input={"path": "new.txt", "content": "one\ntwo\n"},
            ),
        )
        frame: JsonFrame = await desktop_helper.read_frame()

        assert frame["event"] == "history_events"
        [write_view] = frame["payload"]["page"]["events"]
        assert write_view["tool_file_change"] == {
            "operation": "write",
            "path": "new.txt",
            "edits": [],
            "content": "one\ntwo\n",
        }


class TestRejectsInvalidRequests:
    """A6: each invalid request gets a named error, and the helper keeps serving."""

    async def test_rejects_invalid_requests(
        self,
        desktop_helper: DesktopHelperProcess,
        session_history_store: FilesystemSessionHistoryStore,
        tmp_path: Path,
    ) -> None:
        """Unknown session, bad UUID, unknown operation, bad version, bad JSON and an oversized line."""
        unknown_session_id: str = str(uuid4())

        unknown_session = await desktop_helper.request(
            operation="read_session_history",
            payload={"session_id": unknown_session_id, "after_sequence": 0},
        )
        assert unknown_session["outcome"] == "error"
        assert unknown_session["error"]["code"] == "session_not_found"
        await _assert_still_serving(desktop_helper=desktop_helper)

        bad_uuid = await desktop_helper.request(
            operation="read_session_history",
            payload={"session_id": "not-a-uuid", "after_sequence": 0},
        )
        assert bad_uuid["error"]["code"] == "invalid_request"
        await _assert_still_serving(desktop_helper=desktop_helper)

        unknown_operation = await desktop_helper.request(operation="teleport_session", payload={})
        assert unknown_operation["error"]["code"] == "unknown_operation"
        await _assert_still_serving(desktop_helper=desktop_helper)

        # send_prompt is served (113.a.2.2): an empty payload is invalid_request, not unknown_operation.
        send_prompt = await desktop_helper.request(operation="send_prompt", payload={})
        assert send_prompt["error"]["code"] == "invalid_request"
        await _assert_still_serving(desktop_helper=desktop_helper)

        request_id: str = await desktop_helper.send_request(operation="list_sessions", protocol_version=2)
        wrong_version = await desktop_helper.read_frame()
        assert wrong_version["request_id"] == request_id
        assert wrong_version["error"]["code"] == "unsupported_version"
        await _assert_still_serving(desktop_helper=desktop_helper)

        await desktop_helper.send_line(raw=b"{not json")
        not_json = await desktop_helper.read_frame()
        assert not_json["request_id"] is None
        assert not_json["error"]["code"] == "invalid_request"
        await _assert_still_serving(desktop_helper=desktop_helper)

        oversized_payload: str = "x" * (MAX_FRAME_BYTES + 1024 * 1024)
        oversized_line: bytes = json.dumps(
            {
                "protocol_version": 1,
                "request_id": str(uuid4()),
                "operation": "list_sessions",
                "payload": {"pad": oversized_payload},
            }
        ).encode("utf-8")
        await desktop_helper.send_line(raw=oversized_line)
        too_large = await desktop_helper.read_frame()
        assert too_large["request_id"] is None
        assert too_large["error"]["code"] == "frame_too_large"
        await _assert_still_serving(desktop_helper=desktop_helper)


async def _assert_still_serving(*, desktop_helper: DesktopHelperProcess) -> None:
    """Prove the helper answers a normal request after an error.

    Args:
        desktop_helper (DesktopHelperProcess): Helper under test.
    """
    listing: JsonFrame = await desktop_helper.request(operation="list_sessions")
    assert listing["outcome"] == "ok"


class TestStdoutCarriesOnlyFrames:
    """A7: output written to sys.stdout by code inside the helper never corrupts the frames."""

    async def test_stdout_carries_only_frames(self, tmp_path: Path) -> None:
        """A library printing during a request lands on stderr; every stdout line is a frame."""
        async with desktop_helper_process(
            argv=NOISY_HELPER_ARGV, stderr_path=tmp_path / "noisy-helper.stderr"
        ) as helper:
            first: JsonFrame = await helper.request(operation="list_sessions")
            second: JsonFrame = await helper.request(operation="list_sessions")
            helper.close_stdin()
            exit_code: int = await helper.wait()

        assert first["outcome"] == "ok"
        assert second["outcome"] == "ok"
        assert exit_code == 0
        stderr_text: str = (tmp_path / "noisy-helper.stderr").read_text(encoding="utf-8")
        assert "library noise on stdout" in stderr_text


class TestEndOfInputStopsHelperOnly:
    """A8: closing stdin stops the helper with exit 0 and leaves the TUI lease alone."""

    async def test_eof_stops_helper_only(
        self,
        session_history_store: FilesystemSessionHistoryStore,
        lease_store: SessionOwnershipLeaseStore,
        channel_gateway: ChannelGateway,
        tmp_path: Path,
    ) -> None:
        """The helper exits 0 and the owner.json bytes are unchanged afterwards."""
        session_id: str = str(uuid4())
        await register_session_metadata(
            history_store=session_history_store, session_id=session_id, workdir=tmp_path
        )
        await open_live_signals(lease_store=lease_store, gateway=channel_gateway, session_id=session_id)
        lease_path: Path = session_history_store.root / session_id / "owner.json"
        lease_bytes_before: bytes = lease_path.read_bytes()

        async with desktop_helper_process(argv=HELPER_ARGV, stderr_path=tmp_path / "helper.stderr") as helper:
            await helper.request(operation="list_sessions")
            helper.close_stdin()
            exit_code: int = await helper.wait()

        assert exit_code == 0
        assert lease_path.read_bytes() == lease_bytes_before
        assert await lease_store.read(session_id=session_id) is not None
