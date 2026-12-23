"""The glass: one click-through window per monitor where Claude's hand shows.

Draws three things, all in the warm marker ink:

* **Claude's pointer** (``pointer.py``) while Claude has the mouse: the bridge animates it
  in screen space and hands every overlay the same sample, so it crosses monitors cleanly.

* **pulses**: a short (~450 ms) mark where an input just landed. A click is two quick
  concentric rings; a move a small ring; typing a caret with a line running out of it;
  a scroll a little wheel.
* **marks**: annotations Claude draws to show you something (circle, arrow, box, label,
  each with an optional note on a paper tag). They draw on like a pen stroke and stay
  until cleared or replaced.

The window never takes focus or input (WS_EX_TRANSPARENT | WS_EX_LAYERED |
WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW) and is excluded from screen capture
(WDA_EXCLUDEFROMCAPTURE), so Claude's screenshots never contain its own marks. It hides
itself whenever there is nothing to draw, so an idle tandem leaves no window over your
desktop. GUI thread only; ``bridge.QtSurface`` does the marshalling.
"""

from __future__ import annotations

import logging
import math
import time
from dataclasses import dataclass, field
from typing import Literal

from PySide6.QtCore import QPointF, QRect, QRectF, Qt, QTimer
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontMetricsF,
    QPainter,
    QPainterPath,
    QPaintEvent,
    QPen,
    QScreen,
    QShowEvent,
)
from PySide6.QtWidgets import QWidget

from tandem.host import native
from tandem.ui import ink, pointer, theme
from tandem.ui.dpi import ScreenMap

log = logging.getLogger(__name__)

PulseKind = Literal["click", "move", "type", "scroll"]

PULSE_S: dict[str, float] = {"click": 0.45, "move": 0.32, "type": 0.45, "scroll": 0.50}
DRAW_ON_S = 0.26  # a stroke drawing itself on
STAGGER_S = 0.06  # between successive marks of one annotate()
FADE_OUT_S = 0.16
STROKE_W = 3.4
HALO_W = 2.6  # extra width of the light edge under each stroke
TAG_MAX_W = 280.0


@dataclass
class _Pulse:
    kind: str
    at: QPointF
    born: float
    duration: float
    calm: bool  # reduced motion: no expansion, just appear and fade

    def bounds(self) -> QRect:
        r = 44
        return QRect(int(self.at.x()) - r, int(self.at.y()) - r, 2 * r, 2 * r)


@dataclass
class _Tag:
    origin: QPointF
    size: tuple[float, float]
    title: str  # label text ("" for notes on shapes)
    note: str
    tilt: float


@dataclass
class _Drawn:
    strokes: list[list[QPointF]]
    lengths: list[float]
    tag: _Tag | None
    born: float
    bounds: QRectF
    fading_since: float | None = None
    calm: bool = False

    def total_length(self) -> float:
        return sum(self.lengths) or 1.0


@dataclass
class _Debug:
    rect: QRectF | None = None
    color: QColor = field(default_factory=lambda: QColor(255, 0, 255))


def _flags() -> Qt.WindowType:
    return (Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool | Qt.WindowType.WindowTransparentForInput
            | Qt.WindowType.WindowDoesNotAcceptFocus | Qt.WindowType.NoDropShadowWindowHint)


