"""Measure streaming answer render cost and prompt latency in a headless Slo TUI.

WHAT: Streams a fixed Markdown answer (2k, 9k and 27k characters by default) in 13-character
    deltas into one mounted ``AssistantStreamBlock`` at the real 30 fps flush, while a pilot presses
    one key in ``PromptInputComponent`` every 50 ms. For every answer flush it times the compile, the
    theme lookup, and ``Static.update`` through the end of the next screen layout/paint. It also times
    the key-to-next-paint latency, the completed-truth boundary and the aborted-answer replay path.
WHO: Developers run it by hand before and after each spec 116 slice (``--label baseline``,
    ``--label 116.a.1`` ...). It is not a test and has no pass/fail threshold.
WHEN: Writes ``benchmarks/116/<label>-<git-sha>.json`` and prints a p50/p95/max table.

The timings come from ``time.perf_counter_ns`` wrappers installed around the existing calls in this
process only; production code is not modified. The compile wrapper covers
``MarkdownContentCompiler.compile`` and, when present, ``StreamingMarkdownCompiler.compile_update``
and ``compile_final``; nested calls are counted once.

Run from the application root::

    set -a && . ./environments/tests.env && set +a && export SLO_HERDR_DISABLED=1
    PYTHONPATH="$PWD" poetry run python scripts/bench_stream_render.py --label baseline
"""

from __future__ import annotations

import argparse
import asyncio
import json
import platform
import subprocess
import sys
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional
from uuid import uuid4

from langchain_core.messages import AIMessage
from textual import events
from textual.pilot import Pilot
from textual.screen import Screen

from src.agents.providers.faux import FauxChatModel
from src.agents.slo_agent.agent import SloAgent
from src.agents.slo_agent.sessions.service import SloAgentSession
from src.tui.app import SloTUI
from src.tui.components.chat_transcript.component import ChatTranscriptComponent
from src.tui.components.prompt_input.component import PromptInputComponent
from src.tui.widgets import assistant_stream_block as answer_module
from src.tui.widgets import markdown_content_compiler as compiler_module
from src.tui.widgets.assistant_stream_block import AssistantAnswerBody, AssistantStreamBlock

STREAM_UNIT: str = (
    "# Unit\n\n"
    "This is a paragraph with **bold** words and `inline code` for incremental rendering "
    "and a stable, bounded live tail xyz123456789012.\n\n"
    "- first item\n- second item\n\n"
    "```python\nvalue = 1\nprint(value)\n```\n\n"
)
"""Same literal as ``tests/tui/streaming_markdown_corpus.STREAM_UNIT`` (kept here so the baseline runs
before that module and the streaming compiler exist)."""

MIXED_CONTENT: str = (
    "| name | value |\n|---|---:|\n| alpha | **1** |\n| beta | 2 |\n\n"
    "1. first step\n2. second step with `code`\n\n"
    "> quoted note with a [link](https://example.test)\n\n"
    "```diff\n-old line\n+new line\n```\n\n"
)
DELTA_SIZE: int = 13
KEY_INTERVAL_SECONDS: float = 0.05
TERMINAL_REPEATS: int = 5
DEFAULT_SIZES: tuple[int, ...] = (2_000, 9_000, 27_000)


@dataclass
class FlushRecord:
    """Timings for one answer flush of the streamed block.

    Attributes:
        compile_ns (int): Time spent compiling inside the flush.
        theme_ns (int): Time spent resolving theme spans inside the flush.
        update_started_ns (Optional[int]): Clock value when ``Static.update`` started, if it ran.
        paint_finished_ns (Optional[int]): Clock value when the next screen update finished.
        compiled_characters (Optional[int]): Characters the streaming compiler reported, if any.
    """

    compile_ns: int = 0
    theme_ns: int = 0
    update_started_ns: Optional[int] = None
    paint_finished_ns: Optional[int] = None
    compiled_characters: Optional[int] = None


@dataclass
class ScopeRecord:
    """Compile and theme time accumulated inside one timed scope.

    Attributes:
        compile_ns (int): Compile time inside the scope.
        theme_ns (int): Theme lookup time inside the scope.
    """

    compile_ns: int = 0
    theme_ns: int = 0


@dataclass
class KeyRecord:
    """One pilot key press and when the prompt painted it.

    Attributes:
        sent_ns (int): Clock value just before the pilot sent the key.
        handled_ns (Optional[int]): Clock value when the prompt finished handling it.
        paint_finished_ns (Optional[int]): Clock value when the next screen update finished.
    """

    sent_ns: int
    handled_ns: Optional[int] = None
    paint_finished_ns: Optional[int] = None


