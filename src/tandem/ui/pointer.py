"""Claude's pointer: the cursor you watch while Claude has the mouse.

The real pointer is hidden while Claude drives (``win/cursor.py``) and this one is drawn on
the glass instead. It glides to each target, then the real pointer jumps there instantly and
the click lands, so what you see is one hand moving at a readable pace.

The look: a compact warm-ink dart (no tail, unlike the Windows arrow) with a thin paper rim
and a small contact shadow, and a paper name tag with the same ink tab as Claude's notes, so
it reads as "Claude's", not yours, over light and dark content alike. A click dips the dart
like a press. Nothing glows.

``PointerMotion`` is the pure part (time is passed in, screen-space floats) and is unit
tested; the painting helpers draw one ``PointerSample`` in a window's local coordinates.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from functools import lru_cache

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QFont, QFontMetricsF, QPainter, QPainterPath, QPen

from tandem.ui import theme

FPoint = tuple[float, float]

APPEAR_S = 0.14  # the real pointer turning into Claude's
VANISH_S = 0.16
PRESS_S = 0.22
PRESS_DOWN = 0.28  # fraction of PRESS_S spent going down; the release is slower
PRESS_DEPTH = 0.17  # dart scale dip at the bottom of a press
JUMP_PX = 2.0  # closer than this, glides become jumps
LABEL = "Claude"

# The dart, tip (the hotspot) at the origin, logical px. A tailless arrowhead with a notch.
_DART: tuple[FPoint, ...] = ((0.0, 0.0), (0.0, 20.0), (5.5, 15.1), (14.1, 14.5))
_RIM_W = 3.4  # paper rim (stroke width, half of it outside the dart)
_TAG_GAP: FPoint = (12.0, 17.5)  # tag top-left relative to the tip, unflipped
_TAB_X, _TAB_W, _TEXT_X, _TAG_PAD_R, _TAG_PAD_Y, _TAG_R = 3.0, 2.5, 9.5, 6.5, 1.5, 4.5
_EDGE = 4.0  # keep the tag this far inside the screen


@dataclass(frozen=True)
class PointerSample:
    """Claude's pointer at one instant."""

    at: FPoint  # the tip, physical screen px
    scale: float  # dart scale (presses dip it)
    alpha: float
    flip: tuple[bool, bool] = (False, False)  # tag to the left / above the tip


