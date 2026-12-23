"""``QtSurface``: the one object the rest of tandem talks to about the screen.

Implements ``contracts.Surface``. Every method may be called from any thread (the input
worker calls ``pulse``/``step_aside`` between SendInput calls) and returns at once: calls
are turned into queued Qt signals and run on the GUI thread, in order. The only method
that answers is ``protected_rects()``, and it reads a lock-guarded cache that the GUI
thread keeps current.

``step_aside`` is asynchronous like everything else: the pill moves on the GUI thread's
next turn (well under a frame when the loop is idle), and ``protected_rects()`` reflects
the move once it has happened. A caller about to click must re-check
``protected_rects()`` rather than assume the move is done.

Claude's pointer
----------------
``cursor_to`` glides Claude's drawn pointer (``pointer.py``) to a screen point. The first
glide of a working stretch starts where the real pointer is, so your arrow visibly turns into
Claude's. Given a ``cursor_hider`` (``win.cursor.SystemCursorHider``), the surface also hides
the real pointer for exactly as long as Claude's stands in for it, and every state change is
the one place that decides:

* THINKING, ACTING: Claude's pointer shows (once Claude has moved it); the real one is hidden.
* REVIEWING: Claude's pointer stays on the step it wants to take; yours is back, for the card.
* PAUSED, WAITING, DONE, STOPPED, ERROR, IDLE: Claude's pointer fades; yours is back.
* ``close()`` gives the real pointer back too, and waits until it has.

Hiding and restoring run on one worker thread, in order: reloading the pointer scheme takes
tens of milliseconds and must not stall the GUI thread mid-animation.
"""

from __future__ import annotations

import logging
import math
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import replace
from typing import Literal, Protocol

from PySide6.QtCore import QObject, Qt, QTimer, Signal
from PySide6.QtGui import QGuiApplication, QScreen

from tandem.contracts import MonitorInfo, Point, Rect, SessionState, Shape
from tandem.host import native
from tandem.ui import ink, pointer, theme
from tandem.ui.composer import Composer
from tandem.ui.dpi import ScreenMap, map_for_point, map_for_rect, qscreen_for, qt_screen_maps
from tandem.ui.overlay import Overlay
from tandem.ui.pill import Pill

log = logging.getLogger(__name__)

PulseKind = Literal["click", "move", "type", "scroll"]
_QUEUED = Qt.ConnectionType.QueuedConnection

# States in which Claude's pointer may show, and those in which it stands in for yours.
POINTER_STATES = frozenset({SessionState.THINKING, SessionState.ACTING, SessionState.REVIEWING})
HIDE_REAL_STATES = frozenset({SessionState.THINKING, SessionState.ACTING})
PRESS_RADIUS_PX = 8  # a click this close to where the pointer is headed presses it
POINTER_FRAME_MS = 16


class CursorHider(Protocol):
    """``win.cursor.SystemCursorHider``, or a test double."""

    def hide(self) -> bool: ...

    def restore(self) -> bool: ...