@dataclass
class RenderProbe:
    """Process-local measurement state shared by the wrappers.

    Attributes:
        block (Optional[AssistantStreamBlock]): The streamed block whose flushes are recorded.
        flushes (list[FlushRecord]): Completed flush records for the current size.
        scope (Optional[FlushRecord | ScopeRecord]): Where compile and theme time is added now.
        compile_depth (int): Nesting depth of compile calls, so nested calls count once.
        pending_paints (list[FlushRecord | KeyRecord]): Records waiting for the next screen update.
        sent_keys (deque[KeyRecord]): Keys sent but not yet handled by the prompt.
        keys (list[KeyRecord]): Every key record for the current size.
    """

    block: Optional[AssistantStreamBlock] = None
    flushes: list[FlushRecord] = field(default_factory=list)
    scope: Optional[FlushRecord | ScopeRecord] = None
    compile_depth: int = 0
    pending_paints: list[FlushRecord | KeyRecord] = field(default_factory=list)
    sent_keys: deque[KeyRecord] = field(default_factory=deque)
    keys: list[KeyRecord] = field(default_factory=list)


PROBE: RenderProbe = RenderProbe()


def _timed_compile(*, original: Callable[..., Any]) -> Callable[..., Any]:
    """Wrap one compile entry point so its outermost call adds to the current scope."""

    def wrapper(*args: Any, **kwargs: Any) -> Any:
        """Time the outermost compile call and record streaming character counts."""
        PROBE.compile_depth += 1
        started: int = time.perf_counter_ns()
        try:
            result: Any = original(*args, **kwargs)
        finally:
            PROBE.compile_depth -= 1
        elapsed: int = time.perf_counter_ns() - started
        if PROBE.compile_depth == 0 and PROBE.scope is not None:
            PROBE.scope.compile_ns += elapsed
            characters: Optional[int] = getattr(result, "compiled_characters", None)
            if isinstance(PROBE.scope, FlushRecord) and characters is not None:
                PROBE.scope.compiled_characters = characters
        return result

    return wrapper


def _timed_theme(*, original: Callable[..., Any]) -> Callable[..., Any]:
    """Wrap ``_resolve_semantic_spans`` so its time adds to the current scope."""

    def wrapper(**kwargs: Any) -> Any:
        """Time one theme lookup."""
        started: int = time.perf_counter_ns()
        result: Any = original(**kwargs)
        if PROBE.scope is not None:
            PROBE.scope.theme_ns += time.perf_counter_ns() - started
        return result

    return wrapper


def _install_probes() -> None:
    """Wrap the existing compile, theme, update, flush, key and paint calls in this process."""
    compiler_class: Any = compiler_module.MarkdownContentCompiler
    compiler_class.compile = classmethod(
        _timed_compile(original=compiler_class.compile.__func__)  # type: ignore[attr-defined]
    )
    streaming_class: Any = getattr(compiler_module, "StreamingMarkdownCompiler", None)
    if streaming_class is not None:
        streaming_class.compile_update = _timed_compile(original=streaming_class.compile_update)
        streaming_class.compile_final = _timed_compile(original=streaming_class.compile_final)
    theme_owners: list[Any] = [answer_module]
    try:
        from src.tui.widgets import compiled_markdown_body as body_module

        theme_owners.append(body_module)
    except ImportError:
        pass
    for owner in theme_owners:
        if hasattr(owner, "_resolve_semantic_spans"):
            owner._resolve_semantic_spans = _timed_theme(original=owner._resolve_semantic_spans)
    _install_flush_probe()
    _install_update_probe()
    _install_key_probe()
    _install_paint_probe()


def _install_flush_probe() -> None:
    """Record one ``FlushRecord`` per rendering flush of the streamed block."""
    original: Callable[[AssistantStreamBlock], None] = AssistantStreamBlock._flush_dirty_regions

    def wrapper(self: AssistantStreamBlock) -> None:
        """Scope compile/theme time to this flush when it is the streamed block's."""
        if self is not PROBE.block or PROBE.scope is not None:
            original(self)
            return
        record: FlushRecord = FlushRecord()
        PROBE.scope = record
        try:
            original(self)
        finally:
            PROBE.scope = None
        if record.update_started_ns is not None:
            PROBE.flushes.append(record)

    AssistantStreamBlock._flush_dirty_regions = wrapper  # type: ignore[method-assign]


