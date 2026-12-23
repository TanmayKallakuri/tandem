"""The status pill: a small paper capsule at the bottom-centre of the task's monitor.

It says who has the controls (the tandem mark: Claude's ink dot and your dot, the filled
one is driving), what Claude is doing in one line, the step underway, and always offers
Stop. When you take over it offers Resume. When a step needs you it opens into a review
card: the reason, the step, and the two choices, with a thin ring around "Go now"
running down when Claude will continue on its own.

Never takes focus (Qt.WindowDoesNotAcceptFocus + WS_EX_NOACTIVATE) but is clickable,
and is excluded from screen capture so Claude never sees it. The window is a fixed
transparent canvas; the card is painted inside it so it can change shape smoothly, and
fully transparent pixels let clicks fall through to whatever is underneath (on a Mac
``hover.PointerWatch`` sees to that).

GUI thread only, except where noted; ``bridge.QtSurface`` does the marshalling.
"""

from __future__ import annotations

import itertools
import logging
import math
import time
from dataclasses import dataclass
from typing import Literal

from PySide6.QtCore import QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import (
    QColor,
    QEnterEvent,
    QFont,
    QFontMetricsF,
    QGuiApplication,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPaintEvent,
    QPen,
    QScreen,
    QShowEvent,
    QTextLayout,
    QTextOption,
)
from PySide6.QtWidgets import QWidget

from tandem.contracts import Point, Rect, SessionState, Verdict
from tandem.host import native
from tandem.names import MAC
from tandem.ui import theme, wording
from tandem.ui.dpi import ScreenMap, contains_point, scale_of
from tandem.ui.hover import PointerWatch
from tandem.ui.paint import capsule_outline, soft_shadow, tandem_mark
from tandem.ui.reviewer import Countdown
from tandem.ui.wording import ReviewCard

log = logging.getLogger(__name__)

Dock = Literal["bottom", "top"]
ButtonKind = Literal["quiet", "primary"]

MARGIN = 24.0  # transparent canvas around the card, room for its shadow
CANVAS_W = 540.0 + 2 * MARGIN
CANVAS_H = 300.0 + 2 * MARGIN
STATUS_W, STATUS_H = 480.0, 56.0
REVIEW_W = 500.0
EDGE_GAP = 0.0  # card distance from the work-area edge beyond MARGIN
MORPH_S = 0.20
YES_AFTER_S = 0.5  # a new "yes" button ignores clicks this long: they were meant for what was there
APPEAR_S = 0.18
BATON_S = 0.22
AUTO_HIDE_S = 7.0
NOTICE_S = 5.0
BREATH_FRAME_S = 0.05  # THINKING breathing repaint interval (~20 fps)
PROTECT_SLACK = 20  # logical px of shadow around the card that still catches clicks


@dataclass
class _Button:
    id: str
    label: str
    kind: ButtonKind
    rect: QRectF  # card-local
    glyph: str = ""  # "stop" draws a small square before the label


@dataclass
class _Notice:
    title: str
    text: str
    tone: str
    until: float


def _flags() -> Qt.WindowType:
    return (Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool | Qt.WindowType.WindowDoesNotAcceptFocus
            | Qt.WindowType.NoDropShadowWindowHint)


def wrap_lines(text: str, font: QFont, width: float, max_lines: int) -> list[str]:
    """Word-wrap ``text`` into at most ``max_lines`` lines, eliding the last."""
    if not text:
        return []
    layout = QTextLayout(text, font)
    anywhere = QTextOption()  # a long word without spaces must not run off the card
    anywhere.setWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
    layout.setTextOption(anywhere)
    layout.beginLayout()
    lines: list[tuple[int, int]] = []
    while True:
        line = layout.createLine()
        if not line.isValid():
            break
        line.setLineWidth(width)
        lines.append((line.textStart(), line.textLength()))
    layout.endLayout()
    out = [text[s:s + n].rstrip() for s, n in lines[:max_lines]]
    if len(lines) > max_lines:
        rest = text[lines[max_lines - 1][0]:].strip()
        out[-1] = QFontMetricsF(font).elidedText(rest, Qt.TextElideMode.ElideRight, width)
    return out


