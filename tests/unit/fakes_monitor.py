"""Multi-monitor test doubles (kept apart from fakes.py)."""

from __future__ import annotations

from typing import Any

from tandem.contracts import MonitorInfo

from .fakes import FakeScreen, FakeSurface

MON1 = MonitorInfo(1, 0, 0, 2560, 1600, True)
MON2 = MonitorInfo(2, 2560, 0, 3840, 2160, False)


class FakeMultiScreen(FakeScreen):
    """Two monitors; select_monitor switches which one frames come from."""

    def __init__(self, mons: list[MonitorInfo] | None = None) -> None:
        super().__init__()
        self.mons = mons or [MON1, MON2]
        self.current = self.mons[0]
        self.selected: list[int] = []
        self.thumb_calls: list[tuple[int, int]] = []

    def monitors(self):  # type: ignore[no-untyped-def]
        return list(self.mons)

    def select_monitor(self, index: int) -> MonitorInfo:
        self.selected.append(index)
        self.current = next(m for m in self.mons if m.index == index)
        self.frame_kw["monitor"] = self.current
        return self.current

    def thumbnail(self, monitor_index: int, *, max_edge: int = 384) -> bytes:
        self.thumb_calls.append((monitor_index, max_edge))
        return b"thumb%d" % monitor_index


class FakeMonitorSurface(FakeSurface):
    def set_monitor(self, monitor: Any) -> None:
        self.events.append(("set_monitor", monitor))