class QtSurface(QObject):
    _sig_state = Signal(object, str)
    _sig_narrate = Signal(str)
    _sig_step = Signal(str)
    _sig_pulse = Signal(object, str)
    _sig_annotate = Signal(object)
    _sig_clear = Signal()
    _sig_aside = Signal(object)
    _sig_monitor = Signal(object)
    _sig_notice = Signal(str, str, str)
    _sig_cursor = Signal(object, float)
    _sig_cursor_hide = Signal()

    def __init__(self, *, composer: Composer | None = None, exclude_from_capture: bool = True,
                 claude_cursor: bool = True, cursor_hider: CursorHider | None = None,
                 parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._exclude = exclude_from_capture
        self.pill = Pill(exclude_from_capture=exclude_from_capture)
        self.composer = composer
        self._overlays: list[Overlay] = []
        self._maps: list[ScreenMap] = []
        self._monitor: Rect | None = None
        self._marks: list[ink.Mark] = []
        self._lock = threading.Lock()
        self._protected: list[Rect] = []
        self._watched: list[QScreen] = []  # screens whose signals we are already connected to
        self._by_key: dict[object, Overlay] = {}
        self._rebuild_pending = False
        self._closed = False
        self._state = SessionState.IDLE
        self._claude_cursor = claude_cursor
        self._hider = cursor_hider
        self._hider_pool = (ThreadPoolExecutor(1, thread_name_prefix="tandem-pointer")
                            if cursor_hider is not None else None)
        self._hider_job: Future[None] | None = None
        self._real_hidden = False  # what we last asked the worker for
        self._hider_failed = False  # the worker's last request didn't take; retry next sync
        self._pointer = pointer.PointerMotion()
        self._pointer_timer = QTimer(self)
        self._pointer_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._pointer_timer.setInterval(POINTER_FRAME_MS)
        self._pointer_timer.timeout.connect(self._tick_pointer)

        self._sig_state.connect(self._on_state, _QUEUED)
        self._sig_narrate.connect(self.pill.narrate, _QUEUED)
        self._sig_step.connect(self.pill.show_step, _QUEUED)
        self._sig_pulse.connect(self._on_pulse, _QUEUED)
        self._sig_annotate.connect(self._on_annotate, _QUEUED)
        self._sig_clear.connect(self._on_clear, _QUEUED)
        self._sig_aside.connect(self._on_aside, _QUEUED)
        self._sig_monitor.connect(self._on_monitor, _QUEUED)
        self._sig_notice.connect(self._on_notice, _QUEUED)
        self._sig_cursor.connect(self._on_cursor_to, _QUEUED)
        self._sig_cursor_hide.connect(self._on_cursor_hide, _QUEUED)

        self.pill.geometry_changed.connect(self._refresh_protected)
        if composer is not None:
            composer.geometry_changed.connect(self._on_composer)

        app = QGuiApplication.instance()
        if isinstance(app, QGuiApplication):
            app.screenAdded.connect(lambda *_: self._schedule_rebuild())
            app.screenRemoved.connect(lambda *_: self._schedule_rebuild())
        self._rebuild_screens()

    # ------------------------------------------------------------------ Surface (any thread)

    def set_state(self, state: SessionState, text: str = "") -> None:
        self._sig_state.emit(state, text)

    def narrate(self, text: str) -> None:
        self._sig_narrate.emit(text)

    def show_step(self, text: str) -> None:
        self._sig_step.emit(text)

    def pulse(self, p: Point, kind: PulseKind) -> None:
        self._sig_pulse.emit((int(p[0]), int(p[1])), kind)

    def annotate(self, shapes: list[Shape]) -> None:
        marks, errors = ink.parse_shapes(shapes)
        for err in errors:
            log.warning("annotation skipped: %s", err)
        self._sig_annotate.emit(marks)

    def clear_annotations(self) -> None:
        self._sig_clear.emit()

    def protected_rects(self) -> list[Rect]:
        with self._lock:
            return list(self._protected)

    def step_aside(self, p: Point) -> None:
        self._sig_aside.emit((int(p[0]), int(p[1])))

    def cursor_to(self, p: Point, *, duration_s: float) -> None:
        self._sig_cursor.emit((int(p[0]), int(p[1])), float(duration_s))

    def cursor_hide(self) -> None:
        self._sig_cursor_hide.emit()

    # ------------------------------------------------------------------ extras (any thread)

    def set_monitor(self, monitor: MonitorInfo | Rect | None) -> None:
        """Which monitor the task is on (screen space). The pill lives there. None means
        the primary monitor."""
        rect = monitor.rect if isinstance(monitor, MonitorInfo) else monitor
        self._sig_monitor.emit(rect)

    def notice(self, title: str, text: str, tone: str = "danger") -> None:
        """A transient line on the pill (e.g. "Blocked" + why)."""
        self._sig_notice.emit(title, text, tone)

    @property
    def capture_excluded(self) -> bool:
        """True when every window we draw is hidden from screen capture. GUI thread."""
        windows: list[Overlay | Pill | Composer] = [*self._overlays, self.pill]
        if self.composer is not None:
            windows.append(self.composer)
        return all(w.capture_excluded for w in windows)

    @property
    def overlays(self) -> list[Overlay]:
        return list(self._overlays)

    @property
    def pointer_motion(self) -> pointer.PointerMotion:
        """Claude's pointer. GUI thread."""
        return self._pointer

    @property
    def real_cursor_hidden(self) -> bool:
        """True while this surface has the real pointer hidden (as far as it knows: the
        worker may still be on it, see ``wait_real_cursor``). GUI thread."""
        return self._real_hidden and not self._hider_failed

    def wait_real_cursor(self, timeout_s: float = 2.0) -> None:
        """Block until the latest hide/restore has run. Tests and shutdown only."""
        job = self._hider_job
        if job is not None:
            job.result(timeout=timeout_s)

    def close(self) -> None:
        self._closed = True
        self._pointer_timer.stop()
        self._pointer.hide(time.monotonic(), calm=True)
        pool, self._hider_pool = self._hider_pool, None
        if pool is not None:
            # Whatever was asked before, the last word is "give it back", and we wait for it.
            self._real_hidden = False
            self._hider_job = pool.submit(self._apply_real_cursor, False)
            pool.shutdown(wait=True)
        for o in self._overlays:
            o.close()
            o.deleteLater()
        self._overlays.clear()
        self._by_key.clear()
        self.pill.close()

    # ------------------------------------------------------------------ GUI thread

    def _on_state(self, state: SessionState, text: str) -> None:
        self._state = state
        if state is SessionState.IDLE:
            self._on_clear()
        if state in POINTER_STATES:
            self._sync_real_cursor()
        else:
            self._on_cursor_hide()  # Claude let go: its pointer fades and yours comes back
        self.pill.set_state(state, text)

    def _on_cursor_to(self, p: Point, duration_s: float) -> None:
        # Out-of-turn glides (queued before a pause or Stop landed) are dropped, so the
        # pointer never reappears while you have the controls.
        if not self._claude_cursor or self._closed or self._state not in POINTER_STATES:
            return
        now = time.monotonic()
        calm = not theme.motion_enabled()
        if not self._pointer.visible:
            here = native.cursor_pos()  # your pointer turns into Claude's where it stands
            self._pointer.show(here if here is not None else p, now, calm=calm)
        self._pointer.glide_to(p, duration_s, now, calm=calm)
        self._sync_real_cursor()
        self._drive_pointer(now)

    def _on_cursor_hide(self) -> None:
        now = time.monotonic()
        self._pointer.hide(now, calm=not theme.motion_enabled())
        self._sync_real_cursor()
        self._drive_pointer(now)

    def _sync_real_cursor(self) -> None:
        """Hide the real pointer exactly while Claude's stands in for it."""
        if self._hider_pool is None or self._closed:
            return
        want = self._pointer.visible and self._state in HIDE_REAL_STATES
        if want == self._real_hidden and not self._hider_failed:
            return
        self._real_hidden, self._hider_failed = want, False
        self._hider_job = self._hider_pool.submit(self._apply_real_cursor, want)

    def _apply_real_cursor(self, hide: bool) -> None:
        """Worker thread. Jobs run one at a time in the order they were asked for, so the
        last request always wins."""
        assert self._hider is not None
        try:
            ok = self._hider.hide() if hide else self._hider.restore()
        except Exception:
            log.exception("couldn't %s the real pointer", "hide" if hide else "restore")
            ok = False
        if not ok:
            log.warning("couldn't %s the real pointer; trying again on the next change",
                        "hide" if hide else "restore")
        # A failed hide leaves yours showing (retried on the next glide); a failed restore
        # is retried on the next state change.
        self._hider_failed = not ok

    def _drive_pointer(self, now: float) -> None:
        self._push_pointer(now)
        if self._pointer.animating(now) and not self._pointer_timer.isActive():
            self._pointer_timer.start()

    def _tick_pointer(self) -> None:
        now = time.monotonic()
        self._push_pointer(now)
        if not self._pointer.animating(now):
            self._pointer_timer.stop()

    def _push_pointer(self, now: float) -> None:
        sample = self._pointer.sample(now)
        if sample is not None:
            sample = replace(sample, flip=self._tag_flip(sample.at))
        for o in self._overlays:
            o.set_pointer(sample)

    def _tag_flip(self, at: tuple[float, float]) -> tuple[bool, bool]:
        """Decided once, on the monitor under the tip, so every overlay agrees."""
        m = map_for_point(self._maps, (int(at[0]), int(at[1])))
        if m is None:
            return (False, False)
        w, h = m.logical_size
        return pointer.flips_for(m.to_local(at), pointer.tag_size(), (0.0, 0.0, w, h))

    def _on_pulse(self, p: Point, kind: PulseKind) -> None:
        if kind == "click" and self._pointer.visible:
            tx, ty = self._pointer.target
            if math.hypot(tx - p[0], ty - p[1]) <= PRESS_RADIUS_PX:
                now = time.monotonic()
                self._pointer.press(now, calm=not theme.motion_enabled())
                self._drive_pointer(now)
        for o in self._overlays:
            if o.screen_map.contains(p):
                o.pulse(p, kind)
                return
        m = map_for_point(self._maps, p)
        log.debug("pulse at %s is off every screen (nearest %s)", p, m.name if m else None)

    def _on_annotate(self, marks: list[ink.Mark]) -> None:
        self._marks = list(marks)
        for o in self._overlays:
            o.annotate(marks)

    def _on_clear(self) -> None:
        self._marks = []
        for o in self._overlays:
            o.clear()

    def _on_aside(self, p: Point) -> None:
        if self.pill.step_aside_from(p):
            log.debug("pill stepped aside from %s", p)
        self._refresh_protected()

    def _on_monitor(self, rect: Rect | None) -> None:
        self._monitor = rect
        self._place_pill()

    def _on_notice(self, title: str, text: str, tone: str) -> None:
        self.pill.show_notice(title, text, tone=tone)

    def _on_composer(self) -> None:
        assert self.composer is not None
        self.pill.go_under_composer(self.composer.isVisible())
        self._refresh_protected()

    def _refresh_protected(self) -> None:
        rects: list[Rect] = []
        r = self.pill.protected_rect()
        if r is not None:
            rects.append(r)
        if self.composer is not None:
            c = self.composer.protected_rect()
            if c is not None:
                rects.append(c)
        with self._lock:
            self._protected = rects

    @staticmethod
    def _qscreen_for(m: ScreenMap) -> QScreen | None:
        return qscreen_for(m)

    def _place_pill(self) -> None:
        target: ScreenMap | None = None
        if self._monitor is not None:
            target = map_for_rect(self._maps, self._monitor)
        if target is None and self._maps:
            target = next((m for m in self._maps if m.is_primary), self._maps[0])
        if target is not None:
            self.pill.set_screen(target, self._qscreen_for(target))
        self._refresh_protected()

    def _schedule_rebuild(self, *_args: object) -> None:
        """Coalesce a burst of screen signals into one rebuild on the next loop turn."""
        if self._rebuild_pending or self._closed:
            return
        self._rebuild_pending = True
        QTimer.singleShot(0, self._run_scheduled_rebuild)

    def _run_scheduled_rebuild(self) -> None:
        self._rebuild_pending = False
        if not self._closed:
            self._rebuild_screens()

    def _watch(self, qs: QScreen) -> None:
        if any(w is qs for w in self._watched):
            return
        self._watched.append(qs)
        for sig in (qs.geometryChanged, qs.physicalDotsPerInchChanged,
                    qs.availableGeometryChanged):
            sig.connect(self._schedule_rebuild)

    def _rebuild_screens(self) -> None:
        self._maps = qt_screen_maps()
        live = QGuiApplication.screens()
        self._watched = [w for w in self._watched if any(w is s for s in live)]
        old = dict(self._by_key)
        fresh: list[Overlay] = []
        by_key: dict[object, Overlay] = {}
        for m in self._maps:
            qs = self._qscreen_for(m)
            if qs is not None:
                self._watch(qs)
            key: object = qs if qs is not None else (m.device, m.name, m.phys[0], m.phys[1])
            o = old.pop(key, None)
            if o is None:
                o = Overlay(m, qs, exclude_from_capture=self._exclude)
                if self._marks:  # only a new overlay needs them; set_screen_map re-applies
                    o.annotate(self._marks, animate=False)
            else:
                o.set_screen_map(m, qs)
            by_key[key] = o
            fresh.append(o)
        for o in old.values():
            o.close()
            o.deleteLater()
        self._overlays = fresh
        self._by_key = by_key
        self._push_pointer(time.monotonic())
        self._place_pill()
