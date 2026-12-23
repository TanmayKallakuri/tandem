"""Decides from physical input whether the person takes over or stops. No system calls."""

from __future__ import annotations

import math

VK_ESCAPE = 0x1B  # Windows' key codes
MODIFIER_VKS = frozenset({0x10, 0x11, 0x12, 0x5B, 0x5C, 0xA0, 0xA1, 0xA2, 0xA3, 0xA4, 0xA5})


class WatchLogic:
    """Events returned: takeover:mouse, takeover:click, takeover:key, esc_once, stop.
    ``escape`` and ``modifiers`` are the system's own key codes; Windows' by default."""

    def __init__(self, takeover_move_px: int, double_esc_s: float, *,
                 escape: int = VK_ESCAPE, modifiers: frozenset[int] = MODIFIER_VKS) -> None:
        self._escape = escape
        self._modifiers = modifiers
        self.takeover_move_px = takeover_move_px
        self.double_esc_s = double_esc_s
        self.armed = False
        self.moves = True  # whether moving the mouse counts as taking over
        self.session_active = False
        self.origin: tuple[int, int] | None = None
        self.last_physical_input = 0.0
        self._taken = False
        self._last_esc: float | None = None

    def arm(self, origin: tuple[int, int] | None = None, *, moves: bool = True) -> None:
        self.armed = True
        self.moves = moves
        self._taken = False
        self.origin = origin

    def disarm(self) -> None:
        self.armed = False

    def set_session_active(self, active: bool) -> None:
        if active != self.session_active:  # a request that becomes a task keeps the first Esc
            self._last_esc = None
        self.session_active = active

    def _can_take_over(self) -> bool:
        return self.armed and not self._taken

    def on_mouse_move(self, x: int, y: int, injected: bool, now: float) -> list[str]:
        if injected:
            return []
        self.last_physical_input = now
        if not self._can_take_over() or not self.moves:
            return []
        if self.origin is None:
            self.origin = (x, y)
            return []
        if math.hypot(x - self.origin[0], y - self.origin[1]) > self.takeover_move_px:
            self._taken = True
            return ["takeover:mouse"]
        return []

    def on_mouse_button(self, injected: bool, now: float) -> list[str]:
        if injected:
            return []
        self.last_physical_input = now
        if self._can_take_over():
            self._taken = True
            return ["takeover:click"]
        return []

    def on_key_down(self, vk: int, injected: bool, now: float) -> list[str]:
        if injected:
            return []
        self.last_physical_input = now
        if vk == self._escape:
            if not self.session_active:
                return []
            if self._last_esc is not None and now - self._last_esc <= self.double_esc_s:
                self._last_esc = None
                return ["stop"]
            self._last_esc = now
            return ["esc_once"]
        if vk in self._modifiers:
            return []
        if self._can_take_over():
            self._taken = True
            return ["takeover:key"]
        return []