class PointerMotion:
    """Where Claude's pointer is and how it looks, as a function of time. GUI thread."""

    def __init__(self) -> None:
        self._from: FPoint = (0.0, 0.0)
        self._to: FPoint = (0.0, 0.0)
        self._t0 = 0.0
        self._dur = 0.0
        self._shown: float | None = None  # when it appeared; None = not on screen
        self._hiding: float | None = None  # fading out since
        self._pressed: float | None = None
        self._appear_s = APPEAR_S
        self._vanish_s = VANISH_S
        self._press_s = PRESS_S

    # ------------------------------------------------------------------ state

    @property
    def visible(self) -> bool:
        """On screen and not on its way out."""
        return self._shown is not None and self._hiding is None

    @property
    def target(self) -> FPoint:
        return self._to

    def position(self, now: float) -> FPoint:
        if self._dur <= 0:
            return self._to
        e = theme.ease_out_cubic((now - self._t0) / self._dur)
        return (theme.lerp(self._from[0], self._to[0], e),
                theme.lerp(self._from[1], self._to[1], e))

    # ------------------------------------------------------------------ commands

    def show(self, at: FPoint, now: float, *, calm: bool = False) -> None:
        """Appear at ``at`` (where the real pointer was). No-op when already visible."""
        if self.visible:
            return
        if self._shown is not None:  # still fading out: take it back from where it is
            self._hiding, self._appear_s = None, 0.0
            return
        self._from = self._to = at
        self._dur = 0.0
        self._shown, self._hiding, self._pressed = now, None, None
        self._appear_s = 0.0 if calm else APPEAR_S

    def glide_to(self, p: FPoint, duration_s: float, now: float, *, calm: bool = False) -> None:
        """Ease from wherever it is right now (mid-glide included) to ``p``."""
        here = self.position(now)
        dist = math.hypot(p[0] - here[0], p[1] - here[1])
        self._from, self._to, self._t0 = here, p, now
        self._dur = 0.0 if calm or dist < JUMP_PX else max(duration_s, 0.0)

    def press(self, now: float, *, calm: bool = False) -> None:
        if self.visible and not calm:
            self._pressed = now
            self._press_s = PRESS_S

    def hide(self, now: float, *, calm: bool = False) -> None:
        if not self.visible:
            return
        self._vanish_s = 0.0 if calm else VANISH_S
        self._hiding = now
        if calm:
            self._shown = self._hiding = None

    # ------------------------------------------------------------------ sampling

    def sample(self, now: float) -> PointerSample | None:
        """The pointer at ``now``, None when it is not on screen. Forgets a finished fade."""
        if self._shown is None:
            return None
        appear = 1.0
        if self._appear_s > 0:
            appear = theme.ease_out_cubic((now - self._shown) / self._appear_s)
        alpha = appear
        if self._hiding is not None:
            if self._vanish_s <= 0 or now - self._hiding >= self._vanish_s:
                self._shown = self._hiding = None  # the fade is over: gone
                return None
            alpha *= 1 - (now - self._hiding) / self._vanish_s
        scale = 1.0
        if self._pressed is not None:
            scale = press_scale((now - self._pressed) / self._press_s)
        scale *= theme.lerp(0.88, 1.0, appear)  # settles in as the real pointer hands over
        return PointerSample(self.position(now), scale, max(alpha, 0.0))

    def animating(self, now: float) -> bool:
        if self._shown is None:
            return False
        return (self._hiding is not None
                or (self._dur > 0 and now - self._t0 < self._dur)
                or (self._appear_s > 0 and now - self._shown < self._appear_s)
                or (self._pressed is not None and now - self._pressed < self._press_s))


def press_scale(t: float) -> float:
    """1.0 -> 1 - PRESS_DEPTH quickly, then back with a soft landing."""
    if t <= 0 or t >= 1:
        return 1.0
    if t < PRESS_DOWN:
        return 1 - PRESS_DEPTH * theme.ease_out_cubic(t / PRESS_DOWN)
    return 1 - PRESS_DEPTH * (1 - theme.ease_out_cubic((t - PRESS_DOWN) / (1 - PRESS_DOWN)))


# --------------------------------------------------------------------------- geometry


@lru_cache(maxsize=1)
def _tag_font() -> QFont:
    return theme.font(11, weight=QFont.Weight.DemiBold)


@lru_cache(maxsize=1)
def tag_size() -> FPoint:
    """Logical size of the name tag."""
    fm = QFontMetricsF(_tag_font())
    return (math.ceil(_TEXT_X + fm.horizontalAdvance(LABEL) + _TAG_PAD_R),
            math.ceil(fm.height() + 2 * _TAG_PAD_Y))


def tag_offset(flip: tuple[bool, bool], size: FPoint) -> FPoint:
    """Top-left of the tag relative to the tip, logical px."""
    w, h = size
    x = -(w + 4.0) if flip[0] else _TAG_GAP[0]
    y = -(h + 2.0) if flip[1] else _TAG_GAP[1]
    return (x, y)


def flips_for(tip: FPoint, size: FPoint, bounds: tuple[float, float, float, float]
              ) -> tuple[bool, bool]:
    """Which way the tag must flip to stay inside ``bounds`` (x0, y0, x1, y1), all in the
    same units as ``tip`` and ``size``."""
    x0, y0, x1, y1 = bounds
    w, h = size
    right = tip[0] + _TAG_GAP[0] + w > x1 - _EDGE and tip[0] - (w + 4.0) >= x0 + _EDGE
    below = tip[1] + _TAG_GAP[1] + h > y1 - _EDGE and tip[1] - (h + 2.0) >= y0 + _EDGE
    return (right, below)