class Overlay(QWidget):
    def __init__(self, screen_map: ScreenMap, qscreen: QScreen | None, *,
                 exclude_from_capture: bool = True) -> None:
        super().__init__(None, _flags())
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WidgetAttribute.WA_MacAlwaysShowToolWindow)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setWindowTitle("tandem overlay")
        self._want_excluded = exclude_from_capture and not native.capturable_requested()
        self.capture_excluded = False
        self._map = screen_map
        self._qscreen = qscreen
        self._source: list[ink.Mark] = []
        self._drawn: list[_Drawn] = []
        self._pulses: list[_Pulse] = []
        self._debug = _Debug()
        self._pointer: pointer.PointerSample | None = None
        self._pointer_tip: QPointF | None = None  # local logical px
        self._pointer_rect = QRect()  # last painted bounds, local
        self._timer = QTimer(self)
        self._timer.setInterval(16)
        self._timer.timeout.connect(self._tick)
        self._place()
        self.winId()  # create the HWND now so it is excluded before it is ever shown
        self._apply_native()

    # ------------------------------------------------------------------ setup

    @property
    def screen_map(self) -> ScreenMap:
        return self._map

    def set_screen_map(self, screen_map: ScreenMap, qscreen: QScreen | None) -> None:
        self._map, self._qscreen = screen_map, qscreen
        self._pointer = self._pointer_tip = None  # the bridge pushes it again, re-mapped
        self._pointer_rect = QRect()
        self._place()
        self._apply_native()
        source = list(self._source)
        self._drawn.clear()
        if source:
            self._source = []
            self.annotate(source, animate=False)
        self.update()
        self._maybe_hide()

    def _place(self) -> None:
        if self._qscreen is not None:
            if self.windowHandle() is not None:
                self.windowHandle().setScreen(self._qscreen)
            self.setGeometry(self._qscreen.geometry())
        else:
            lw, lh = self._map.logical_size
            ox, oy = self._map.logical_origin
            self.setGeometry(int(ox), int(oy), math.ceil(lw), math.ceil(lh))

    def _apply_native(self) -> None:
        hwnd = int(self.winId())
        native.add_ex_style(hwnd, native.WS_EX_TRANSPARENT | native.WS_EX_LAYERED
                            | native.WS_EX_NOACTIVATE | native.WS_EX_TOOLWINDOW)
        if self._want_excluded:
            self.capture_excluded = native.exclude_from_capture(hwnd)
            if not self.capture_excluded and native.IS_WINDOWS:
                log.warning("overlay on %s could not be excluded from capture", self._map.name)

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        self._apply_native()  # idempotent; covers a recreated native window
        native.raise_topmost(int(self.winId()))

    # ------------------------------------------------------------------ API (GUI thread)

    def pulse(self, p: tuple[int, int], kind: PulseKind) -> None:
        lx, ly = self._map.to_local(p)
        now = time.monotonic()
        calm = not theme.motion_enabled()
        pulse = _Pulse(kind, QPointF(lx, ly), now, PULSE_S.get(kind, 0.45), calm)
        self._pulses = [q for q in self._pulses if now - q.born < q.duration][-12:]
        self._pulses.append(pulse)
        self._wake()
        self.update(pulse.bounds())

    def annotate(self, marks: list[ink.Mark], *, animate: bool = True) -> None:
        """Replace the current marks (screen-space) with ``marks``."""
        now = time.monotonic()
        for d in self._drawn:
            if d.fading_since is None:
                d.fading_since = now
        calm = not (animate and theme.motion_enabled())
        bounds = self._bounds_local()
        fresh: list[_Drawn] = []
        for mark in marks:
            local = ink.map_mark(mark, self._map.to_local, 1 / self._map.dpr)
            if not self._visible_here(local, bounds):
                continue
            born = now if calm else now + len(fresh) * STAGGER_S
            fresh.append(self._prepare(local, born, bounds, calm))
        self._source = list(marks)
        self._drawn.extend(fresh)
        if self._drawn:  # nothing here (marks on another monitor): stay hidden
            self._wake()
            self.update()

    def clear(self) -> None:
        now = time.monotonic()
        calm = not theme.motion_enabled()
        for d in self._drawn:
            if d.fading_since is None:
                d.fading_since = now - (FADE_OUT_S if calm else 0.0)
        self._source = []
        if self._drawn:
            self._wake()
            self.update()

    def has_marks(self) -> bool:
        return bool(self._source)

    def set_pointer(self, sample: pointer.PointerSample | None) -> None:
        """Draw Claude's pointer as ``sample`` says (tip in screen space), or not at all.
        Only the part that falls on this monitor shows; the rest is another overlay's."""
        tip: QPointF | None = None
        if sample is not None:
            lx, ly = self._map.to_local(sample.at)
            w, h = self._map.logical_size
            if pointer.local_bounds(QPointF(lx, ly), sample.flip).intersects(QRectF(0, 0, w, h)):
                tip = QPointF(lx, ly)
        old = self._pointer_rect
        if sample is None or tip is None:
            self._pointer = self._pointer_tip = None
            self._pointer_rect = QRect()
            if not old.isEmpty():
                self.update(old)
            self._maybe_hide()
            return
        self._pointer, self._pointer_tip = sample, tip
        self._pointer_rect = pointer.local_bounds(tip, sample.flip).toAlignedRect().adjusted(
            -2, -2, 2, 2)
        if not self.isVisible():
            self._ensure_shown()
        self.update(old.united(self._pointer_rect))

    @property
    def pointer_tip(self) -> tuple[float, float] | None:
        """Where the pointer's tip is drawn, local logical px (None when it isn't here)."""
        t = self._pointer_tip
        return None if t is None else (t.x(), t.y())

    def debug_fill(self, rect: QRectF | None, color: QColor | None = None) -> None:
        """Test hook: paint a solid rect (local logical coords) so capture tests have
        something unmistakable to look for."""
        self._debug = _Debug(rect, color or QColor(255, 0, 255))
        if rect is not None:
            self._ensure_shown()
        self.update()
        self._maybe_hide()

    # ------------------------------------------------------------------ internals

    def _bounds_local(self) -> ink.FBox:
        w, h = self._map.logical_size
        return (0.0, 0.0, w, h)

    @staticmethod
    def _visible_here(mark: ink.Mark, bounds: ink.FBox) -> bool:
        x0, y0, x1, y1 = ink.mark_bounds(mark)
        pad = 60.0
        return not (x1 < bounds[0] - pad or y1 < bounds[1] - pad
                    or x0 > bounds[2] + pad or y0 > bounds[3] + pad)

    def _prepare(self, mark: ink.Mark, born: float, bounds: ink.FBox, calm: bool) -> _Drawn:
        strokes = [[QPointF(x, y) for x, y in s] for s in ink.strokes_for(mark)]
        lengths = [ink.path_length([(p.x(), p.y()) for p in s]) for s in strokes]
        tag: _Tag | None = None
        title = mark.text if isinstance(mark, ink.Label) else ""
        if title or mark.note:
            size = _tag_size(title, mark.note)
            ox, oy = ink.tag_origin(mark, size, bounds)
            tag = _Tag(QPointF(ox, oy), size, title, mark.note, ink.tilt_of(mark))
        box = QRectF()
        for s in strokes:
            for p in s:
                box = box.united(QRectF(p, p).adjusted(-1, -1, 1, 1))
        if tag is not None:
            box = box.united(QRectF(tag.origin, QPointF(tag.origin.x() + tag.size[0],
                                                        tag.origin.y() + tag.size[1])))
        return _Drawn(strokes, lengths, tag, born, box.adjusted(-12, -12, 12, 12), calm=calm)

    def _wake(self) -> None:
        self._ensure_shown()
        if not self._timer.isActive():
            self._timer.start()

    def _ensure_shown(self) -> None:
        if not self.isVisible():
            self.show()
        native.raise_topmost(int(self.winId()))

    def _maybe_hide(self) -> None:
        if (not self._pulses and not self._drawn and self._debug.rect is None
                and self._pointer is None and self.isVisible()):
            self.hide()

    def _tick(self) -> None:
        now = time.monotonic()
        dirty = QRect()
        alive = []
        for p in self._pulses:
            dirty = dirty.united(p.bounds())
            if now - p.born < p.duration:
                alive.append(p)
        self._pulses = alive
        keep = []
        for d in self._drawn:
            animating = (now - d.born) < DRAW_ON_S + 0.2 or d.fading_since is not None
            if animating:
                dirty = dirty.united(d.bounds.toAlignedRect())
            if d.fading_since is not None and now - d.fading_since >= FADE_OUT_S:
                continue
            keep.append(d)
        self._drawn = keep
        if not dirty.isEmpty():
            self.update(dirty)
        still_moving = bool(self._pulses) or any(
            (now - d.born) < DRAW_ON_S + 0.2 or d.fading_since is not None for d in self._drawn)
        if not still_moving:
            self._timer.stop()
            self._maybe_hide()

    # ------------------------------------------------------------------ painting

    def paintEvent(self, event: QPaintEvent) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)
        now = time.monotonic()
        if self._debug.rect is not None:
            painter.fillRect(self._debug.rect, self._debug.color)
        for d in self._drawn:
            self._paint_mark(painter, d, now)
        for p in self._pulses:
            self._paint_pulse(painter, p, now)
        if self._pointer is not None and self._pointer_tip is not None:
            pointer.paint(painter, self._pointer_tip, self._pointer)  # on top of the rings
        painter.end()

    def _paint_mark(self, painter: QPainter, d: _Drawn, now: float) -> None:
        age = now - d.born
        if age < 0:
            return
        progress = 1.0 if d.calm else theme.ease_out_cubic(age / DRAW_ON_S)
        alpha = 1.0
        if d.fading_since is not None:
            alpha = 1.0 - min(max((now - d.fading_since) / FADE_OUT_S, 0.0), 1.0)
        if alpha <= 0:
            return
        # Draw the strokes on in order, by length.
        budget = progress * d.total_length()
        for stroke, length in zip(d.strokes, d.lengths, strict=True):
            if budget <= 0:
                break
            frac = min(budget / length, 1.0) if length else 1.0
            budget -= length
            pts = stroke if frac >= 1 else [
                QPointF(x, y) for x, y in ink.trim([(p.x(), p.y()) for p in stroke], frac)]
            _marker_stroke(painter, pts, alpha)
        if d.tag is not None:
            tag_in = 1.0 if d.calm else theme.ease_out_cubic((age - DRAW_ON_S * 0.55) / 0.18)
            if tag_in > 0:
                _paint_tag(painter, d.tag, alpha * tag_in, lift=(1 - tag_in) * 4)

    def _paint_pulse(self, painter: QPainter, p: _Pulse, now: float) -> None:
        t = min(max((now - p.born) / p.duration, 0.0), 1.0)
        if t >= 1:
            return
        ink_c = theme.MARKER_INK
        if p.calm:
            fade = 1.0 if t < 0.6 else 1 - (t - 0.6) / 0.4
            if p.kind == "click":
                _ring(painter, p.at, 13, 2.2, theme.with_alpha(ink_c, 0.9 * fade))
            elif p.kind == "move":
                _ring(painter, p.at, 7, 1.6, theme.with_alpha(ink_c, 0.6 * fade))
            elif p.kind == "type":
                _caret(painter, p.at, 1.0, fade)
            else:
                _wheel(painter, p.at, 0.5, fade)
            return
        if p.kind == "click":
            for delay, radius, strength in ((0.0, 22.0, 0.95), (0.16, 34.0, 0.6)):
                u = (t - delay) / (1 - delay)
                if u <= 0:
                    continue
                e = theme.ease_out_cubic(u)
                _ring(painter, p.at, theme.lerp(5, radius, e), theme.lerp(2.8, 1.1, e),
                      theme.with_alpha(ink_c, strength * (1 - u) ** 1.3))
            dot = (1 - t) ** 2
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(theme.with_alpha(ink_c, 0.9 * dot))
            painter.drawEllipse(p.at, 3.0 * dot + 0.5, 3.0 * dot + 0.5)
        elif p.kind == "move":
            e = theme.ease_out_cubic(t)
            _ring(painter, p.at, theme.lerp(3, 11, e), 1.6, theme.with_alpha(ink_c, 0.55 * (1 - t)))
        elif p.kind == "type":
            _caret(painter, p.at, theme.ease_out_cubic(t / 0.6), 1 - max(0.0, (t - 0.55) / 0.45))
        else:
            _wheel(painter, p.at, t, 1 - max(0.0, (t - 0.6) / 0.4))


