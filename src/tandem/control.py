"""Who has the wheel right now: Claude, the user (took over), or nobody (stopped).

``halt`` is a threading.Event so the input worker thread can see it between steps and
inside ``hold_key``; everything else lives on the asyncio loop.
"""

from __future__ import annotations

import asyncio
import threading
from enum import Enum


class Mode(Enum):
    RUNNING = "running"
    PAUSED = "paused"  # the user took over; Claude waits for Resume
    STOPPED = "stopped"


class Control:
    def __init__(self) -> None:
        self.halt = threading.Event()
        self.mode = Mode.RUNNING
        self.reason = ""
        # Bumped on every takeover/stop, so a batch can tell it was interrupted even if the
        # user handed control back before the batch looked.
        self.epoch = 0
        self._changed = asyncio.Event()

    def begin_task(self) -> None:
        self.halt.clear()
        self.mode = Mode.RUNNING
        self.reason = ""

    def takeover(self, how: str) -> bool:
        """The user touched the mouse/keyboard. Returns True if this paused a running task."""
        if self.mode is not Mode.RUNNING:
            return False
        self.mode = Mode.PAUSED
        self.reason = how
        self.epoch += 1
        self.halt.set()
        self._changed.set()
        return True

    def resume(self) -> None:
        if self.mode is Mode.PAUSED:
            self.mode = Mode.RUNNING
            self.reason = ""
            self.halt.clear()
            self._changed.set()

    def stop(self) -> None:
        self.mode = Mode.STOPPED
        self.reason = "stop"
        self.epoch += 1
        self.halt.set()
        self._changed.set()

    @property
    def paused(self) -> bool:
        return self.mode is Mode.PAUSED

    @property
    def stopped(self) -> bool:
        return self.mode is Mode.STOPPED

    async def wait_while_paused(self) -> bool:
        """Block while the user has control. True once resumed, False if stopped."""
        while self.mode is Mode.PAUSED:
            self._changed.clear()
            if self.mode is not Mode.PAUSED:
                break
            await self._changed.wait()
        return self.mode is Mode.RUNNING