def _install_update_probe() -> None:
    """Mark when the answer body's ``Static.update`` starts inside a recorded flush."""
    original: Callable[..., None] = AssistantAnswerBody.update

    def wrapper(self: AssistantAnswerBody, *args: Any, **kwargs: Any) -> None:
        """Start the update-through-paint clock for the current flush."""
        if isinstance(PROBE.scope, FlushRecord) and PROBE.scope.update_started_ns is None:
            PROBE.scope.update_started_ns = time.perf_counter_ns()
            PROBE.pending_paints.append(PROBE.scope)
        original(self, *args, **kwargs)

    AssistantAnswerBody.update = wrapper  # type: ignore[assignment]


def _install_key_probe() -> None:
    """Mark when the prompt finishes handling each pilot key."""
    original: Callable[[PromptInputComponent, events.Key], Awaitable[None]] = PromptInputComponent._on_key

    async def wrapper(self: PromptInputComponent, event: events.Key) -> None:
        """Pair the handled key with the oldest sent key."""
        await original(self, event)
        if PROBE.sent_keys:
            record: KeyRecord = PROBE.sent_keys.popleft()
            record.handled_ns = time.perf_counter_ns()
            PROBE.pending_paints.append(record)

    PromptInputComponent._on_key = wrapper  # type: ignore[method-assign]


def _install_paint_probe() -> None:
    """Finish every pending record when the next screen layout/paint completes."""
    original: Callable[[Screen[Any]], None] = Screen._on_timer_update

    def wrapper(self: Screen[Any]) -> None:
        """Run Textual's screen update, then stamp the records it painted."""
        original(self)
        if not PROBE.pending_paints:
            return
        finished: int = time.perf_counter_ns()
        for record in PROBE.pending_paints:
            record.paint_finished_ns = finished
        PROBE.pending_paints.clear()

    Screen._on_timer_update = wrapper  # type: ignore[method-assign]