# --------------------------------------------------------------------------- drawing helpers


def _path(points: list[QPointF]) -> QPainterPath:
    path = QPainterPath(points[0])
    for q in points[1:]:
        path.lineTo(q)
    return path


def _pen(color: QColor, width: float) -> QPen:
    pen = QPen(color, width)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    return pen


def _marker_stroke(painter: QPainter, pts: list[QPointF], alpha: float) -> None:
    """Ink with a thin light edge beneath it, so it reads on dark and light content."""
    if len(pts) < 2:
        return
    path = _path(pts)
    painter.setBrush(Qt.BrushStyle.NoBrush)
    painter.setPen(_pen(theme.with_alpha(theme.MARKER_HALO, alpha), STROKE_W + HALO_W))
    painter.drawPath(path)
    painter.setPen(_pen(theme.with_alpha(theme.MARKER_INK, 0.94 * alpha), STROKE_W))
    painter.drawPath(path)


def _ring(painter: QPainter, c: QPointF, r: float, width: float, color: QColor) -> None:
    painter.setBrush(Qt.BrushStyle.NoBrush)
    halo = theme.with_alpha(theme.MARKER_HALO, color.alphaF() * 0.7)
    painter.setPen(_pen(halo, width + 2.0))
    painter.drawEllipse(c, r, r)
    painter.setPen(_pen(color, width))
    painter.drawEllipse(c, r, r)