def local_bounds(tip: QPointF, flip: tuple[bool, bool]) -> QRectF:
    """Everything a sample paints (dart, rim, shadow, tag), around ``tip`` in local px."""
    size = tag_size()
    ox, oy = tag_offset(flip, size)
    dart = QRectF(-3.0, -3.0, 20.0, 27.0)
    tag = QRectF(ox - 4.0, oy - 3.0, size[0] + 8.0, size[1] + 9.0)
    return dart.united(tag).translated(tip)


# --------------------------------------------------------------------------- painting


def _dart_path() -> QPainterPath:
    path = QPainterPath(QPointF(*_DART[0]))
    for x, y in _DART[1:]:
        path.lineTo(x, y)
    path.closeSubpath()
    return path


def _pen(color: QColor, width: float) -> QPen:
    pen = QPen(color, width)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    return pen


def paint(painter: QPainter, tip: QPointF, sample: PointerSample) -> None:
    """Draw ``sample`` with its tip at ``tip`` (local logical px)."""
    a = min(max(sample.alpha, 0.0), 1.0)
    if a <= 0:
        return
    pal = theme.LIGHT  # paper is paper, whatever the theme
    painter.save()
    painter.translate(tip)
    _paint_tag(painter, tag_offset(sample.flip, tag_size()), a)
    painter.scale(sample.scale, sample.scale)  # around the tip: presses don't move the hotspot
    dart = _dart_path()
    # contact shadow: two offset copies, warm and faint, below and to the right
    painter.setPen(Qt.PenStyle.NoPen)
    for dx, dy, k in ((0.9, 2.2, 0.10), (0.4, 1.0, 0.16)):
        painter.setBrush(theme.with_alpha(pal.shadow, k * a / max(pal.shadow.alphaF(), 0.01)))
        painter.drawPath(dart.translated(dx, dy))
    painter.setBrush(Qt.BrushStyle.NoBrush)
    painter.setPen(_pen(theme.with_alpha(pal.paper, a), _RIM_W))
    painter.drawPath(dart)
    painter.setBrush(theme.with_alpha(theme.MARKER_INK, a))
    painter.setPen(_pen(theme.with_alpha(theme.MARKER_INK, a), 1.1))
    painter.drawPath(dart)
    painter.restore()


def _paint_tag(painter: QPainter, origin: FPoint, a: float) -> None:
    pal = theme.LIGHT
    w, h = tag_size()
    rect = QRectF(origin[0], origin[1], w, h)
    painter.setPen(Qt.PenStyle.NoPen)
    for spread, dy, k in ((3.0, 2.0, 0.10), (1.2, 0.8, 0.16)):
        painter.setBrush(theme.with_alpha(pal.shadow, k * a / max(pal.shadow.alphaF(), 0.01)))
        painter.drawRoundedRect(rect.adjusted(-spread / 2, dy, spread / 2, dy + spread / 2),
                                _TAG_R + spread / 2, _TAG_R + spread / 2)
    painter.setBrush(theme.with_alpha(pal.paper, a))
    painter.setPen(QPen(theme.with_alpha(pal.edge, a), 1.0))
    painter.drawRoundedRect(rect, _TAG_R, _TAG_R)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(theme.with_alpha(theme.MARKER_INK, a))
    painter.drawRoundedRect(QRectF(rect.left() + _TAB_X, rect.top() + 3.5, _TAB_W, h - 7.0),
                            1.25, 1.25)
    painter.setFont(_tag_font())
    painter.setPen(theme.with_alpha(pal.text, a))
    painter.drawText(rect.adjusted(_TEXT_X, 0, 0, 0),
                     int(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft), LABEL)
