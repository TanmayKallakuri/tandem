"""The pieces of the setup window: the road, choices, buttons and the voice line.

They are ordinary Qt controls underneath (so Tab, Space and screen readers work) with
tandem's own drawing on top.
"""

from __future__ import annotations

import math
import time
from collections import deque
from collections.abc import Callable, Sequence

from PySide6.QtCore import QPointF, QRectF, QSize, Qt, QTimer
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontMetricsF,
    QPainter,
    QPainterPath,
    QPaintEvent,
    QPen,
)
from PySide6.QtWidgets import QAbstractButton, QComboBox, QPushButton, QWidget

from tandem.ui import theme
from tandem.ui.paint import dot, tandem_mark

WRAP = int(Qt.TextFlag.TextWordWrap | Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)


def wrapped_height(text: str, font: QFont, width: float) -> float:
    if not text:
        return 0.0
    return QFontMetricsF(font).boundingRect(QRectF(0, 0, width, 10_000), WRAP, text).height()


def _focus_ring(p: QPainter, rect: QRectF, radius: float, pal: theme.Palette) -> None:
    p.setBrush(Qt.BrushStyle.NoBrush)
    p.setPen(QPen(theme.with_alpha(pal.you, 0.55), 1.5))
    p.drawRoundedRect(rect, radius, radius)


def _painter(w: QWidget) -> QPainter:
    p = QPainter(w)
    p.setRenderHints(QPainter.RenderHint.Antialiasing | QPainter.RenderHint.TextAntialiasing)
    return p


# ============================================================================ the road


