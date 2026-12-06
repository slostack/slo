"""Equivalence, cost and guard tests for the incremental Markdown compiler (spec 116.a.1 A1–A10)."""

from __future__ import annotations

import logging
import random
from collections.abc import Iterator
from unittest.mock import patch

import pytest
from textual.content import Content
from textual.theme import Theme

from src.tui.theme import SLO_DARK_THEME, SLO_DEFAULT_THEME
from src.tui.widgets.markdown_content_compiler import (
    MarkdownContentCompiler,
    MarkdownContentDAO,
    MarkdownStreamFrameDAO,
    StreamingMarkdownCompiler,
    _resolve_semantic_spans,
)
from tests.tui.streaming_markdown_corpus import (
    EQUIVALENCE_CORPUS,
    RANDOM_FRAGMENTS,
    RANDOM_SEPARATORS,
    REFERENCE_EXCEPTION_CORPUS,
    STREAM_DELTA_SIZE,
    STREAM_UNIT,
    canonical_content,
    stream_prefixes,
)

_SEED: int = 116


def _single_characters() -> Iterator[int]:
    """Yield delta size 1 forever."""
    while True:
        yield 1


def _fixed_deltas(*, size: int) -> Iterator[int]:
    """Yield one fixed delta size forever."""
    while True:
        yield size


def _random_deltas(*, rng: random.Random, low: int, high: int) -> Iterator[int]:
    """Yield seeded random delta sizes in ``[low, high]`` forever."""
    while True:
        yield rng.randint(low, high)


def _assert_every_prefix_matches(*, source: str, delta_sizes: Iterator[int], name: str) -> None:
    """Stream ``source`` through one compiler and compare every frame with a full compile."""
    compiler: StreamingMarkdownCompiler = StreamingMarkdownCompiler()
    for prefix in stream_prefixes(source=source, delta_sizes=delta_sizes):
        frame: MarkdownStreamFrameDAO = compiler.compile_update(raw_markdown=prefix)
        full: MarkdownContentDAO = MarkdownContentCompiler.compile(raw_markdown=prefix)
        assert canonical_content(content=frame.content) == canonical_content(content=full), (name, prefix)


def _random_document(*, rng: random.Random) -> str:
    """Build one seeded random document from 3–14 fragments and separators."""
    fragment_count: int = rng.randint(3, 14)
    return "".join(
        rng.choice(RANDOM_FRAGMENTS) + rng.choice(RANDOM_SEPARATORS) for _ in range(fragment_count)
    )


class TestStreamingEquivalence:
    """Every streamed prefix matches a full compile in canonical span order (A1–A3)."""

    @pytest.mark.parametrize("name", sorted(EQUIVALENCE_CORPUS))
    def test_every_character_prefix_matches_a_full_compile(self, name: str) -> None:
        """A1: one character at a time."""
        _assert_every_prefix_matches(
            source=EQUIVALENCE_CORPUS[name], delta_sizes=_single_characters(), name=name
        )

    @pytest.mark.parametrize("name", sorted(EQUIVALENCE_CORPUS))
    def test_every_delta_prefix_matches_a_full_compile(self, name: str) -> None:
        """A2: seeded random deltas of 1–25 characters."""
        _assert_every_prefix_matches(
            source=EQUIVALENCE_CORPUS[name],
            delta_sizes=_random_deltas(rng=random.Random(_SEED), low=1, high=25),
            name=name,
        )

    def test_random_fragment_documents_match_a_full_compile(self) -> None:
        """A3: 150 seeded random documents streamed in 1–12 character deltas."""
        rng: random.Random = random.Random(_SEED)
        for index in range(150):
            source: str = _random_document(rng=rng)
            _assert_every_prefix_matches(
                source=source, delta_sizes=_random_deltas(rng=rng, low=1, high=12), name=f"random-{index}"
            )


class TestKnownExceptions:
    """The forward-reference exception lags while streaming and is repaired at completed truth (A4)."""

    def test_forward_reference_is_repaired_by_compile_final(self) -> None:
        """A4: some prefix differs from the full compile; compile_final equals it exactly."""
        source: str = REFERENCE_EXCEPTION_CORPUS["ref_forward"]
        compiler: StreamingMarkdownCompiler = StreamingMarkdownCompiler()
        differing_prefixes: list[str] = []
        for prefix in stream_prefixes(source=source, delta_sizes=_single_characters()):
            frame: MarkdownStreamFrameDAO = compiler.compile_update(raw_markdown=prefix)
            full: MarkdownContentDAO = MarkdownContentCompiler.compile(raw_markdown=prefix)
            if canonical_content(content=frame.content) != canonical_content(content=full):
                differing_prefixes.append(prefix)
        final: MarkdownStreamFrameDAO = compiler.compile_final(raw_markdown=source)
        assert differing_prefixes
        assert final.content == MarkdownContentCompiler.compile(raw_markdown=source)
        assert final.content.visible_text.startswith("See guide now.")


class TestCompileCost:
    """Per-update compile work does not grow with the answer (A5)."""

    @staticmethod
    def _stream_frames(*, source: str) -> list[MarkdownStreamFrameDAO]:
        """Stream ``source`` in fixed deltas and return every frame."""
        compiler: StreamingMarkdownCompiler = StreamingMarkdownCompiler()
        return [
            compiler.compile_update(raw_markdown=prefix)
            for prefix in stream_prefixes(source=source, delta_sizes=_fixed_deltas(size=STREAM_DELTA_SIZE))
        ]

    def test_compiled_characters_per_update_do_not_grow_with_answer_length(self) -> None:
        """A5: the 4-unit and 40-unit maxima are equal and bounded; the long run freezes."""
        short_frames: list[MarkdownStreamFrameDAO] = self._stream_frames(source=STREAM_UNIT * 4)
        long_frames: list[MarkdownStreamFrameDAO] = self._stream_frames(source=STREAM_UNIT * 40)
        short_max: int = max(frame.compiled_characters for frame in short_frames)
        long_max: int = max(frame.compiled_characters for frame in long_frames)
        assert short_max == long_max
        assert long_max <= 2 * (len(STREAM_UNIT) + STREAM_DELTA_SIZE)
        assert long_frames[-1].frozen_characters > 0


