"""Notice when the owner stops receiving frames, even if its event loop is blocked."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable


class SilenceWatchdog:
    """A one-shot silence deadline for the process lifetime of a proxy or installer."""

    def __init__(
        self,
        *,
        silence_seconds: float,
        on_silence: Callable[[], None],
        clock: Callable[[], float] = time.monotonic,
        check_interval_seconds: float = 1.0,
    ) -> None:
        """Configure the deadline; nothing runs until ``start``.

        Args:
            silence_seconds (float): Seconds without a frame before ``on_silence`` runs.
            on_silence (Callable[[], None]): Called once, on the watchdog's daemon thread.
            clock (Callable[[], float]): Monotonic clock used for the deadline.
            check_interval_seconds (float): Upper bound on the delay between checks.
        """
        self._silence_seconds = silence_seconds
        self._on_silence = on_silence
        self._clock = clock
        self._check_interval_seconds = check_interval_seconds
        self._frame_lock = threading.Lock()
        self._last_frame_at: float = 0.0
        self._thread = threading.Thread(target=self._watch_frames, name="lsp-silence-watchdog", daemon=True)

    def start(self) -> None:
        """Start the silence deadline and arm the watchdog once before serving frames."""
        self.frame_received()
        self._thread.start()

    def frame_received(self) -> None:
        """Reset the silence deadline as soon as the owner's stdin reader sees a frame."""
        with self._frame_lock:
            self._last_frame_at = self._clock()

    def _watch_frames(self) -> None:
        """Check for expired silence, then call the owner once outside the frame lock."""
        while True:
            time.sleep(min(self._check_interval_seconds, self._silence_seconds))
            with self._frame_lock:
                if self._clock() - self._last_frame_at >= self._silence_seconds:
                    break
        self._on_silence()
