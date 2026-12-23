"""The composer: where you tell Claude what to do.

Appears on the hotkey near the bottom-centre of the monitor you are working on and takes
focus (it is the one tandem surface that does). It remembers which window was in front
before it opened and hands focus straight back on submit or dismiss, so Claude starts in
the app you were using.

Enter starts, Shift+Enter adds a line, Esc closes, Up on the first line opens your recent
tasks (Up/Down to choose, Enter to put one in the box). Ctrl+1/2/3 picks a speed, Ctrl+0
leaves it to tandem (Cmd on a Mac, which is what Qt calls Control there).
Clicking anywhere else closes it and keeps the draft for next time.
"""

from __future__ import annotations

import json
import logging
import math
import time
from pathlib import Path

from PySide6.QtCore import QEvent, QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontMetricsF,
    QGuiApplication,
    QHideEvent,
    QKeyEvent,
    QMouseEvent,
    QPainter,
    QPaintEvent,
    QPalette,
    QPen,
    QScreen,
    QShowEvent,
    QTextOption,
)
from PySide6.QtWidgets import QFrame, QPlainTextEdit, QWidget

from tandem.config import SPEED_NAMES
from tandem.contracts import Rect
from tandem.host import native
from tandem.names import MAC, pick
from tandem.ui import theme
from tandem.ui.dpi import (
    ScreenMap,
    map_for_point,
    map_for_rect,
    qscreen_for,
    qt_screen_maps,
    scale_of,
)
from tandem.ui.hover import PointerWatch
from tandem.ui.paint import soft_shadow, tandem_mark

log = logging.getLogger(__name__)

SPEEDS: tuple[tuple[str, str], ...] = tuple(SPEED_NAMES.items())
PLACEHOLDER = "What should Claude do?"
HINT_GAP = "   \u00b7   "
ENTER = pick("Enter", "Return")  # as it says on the key
HISTORY_KEEP = 20
HISTORY_SHOW = 5

MARGIN = 24.0
CARD_W = 600.0
CANVAS_W = CARD_W + 2 * MARGIN
CANVAS_H = 430.0 + 2 * MARGIN
LIFT = 88.0  # card bottom above the work-area bottom
MAX_LINES = 6
PAD_TOP, TEXT_X, PAD_RIGHT = 15.0, 52.0, 20.0
ROW_H = 30.0
FOOT_H = 30.0
HISTORY_ROW = 30.0
OPEN_S, CLOSE_S, BATON_S = 0.16, 0.14, 0.18


def history_load(path: Path | None) -> list[str]:
    if path is None or not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        log.warning("could not read task history at %s", path)
        return []
    return [s for s in data if isinstance(s, str) and s.strip()][:HISTORY_KEEP] if isinstance(
        data, list) else []


def history_add(history: list[str], text: str) -> list[str]:
    """Most recent first, no duplicates, bounded."""
    text = text.strip()
    if not text:
        return history
    return [text, *[h for h in history if h != text]][:HISTORY_KEEP]


class _Editor(QPlainTextEdit):
    def __init__(self, owner: Composer) -> None:
        super().__init__(owner)
        self._owner = owner
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setWordWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        self.setTabChangesFocus(True)
        self.setPlaceholderText(PLACEHOLDER)
        self.document().setDocumentMargin(2)
        self.viewport().setAutoFillBackground(False)
        self.setAutoFillBackground(False)
        self.setCursorWidth(2)
        self.setFont(theme.font(16))

    def keyPressEvent(self, e: QKeyEvent) -> None:
        if self._owner.handle_key(e):
            e.accept()
            return
        super().keyPressEvent(e)

    def first_visual_line(self) -> bool:
        cur = self.textCursor()
        if cur.blockNumber() != 0:
            return False
        layout = cur.block().layout()
        return layout is None or layout.lineForTextPosition(cur.positionInBlock()).lineNumber() == 0

    def visual_lines(self) -> int:
        return max(1, round(self.document().documentLayout().documentSize().height()))