class TestStreamingGuards:
    """Rewritten prefixes, carriage returns and parser failures fall back safely (A6–A8)."""

    def test_rewritten_prefix_resets_the_frozen_part(self) -> None:
        """A6: a diverged prefix drops the frozen part and still matches the full compile."""
        compiler: StreamingMarkdownCompiler = StreamingMarkdownCompiler()
        first: MarkdownStreamFrameDAO = compiler.compile_update(raw_markdown="a\n\nb\n\nc\n")
        second: MarkdownStreamFrameDAO = compiler.compile_update(raw_markdown="X\n\nb")
        assert first.frozen_characters == 6
        assert second.frozen_characters == 0
        assert canonical_content(content=first.content) == canonical_content(
            content=MarkdownContentCompiler.compile(raw_markdown="a\n\nb\n\nc\n")
        )
        assert second.content == MarkdownContentCompiler.compile(raw_markdown="X\n\nb")

    def test_carriage_return_source_is_compiled_whole(self) -> None:
        """A7: a source containing CR is compiled whole without freezing."""
        source: str = EQUIVALENCE_CORPUS["crlf"]
        frame: MarkdownStreamFrameDAO = StreamingMarkdownCompiler().compile_update(raw_markdown=source)
        assert frame.frozen_characters == 0
        assert frame.is_full_compile is True
        assert frame.content == MarkdownContentCompiler.compile(raw_markdown=source)

    def test_parser_failure_falls_back_to_the_full_compile(self, caplog: pytest.LogCaptureFixture) -> None:
        """A8: a third-party parser failure logs without source and returns the full-compile fallback."""
        source: str = "# Heading\n\nconfidential words\n\nmore confidential words\n"
        compiler: StreamingMarkdownCompiler = StreamingMarkdownCompiler()
        assert compiler.compile_update(raw_markdown=source).frozen_characters > 0
        grown: str = source + "tail confidential words"
        with caplog.at_level(logging.WARNING):
            with patch(
                "src.tui.widgets.markdown_content_compiler.MarkdownIt.parse", side_effect=RuntimeError
            ):
                frame: MarkdownStreamFrameDAO = compiler.compile_update(raw_markdown=grown)
                expected: MarkdownContentDAO = MarkdownContentCompiler.compile(raw_markdown=grown)
        assert frame.content == expected
        assert frame.content.visible_text == grown
        assert frame.frozen_characters == 0
        assert "streaming_markdown_compilation_failed" in caplog.text
        assert "confidential" not in caplog.text


class TestCompileFinal:
    """Completed truth compiles each text once (A9)."""

    def test_compile_final_compiles_each_text_once(self) -> None:
        """A9: a cached full compile is reused; a frozen join is not a cache."""
        single: StreamingMarkdownCompiler = StreamingMarkdownCompiler()
        single.compile_update(raw_markdown="just one paragraph")
        single_final: MarkdownStreamFrameDAO = single.compile_final(raw_markdown="just one paragraph")
        multi_source: str = "a\n\nb\n\nc\n"
        multi: StreamingMarkdownCompiler = StreamingMarkdownCompiler()
        assert multi.compile_update(raw_markdown=multi_source).is_full_compile is False
        first_final: MarkdownStreamFrameDAO = multi.compile_final(raw_markdown=multi_source)
        second_final: MarkdownStreamFrameDAO = multi.compile_final(raw_markdown=multi_source)
        assert single_final.compiled_characters == 0
        assert first_final.compiled_characters == len(multi_source)
        assert second_final.compiled_characters == 0
        assert all(frame.is_full_compile for frame in (single_final, first_final, second_final))
        assert first_final.content == MarkdownContentCompiler.compile(raw_markdown=multi_source)


class TestSpanOrder:
    """Order-only span differences render identically in both Slo themes (A10)."""

    @staticmethod
    def _segments(*, content: MarkdownContentDAO, theme: Theme) -> list[object]:
        """Render compiled content with one theme's resolved styles."""
        spans = _resolve_semantic_spans(spans=content.spans, theme_variables=theme.variables)
        return list(Content(text=content.visible_text, spans=list(spans)).render_segments())

    def test_order_only_differences_render_identically(self) -> None:
        """A10: every order-only difference over the corpus renders the same segments."""
        order_only_differences: int = 0
        for name, source in sorted(EQUIVALENCE_CORPUS.items()):
            compiler: StreamingMarkdownCompiler = StreamingMarkdownCompiler()
            for prefix in stream_prefixes(source=source, delta_sizes=_single_characters()):
                frame: MarkdownStreamFrameDAO = compiler.compile_update(raw_markdown=prefix)
                full: MarkdownContentDAO = MarkdownContentCompiler.compile(raw_markdown=prefix)
                if frame.content.spans == full.spans:
                    continue
                order_only_differences += 1
                for theme in (SLO_DEFAULT_THEME, SLO_DARK_THEME):
                    assert self._segments(content=frame.content, theme=theme) == self._segments(
                        content=full, theme=theme
                    ), (name, prefix, theme.name)
        assert order_only_differences > 0