def build_answer(*, size: int) -> str:
    """Return exactly ``size`` characters of repeated stream unit plus mixed Markdown."""
    section: str = STREAM_UNIT + MIXED_CONTENT
    return (section * (size // len(section) + 1))[:size]


def summarize(*, values_ms: list[float]) -> dict[str, Optional[float]]:
    """Return nearest-rank p50, p95 and max for one metric, plus its sample count."""
    if not values_ms:
        return {"count": 0, "p50": None, "p95": None, "max": None}
    ordered: list[float] = sorted(values_ms)

    def rank(*, fraction: float) -> float:
        """Return the nearest-rank percentile."""
        index: int = max(0, min(len(ordered) - 1, int(round(fraction * len(ordered) + 0.5)) - 1))
        return round(ordered[index], 3)

    return {
        "count": len(ordered),
        "p50": rank(fraction=0.50),
        "p95": rank(fraction=0.95),
        "max": rank(fraction=1.0),
    }


def _ms(*, nanoseconds: int) -> float:
    """Convert nanoseconds to milliseconds."""
    return nanoseconds / 1_000_000


async def _wait_until(*, pilot: Pilot[Any], predicate: Callable[[], bool], timeout_seconds: float) -> None:
    """Poll the app until ``predicate`` holds, bounded by ``timeout_seconds``."""
    async with asyncio.timeout(timeout_seconds):
        while not predicate():
            await pilot.pause(delay=0.01)


async def _press_keys_while(*, pilot: Pilot[Any], streaming: asyncio.Event) -> None:
    """Send one key every 50 ms through the pilot until streaming ends."""
    presses: set[asyncio.Task[None]] = set()

    async def press_one() -> None:
        """Record the send time and press one printable key."""
        record: KeyRecord = KeyRecord(sent_ns=time.perf_counter_ns())
        PROBE.sent_keys.append(record)
        PROBE.keys.append(record)
        await pilot.press("x")

    while not streaming.is_set():
        task: asyncio.Task[None] = asyncio.create_task(press_one())
        presses.add(task)
        task.add_done_callback(presses.discard)
        await asyncio.sleep(KEY_INTERVAL_SECONDS)
    if presses:
        await asyncio.gather(*presses)


async def _stream_answer(*, block: AssistantStreamBlock, answer: str, delta_interval_seconds: float) -> None:
    """Append ``answer`` in 13-character deltas at a fixed producer rate."""
    for offset in range(0, len(answer), DELTA_SIZE):
        block.append_text(delta=answer[offset : offset + DELTA_SIZE])
        await asyncio.sleep(delta_interval_seconds)


async def _measure_terminal_paths(
    *, transcript: ChatTranscriptComponent, block: AssistantStreamBlock, answer: str
) -> dict[str, Any]:
    """Time completed truth on the streamed block, a direct full compile, and replay set_answer -> abort."""
    finalize_scope: ScopeRecord = ScopeRecord()
    PROBE.scope = finalize_scope
    started: int = time.perf_counter_ns()
    block.finalize(final_text=answer)
    finalize_ns: int = time.perf_counter_ns() - started
    PROBE.scope = None
    full_compile_ms: list[float] = []
    for _ in range(TERMINAL_REPEATS):
        started = time.perf_counter_ns()
        compiler_module.MarkdownContentCompiler.compile(raw_markdown=answer)
        full_compile_ms.append(_ms(nanoseconds=time.perf_counter_ns() - started))
    replay_total_ms: list[float] = []
    replay_compile_ms: list[float] = []
    for _ in range(TERMINAL_REPEATS):
        replay_block: AssistantStreamBlock = await transcript.mount_assistant_block()
        replay_scope: ScopeRecord = ScopeRecord()
        PROBE.scope = replay_scope
        started = time.perf_counter_ns()
        replay_block.set_answer(content=answer)
        replay_block.mark_aborted()
        replay_total_ms.append(_ms(nanoseconds=time.perf_counter_ns() - started))
        PROBE.scope = None
        replay_compile_ms.append(_ms(nanoseconds=replay_scope.compile_ns))
        await replay_block.remove()
    return {
        "completed_truth_finalize_ms": round(_ms(nanoseconds=finalize_ns), 3),
        "completed_truth_finalize_compile_ms": round(_ms(nanoseconds=finalize_scope.compile_ns), 3),
        "completed_truth_full_compile_ms": summarize(values_ms=full_compile_ms),
        "replay_set_answer_mark_aborted_ms": summarize(values_ms=replay_total_ms),
        "replay_set_answer_mark_aborted_compile_ms": summarize(values_ms=replay_compile_ms),
    }


async def _measure_size(
    *, app: SloTUI, pilot: Pilot[Any], size: int, delta_interval_seconds: float
) -> dict[str, Any]:
    """Stream one answer size while typing, then measure its terminal paths."""
    transcript: ChatTranscriptComponent = app.query_one(ChatTranscriptComponent)
    prompt: PromptInputComponent = app.query_one(PromptInputComponent)
    prompt.load_text("")
    prompt.focus()
    await pilot.pause()
    PROBE.flushes = []
    PROBE.keys = []
    PROBE.sent_keys.clear()
    answer: str = build_answer(size=size)
    block: AssistantStreamBlock = await transcript.mount_assistant_block()
    PROBE.block = block
    streaming_done: asyncio.Event = asyncio.Event()
    typing: asyncio.Task[None] = asyncio.create_task(_press_keys_while(pilot=pilot, streaming=streaming_done))
    started: int = time.perf_counter_ns()
    await _stream_answer(block=block, answer=answer, delta_interval_seconds=delta_interval_seconds)
    await _wait_until(
        pilot=pilot, predicate=lambda: block._last_rendered_answer == answer, timeout_seconds=120.0
    )
    stream_ns: int = time.perf_counter_ns() - started
    streaming_done.set()
    await typing
    await _wait_until(
        pilot=pilot,
        predicate=lambda: not PROBE.pending_paints and not PROBE.sent_keys,
        timeout_seconds=30.0,
    )
    PROBE.block = None
    painted: list[FlushRecord] = [
        record for record in PROBE.flushes if record.update_started_ns and record.paint_finished_ns
    ]
    keys: list[KeyRecord] = [record for record in PROBE.keys if record.paint_finished_ns is not None]
    result: dict[str, Any] = {
        "size": size,
        "stream_wall_ms": round(_ms(nanoseconds=stream_ns), 3),
        "flush_count": len(PROBE.flushes),
        "flush_compile_ms": summarize(values_ms=[_ms(nanoseconds=r.compile_ns) for r in PROBE.flushes]),
        "flush_theme_ms": summarize(values_ms=[_ms(nanoseconds=r.theme_ns) for r in PROBE.flushes]),
        "flush_update_through_paint_ms": summarize(
            values_ms=[_ms(nanoseconds=r.paint_finished_ns - r.update_started_ns) for r in painted]  # type: ignore[operator]
        ),
        "flush_compiled_characters": summarize(
            values_ms=[
                float(r.compiled_characters) for r in PROBE.flushes if r.compiled_characters is not None
            ]
        ),
        "key_count": len(PROBE.keys),
        "key_to_paint_ms": summarize(
            values_ms=[_ms(nanoseconds=r.paint_finished_ns - r.sent_ns) for r in keys]  # type: ignore[operator]
        ),
    }
    result.update(await _measure_terminal_paths(transcript=transcript, block=block, answer=answer))
    await block.remove()
    return result


def _git_sha() -> str:
    """Return the short HEAD commit of this checkout."""
    return subprocess.run(
        ["git", "rev-parse", "--short", "HEAD"], capture_output=True, text=True, check=True
    ).stdout.strip()


def _git_is_dirty() -> bool:
    """Return whether the checkout has uncommitted changes (the run measures the worktree)."""
    status: str = subprocess.run(
        ["git", "status", "--porcelain"], capture_output=True, text=True, check=True
    ).stdout
    return bool(status.strip())


async def run_benchmark(*, sizes: tuple[int, ...], delta_interval_seconds: float) -> list[dict[str, Any]]:
    """Start a headless SloTUI with a FauxChatModel and measure every requested size."""
    _install_probes()
    session: SloAgentSession = SloAgentSession(
        agent=SloAgent(llm=FauxChatModel(responses=[AIMessage(content="unused")])),
        workdir=Path(".").resolve(),
        session_id=str(uuid4()),
    )
    app: SloTUI = SloTUI(session=session)
    results: list[dict[str, Any]] = []
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        for size in sizes:
            results.append(
                await _measure_size(
                    app=app, pilot=pilot, size=size, delta_interval_seconds=delta_interval_seconds
                )
            )
    return results


def print_table(*, results: list[dict[str, Any]]) -> None:
    """Print p50 / p95 / max per metric and size."""
    metrics: tuple[str, ...] = (
        "flush_compile_ms",
        "flush_theme_ms",
        "flush_update_through_paint_ms",
        "flush_compiled_characters",
        "key_to_paint_ms",
        "completed_truth_full_compile_ms",
        "replay_set_answer_mark_aborted_ms",
        "replay_set_answer_mark_aborted_compile_ms",
    )
    print(f"{'metric':44} {'size':>6} {'n':>5} {'p50':>10} {'p95':>10} {'max':>10}")
    for result in results:
        for metric in metrics:
            summary: dict[str, Optional[float]] = result[metric]
            print(
                f"{metric:44} {result['size']:>6} {summary['count']!s:>5} "
                f"{summary['p50']!s:>10} {summary['p95']!s:>10} {summary['max']!s:>10}"
            )
        print(
            f"{'completed_truth_finalize_ms (compile)':44} {result['size']:>6} {'1':>5} "
            f"{result['completed_truth_finalize_ms']!s:>10} ({result['completed_truth_finalize_compile_ms']})"
        )


def main() -> None:
    """Parse arguments, run the benchmark and write its JSON file."""
    parser: argparse.ArgumentParser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--label", required=True, help="Run name, e.g. baseline or 116.a.1")
    parser.add_argument(
        "--sizes", default=",".join(str(size) for size in DEFAULT_SIZES), help="Comma-separated answer sizes"
    )
    parser.add_argument(
        "--delta-interval-ms", type=float, default=10.0, help="Producer pause after each 13-char delta"
    )
    parser.add_argument("--output-dir", default="benchmarks/116", help="Directory for the JSON result")
    arguments: argparse.Namespace = parser.parse_args()
    sizes: tuple[int, ...] = tuple(int(value) for value in arguments.sizes.split(","))
    results: list[dict[str, Any]] = asyncio.run(
        run_benchmark(sizes=sizes, delta_interval_seconds=arguments.delta_interval_ms / 1000)
    )
    sha: str = _git_sha()
    output: Path = Path(arguments.output_dir) / f"{arguments.label}-{sha}.json"
    output.parent.mkdir(parents=True, exist_ok=True)
    document: dict[str, Any] = {
        "label": arguments.label,
        "git_sha": sha,
        "worktree_dirty": _git_is_dirty(),
        "python": sys.version.split()[0],
        "platform": platform.platform(),
        "delta_size": DELTA_SIZE,
        "delta_interval_ms": arguments.delta_interval_ms,
        "key_interval_ms": KEY_INTERVAL_SECONDS * 1000,
        "flush_interval_ms": round(answer_module._STREAM_FLUSH_INTERVAL_SECONDS * 1000, 3),
        "terminal_size": [120, 40],
        "results": results,
    }
    output.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
    print_table(results=results)
    print(f"wrote {output}")


if __name__ == "__main__":
    main()
