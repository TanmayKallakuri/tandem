"""A driver that touches nothing: it only notes what it was asked (dry runs, tests)."""

from __future__ import annotations

import threading
from typing import Literal

from .contracts import Point, ScrollDirection


class DryRunDriver:
    """Same interface as the real driver; does nothing but record what it was asked."""

    def __init__(self, start: Point = (0, 0)) -> None:
        self.calls: list[str] = []
        self._pos: Point = start

    def move(self, p: Point, *, duration_s: float) -> None:
        self.calls.append(f"move {p} over {duration_s:g}s")
        self._pos = p

    def click(self, p: Point | None, *, button: Literal["left", "right", "middle"],
              count: int, modifiers: str | None) -> None:  # fmt: skip
        self.calls.append(f"click {button} x{count} at {p if p is not None else 'cursor'}"
                          + (f" with {modifiers}" if modifiers else ""))  # fmt: skip
        if p is not None:
            self._pos = p

    def button(self, *, down: bool) -> None:
        self.calls.append(f"left button {'down' if down else 'up'} at {self._pos}")

    def drag(self, start: Point, end: Point, *, modifiers: str | None,
             duration_s: float) -> None:  # fmt: skip
        self.calls.append(f"drag {start} -> {end} over {duration_s:g}s"
                          + (f" with {modifiers}" if modifiers else ""))  # fmt: skip
        self._pos = end

    def scroll(self, p: Point | None, *, direction: ScrollDirection, amount: int,
               modifiers: str | None) -> None:  # fmt: skip
        self.calls.append(f"scroll {direction} x{amount} at {p if p is not None else 'cursor'}"
                          + (f" with {modifiers}" if modifiers else ""))  # fmt: skip
        if p is not None:
            self._pos = p

    def type_text(self, text: str, *, cancel: threading.Event | None = None) -> str | None:
        self.calls.append(f"type {text!r}")
        return f"typed {len(text)} characters"

    def key(self, combo: str, *, repeat: int) -> None:
        self.calls.append(f"key {combo} x{repeat}")

    def hold_key(self, combo: str, *, duration_s: float, cancel: threading.Event) -> None:
        self.calls.append(f"hold_key {combo} for {duration_s:g}s")

    def cursor_position(self) -> Point:
        return self._pos

    def release_all(self) -> None:
        self.calls.append("release_all")
