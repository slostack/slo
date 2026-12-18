"""Thinking text returned by Claude reaches the saved history before the answer."""

from pathlib import Path

import pytest

from tests.bridges.claude.test_response_boundaries import BlocksTransport, run_scripted_turns


async def test_thinking_text_reaches_history(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A2: thinking deltas with text are saved in events.jsonl ahead of the answer."""
    transport = BlocksTransport(
        scripts=[
            {
                "blocks": [("thinking", "Weigh both doors."), ("text", "Take the left door.")],
                "stop_reason": "end_turn",
                "result": "Take the left door.",
            }
        ]
    )
    turns, store = await run_scripted_turns(
        tmp_path=tmp_path, monkeypatch=monkeypatch, transport=transport, prompts=["puzzle"]
    )
    assert turns[0][-1].kind == "run_completed"
    events = await store.load_events(session_id="scripted")
    deltas = [e.payload for e in events if e.kind == "assistant_delta"]
    thinking_at = [i for i, d in enumerate(deltas) if d.delta_kind == "thinking_delta"]
    text_at = [i for i, d in enumerate(deltas) if d.delta_kind == "text_delta"]
    assert "Weigh both doors." in "".join(deltas[i].delta or "" for i in thinking_at)
    assert thinking_at and text_at and max(thinking_at) < min(text_at)
