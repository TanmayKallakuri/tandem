"""Screen space <-> Qt logical coordinates, one monitor at a time.

Everything outside the UI speaks physical pixels on the virtual desktop (the process is
per-monitor DPI aware v2). Qt speaks logical coordinates: per screen, Qt 6 on Windows
keeps the screen's top-left at its native position and divides distances from it by the
screen's devicePixelRatio. So for a point on screen S::

    logical = S.logical_origin + (physical - S.physical_origin) / S.dpr

We never assume ``logical_origin == physical_origin``; we pair each QScreen with its Win32
monitor and carry both origins.

Pairing: ``QScreen.name()`` equals ``MONITORINFOEXW.szDevice`` (``\\\\.\\DISPLAY1``) for
some displays, but Qt reports the EDID friendly name (``DELL U2720Q``) for others, so we
fall back to matching origins, then sizes.

A Mac speaks points everywhere, and so does Qt there. Read "physical" as points: the scale is
1 however sharp the screen is.

Everything above ``qt_screen_maps`` is pure and unit-tested.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

from tandem.contracts import Point, Rect
from tandem.host import native
from tandem.names import MAC

if TYPE_CHECKING:
    from PySide6.QtGui import QScreen
    from PySide6.QtWidgets import QWidget

FPoint = tuple[float, float]
FRect = tuple[float, float, float, float]  # x, y, width, height (Qt style), logical


@dataclass(frozen=True)
class QtScreenInfo:
    """The parts of a QScreen we need, so matching can be tested without Qt."""

    name: str
    geometry: tuple[int, int, int, int]  # logical x, y, width, height
    available: tuple[int, int, int, int]  # logical work area x, y, width, height
    dpr: float


@dataclass(frozen=True)
class ScreenMap:
    name: str  # QScreen.name()
    device: str  # Win32 device name, "" when it had to be inferred
    phys: Rect  # physical x0, y0, x1, y1 (x1/y1 exclusive)
    work: Rect  # physical work area
    logical_origin: FPoint  # QScreen.geometry().topLeft()
    dpr: float
    is_primary: bool = False

    @property
    def phys_size(self) -> tuple[int, int]:
        return (self.phys[2] - self.phys[0], self.phys[3] - self.phys[1])

    @property
    def logical_size(self) -> FPoint:
        w, h = self.phys_size
        return (w / self.dpr, h / self.dpr)

    def contains(self, p: Point) -> bool:
        return self.phys[0] <= p[0] < self.phys[2] and self.phys[1] <= p[1] < self.phys[3]

    # -- points
    def to_local(self, p: tuple[float, float]) -> FPoint:
        """Physical point -> coordinates inside a window that exactly covers this screen."""
        return ((p[0] - self.phys[0]) / self.dpr, (p[1] - self.phys[1]) / self.dpr)

    def to_logical(self, p: tuple[float, float]) -> FPoint:
        lx, ly = self.to_local(p)
        return (self.logical_origin[0] + lx, self.logical_origin[1] + ly)

    def from_local(self, lp: tuple[float, float]) -> Point:
        return (self.phys[0] + round(lp[0] * self.dpr), self.phys[1] + round(lp[1] * self.dpr))

    def from_logical(self, lp: tuple[float, float]) -> Point:
        return self.from_local((lp[0] - self.logical_origin[0], lp[1] - self.logical_origin[1]))

    # -- rects
    def logical_rect_to_physical(self, r: FRect) -> Rect:
        """Logical (x, y, w, h) -> the smallest physical rect covering it."""
        x0 = self.phys[0] + math.floor((r[0] - self.logical_origin[0]) * self.dpr)
        y0 = self.phys[1] + math.floor((r[1] - self.logical_origin[1]) * self.dpr)
        x1 = self.phys[0] + math.ceil((r[0] + r[2] - self.logical_origin[0]) * self.dpr)
        y1 = self.phys[1] + math.ceil((r[1] + r[3] - self.logical_origin[1]) * self.dpr)
        return (x0, y0, x1, y1)

    def physical_rect_to_logical(self, r: Rect) -> FRect:
        x0, y0 = self.to_logical((r[0], r[1]))
        return (x0, y0, (r[2] - r[0]) / self.dpr, (r[3] - r[1]) / self.dpr)

    def work_logical(self) -> FRect:
        return self.physical_rect_to_logical(self.work)


def _close(a: float, b: float, tol: float) -> bool:
    return abs(a - b) <= tol


def _phys_size_fits(q: QtScreenInfo, m: native.NativeMonitor) -> bool:
    w, h = m.rect[2] - m.rect[0], m.rect[3] - m.rect[1]
    # Qt rounds logical sizes, so allow a couple of physical pixels of slack.
    tol = max(2.0, q.dpr * 1.01)
    return _close(q.geometry[2] * q.dpr, w, tol) and _close(q.geometry[3] * q.dpr, h, tol)


def _make(q: QtScreenInfo, m: native.NativeMonitor | None) -> ScreenMap:
    if m is not None:
        return ScreenMap(
            name=q.name, device=m.device, phys=m.rect, work=m.work,
            logical_origin=(float(q.geometry[0]), float(q.geometry[1])),
            dpr=q.dpr, is_primary=m.is_primary,
        )
    # No Win32 monitor to pair with (not on Windows, offscreen tests): infer.
    x, y, w, h = q.geometry
    phys = (x, y, x + round(w * q.dpr), y + round(h * q.dpr))
    ax, ay, aw, ah = q.available
    work = (x + round((ax - x) * q.dpr), y + round((ay - y) * q.dpr),
            x + round((ax - x + aw) * q.dpr), y + round((ay - y + ah) * q.dpr))
    return ScreenMap(name=q.name, device="", phys=phys, work=work,
                     logical_origin=(float(x), float(y)), dpr=q.dpr, is_primary=(x, y) == (0, 0))


def match_screens(
    qt: Sequence[QtScreenInfo], real: Sequence[native.NativeMonitor],
) -> list[ScreenMap]:
    """Pair every Qt screen with a Win32 monitor. Order follows ``qt``."""
    pairs: dict[int, native.NativeMonitor] = {}
    used: set[int] = set()

    def take(qi: int, mi: int) -> None:
        pairs[qi] = real[mi]
        used.add(mi)

    # 1. Device name (works for displays Qt does not have a friendly name for).
    for qi, q in enumerate(qt):
        for mi, m in enumerate(real):
            if mi not in used and q.name and q.name.lower() == m.device.lower():
                take(qi, mi)
                break
    # 2. Same origin and a size consistent with the DPR (Qt 6 keeps the real origin).
    for qi, q in enumerate(qt):
        if qi in pairs:
            continue
        for mi, m in enumerate(real):
            if (mi not in used and (q.geometry[0], q.geometry[1]) == (m.rect[0], m.rect[1])
                    and _phys_size_fits(q, m)):
                take(qi, mi)
                break
    # 3. Size alone, only when it is unambiguous.
    for qi, q in enumerate(qt):
        if qi in pairs:
            continue
        fits = [mi for mi, m in enumerate(real) if mi not in used and _phys_size_fits(q, m)]
        if len(fits) == 1:
            take(qi, fits[0])
    return [_make(q, pairs.get(qi)) for qi, q in enumerate(qt)]


def _distance_to_rect(p: Point, r: Rect) -> float:
    dx = max(r[0] - p[0], 0, p[0] - (r[2] - 1))
    dy = max(r[1] - p[1], 0, p[1] - (r[3] - 1))
    return math.hypot(dx, dy)


def map_for_point(maps: Sequence[ScreenMap], p: Point) -> ScreenMap | None:
    """The screen containing ``p``, else the nearest one."""
    if not maps:
        return None
    for m in maps:
        if m.contains(p):
            return m
    return min(maps, key=lambda m: _distance_to_rect(p, m.phys))


def overlap(a: Rect, b: Rect) -> int:
    w = min(a[2], b[2]) - max(a[0], b[0])
    h = min(a[3], b[3]) - max(a[1], b[1])
    return max(w, 0) * max(h, 0)


def map_for_rect(maps: Sequence[ScreenMap], r: Rect) -> ScreenMap | None:
    """The screen sharing the most area with ``r`` (nearest to its centre if none)."""
    if not maps:
        return None
    best = max(maps, key=lambda m: overlap(m.phys, r))
    if overlap(best.phys, r) > 0:
        return best
    return map_for_point(maps, ((r[0] + r[2]) // 2, (r[1] + r[3]) // 2))


def contains_point(r: Rect, p: Point, *, slack: int = 0) -> bool:
    return r[0] - slack <= p[0] < r[2] + slack and r[1] - slack <= p[1] < r[3] + slack


# --------------------------------------------------------------------------- Qt glue


def scale_of(window: QWidget) -> float:
    """Physical pixels per logical one where ``window`` is."""
    return 1.0 if MAC else window.devicePixelRatioF() or 1.0


def qt_screen_maps() -> list[ScreenMap]:
    """Current screens, paired with Win32 monitors. Needs a QGuiApplication."""
    from PySide6.QtGui import QGuiApplication

    infos = []
    for s in QGuiApplication.screens():
        g, a = s.geometry(), s.availableGeometry()
        infos.append(QtScreenInfo(
            name=s.name(),
            geometry=(g.x(), g.y(), g.width(), g.height()),
            available=(a.x(), a.y(), a.width(), a.height()),
            dpr=1.0 if MAC else float(s.devicePixelRatio()),
        ))
    return match_screens(infos, native.enum_monitors())


def qscreen_for(m: ScreenMap) -> QScreen | None:
    """The QScreen behind ``m``. Names can collide (identical monitors), so the screen's
    origin, which is unique, decides first and the name only breaks a tie."""
    from PySide6.QtGui import QGuiApplication

    screens = QGuiApplication.screens()
    at_origin = [s for s in screens
                 if (float(s.geometry().x()), float(s.geometry().y())) == m.logical_origin]
    for s in at_origin:
        if s.name() == m.name:
            return s
    if len(at_origin) == 1:
        return at_origin[0]
    return next((s for s in screens if s.name() == m.name), None)
