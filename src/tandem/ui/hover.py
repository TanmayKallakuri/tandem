"""Where the pointer is over a window of ours, and whether that has the keyboard, on a Mac.

Qt says nothing about the pointer while another app is in front, which there is nearly always:
tandem's windows stay out of the way. And a Mac window made to let clicks through never goes
back to doing that for its see-through parts only: it takes every click or none. So while such a
window is up we look for ourselves, and it takes clicks only with the pointer on its card.
Nor does Qt notice when one of them loses the keyboard to the app in front.

Windows does both by itself; there this does nothing.
"""

from __future__ import annotations

import time
from collections.abc import Callable

from PySide6.QtCore import QObject, QPointF, QRectF, QTimer, Signal
from PySide6.QtWidgets import QWidget

from tandem.host import native
from tandem.names import MAC

LOOK_MS = 25
SETTLE_S = 0.35  # after showing, a window may still be waiting for the keyboard


class PointerWatch(QObject):
    changed = Signal()  # the window started or stopped taking clicks

    def __init__(self, window: QWidget, card: Callable[[], QRectF], *,
                 at: Callable[[QPointF], None], left: Callable[[], None],
                 keyboard_lost: Callable[[], None] | None = None) -> None:
        super().__init__(window)
        self._window, self._card = window, card
        self._at, self._left = at, left
        self._keyboard_lost = keyboard_lost  # None: this window never has it
        self._shown_at = 0.0
        self.takes_clicks = False  # all over the window, not just on the card
        self._timer = QTimer(self)
        self._timer.setInterval(LOOK_MS)
        self._timer.timeout.connect(self._look)

    def start(self) -> None:
        """The window is about to show. Ends by itself once it is hidden."""
        if MAC:
            self._take_clicks(False)
            self._timer.start()
            self._shown_at = time.monotonic()

    def _look(self) -> None:
        here = native.cursor_pos() if self._window.isVisible() else None
        pos = QPointF(self._window.mapFromGlobal(QPointF(*here))) if here is not None else None
        on_card = pos is not None and self._card().contains(pos)
        if on_card != self.takes_clicks:
            self._take_clicks(on_card)
            if not on_card:
                self._left()
        if pos is not None and on_card:
            self._at(pos)
        if not self._window.isVisible():
            self._timer.stop()
        elif (self._keyboard_lost is not None
                and time.monotonic() - self._shown_at > SETTLE_S
                and native.foreground_window() != int(self._window.winId())):
            self._keyboard_lost()

    def _take_clicks(self, take: bool) -> None:
        self.takes_clicks = take
        through = native.WS_EX_TRANSPARENT
        native.add_ex_style(int(self._window.winId()), 0 if take else through,
                            remove=through if take else 0)
        self.changed.emit()