class Composer(QWidget):
    submitted = Signal(str, str)  # text, speed (one of config.SPEED_NAMES)
    dismissed = Signal()
    geometry_changed = Signal()  # shown, hidden or resized: protected rects need a refresh

    def __init__(self, *, speed: str = "auto", history: list[str] | None = None,
                 history_path: Path | None = None, exclude_from_capture: bool = True) -> None:
        super().__init__(None, Qt.WindowType.FramelessWindowHint
                         | Qt.WindowType.WindowStaysOnTopHint | Qt.WindowType.Tool
                         | Qt.WindowType.NoDropShadowWindowHint)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_MacAlwaysShowToolWindow)
        self.setMouseTracking(True)
        self.setWindowTitle("tandem")
        self.setAccessibleName("Tell Claude what to do")
        self.resize(int(CANVAS_W), int(CANVAS_H))

        self._want_excluded = exclude_from_capture and not native.capturable_requested()
        self.capture_excluded = False
        self._history_path = history_path
        self._history = history if history is not None else history_load(history_path)
        self._speed = speed if speed in dict(SPEEDS) else "auto"
        self._history_open = False
        self._history_sel = 0
        self._hover_speed: str | None = None
        self._hover_row: int | None = None
        self._prev_fg = 0
        self._closing = False
        self._open_seq = 0
        self._open_t0 = 0.0
        self._close_t0: float | None = None
        self._baton_t0: float | None = None
        self._map: ScreenMap | None = None

        self.editor = _Editor(self)
        self.editor.document().contentsChanged.connect(self._relayout)
        self._style_editor()

        self._watch = PointerWatch(self, self._card_rect, at=self._pointer_at,
                                   left=self._pointer_left,
                                   keyboard_lost=lambda: self.dismiss(restore=False))
        self._frame = QTimer(self)
        self._frame.setInterval(16)
        self._frame.timeout.connect(self._on_frame)
        app = QGuiApplication.instance()
        if isinstance(app, QGuiApplication):
            app.styleHints().colorSchemeChanged.connect(lambda *_: self._style_editor())

        self.winId()
        self._apply_native()
        self._relayout()

    # ------------------------------------------------------------------ public

    @property
    def speed(self) -> str:
        return self._speed

    def set_speed(self, speed: str) -> None:
        if speed in dict(SPEEDS) and speed != self._speed:
            self._speed = speed
            self.update()

    @property
    def history(self) -> list[str]:
        return list(self._history)

    @property
    def previous_foreground(self) -> int:
        return self._prev_fg

    def open(self, screen_map: ScreenMap | None = None, qscreen: QScreen | None = None) -> None:
        """Show and take focus. Remembers the window that was in front."""
        if self.isVisible() and self._close_t0 is None:
            self._activate()
            return
        fg = native.foreground_window()
        # Always overwrite: a stale HWND from an earlier session must never be restored.
        self._prev_fg = fg if fg and fg != int(self.winId()) else 0
        if screen_map is None:
            screen_map, qscreen = self._active_screen()
        self._map = screen_map
        self._closing = False
        self._close_t0 = None
        self._baton_t0 = None
        self._history_open = False
        native.add_ex_style(int(self.winId()), 0, remove=native.WS_EX_TRANSPARENT)
        self._place(screen_map, qscreen)
        self._open_t0 = time.monotonic()
        self._relayout()
        self.show()
        self._activate()
        self._verify_activation()
        self._kick()

    def submit(self) -> None:
        text = self.editor.toPlainText().strip()
        if not text:
            return
        self._history = history_add(self._history, text)
        self._save_history()
        speed = self._speed
        self.editor.clear()
        self._baton_t0 = time.monotonic()
        self._close(restore=True)
        self.submitted.emit(text, speed)

    def dismiss(self, *, restore: bool = True) -> None:
        """Close, keeping the draft for next time."""
        if not self.isVisible() or self._closing:
            return
        self._close(restore=restore)
        self.dismissed.emit()

    def protected_rect(self) -> Rect | None:
        if not self.isVisible() or self._closing:
            return None
        card = self._card_rect()
        dpr = scale_of(self)
        win = native.window_rect(int(self.winId()))
        if win is None:
            if self._map is None:
                return None
            g = self.geometry()
            win = (*self._map.from_logical((g.x(), g.y())), 0, 0)
        return (win[0] + math.floor((card.left() - 12) * dpr),
                win[1] + math.floor((card.top() - 12) * dpr),
                win[0] + math.ceil((card.right() + 12) * dpr),
                win[1] + math.ceil((card.bottom() + 12) * dpr))

    # ------------------------------------------------------------------ keys

    def handle_key(self, e: QKeyEvent) -> bool:
        key, mods = e.key(), e.modifiers()
        enter = key in (Qt.Key.Key_Return, Qt.Key.Key_Enter)
        if self._history_open:
            if key == Qt.Key.Key_Up:
                self._history_sel = min(self._history_sel + 1, self._history_count() - 1)
                self.update()
                return True
            if key == Qt.Key.Key_Down:
                if self._history_sel == 0:
                    self._set_history(False)
                else:
                    self._history_sel -= 1
                    self.update()
                return True
            if enter or key == Qt.Key.Key_Tab:
                self._take_history(self._history_sel)
                return True
            if key == Qt.Key.Key_Escape:
                self._set_history(False)
                return True
            self._set_history(False)  # any other key: back to typing
        if enter:
            if mods & Qt.KeyboardModifier.ShiftModifier:
                self.editor.insertPlainText("\n")
            else:
                self.submit()
            return True
        if key == Qt.Key.Key_Escape:
            self.dismiss()
            return True
        if key == Qt.Key.Key_Up and self._history and self.editor.first_visual_line():
            self._history_sel = 0
            self._set_history(True)
            return True
        if mods & Qt.KeyboardModifier.ControlModifier and key in (
                Qt.Key.Key_0, Qt.Key.Key_1, Qt.Key.Key_2, Qt.Key.Key_3):
            self.set_speed(SPEEDS[int(key) - int(Qt.Key.Key_0)][0])  # Auto comes first
            return True
        return False

    def _history_count(self) -> int:
        return min(len(self._history), HISTORY_SHOW)

    def _set_history(self, open_: bool) -> None:
        if open_ == self._history_open:
            return
        self._history_open = open_ and bool(self._history)
        self._hover_row = None
        self._relayout()

    def _take_history(self, index: int) -> None:
        if 0 <= index < len(self._history):
            self.editor.setPlainText(self._history[index])
            cur = self.editor.textCursor()
            cur.movePosition(cur.MoveOperation.End)
            self.editor.setTextCursor(cur)
        self._set_history(False)

    # ------------------------------------------------------------------ internals

    def _apply_native(self) -> None:
        hwnd = int(self.winId())
        native.add_ex_style(hwnd, native.WS_EX_TOOLWINDOW)
        if self._want_excluded:
            self.capture_excluded = native.exclude_from_capture(hwnd)

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        self._apply_native()
        self._watch.start()
        self.geometry_changed.emit()

    def hideEvent(self, event: QHideEvent) -> None:
        super().hideEvent(event)
        self.geometry_changed.emit()

    def changeEvent(self, event: QEvent) -> None:
        super().changeEvent(event)
        if (event.type() == QEvent.Type.ActivationChange and self.isVisible()
                and not self.isActiveWindow() and not self._closing
                and time.monotonic() - self._open_t0 > 0.25):
            # You clicked somewhere else: get out of the way, keep the draft.
            self._close(restore=False)
            self.dismissed.emit()

    def _verify_activation(self) -> None:
        """Keystrokes must never go to the app behind a visible composer: if the system will
        not give us the foreground, retry once, then give up and close."""
        self._open_seq += 1
        seq = self._open_seq

        def check(final: bool) -> None:
            if seq != self._open_seq or not self.isVisible() or self._closing:
                return
            if native.foreground_window() == int(self.winId()):
                return
            if not final:
                self._activate()
                return
            log.warning("composer could not take the foreground; closing it")
            self.dismiss(restore=False)

        QTimer.singleShot(150, lambda: check(False))
        QTimer.singleShot(300, lambda: check(True))

    def _activate(self) -> None:
        self.raise_()
        self.activateWindow()
        native.set_foreground(int(self.winId()))
        self.editor.setFocus(Qt.FocusReason.ActiveWindowFocusReason)

    def _close(self, *, restore: bool) -> None:
        self._closing = True
        self._set_history(False)
        hwnd = int(self.winId())
        native.add_ex_style(hwnd, native.WS_EX_TRANSPARENT)  # clicks pass while it fades
        if (restore and self._prev_fg and native.is_window(self._prev_fg)
                and not native.set_foreground(self._prev_fg)):
            log.info("could not hand focus back to %#x", self._prev_fg)
        self._close_t0 = time.monotonic()
        if MAC or not theme.motion_enabled():
            self._finish_close()  # a Mac gives the keyboard back when the window is gone
        else:
            self._kick()

    def _finish_close(self) -> None:
        self._close_t0 = None
        self.hide()

    def _active_screen(self) -> tuple[ScreenMap | None, QScreen | None]:
        maps = qt_screen_maps()
        target: ScreenMap | None = None
        mon = native.monitor_of_window(self._prev_fg) if self._prev_fg else None
        if mon is not None:
            target = map_for_rect(maps, mon.rect)
        if target is None:
            cur = native.cursor_pos()
            target = map_for_point(maps, cur) if cur else None
        if target is None and maps:
            target = next((m for m in maps if m.is_primary), maps[0])
        qs = None
        if target is not None:
            qs = qscreen_for(target)
        return target, qs

    def _place(self, screen_map: ScreenMap | None, qscreen: QScreen | None) -> None:
        if qscreen is not None and self.windowHandle() is not None:
            self.windowHandle().setScreen(qscreen)
        if screen_map is None:
            return
        wx, wy, ww, wh = screen_map.work_logical()
        x = wx + (ww - CANVAS_W) / 2
        y = wy + wh - LIFT + MARGIN - CANVAS_H
        self.setGeometry(round(x), round(y), int(CANVAS_W), int(CANVAS_H))

    def _style_editor(self) -> None:
        pal = theme.palette()
        qp = self.editor.palette()
        for role, color in ((QPalette.ColorRole.Text, pal.text),
                            (QPalette.ColorRole.PlaceholderText, pal.text_3),
                            (QPalette.ColorRole.Highlight, theme.with_alpha(pal.ink, 0.28)),
                            (QPalette.ColorRole.HighlightedText, pal.text),
                            (QPalette.ColorRole.Base, QColor(0, 0, 0, 0))):
            qp.setColor(role, color)
        self.editor.setPalette(qp)
        self.editor.setStyleSheet("QPlainTextEdit { background: transparent; border: none; }")
        self.update()

    # layout ---------------------------------------------------------------

    def _line_h(self) -> float:
        return QFontMetricsF(self.editor.font()).lineSpacing()

    def _editor_h(self) -> float:
        lines = min(self.editor.visual_lines(), MAX_LINES)
        return math.ceil(lines * self._line_h() + 4 + 2)

    def _history_h(self) -> float:
        if not self._history_open:
            return 0.0
        return 28.0 + self._history_count() * HISTORY_ROW + 8.0

    def _card_size(self) -> tuple[float, float]:
        h = PAD_TOP + self._history_h() + self._editor_h() + 8 + FOOT_H + 10
        return (CARD_W, h)

    def _card_rect(self) -> QRectF:
        w, h = self._card_size()
        return QRectF((CANVAS_W - w) / 2, CANVAS_H - MARGIN - h, w, h)

    def _relayout(self) -> None:
        card = self._card_rect()
        top = card.top() + PAD_TOP + self._history_h()
        self.editor.setGeometry(round(card.left() + TEXT_X - 4), round(top),
                                round(card.width() - TEXT_X - PAD_RIGHT + 4),
                                round(self._editor_h()))
        if self.editor.visual_lines() <= MAX_LINES:
            self.editor.verticalScrollBar().setValue(0)
        self.update()
        self.geometry_changed.emit()

    def _speed_rects(self) -> list[tuple[str, str, QRectF]]:
        card = self._card_rect()
        font = theme.font(12, weight=QFont.Weight.DemiBold)
        fm = QFontMetricsF(font)
        y = card.bottom() - 10 - FOOT_H + 3
        h = FOOT_H - 6
        right = card.right() - PAD_RIGHT + 6
        out: list[tuple[str, str, QRectF]] = []
        for key, label in reversed(SPEEDS):
            w = fm.horizontalAdvance(label) + 20
            out.append((key, label, QRectF(right - w, y, w, h)))
            right -= w + 2
        return list(reversed(out))

    def _history_rows(self) -> list[QRectF]:
        if not self._history_open:
            return []
        card = self._card_rect()
        top = card.top() + PAD_TOP + 26
        n = self._history_count()
        # Newest sits nearest the input, so Up walks back in time, the way a shell does.
        return [QRectF(card.left() + 10, top + (n - 1 - i) * HISTORY_ROW, card.width() - 20,
                       HISTORY_ROW) for i in range(n)]

    # mouse ------------------------------------------------------------------

    def mouseMoveEvent(self, e: QMouseEvent) -> None:
        self._pointer_at(e.position())

    def _pointer_at(self, pos: QPointF) -> None:
        hover = next((k for k, _l, r in self._speed_rects() if r.contains(pos)), None)
        row = next((i for i, r in enumerate(self._history_rows()) if r.contains(pos)), None)
        if hover != self._hover_speed or row != self._hover_row:
            self._hover_speed, self._hover_row = hover, row
            if row is not None:
                self._history_sel = row
            self.update()

    def mousePressEvent(self, e: QMouseEvent) -> None:
        pos = e.position()
        for key, _label, r in self._speed_rects():
            if r.contains(pos):
                self.set_speed(key)
                break
        for i, r in enumerate(self._history_rows()):
            if r.contains(pos):
                self._take_history(i)
                break
        self.editor.setFocus()

    def leaveEvent(self, e: QEvent) -> None:
        self._pointer_left()

    def _pointer_left(self) -> None:
        self._hover_speed = self._hover_row = None
        self.update()

    # animation --------------------------------------------------------------

    def _kick(self) -> None:
        if not self._frame.isActive():
            self._frame.start()

    def _on_frame(self) -> None:
        now = time.monotonic()
        if self._close_t0 is not None:
            closing_for = now - self._close_t0
            wait = CLOSE_S + (BATON_S if self._baton_t0 is not None else 0.0)
            if closing_for >= wait:
                self._finish_close()
                self._frame.stop()
                return
        elif now - self._open_t0 > OPEN_S + 0.05:
            self._frame.stop()
        self.update()

    # painting ---------------------------------------------------------------

    def paintEvent(self, event: QPaintEvent) -> None:
        now = time.monotonic()
        motion = theme.motion_enabled()
        pal = theme.palette()
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setRenderHint(QPainter.RenderHint.TextAntialiasing)
        appear = 1.0 if not motion else theme.ease_out_cubic((now - self._open_t0) / OPEN_S)
        baton = 0.0
        if self._baton_t0 is not None:
            baton = 1.0 if not motion else theme.ease_in_out((now - self._baton_t0) / BATON_S)
        if self._close_t0 is not None and motion:
            hold = BATON_S if self._baton_t0 is not None else 0.0
            appear = min(appear, 1 - theme.ease_out_cubic(
                (now - self._close_t0 - hold) / CLOSE_S))
        if appear <= 0:
            p.end()
            return
        p.setOpacity(appear)
        card = self._card_rect().translated(0, (1 - appear) * 8)
        soft_shadow(p, card, 18.0, pal)
        p.setPen(QPen(pal.edge, 1.0))
        p.setBrush(pal.paper)
        p.drawRoundedRect(card.adjusted(0.5, 0.5, -0.5, -0.5), 18.0, 18.0)

        # the tandem mark, level with the first line of text: you hold the controls
        # until you press Enter, then the baton passes to Claude
        editor_top = card.top() + PAD_TOP + self._history_h()
        cy = editor_top + 2 + self._line_h() / 2
        cx = card.left() + 26
        tandem_mark(p, cx, cy, claude=baton, you=1 - baton, claude_color=pal.ink,
                    you_color=pal.you, link=pal.text_3)

        if self._history_open:
            self._paint_history(p, card, pal)
        self._paint_footer(p, card, pal)
        p.end()

    def _paint_history(self, p: QPainter, card: QRectF, pal: theme.Palette) -> None:
        cap = theme.font(12, weight=QFont.Weight.DemiBold)
        fm = QFontMetricsF(cap)
        p.setFont(cap)
        p.setPen(pal.text_3)
        p.drawText(QPointF(card.left() + TEXT_X, card.top() + PAD_TOP + fm.ascent()), "Recent")
        row_font = theme.font(14)
        rfm = QFontMetricsF(row_font)
        p.setFont(row_font)
        for i, r in enumerate(self._history_rows()):
            if i == self._history_sel:
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(pal.paper_raised)
                p.drawRoundedRect(r, 8, 8)
            p.setPen(pal.text if i == self._history_sel else pal.text_2)
            text = rfm.elidedText(" ".join(self._history[i].split()),
                                  Qt.TextElideMode.ElideRight, r.width() - TEXT_X - 10)
            p.drawText(QPointF(card.left() + TEXT_X, r.center().y() + rfm.ascent() / 2 - 2),
                       text)
        rows = self._history_rows()
        sep_y = max(r.bottom() for r in rows) + 4 if rows else 0
        p.setPen(QPen(pal.edge, 1.0))
        p.drawLine(QPointF(card.left() + 16, sep_y), QPointF(card.right() - 16, sep_y))

    def _paint_footer(self, p: QPainter, card: QRectF, pal: theme.Palette) -> None:
        hint_font = theme.font(12)
        fm = QFontMetricsF(hint_font)
        rects = self._speed_rects()
        base_y = rects[0][2].center().y() + fm.ascent() / 2 - 1.5
        bits = [f"{ENTER} to start", f"Shift+{ENTER} for a new line"]
        if self._history and not self._history_open:
            bits.append("\u2191 recent")
        if self._history_open:
            bits = [f"{ENTER} to use", "Esc to go back"]
        room = rects[0][2].left() - (card.left() + TEXT_X) - 12
        while len(bits) > 1 and fm.horizontalAdvance(HINT_GAP.join(bits)) > room:
            # the middle one goes first: how to start and "recent" are what people look for
            bits.pop(1 if len(bits) > 2 else -1)
        hint = HINT_GAP.join(bits)
        p.setFont(hint_font)
        p.setPen(pal.text_3)
        p.drawText(QPointF(card.left() + TEXT_X, base_y),
                   fm.elidedText(hint, Qt.TextElideMode.ElideRight, room))
        # speed: a quiet segmented control
        seg_font = theme.font(12, weight=QFont.Weight.DemiBold)
        sfm = QFontMetricsF(seg_font)
        p.setFont(seg_font)
        track = rects[0][2].united(rects[-1][2]).adjusted(-3, -3, 3, 3)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(theme.with_alpha(pal.paper_raised, 0.8))
        p.drawRoundedRect(track, track.height() / 2, track.height() / 2)
        for key, label, r in rects:
            selected = key == self._speed
            if selected:
                p.setBrush(pal.paper)
                p.setPen(QPen(pal.edge, 1.0))
                p.drawRoundedRect(r, r.height() / 2, r.height() / 2)
            color = pal.text if selected else (
                pal.text_2 if key == self._hover_speed else pal.text_3)
            p.setPen(color)
            tx = r.center().x() - sfm.horizontalAdvance(label) / 2
            p.drawText(QPointF(tx, r.center().y() + sfm.ascent() / 2 - 1.5), label)

    def _save_history(self) -> None:
        if self._history_path is None:
            return
        try:
            self._history_path.parent.mkdir(parents=True, exist_ok=True)
            self._history_path.write_text(json.dumps(self._history, ensure_ascii=False),
                                          encoding="utf-8")
        except OSError:
            log.warning("could not save task history to %s", self._history_path)