class Pill(QWidget):
    stop_clicked = Signal()
    resume_clicked = Signal()
    handoff_done = Signal()
    decided = Signal(str)  # "primary" | "secondary", from the review card
    closed = Signal()
    geometry_changed = Signal()  # the card moved, resized, appeared or vanished

    def __init__(self, *, exclude_from_capture: bool = True) -> None:
        super().__init__(None, _flags())
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WidgetAttribute.WA_MacAlwaysShowToolWindow)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setMouseTracking(True)
        self.setWindowTitle("tandem")
        self.setAccessibleName("tandem status")
        self.resize(int(CANVAS_W), int(CANVAS_H))

        self._want_excluded = exclude_from_capture and not native.capturable_requested()
        self.capture_excluded = False
        self._under_composer = False
        self._map: ScreenMap | None = None
        self._qscreen: QScreen | None = None
        self._dock: Dock = "bottom"

        self._state = SessionState.IDLE
        self._detail = ""
        self._step = ""
        self._card: ReviewCard | None = None
        self._card_token = 0
        self._card_locked = False
        self._countdown: Countdown | None = None
        self._notice: _Notice | None = None
        self._tokens = itertools.count(1)

        # animation state
        self._size_from = (STATUS_W, STATUS_H)
        self._size_to = (STATUS_W, STATUS_H)
        self._morph_t0 = 0.0
        self._content_t0 = 0.0
        self._appear_t0 = 0.0
        self._leaving_t0: float | None = None
        self._baton_from = (0.0, 0.0)
        self._baton_to = (0.0, 0.0)
        self._baton_t0 = 0.0

        self._buttons: list[_Button] = []
        self._buttons_t0 = 0.0  # when these buttons appeared
        self._buttons_card: object = None  # and the card they belong to
        self._hover: str | None = None
        self._pressed: str | None = None
        self._card_hovered = False

        self._watch = PointerWatch(self, self.card_rect, at=self._pointer_at,
                                   left=self._pointer_left)
        self._watch.changed.connect(self.geometry_changed)

        self._last_breath_paint = 0.0
        self._frame = QTimer(self)
        self._frame.setInterval(16)
        self._frame.timeout.connect(self._on_frame)
        self._auto_hide = QTimer(self)
        self._auto_hide.setSingleShot(True)
        self._auto_hide.timeout.connect(self._auto_hide_fired)
        self._notice_timer = QTimer(self)
        self._notice_timer.setSingleShot(True)
        self._notice_timer.timeout.connect(self._notice_expired)

        app = QGuiApplication.instance()
        if isinstance(app, QGuiApplication):
            app.styleHints().colorSchemeChanged.connect(lambda *_: self.update())

        self.winId()
        self._apply_native()

    # ------------------------------------------------------------------ native

    def _apply_native(self) -> None:
        hwnd = int(self.winId())
        native.add_ex_style(hwnd, native.WS_EX_NOACTIVATE | native.WS_EX_TOOLWINDOW,
                            remove=native.WS_EX_TOPMOST if self._under_composer else 0)
        if self._want_excluded:
            self.capture_excluded = native.exclude_from_capture(hwnd)

    def go_under_composer(self, under: bool) -> None:
        """On a Mac the pill is higher up than the composer, and a card on it would cover the
        text box. On Windows the last one raised is in front, which is the composer."""
        if MAC and under != self._under_composer:
            self._under_composer = under
            self._apply_native()

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        self._apply_native()
        native.raise_topmost(int(self.winId()))
        self._watch.start()
        self.geometry_changed.emit()

    # ------------------------------------------------------------------ placement

    def set_screen(self, screen_map: ScreenMap, qscreen: QScreen | None) -> None:
        self._map, self._qscreen = screen_map, qscreen
        self._place()

    @property
    def dock(self) -> Dock:
        return self._dock

    def _place(self) -> None:
        if self._map is None:
            return
        if self._qscreen is not None and self.windowHandle() is not None:
            self.windowHandle().setScreen(self._qscreen)
        wx, wy, ww, wh = self._map.work_logical()
        x = wx + (ww - CANVAS_W) / 2
        y = wy + EDGE_GAP if self._dock == "top" else wy + wh - CANVAS_H - EDGE_GAP
        before = self.geometry()
        self.setGeometry(round(x), round(y), int(CANVAS_W), int(CANVAS_H))
        if self.geometry() != before:
            self._hold_yes()
        self.geometry_changed.emit()

    def step_aside_from(self, p: Point) -> bool:
        """If ``p`` (physical) is under the card, move to the other edge of the screen
        for the rest of the task. Returns True if it moved."""
        rect = self.protected_rect()
        if rect is None or not contains_point(rect, p):
            return False
        self._dock = "top" if self._dock == "bottom" else "bottom"
        self._place()
        self._appear_t0 = time.monotonic()
        self._kick()
        return True

    # ------------------------------------------------------------------ geometry queries

    def card_rect(self, *, target: bool = False) -> QRectF:
        """The card in canvas-local logical coordinates (current animated size)."""
        w, h = self._size_to if target else self._current_size()
        x = (CANVAS_W - w) / 2
        y = MARGIN if self._dock == "top" else CANVAS_H - MARGIN - h
        return QRectF(x, y, w, h)

    def protected_rect(self) -> Rect | None:
        """Physical rect of the card plus the shadow that still catches clicks, or None
        when hidden. Covers both the current and target size while morphing."""
        if not self.isVisible() or self._leaving_t0 is not None:
            return None
        local = self.card_rect().united(self.card_rect(target=True)).adjusted(
            -PROTECT_SLACK, -PROTECT_SLACK, PROTECT_SLACK, PROTECT_SLACK)
        if self._watch.takes_clicks:
            local = QRectF(self.rect())
        dpr = scale_of(self)
        win = native.window_rect(int(self.winId()))
        if win is not None:
            ox, oy = win[0], win[1]
        elif self._map is not None:
            g = self.geometry()
            ox, oy = self._map.from_logical((g.x(), g.y()))
        else:
            return None
        return (ox + math.floor(local.left() * dpr), oy + math.floor(local.top() * dpr),
                ox + math.ceil(local.right() * dpr), oy + math.ceil(local.bottom() * dpr))

    # ------------------------------------------------------------------ content API

    @property
    def state(self) -> SessionState:
        return self._state

    @property
    def detail(self) -> str:
        return self._detail

    def set_state(self, state: SessionState, text: str = "") -> None:
        prev = self._state
        self._detail = wording.next_detail(prev, state, text, self._detail)
        self._state = state
        if not wording.shows_step(state):
            self._step = ""
        if self._card is not None and state in (SessionState.IDLE, SessionState.STOPPED,
                                                 SessionState.ERROR, SessionState.DONE):
            # A stopped task can't go ahead with anything that was waiting on you.
            self._drop_card(cancel=True)
        self._set_baton()
        if state is SessionState.IDLE:
            self._leave()
            return
        self._auto_hide.stop()
        if state in (SessionState.DONE, SessionState.STOPPED):
            self._auto_hide.start(int(AUTO_HIDE_S * 1000))
        self._arrive()
        self._relayout()

    def narrate(self, text: str) -> None:
        line = wording.last_line(text)
        if line:
            self._detail = line
            self.update()

    def show_step(self, text: str) -> None:
        self._step = wording.last_line(text)
        self.update()

    # ReviewHost ----------------------------------------------------------

    def show_review(self, card: ReviewCard, countdown: Countdown | None) -> int:
        self._card = card
        self._countdown = countdown
        self._card_locked = False
        self._card_token = next(self._tokens)
        if self._card_hovered and countdown is not None and not card.watched:
            countdown.hold(time.monotonic())
        self._set_baton()
        self._arrive()
        self._relayout()
        return self._card_token

    def hide_review(self, token: int) -> None:
        if token == self._card_token and self._card is not None:
            self._drop_card(cancel=False)
            self._set_baton()
            self._relayout()

    def show_notice(self, title: str, text: str, *, tone: str = "danger") -> None:
        self._notice = _Notice(title, wording.last_line(text), tone,
                               time.monotonic() + NOTICE_S)
        self._notice_timer.start(int(NOTICE_S * 1000))
        self._arrive()
        self._relayout()

    # ------------------------------------------------------------------ state helpers

    def _drop_card(self, *, cancel: bool) -> None:
        had = self._card is not None and not self._card_locked
        self._card = None
        self._countdown = None
        self._card_locked = False
        if cancel and had:
            self.decided.emit("secondary")

    def _set_baton(self) -> None:
        target = wording.baton(self._state, self._card.verdict if self._card else None)
        if target != self._baton_to:
            self._baton_from = self._baton_now()
            self._baton_to = target
            self._baton_t0 = time.monotonic()
            self._kick()

    def _baton_now(self) -> tuple[float, float]:
        if not theme.motion_enabled():
            return self._baton_to
        t = theme.ease_in_out((time.monotonic() - self._baton_t0) / BATON_S)
        return (theme.lerp(self._baton_from[0], self._baton_to[0], t),
                theme.lerp(self._baton_from[1], self._baton_to[1], t))

    def _arrive(self) -> None:
        if self._map is None:
            self._fallback_screen()
        if not self.isVisible() or self._leaving_t0 is not None:
            self._leaving_t0 = None
            self._appear_t0 = time.monotonic()
            self.show()
            native.raise_topmost(int(self.winId()))
            self._kick()

    def _fallback_screen(self) -> None:
        from tandem.ui.dpi import qt_screen_maps

        maps = qt_screen_maps()
        primary = next((m for m in maps if m.is_primary), maps[0] if maps else None)
        if primary is not None:
            screens = QGuiApplication.screens()
            qs = next((s for s in screens if s.name() == primary.name), None)
            self.set_screen(primary, qs)

    def _leave(self) -> None:
        if not self.isVisible() or self._leaving_t0 is not None:
            return
        self._auto_hide.stop()
        self._leaving_t0 = time.monotonic()
        self.geometry_changed.emit()
        self._kick()

    def _finish_leave(self) -> None:
        self._leaving_t0 = None
        self.hide()
        self._notice = None
        self._hover = self._pressed = None
        self._buttons = []  # whatever comes next starts fresh
        self._card_hovered = False  # no leave event arrives for a hidden window
        self._dock = "bottom"  # the next task starts in the usual place
        self._place()
        self.geometry_changed.emit()

    def _auto_hide_fired(self) -> None:
        if self._card_hovered:
            self._auto_hide.start(1500)
            return
        if self._state in (SessionState.DONE, SessionState.STOPPED):
            self._leave()

    def _notice_expired(self) -> None:
        if self._notice is not None and self._card_hovered:
            self._notice_timer.start(1500)
            return
        self._notice = None
        self._relayout()

    # ------------------------------------------------------------------ layout

    def _target_size(self) -> tuple[float, float]:
        if self._card is None:
            return (STATUS_W, STATUS_H)
        return (REVIEW_W, self._review_height(REVIEW_W))

    def _current_size(self) -> tuple[float, float]:
        if not theme.motion_enabled():
            return self._size_to
        t = theme.ease_out_cubic((time.monotonic() - self._morph_t0) / MORPH_S)
        return (theme.lerp(self._size_from[0], self._size_to[0], t),
                theme.lerp(self._size_from[1], self._size_to[1], t))

    def _relayout(self) -> None:
        target = self._target_size()
        if target != self._size_to:
            self._size_from = self._current_size()
            self._size_to = target
            self._morph_t0 = time.monotonic()
            self._content_t0 = self._morph_t0
            self.geometry_changed.emit()
        buttons = self._layout_buttons()
        if ([b.id for b in buttons] != [b.id for b in self._buttons]
                or self._buttons_card is not self._card):
            self._hold_yes()
            self._buttons_card = self._card
        self._buttons = buttons
        self._kick()
        self.update()

    def _hold_yes(self) -> None:
        """The buttons changed under the pointer: no click made for the old ones is a yes."""
        self._buttons_t0 = time.monotonic()
        if self._pressed in ("primary", "resume"):
            self._pressed = None

    def _layout_buttons(self) -> list[_Button]:
        w, h = self._size_to
        specs: list[tuple[str, str, ButtonKind, str]] = []
        if self._card is not None:
            specs = [("secondary", self._card.secondary, "quiet", ""),
                     ("primary", self._card.primary, "primary", "")]
            if self._card.watched:
                specs = specs[:1]  # reaching for anything pauses Claude already
        elif self._state is SessionState.PAUSED:
            # Stop keeps its place at the right: reaching for it is what paused the task.
            specs = [("resume", "Resume", "primary", ""), ("stop", "Stop", "quiet", "stop")]
        elif wording.is_terminal(self._state):
            specs = [("close", "Close", "quiet", "")]
        elif self._state is not SessionState.IDLE:
            specs = [("stop", "Stop", "quiet", "stop")]
        fm = QFontMetricsF(theme.font(13, weight=QFont.Weight.DemiBold))
        bh = 32.0
        right = w - (12.0 if self._card is None else 16.0)
        y = (h - bh) / 2 if self._card is None else h - 16.0 - bh
        out: list[_Button] = []
        for bid, label, kind, glyph in reversed(specs):
            bw = fm.horizontalAdvance(label) + 28 + (14 if glyph else 0)
            rect = QRectF(right - bw, y, bw, bh)
            out.append(_Button(bid, label, kind, rect, glyph))
            right -= bw + 8
        return list(reversed(out))

    _TEXT_X = 52.0

    def _review_text_width(self, w: float) -> float:
        return w - self._TEXT_X - 22.0

    def _review_height(self, w: float) -> float:
        card = self._card
        if card is None:
            return STATUS_H
        tw = self._review_text_width(w)
        h = 18.0
        hf, bf, sf = self._review_fonts()
        h += len(wrap_lines(card.heading, hf, tw, 2)) * QFontMetricsF(hf).lineSpacing()
        if card.body:
            h += 4 + len(wrap_lines(card.body, bf, tw, 3)) * QFontMetricsF(bf).lineSpacing()
        if card.step:
            h += 6 + QFontMetricsF(sf).lineSpacing()
        return math.ceil(h + 16 + 32 + 16)

    @staticmethod
    def _review_fonts() -> tuple[QFont, QFont, QFont]:
        return (theme.font(15, weight=QFont.Weight.DemiBold), theme.font(13),
                theme.font(12))

    # ------------------------------------------------------------------ animation

    def _kick(self) -> None:
        if not self._frame.isActive():
            self._frame.start()

    def _animating(self, now: float, *, breathing: bool = True) -> bool:
        if not theme.motion_enabled():
            return self._countdown is not None or self._leaving_t0 is not None
        return (now - self._morph_t0 < MORPH_S + 0.05
                or now - self._appear_t0 < APPEAR_S + 0.05
                or now - self._baton_t0 < BATON_S + 0.05
                or now - self._content_t0 < MORPH_S + 0.15
                or self._leaving_t0 is not None
                or self._countdown is not None
                or (breathing and self._state in (SessionState.THINKING, SessionState.LISTENING)
                    and self._card is None))

    def _on_frame(self) -> None:
        now = time.monotonic()
        if self._leaving_t0 is not None and (
                not theme.motion_enabled() or now - self._leaving_t0 >= APPEAR_S * 0.8):
            self._finish_leave()
        # The THINKING breath is slow: repaint it at ~20 fps, everything else at the frame rate.
        if (self._animating(now, breathing=False)
                or now - self._last_breath_paint >= BREATH_FRAME_S):
            self._last_breath_paint = now
            self.update()
        if not self._animating(now):
            self._frame.stop()
            self.geometry_changed.emit()  # settle protected rect on the final size

    # ------------------------------------------------------------------ input

    def _button_at(self, pos: QPointF) -> _Button | None:
        card = self.card_rect(target=True)
        local = QPointF(pos.x() - card.x(), pos.y() - card.y())
        for b in self._buttons:
            if b.rect.adjusted(-2, -2, 2, 2).contains(local):
                return b
        return None

    def _pointer_at(self, pos: QPointF) -> None:
        b = self._button_at(pos)
        hover = b.id if b else None
        if hover != self._hover:
            self._hover = hover
            self.update()
        self._set_card_hover(self.card_rect().contains(pos))

    def _pointer_left(self) -> None:
        self._hover = None
        self._pressed = None
        self._set_card_hover(False)
        self.update()

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        self._pointer_at(event.position())

    def enterEvent(self, event: QEnterEvent) -> None:
        self._set_card_hover(self.card_rect().contains(event.position()))

    def leaveEvent(self, event: object) -> None:
        self._pointer_left()

    def _set_card_hover(self, inside: bool) -> None:
        if inside == self._card_hovered:
            return
        self._card_hovered = inside
        if self._countdown is not None and not (self._card is not None and self._card.watched):
            now = time.monotonic()
            if inside:
                self._countdown.hold(now)
            else:
                self._countdown.release(now)
            self.update()

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            b = self._button_at(event.position())
            if (b is not None and b.kind == "primary"
                    and time.monotonic() - self._buttons_t0 < YES_AFTER_S):
                b = None
            self._pressed = b.id if b else None
            self.update()

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() != Qt.MouseButton.LeftButton:
            return
        b = self._button_at(event.position())
        pressed, self._pressed = self._pressed, None
        self.update()
        if b is not None and b.id == pressed:
            self.activate(b.id)

    def activate(self, button_id: str) -> None:
        """Act as if ``button_id`` was clicked (also used by the demo)."""
        if button_id in ("primary", "secondary"):
            if self._card is None or self._card_locked:
                return
            self._card_locked = True
            if button_id == "primary" and self._card.verdict is Verdict.HANDOFF:
                self.handoff_done.emit()
            self.decided.emit(button_id)
        elif button_id == "stop":
            self.stop_clicked.emit()
        elif button_id == "resume":
            self.resume_clicked.emit()
        elif button_id == "close":
            self.closed.emit()
            self._leave()

    # ------------------------------------------------------------------ painting

    def paintEvent(self, event: QPaintEvent) -> None:
        now = time.monotonic()
        motion = theme.motion_enabled()
        pal = theme.palette()
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setRenderHint(QPainter.RenderHint.TextAntialiasing)

        appear = 1.0 if not motion else theme.ease_out_cubic((now - self._appear_t0) / APPEAR_S)
        if self._leaving_t0 is not None:
            appear = 0.0 if not motion else 1 - theme.ease_out_cubic(
                (now - self._leaving_t0) / (APPEAR_S * 0.8))
        if appear <= 0:
            p.end()
            return
        p.setOpacity(appear)
        rise = (1 - appear) * 10 * (1 if self._dock == "bottom" else -1)
        card = self.card_rect().translated(0, rise)
        w, h = card.width(), card.height()
        radius = min(h / 2, 28.0) if self._card is None else 20.0
        if self._card is None and h > STATUS_H + 1:
            radius = theme.lerp(20.0, STATUS_H / 2, max(0.0, 1 - (h - STATUS_H) / 60))

        soft_shadow(p, card, radius, pal)
        p.setPen(QPen(pal.edge, 1.0))
        p.setBrush(pal.paper)
        p.drawRoundedRect(card.adjusted(0.5, 0.5, -0.5, -0.5), radius, radius)

        content = 1.0 if not motion else theme.ease_out_cubic(
            (now - self._content_t0 - MORPH_S * 0.45) / (MORPH_S * 0.8))
        if content <= 0:
            p.end()
            return
        p.save()
        p.translate(card.topLeft())
        p.setOpacity(appear * content)
        p.setClipRect(QRectF(0, 0, w, h))
        if self._card is not None:
            self._paint_review(p, w, h, now, pal)
        else:
            self._paint_status(p, w, h, now, pal)
        for b in self._buttons:
            self._paint_button(p, b, pal, now)
        p.restore()
        p.end()

    def _paint_mark(self, p: QPainter, cx: float, cy: float, now: float,
                    pal: theme.Palette) -> None:
        claude_fill, you_fill = self._baton_now()
        breathing = (self._state in (SessionState.THINKING, SessionState.LISTENING)
                     and self._card is None and theme.motion_enabled())
        wave = 0.5 + 0.5 * math.sin(now * 2 * math.pi / 1.6) if breathing else 1.0
        claude_ink = pal.danger if self._state is SessionState.ERROR else pal.ink
        r_claude = 4.6 + (0.7 * (wave - 0.5) if breathing else 0.0)
        tandem_mark(p, cx, cy, claude=claude_fill * (0.55 + 0.45 * wave), you=you_fill,
                    claude_color=claude_ink, you_color=pal.you, link=pal.text_3,
                    claude_r=r_claude)

    def _paint_status(self, p: QPainter, w: float, h: float, now: float,
                      pal: theme.Palette) -> None:
        self._paint_mark(p, 26.0, h / 2, now, pal)
        x = self._TEXT_X
        right = (self._buttons[0].rect.left() - 14) if self._buttons else w - 18
        avail = max(right - x, 40.0)
        text = wording.status_text(self._state, detail=self._detail, step=self._step)
        title, detail, tone = text.title, text.detail, str(text.tone)
        if self._notice is not None:
            title, detail, tone = self._notice.title, self._notice.text, self._notice.tone
        tf = theme.font(12, weight=QFont.Weight.DemiBold)
        df = theme.font(14)
        sf = theme.font(12)
        tfm, dfm, sfm = QFontMetricsF(tf), QFontMetricsF(df), QFontMetricsF(sf)
        title_color = {"claude": pal.ink, "danger": pal.danger}.get(tone, pal.text)
        if not detail:
            base1 = h / 2 + tfm.ascent() / 2 - 1
            base2 = None
        else:
            block = tfm.height() + 1 + dfm.height()
            top = (h - block) / 2
            base1 = top + tfm.ascent()
            base2 = top + tfm.height() + 1 + dfm.ascent()
        p.setFont(tf)
        p.setPen(title_color)
        title_w = min(tfm.horizontalAdvance(title), avail)
        p.drawText(QPointF(x, base1), tfm.elidedText(title, Qt.TextElideMode.ElideRight, avail))
        if text.step and self._notice is None:
            sx = x + title_w + 8
            room = right - sx
            if room > 40:
                p.setFont(sf)
                p.setPen(pal.text_3)
                p.drawText(QPointF(sx, base1), sfm.elidedText(
                    "\u00b7  " + text.step, Qt.TextElideMode.ElideRight, room))
        if base2 is not None:
            p.setFont(df)
            p.setPen(pal.text)
            p.drawText(QPointF(x, base2), dfm.elidedText(detail, Qt.TextElideMode.ElideRight,
                                                         avail))

    def _paint_review(self, p: QPainter, w: float, h: float, now: float,
                      pal: theme.Palette) -> None:
        card = self._card
        assert card is not None
        hf, bf, sf = self._review_fonts()
        hfm, bfm, sfm = QFontMetricsF(hf), QFontMetricsF(bf), QFontMetricsF(sf)
        tw = self._review_text_width(w)
        x = self._TEXT_X
        y = 18.0
        self._paint_mark(p, 26.0, y + hfm.ascent() - hfm.xHeight() / 2 - 0.5, now, pal)
        p.setFont(hf)
        p.setPen(pal.text)
        for line in wrap_lines(card.heading, hf, tw, 2):
            p.drawText(QPointF(x, y + hfm.ascent()), line)
            y += hfm.lineSpacing()
        if card.body:
            y += 4
            p.setFont(bf)
            p.setPen(pal.text_2)
            for line in wrap_lines(card.body, bf, tw, 3):
                p.drawText(QPointF(x, y + bfm.ascent()), line)
                y += bfm.lineSpacing()
        if card.step:
            y += 6
            p.setFont(sf)
            p.setPen(pal.text_3)
            p.drawText(QPointF(x, y + sfm.ascent()),
                       sfm.elidedText(card.step, Qt.TextElideMode.ElideRight, tw))
        # caption beside the buttons
        remaining = self._countdown.remaining(now) if self._countdown else None
        held = self._countdown.held if self._countdown else False
        caption = wording.countdown_caption(card, remaining, held=held)
        if caption and self._buttons:
            row = self._buttons[0].rect
            room = row.left() - x - 12
            if room > 30:
                p.setFont(sf)
                p.setPen(pal.text_3)
                p.drawText(QPointF(x, row.center().y() + sfm.ascent() / 2 - 1.5),
                           sfm.elidedText(caption, Qt.TextElideMode.ElideRight, room))

    def _paint_button(self, p: QPainter, b: _Button, pal: theme.Palette, now: float) -> None:
        hovered = self._hover == b.id
        pressed = self._pressed == b.id and hovered
        locked = self._card_locked and b.id in ("primary", "secondary")
        r = b.rect.height() / 2
        if b.kind == "primary":
            fill = QColor(pal.ink)
            if hovered:
                fill = theme.mix(pal.ink, pal.text if not pal.dark else pal.paper, 0.12)
            text_c = pal.ink_text
        else:
            fill = theme.with_alpha(pal.paper_raised, 2.0 if hovered else 1.0)
            text_c = pal.text
        if pressed:
            fill = theme.mix(fill, pal.text, 0.12)
        if locked:
            fill = theme.with_alpha(fill, 0.5)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(fill)
        p.drawRoundedRect(b.rect, r, r)
        if b.id == "primary" and self._countdown is not None:
            self._paint_ring(p, b.rect, self._countdown.fraction(now), pal)
        font = theme.font(13, weight=QFont.Weight.DemiBold)
        fm = QFontMetricsF(font)
        p.setFont(font)
        p.setPen(text_c)
        tx = b.rect.left() + 14
        if b.glyph == "stop":
            sq = QRectF(tx, b.rect.center().y() - 4.5, 9, 9)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(text_c)
            p.drawRoundedRect(sq, 2.0, 2.0)
            p.setPen(text_c)
            tx += 14
        p.drawText(QPointF(tx, b.rect.center().y() + fm.ascent() / 2 - fm.descent() / 2 + 0.5),
                   b.label)

    def _paint_ring(self, p: QPainter, rect: QRectF, fraction: float,
                    pal: theme.Palette) -> None:
        ring = rect.adjusted(-4, -4, 4, 4)
        r = ring.height() / 2
        p.setBrush(Qt.BrushStyle.NoBrush)
        track = QPen(theme.with_alpha(pal.ink, 0.30), 1.6)
        p.setPen(track)
        p.drawRoundedRect(ring, r, r)
        pts = capsule_outline(ring, fraction)
        if len(pts) >= 2:
            pen = QPen(pal.ink, 1.8)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            p.setPen(pen)
            path = QPainterPath(pts[0])
            for q in pts[1:]:
                path.lineTo(q)
            p.drawPath(path)