def _caret(painter: QPainter, at: QPointF, grow: float, alpha: float) -> None:
    """A text caret with three characters' worth of dots appearing after it."""
    a = max(alpha, 0.0)
    ink_c = theme.with_alpha(theme.MARKER_INK, 0.95 * a)
    halo = theme.with_alpha(theme.MARKER_HALO, 0.6 * a)
    caret = [QPointF(at.x(), at.y() - 10), QPointF(at.x(), at.y() + 10)]
    painter.setPen(_pen(halo, 4.4))
    painter.drawPath(_path(caret))
    painter.setPen(_pen(ink_c, 2.4))
    painter.drawPath(_path(caret))
    painter.setPen(Qt.PenStyle.NoPen)
    for i in range(3):
        k = min(max(grow * 3 - i, 0.0), 1.0)
        if k <= 0:
            break
        c = QPointF(at.x() + 9 + i * 8, at.y() + 6)
        painter.setBrush(halo)
        painter.drawEllipse(c, 1.5 + 2.0 * k, 1.5 + 2.0 * k)
        painter.setBrush(theme.with_alpha(theme.MARKER_INK, 0.95 * a * k))
        painter.drawEllipse(c, 2.4 * k, 2.4 * k)


def _wheel(painter: QPainter, at: QPointF, t: float, alpha: float) -> None:
    """A small mouse-wheel capsule with its dot rolling once."""
    a = max(alpha, 0.0)
    body = QRectF(at.x() - 8, at.y() - 13, 16, 26)
    painter.setBrush(Qt.BrushStyle.NoBrush)
    painter.setPen(_pen(theme.with_alpha(theme.MARKER_HALO, 0.6 * a), 4.0))
    painter.drawRoundedRect(body, 8, 8)
    painter.setPen(_pen(theme.with_alpha(theme.MARKER_INK, 0.9 * a), 2.0))
    painter.drawRoundedRect(body, 8, 8)
    y = at.y() - 6 + 11 * math.sin(math.pi * min(t / 0.8, 1.0))
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(theme.with_alpha(theme.MARKER_INK, 0.95 * a))
    painter.drawEllipse(QPointF(at.x(), y), 2.6, 2.6)


