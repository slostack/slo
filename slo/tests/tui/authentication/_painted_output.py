"""Read what the Textual compositor actually painted, for authentication pilot tests.

The authentication defects were "instructions never appear" and "the URL is not a
link", which widget model state cannot prove. These helpers read the compositor's
painted strips instead. Shared by the screen, device E2E and authorization link tests
so one compositor-reading implementation exists.
"""

from __future__ import annotations

import time
from typing import Callable, Optional

from rich.segment import Segment
from textual.app import App
from textual.geometry import Region
from textual.pilot import Pilot
from textual.strip import Strip
from textual.widget import Widget

_PAINT_ATTEMPTS: int = 100
_PAINT_ATTEMPT_DELAY_SECONDS: float = 0.05

# Longest a Pilot test waits for a condition before it fails. The CI runner shares
# 6 vCPUs between two parallel jobs, so rendering and background runs are slower
# there than locally. A wait returns on the first poll that sees its condition, so
# this ceiling costs nothing while the code under test is healthy.
TUI_CONDITION_TIMEOUT_SECONDS: float = 12.0


def painted_widget_strips(*, app: App, widget: Widget) -> list[Strip]:
    """Return the painted rows inside one widget's on-screen region.

    WHO: Authorization link painting tests and the device E2E journey.
    WHEN: After a pilot pause, once the presentation has rendered.

    Args:
        app (App): Running harness app whose compositor is read.
        widget (Widget): Widget whose region is cropped out.

    Returns:
        list[Strip]: One cropped strip per painted row of the widget.
    """
    strips: list[Strip] = app.screen._compositor.render_strips()
    region: Region = widget.region.intersection(app.screen.region)
    return [strips[row].crop(start=region.x, end=region.right) for row in range(region.y, region.bottom)]


def painted_text(*, strips: list[Strip]) -> str:
    """Join painted cells without whitespace so wrapped text compares as one string.

    WHO: Painting assertions and ``wait_until_painted``.
    WHEN: After the strips were read from the compositor.

    Args:
        strips (list[Strip]): Painted rows to join.

    Returns:
        str: Whitespace-free painted text.
    """
    return "".join("".join(strip.text.split()) for strip in strips)


def assert_widget_painted(*, app: App, widget: Widget, text: str) -> None:
    """Assert complete expected text in a widget's actual visible compositor cells.

    Called by mounted acceptance tests after their result/paint barrier. Widget
    model text is deliberately insufficient: hidden or clipped output must fail.

    Args:
        app (App): Mounted test application.
        widget (Widget): Status or transcript widget to inspect.
        text (str): Complete safe message expected in the viewport.

    Raises:
        AssertionError: The viewport does not contain the complete widget message.
    """
    painted = painted_text(strips=painted_widget_strips(app=app, widget=widget))
    assert "".join(text.split()) in painted, f"Expected widget paint: {text!r}; got {painted!r}"


def painted_link_targets(*, strips: list[Strip]) -> set[str]:
    """Collect every OSC 8 hyperlink target carried by painted segments.

    WHO: Authorization link painting tests and the device E2E journey.
    WHEN: After the strips were read from the compositor.

    Args:
        strips (list[Strip]): Painted rows to inspect.

    Returns:
        set[str]: Link targets found on the painted segments.
    """
    segments: list[Segment] = [segment for strip in strips for segment in strip]
    return {segment.style.link for segment in segments if segment.style is not None and segment.style.link}


async def wait_for_condition(
    *,
    pilot: Pilot,
    predicate: Callable[[], bool],
    description: str,
    read_last_value: Optional[Callable[[], object]] = None,
) -> None:
    """Pause until ``predicate`` holds, or fail after ``TUI_CONDITION_TIMEOUT_SECONDS``.

    Fixed-count ``pilot.pause()`` loops lose the render race under parallel test
    execution, where cross-process CPU contention delays mounting past any chosen
    pause count. Poll the observable condition instead so the wait adapts to load.
    The bound is wall-clock time, not a poll count, because each pause itself
    takes longer on a loaded runner.

    WHO: Pilot tests that assert on asynchronously mounted widgets or background runs.
    WHEN: After an action whose visible result arrives from a background task, and
        before the assertion that needs that result.

    Args:
        pilot (Pilot): Pilot driving the harness.
        predicate (Callable[[], bool]): Condition polled after each pause.
        description (str): Human-readable condition named in the failure message.
        read_last_value (Optional[Callable[[], object]], optional): Reads the value the
            predicate checks; its repr is added to the failure message. Defaults to None.

    Raises:
        AssertionError: The condition never held within ``TUI_CONDITION_TIMEOUT_SECONDS``.
    """
    deadline: float = time.monotonic() + TUI_CONDITION_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        await pilot.pause(_PAINT_ATTEMPT_DELAY_SECONDS)
        if predicate():
            return
    last_value: str = "not read" if read_last_value is None else repr(read_last_value())
    raise AssertionError(
        f"Condition never held within {TUI_CONDITION_TIMEOUT_SECONDS} s: {description}; "
        f"last value: {last_value}"
    )


async def wait_until_painted(*, pilot: Pilot, text: str, widget: Optional[Widget] = None) -> str:
    """Pause until the viewport paints ``text`` (whitespace-insensitive) or a bounded wait lapses.

    WHO: Screen and device E2E tests whose presentation arrives from a background task.
    WHEN: After the pilot selected a sign-in method.

    Args:
        pilot (Pilot): Pilot driving the harness.
        text (str): Text expected on screen.
        widget (Optional[Widget]): Restrict to this painted region so borders do not
            interrupt wrapped text. Defaults to the entire viewport.

    Returns:
        str: The last whitespace-free painted viewport text, for the caller's assertion.
    """
    expected: str = "".join(text.split())
    painted: str = ""
    for _attempt in range(_PAINT_ATTEMPTS):
        await pilot.pause(_PAINT_ATTEMPT_DELAY_SECONDS)
        strips = (
            pilot.app.screen._compositor.render_strips()
            if widget is None
            else painted_widget_strips(app=pilot.app, widget=widget)
        )
        painted = painted_text(strips=strips)
        if expected in painted:
            return painted
    return painted