class Road(QWidget):
    """Where you are in setup. The tandem mark rides from stop to stop; as everywhere in
    tandem, the filled dot is whoever holds the controls."""

    RIDE_S = 0.55
    INSET = 26.0

    def __init__(self, stops: Sequence[str], parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._stops = list(stops)
        self._from = self._to = 0.0
        self._t0: float | None = None
        self._baton = (0.0, 1.0)  # (Claude, you)
        self.setFixedHeight(74)
        self.setAccessibleName(f"Step 1 of {len(self._stops)}: {self._stops[0]}")
        self._frame = QTimer(self)
        self._frame.setInterval(16)
        self._frame.timeout.connect(self._tick)

    @property
    def index(self) -> int:
        return round(self._to)

    def go(self, index: int) -> None:
        self._from, self._to = self._at(), float(index)
        self.setAccessibleName(f"Step {index + 1} of {len(self._stops)}: {self._stops[index]}")
        if theme.motion_enabled() and self.isVisible():
            self._t0 = time.monotonic()
            self._frame.start()
        else:
            self._t0, self._from = None, self._to
        self.update()

    def set_baton(self, claude: float, you: float) -> None:
        self._baton = (claude, you)
        self.update()

    def _at(self) -> float:
        if self._t0 is None:
            return self._to
        t = theme.ease_in_out((time.monotonic() - self._t0) / self.RIDE_S)
        return theme.lerp(self._from, self._to, t)

    def _tick(self) -> None:
        if self._t0 is None or time.monotonic() - self._t0 >= self.RIDE_S:
            self._t0, self._from = None, self._to
            self._frame.stop()
        self.update()

    def _x(self, stop: float) -> float:
        span = self.width() - 2 * self.INSET
        return self.INSET + span * stop / max(len(self._stops) - 1, 1)

    @staticmethod
    def _y(x: float) -> float:
        """Gentle ground: the same hills every time."""
        return 26.0 + 4.2 * math.sin(x / 47.0) + 2.0 * math.sin(x / 19.0 + 1.3)

    def _path(self, a: float, b: float) -> QPainterPath:
        path = QPainterPath(QPointF(a, self._y(a)))
        x = a
        while x < b:
            x = min(x + 3.0, b)
            path.lineTo(x, self._y(x))
        return path

    def paintEvent(self, event: QPaintEvent) -> None:
        pal = theme.palette()
        p = _painter(self)
        here = self._x(self._at())
        first, last = self._x(0), self._x(len(self._stops) - 1)
        p.setBrush(Qt.BrushStyle.NoBrush)
        ahead = QPen(pal.text_3, 1.3, Qt.PenStyle.CustomDashLine, Qt.PenCapStyle.RoundCap)
        ahead.setDashPattern([1.0, 4.0])
        p.setPen(ahead)
        p.drawPath(self._path(min(here + 16, last), last))
        p.setPen(QPen(pal.text_2, 1.6, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        if here - 16 > first:
            p.drawPath(self._path(first, here - 16))

        for i, name in enumerate(self._stops):
            x = self._x(i)
            if abs(x - here) > 17:
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(pal.text_2 if x < here else pal.paper)
                p.drawEllipse(QPointF(x, self._y(x)), 3.2, 3.2)
                if x > here:
                    p.setPen(QPen(pal.text_3, 1.3))
                    p.setBrush(pal.paper)
                    p.drawEllipse(QPointF(x, self._y(x)), 3.2, 3.2)
            current = i == self.index
            p.setFont(theme.font(12, weight=QFont.Weight.DemiBold if current
                                 else QFont.Weight.Normal))
            p.setPen(pal.text if current else pal.text_2)
            p.drawText(QRectF(x - 60, 48, 120, 18), int(Qt.AlignmentFlag.AlignCenter), name)

        slope = math.degrees(math.atan2(self._y(here + 7) - self._y(here - 7), 14))
        p.save()
        p.translate(here, self._y(here))
        p.rotate(slope)
        p.scale(1.35, 1.35)
        claude, you = self._baton
        tandem_mark(p, 0, 0, claude=claude, you=you, claude_color=pal.ink, you_color=pal.you,
                    link=pal.text_2)
        p.restore()
        p.end()


# ============================================================================ buttons


class Button(QPushButton):
    """``primary`` is the one thing to do next; the others stay quiet."""

    def __init__(self, text: str, *, primary: bool = False, parent: QWidget | None = None) -> None:
        super().__init__(text, parent)
        self._primary = primary
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFont(theme.font(14, weight=QFont.Weight.DemiBold if primary
                                else QFont.Weight.Medium))
        self.setAttribute(Qt.WidgetAttribute.WA_Hover)
        # or a Mac's style makes room for its own button around ours
        self.setAttribute(Qt.WidgetAttribute.WA_LayoutUsesWidgetRect)
        self.setAttribute(Qt.WidgetAttribute.WA_MacShowFocusRect, False)  # ours is enough

    def set_primary(self, primary: bool) -> None:
        self._primary = primary
        self.setFont(theme.font(14, weight=QFont.Weight.DemiBold if primary
                                else QFont.Weight.Medium))
        self.updateGeometry()
        self.update()

    def sizeHint(self) -> QSize:
        w = QFontMetricsF(self.font()).horizontalAdvance(self.text())
        return QSize(math.ceil(w + (44 if self._primary else 24)), 36)

    minimumSizeHint = sizeHint

    def paintEvent(self, event: QPaintEvent) -> None:
        pal = theme.palette()
        p = _painter(self)
        r = QRectF(self.rect()).adjusted(1.5, 1.5, -1.5, -1.5)
        p.setPen(Qt.PenStyle.NoPen)
        if self._primary:
            # Yours to press, so it wears your colour, not Claude's.
            fill = theme.with_alpha(pal.you, 1.0 if self.isEnabled() else 0.25)
            if self.isEnabled() and (self.underMouse() or self.isDown()):
                fill = theme.mix(pal.you, pal.text_2, 0.45 if self.isDown() else 0.22)
            p.setBrush(fill)
            p.drawRoundedRect(r, 9, 9)
            p.setPen(pal.paper)
        else:
            if self.isEnabled() and self.underMouse():
                p.setBrush(pal.paper_raised)
                p.drawRoundedRect(r, 9, 9)
            p.setPen(pal.text if self.isEnabled() else pal.text_3)
        p.setFont(self.font())
        p.drawText(r, int(Qt.AlignmentFlag.AlignCenter), self.text())
        if self.hasFocus():
            _focus_ring(p, r.adjusted(2.5, 2.5, -2.5, -2.5) if self._primary else r, 7,
                        theme.DARK if self._primary and not pal.dark else pal)
        p.end()


class Choice(QAbstractButton):
    """One of a few answers, with room to say what it means."""

    PAD_X, PAD_Y, TEXT_X = 16.0, 13.0, 46.0

    def __init__(self, title: str, body: str, width: int, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setCheckable(True)
        self.setText(title)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover)
        self._title_font = theme.font(15, weight=QFont.Weight.DemiBold)
        self._body_font = theme.font(13)
        self.setFixedWidth(width)
        self.set_body(body)

    def set_body(self, body: str) -> None:
        self._body = body
        self.setAccessibleName(self.text())
        self.setAccessibleDescription(body)
        inner = self.width() - self.TEXT_X - self.PAD_X
        self.setFixedHeight(math.ceil(
            2 * self.PAD_Y + 21 + wrapped_height(body, self._body_font, inner)))
        self.update()

    def sizeHint(self) -> QSize:
        return self.size()

    def paintEvent(self, event: QPaintEvent) -> None:
        pal = theme.palette()
        p = _painter(self)
        r = QRectF(self.rect()).adjusted(1, 1, -1, -1)
        on = self.isChecked()
        p.setPen(QPen(pal.you, 1.5) if on else QPen(pal.edge, 1.0))
        p.setBrush(pal.paper_raised if self.underMouse() and not on else Qt.BrushStyle.NoBrush)
        p.drawRoundedRect(r, 11, 11)
        dot(p, QPointF(25, self.PAD_Y + 10.5), 5.5, pal.you if on else pal.text_3,
            1.0 if on else 0.0)
        p.setFont(self._title_font)
        p.setPen(pal.text)
        w = self.width() - self.TEXT_X - self.PAD_X
        p.drawText(QRectF(self.TEXT_X, self.PAD_Y, w, 21),
                   int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter), self.text())
        p.setFont(self._body_font)
        p.setPen(pal.text_2)
        p.drawText(QRectF(self.TEXT_X, self.PAD_Y + 22, w, self.height()), WRAP, self._body)
        if self.hasFocus() and not on:
            _focus_ring(p, r, 11, pal)
        p.end()


class TaskRow(QAbstractButton):
    """A task you can hand to Claude with one click."""

    def __init__(self, task: str, width: int, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setText(task)
        self.setAccessibleName(f"Ask Claude: {task}")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover)
        self.setFixedSize(width, 48)

    def sizeHint(self) -> QSize:
        return self.size()

    def paintEvent(self, event: QPaintEvent) -> None:
        pal = theme.palette()
        p = _painter(self)
        r = QRectF(self.rect()).adjusted(1, 1, -1, -1)
        hot = self.isEnabled() and (self.underMouse() or self.hasFocus())
        p.setPen(QPen(pal.edge, 1.0))
        p.setBrush(pal.paper_raised if hot else Qt.BrushStyle.NoBrush)
        p.drawRoundedRect(r, 11, 11)
        p.setFont(theme.font(15))
        p.setPen(pal.text if self.isEnabled() else pal.text_3)
        p.drawText(r.adjusted(16, 0, -52, 0),
                   int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter), self.text())
        # the arrow is Claude's: this hands over the controls
        c = pal.ink if self.isEnabled() else pal.text_3
        x, y = r.right() - 30 + (2.0 if hot else 0.0), r.center().y()
        p.setPen(QPen(c, 1.8, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap,
                      Qt.PenJoinStyle.RoundJoin))
        p.drawLine(QPointF(x - 5, y), QPointF(x + 8, y))
        p.drawPolyline([QPointF(x + 3, y - 5), QPointF(x + 8, y), QPointF(x + 3, y + 5)])
        if self.hasFocus():
            _focus_ring(p, r, 11, pal)
        p.end()


class AccessRow(QWidget):
    """Something a Mac has to allow: why, whether it does, and a button until it does."""

    PAD, TEXT_X, SIDE = 13.0, 50.0, 146.0  # SIDE: the column with the button
    DRAW_S = 0.35  # the check mark, once it's allowed
    TICK = (QPointF(-4.4, 0.4), QPointF(-1.3, 3.5), QPointF(4.6, -3.6))

    def __init__(self, title: str, body: str, width: int, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._title, self._body, self._hint = title, body, ""
        self._title_font = theme.font(15, weight=QFont.Weight.DemiBold)
        self._body_font = theme.font(13)
        self.allowed = False
        self._t0: float | None = None
        self.button = Button("Allow", primary=True, parent=self)
        self._frame = QTimer(self)
        self._frame.setInterval(16)
        self._frame.timeout.connect(self._tick)
        self.setFixedWidth(width)
        self._describe()

    def set_state(self, allowed: bool, *, hint: str = "", button: str = "Allow") -> None:
        """``hint`` is what to do next, shown until it's allowed."""
        if allowed and not self.allowed and theme.motion_enabled() and self.isVisible():
            self._t0 = time.monotonic()
            self._frame.start()
        self.allowed, self._hint = allowed, "" if allowed else hint
        self.button.setText(button)
        self.button.setVisible(not allowed)
        self._describe()

    def _describe(self) -> None:
        self.setAccessibleName(f"{self._title}: {'allowed' if self.allowed else 'not allowed yet'}")
        self.setAccessibleDescription(f"{self._body} {self._hint}".strip())
        self.button.setAccessibleName(f"{self.button.text()}: {self._title}")
        self.setFixedHeight(math.ceil(self._hint_y() + (
            4 + wrapped_height(self._hint, self._body_font, self._room()) if self._hint else 0)
            + self.PAD))
        self.button.resize(self.button.sizeHint())
        self.button.move(round(self.width() - self.PAD - self.button.width()),
                         (self.height() - self.button.height()) // 2)
        self.update()

    def _room(self) -> float:
        return self.width() - self.TEXT_X - self.SIDE - self.PAD

    def _hint_y(self) -> float:
        return self.PAD + 22 + wrapped_height(self._body, self._body_font, self._room())

    def sizeHint(self) -> QSize:
        return self.size()

    def _tick(self) -> None:
        if self._t0 is None or time.monotonic() - self._t0 >= self.DRAW_S:
            self._t0 = None
            self._frame.stop()
        self.update()

    def paintEvent(self, event: QPaintEvent) -> None:
        pal = theme.palette()
        p = _painter(self)
        p.setPen(QPen(pal.edge, 1.0))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawRoundedRect(QRectF(self.rect()).adjusted(1, 1, -1, -1), 11, 11)
        self._mark(p, pal)
        left = int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        p.setFont(self._title_font)
        p.setPen(pal.text)
        p.drawText(QRectF(self.TEXT_X, self.PAD, self.width() - self.TEXT_X - self.PAD, 21), left,
                   self._title)
        p.setFont(self._body_font)
        p.setPen(pal.text_2)
        p.drawText(QRectF(self.TEXT_X, self.PAD + 22, self._room(), self.height()), WRAP,
                   self._body)
        p.setPen(pal.text)
        p.drawText(QRectF(self.TEXT_X, self._hint_y() + 4, self._room(), self.height()), WRAP,
                   self._hint)
        if self.allowed:
            p.setPen(pal.text_2)
            p.drawText(QRectF(0, 0, self.width() - self.PAD - 8, self.height()),
                       int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter), "Allowed")
        p.end()

    def _mark(self, p: QPainter, pal: theme.Palette) -> None:
        """An empty ring, then a check mark drawn in one stroke in your colour: you said yes."""
        at = 1.0 if self._t0 is None else theme.ease_out_cubic(
            (time.monotonic() - self._t0) / self.DRAW_S)
        p.save()
        p.translate(26, self.PAD + 11)
        if not self.allowed:
            p.setPen(QPen(pal.text_3, 1.5))
            p.drawEllipse(QPointF(0, 0), 8.6, 8.6)
        else:
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(pal.you)
            p.drawEllipse(QPointF(0, 0), 9.4, 9.4)
            a, b, c = self.TICK
            p.setPen(QPen(pal.paper, 2.0, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap,
                          Qt.PenJoinStyle.RoundJoin))
            p.setBrush(Qt.BrushStyle.NoBrush)
            line = [a, a + (b - a) * min(at / 0.35, 1.0)]
            if at > 0.35:
                line.append(b + (c - b) * ((at - 0.35) / 0.65))
            p.drawPolyline(line)
        p.restore()


class Picker(QComboBox):
    """A drop-down in tandem's colours."""

    def __init__(self, width: int, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setFixedSize(width, 36)
        self.setFont(theme.font(14))
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover)
        self.setAttribute(Qt.WidgetAttribute.WA_LayoutUsesWidgetRect)

    def restyle(self) -> None:
        pal = theme.palette()
        row = theme.mix(pal.paper, pal.text, 0.10).name()
        self.view().setStyleSheet(
            f"QAbstractItemView {{ background: {pal.paper.name()}; color: {pal.text.name()};"
            f" border: 1px solid {theme.mix(pal.paper, pal.text, 0.18).name()}; outline: 0;"
            f" selection-background-color: {row}; selection-color: {pal.text.name()}; }}"
            "QAbstractItemView::item { min-height: 30px; padding-left: 8px; }")
        self.update()

    def paintEvent(self, event: QPaintEvent) -> None:
        pal = theme.palette()
        p = _painter(self)
        r = QRectF(self.rect()).adjusted(1, 1, -1, -1)
        p.setPen(QPen(pal.edge, 1.0))
        p.setBrush(pal.paper_raised)
        p.drawRoundedRect(r, 8, 8)
        p.setFont(self.font())
        p.setPen(pal.text if self.isEnabled() else pal.text_3)
        inner = r.adjusted(12, 0, -34, 0)
        p.drawText(inner, int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
                   QFontMetricsF(self.font()).elidedText(
                       self.currentText(), Qt.TextElideMode.ElideRight, inner.width()))
        x, y = r.right() - 18, r.center().y()
        p.setPen(QPen(pal.text_2, 1.6, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        p.drawPolyline([QPointF(x - 4, y - 2), QPointF(x, y + 2), QPointF(x + 4, y - 2)])
        if self.hasFocus():
            _focus_ring(p, r, 8, pal)
        p.end()


# ============================================================================ the voice line


class VoiceLine(QWidget):
    """Your voice as a pen line: flat when it's quiet, taller the louder you are."""

    STEP = 3.0  # px per reading
    HEARD, HEARD_FOR = 0.34, 5  # this loud, for this many readings, is someone talking

    def __init__(self, width: int, read: Callable[[], float],
                 parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setFixedSize(width, 52)
        self.setAccessibleName("Microphone level")
        self._read = read
        self._levels: deque[float] = deque(maxlen=int(width / self.STEP) + 2)
        self._shown = 0.0
        self._loud = 0
        self.heard = False
        self.on_heard: Callable[[], None] | None = None
        self._frame = QTimer(self)
        self._frame.setInterval(33)
        self._frame.timeout.connect(self.tick)

    def start(self) -> None:
        self._levels.clear()
        self._shown, self._loud, self.heard = 0.0, 0, False
        self._frame.start()

    def stop(self) -> None:
        self._frame.stop()
        self._levels.clear()
        self.update()

    def tick(self) -> None:
        level = self._read()
        self._shown = max(level, self._shown * 0.72)  # rises at once, settles softly
        self._levels.append(self._shown)
        self._loud = self._loud + 1 if self._shown >= self.HEARD else 0
        if not self.heard and self._loud >= self.HEARD_FOR:
            self.heard = True
            if self.on_heard is not None:
                self.on_heard()
        self.update()

    def paintEvent(self, event: QPaintEvent) -> None:
        pal = theme.palette()
        p = _painter(self)
        mid, room = self.height() / 2, self.height() / 2 - 4
        right = self.width() - 6.0
        path = QPainterPath(QPointF(0, mid))
        n = len(self._levels)
        path.lineTo(max(right - n * self.STEP, 0), mid)
        for i, level in enumerate(self._levels):
            x = right - (n - 1 - i) * self.STEP
            if x < 0:
                continue
            # a pen going up and down as the paper moves, each stroke a little different
            side = 1 if i % 2 else -1
            uneven = 0.72 + 0.28 * math.sin(i * 2.399)
            path.lineTo(x, mid + side * level * level * room * uneven)
        color = QColor(pal.you if self.heard else pal.text_2)
        p.setPen(QPen(color, 1.6, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap,
                      Qt.PenJoinStyle.RoundJoin))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawPath(path)
        p.end()


# ============================================================================ small drawings


class Glyph(QWidget):
    """The little pictures beside the safety rules."""

    def __init__(self, kind: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._kind = kind
        self.setFixedSize(62, 40)

    def paintEvent(self, event: QPaintEvent) -> None:
        pal = theme.palette()
        p = _painter(self)
        getattr(self, f"_{self._kind}")(p, pal)
        p.end()

    @staticmethod
    def _pen(c: QColor, w: float = 1.6) -> QPen:
        return QPen(c, w, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap,
                    Qt.PenJoinStyle.RoundJoin)

    def _move(self, p: QPainter, pal: theme.Palette) -> None:
        """Your pointer, just nudged."""
        p.setPen(self._pen(pal.text_3, 1.4))
        for dy, length in ((-5, 9), (1, 13), (7, 8)):
            p.drawLine(QPointF(16 - length / 2, 20 + dy), QPointF(16 + length / 2, 20 + dy))
        arrow = QPainterPath(QPointF(29, 9))
        for x, y in ((29, 28), (33.6, 23.8), (36.8, 31), (40, 29.6), (36.9, 22.6), (43, 22)):
            arrow.lineTo(x, y)
        arrow.closeSubpath()
        p.setPen(self._pen(pal.you, 1.4))
        p.setBrush(pal.you)
        p.drawPath(arrow)

    def _esc(self, p: QPainter, pal: theme.Palette) -> None:
        p.setFont(theme.font(10, weight=QFont.Weight.DemiBold))
        for x in (3.0, 32.0):
            p.setPen(self._pen(pal.you, 1.3))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawRoundedRect(QRectF(x, 8, 26, 23), 5, 5)
            p.drawLine(QPointF(x + 5, 27.5), QPointF(x + 21, 27.5))
            p.drawText(QRectF(x, 8, 26, 19), int(Qt.AlignmentFlag.AlignCenter), "Esc")

    def _check(self, p: QPainter, pal: theme.Palette) -> None:
        """A review card, waiting."""
        p.setPen(self._pen(pal.text_2, 1.3))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawRoundedRect(QRectF(5, 7, 50, 26), 7, 7)
        p.setPen(self._pen(pal.text_3, 1.4))
        p.drawLine(QPointF(13, 15), QPointF(33, 15))
        p.drawLine(QPointF(13, 21), QPointF(28, 21))
        p.setPen(self._pen(pal.ink, 2.0))
        p.drawArc(QRectF(38, 14, 11, 11), 90 * 16, 250 * 16)

    def _secret(self, p: QPainter, pal: theme.Palette) -> None:
        p.setPen(self._pen(pal.text_2, 1.3))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawRoundedRect(QRectF(5, 10, 50, 20), 5, 5)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(pal.you)
        for i in range(4):
            p.drawEllipse(QPointF(14 + i * 8, 20), 2.2, 2.2)
        p.setPen(self._pen(pal.you, 1.5))
        p.drawLine(QPointF(45, 15), QPointF(45, 25))