# --------------------------------------------------------------------------- tags

_TAG_PAD_X, _TAG_PAD_Y, _TAB_W = 10.0, 6.0, 3.0


def _tag_fonts() -> tuple[QFont, QFont]:
    return (theme.font(13, weight=QFont.Weight.DemiBold), theme.font(12))


def _wrapped(fm: QFontMetricsF, text: str, width: float) -> QRectF:
    return fm.boundingRect(QRectF(0, 0, width, 10_000),
                           int(Qt.TextFlag.TextWordWrap), text)


def _tag_size(title: str, note: str) -> tuple[float, float]:
    title_font, note_font = _tag_fonts()
    inner = TAG_MAX_W - 2 * _TAG_PAD_X - _TAB_W
    w = h = 0.0
    if title:
        r = _wrapped(QFontMetricsF(title_font), title, inner)
        w, h = max(w, r.width()), h + r.height()
    if note:
        r = _wrapped(QFontMetricsF(note_font), note, inner)
        w, h = max(w, r.width()), h + r.height() + (2.0 if title else 0.0)
    return (math.ceil(w + 2 * _TAG_PAD_X + _TAB_W), math.ceil(h + 2 * _TAG_PAD_Y))


def _paint_tag(painter: QPainter, tag: _Tag, alpha: float, lift: float) -> None:
    pal = theme.LIGHT  # paper is paper, whatever the theme
    w, h = tag.size
    painter.save()
    painter.translate(tag.origin.x() + w / 2, tag.origin.y() + h / 2 + lift)
    painter.rotate(tag.tilt)
    rect = QRectF(-w / 2, -h / 2, w, h)
    painter.setPen(Qt.PenStyle.NoPen)
    for spread, dy, a in ((4.0, 2.5, 0.10), (1.5, 1.0, 0.16)):
        painter.setBrush(theme.with_alpha(pal.shadow, a * alpha / max(pal.shadow.alphaF(), 0.01)))
        painter.drawRoundedRect(rect.adjusted(-spread / 2, dy, spread / 2, dy + spread / 2),
                                6 + spread / 2, 6 + spread / 2)
    painter.setBrush(theme.with_alpha(pal.paper, alpha))
    painter.setPen(QPen(theme.with_alpha(pal.edge, alpha), 1.0))
    painter.drawRoundedRect(rect, 6, 6)
    # the ink tab that says "Claude wrote this"
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(theme.with_alpha(theme.MARKER_INK, alpha))
    painter.drawRoundedRect(QRectF(rect.left() + 4, rect.top() + 5, _TAB_W, h - 10), 1.5, 1.5)
    title_font, note_font = _tag_fonts()
    x = rect.left() + _TAG_PAD_X + _TAB_W
    y = rect.top() + _TAG_PAD_Y
    inner = w - 2 * _TAG_PAD_X - _TAB_W
    flags = int(Qt.TextFlag.TextWordWrap) | int(Qt.AlignmentFlag.AlignLeft)
    if tag.title:
        painter.setFont(title_font)
        painter.setPen(theme.with_alpha(pal.text, alpha))
        r = _wrapped(QFontMetricsF(title_font), tag.title, inner)
        painter.drawText(QRectF(x, y, inner + 1, r.height() + 1), flags, tag.title)
        y += r.height() + 2
    if tag.note:
        painter.setFont(note_font)
        painter.setPen(theme.with_alpha(pal.text_2 if tag.title else pal.text, alpha))
        r = _wrapped(QFontMetricsF(note_font), tag.note, inner)
        painter.drawText(QRectF(x, y, inner + 1, r.height() + 1), flags, tag.note)
    painter.restore()
