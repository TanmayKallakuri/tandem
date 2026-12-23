"""How loud the microphone is, for the setup window. Nothing is recorded or kept: each
block of sound becomes one number and is dropped."""

from __future__ import annotations

import logging
import math
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from typing import TYPE_CHECKING, Any

from tandem.names import MAC

if TYPE_CHECKING:
    import numpy as np

    from .session import StreamFactory

log = logging.getLogger(__name__)

QUIET_DB, LOUD_DB = -58.0, -14.0  # what counts as silence and as a full-height line
MIC_ANSWER_S = 60.0  # how long to wait for an answer to the Mac's microphone question


def loudness(frame: np.ndarray) -> float:
    """0 (silence) to 1 (loud speech) for a block of 16-bit samples."""
    import numpy as np  # not at the top: the setup window shouldn't wait for it

    if not len(frame):
        return 0.0
    rms = math.sqrt(float(np.mean(np.square(frame.astype(np.float64))))) / 32768.0
    if rms <= 0:
        return 0.0
    return min(max((20 * math.log10(rms) - QUIET_DB) / (LOUD_DB - QUIET_DB), 0.0), 1.0)


class LevelMeter:
    """Opens one microphone at a time. Every audio call runs on one helper thread, in
    order, so switching quickly can't leave two open and the window never waits."""

    def __init__(self, *, stream_factory: StreamFactory | None = None,
                 device_resolver: Callable[[str], int | None] | None = None) -> None:
        self._factory = stream_factory
        self._resolve = device_resolver
        self._thread = ThreadPoolExecutor(1, thread_name_prefix="tandem-setup-audio")
        self._stream: Any = None
        self._peak = 0.0
        self._turn = 0  # of the latest open or close: an older one stops waiting

    def open(self, name: str) -> Future[bool]:
        """Listen to the microphone called ``name`` ("" = the default one) instead."""
        self._turn += 1
        return self._thread.submit(self._open, name, self._turn)

    def close(self) -> Future[None]:
        self._turn += 1
        return self._thread.submit(self._close)

    def run[T](self, fn: Callable[[], T]) -> Future[T]:
        """Any other audio call (listing devices), on the same thread and in order."""
        return self._thread.submit(fn)

    def shutdown(self) -> None:
        self.close()
        self._thread.shutdown(wait=False)

    def take(self) -> float:
        """The loudest moment since the last call."""
        peak, self._peak = self._peak, 0.0
        return peak

    def _open(self, name: str, turn: int) -> bool:
        self._close()
        if MAC and self._factory is None:
            from tandem.mac.speech import microphone_allowed

            # a stream opened without permission would only ever be silent
            if not microphone_allowed(MIC_ANSWER_S, lambda: turn != self._turn):
                return False
        stream = None
        try:
            from .session import _default_stream_factory, find_input_device

            device = (self._resolve or find_input_device)(name)
            stream = (self._factory or _default_stream_factory)(device, self._on_frame)
            stream.start()
        except Exception as exc:
            log.warning("could not open the microphone: %s", type(exc).__name__)
            self._end(stream)
            return False
        self._stream = stream
        return True

    def _close(self) -> None:
        stream, self._stream = self._stream, None
        self._end(stream)
        self._peak = 0.0

    @staticmethod
    def _end(stream: Any) -> None:
        if stream is None:
            return
        try:
            stream.stop()
            stream.close()
        except Exception:
            log.warning("closing the microphone failed", exc_info=True)

    def _on_frame(self, frame: np.ndarray) -> None:
        self._peak = max(self._peak, loudness(frame))
