"""Wires the pieces together and owns the Qt + asyncio loop.

Hotkey -> composer -> Brain.run_task. Physical input -> pause. Double-Esc or Stop -> stop.
Everything that arrives from the watchdog's hook thread is marshalled onto the loop.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, get_args

from PySide6.QtCore import QTimer
from PySide6.QtGui import QAction, QActionGroup, QColor, QIcon, QPainter, QPixmap
from PySide6.QtWidgets import QApplication, QMenu, QSystemTrayIcon

from . import actions as act
from . import cli_files, sdk
from .brain import Brain, TaskResult, jsonl_logger
from .config import (
    DEFAULT_HOTKEY,
    HOTKEY_FALLBACKS,
    SPEED_NAMES,
    Approvals,
    Config,
    ConfigError,
    Speed,
    config_dir,
    data_dir,
    load,
    preferences_path,
)
from .contracts import BatchOutcome, SessionState, Verdict
from .control import Control
from .dryrun import DryRunDriver
from .executor import Executor, ExecutorSettings
from .fastlane import FastLane
from .glue import Route, SpokenReviewer, route_utterance, strip_wake
from .guardian import Guardian
from .host import (
    HELLO,
    QUIT,
    SETUP,
    InputWatchdog,
    RealInputDriver,
    Screen,
    ScreenInspector,
    SystemCursorHider,
    TrayServer,
    ask_running,
    autostart,
    clipboard,
    hotkey_free,
    integrity,
    load_api_key,
    native,
    prepare_process,
    reset_system_cursors,
    say_ready,
)
from .login import Login, saved_login
from .names import COMPUTER, MAC, SYSTEM, TRAY, pick
from .onboarding import Changes, is_done, save_settings
from .tips import SpeedTip
from .ui import theme, wording
from .ui.bridge import QtSurface
from .ui.composer import Composer
from .ui.pill import NOTICE_S, wrap_lines
from .ui.reviewer import QtReviewer
from .ui.setup_window import SetupWindow
from .ui.speed_card import SpeedCard
from .voice.intents import is_refusal

if MAC:
    from .mac import permissions

if TYPE_CHECKING:
    from .voice.session import VoiceSession

log = logging.getLogger(__name__)

PRELOAD_AFTER_S = 0.5  # the setup window is drawn first; a saved login loads it at once
SPEEDS_AFTER_S = 2.5  # from the end of a task to the card about speeds: read the result first
SPEEDS_SEEN_S = 8.0  # how long that card is up before it counts as seen

# A spoken yes/no with no wake word, outside the follow-up window, only answers a review
# that was put up this recently.
REVIEW_ANSWER_S = 15.0
SHUTDOWN_WAIT_S = 10.0
PERMISSION_POLL_S = 2.0  # a Mac: how often to look whether Accessibility has been allowed
NOTICE_W = 330.0  # a Mac: what fits on one line of the pill, beside a button too
NOTICE_EARLY_S = 0.2  # the next line, or goodbye, before the pill drops this one
QUIT_LIMIT_S = 15.0  # a Mac waiting to log out gets its answer by then
NO_KEY = "tandem isn't connected to Claude yet. Log in or add an API key in Setup."
BUSY = "Claude is working on something. Finish or stop it, then save again."
# Whisper keeps only the last ~223 tokens of its prompt, so it has to stay short, with the
# part that matters most (the wake phrase) at the end. No command sentences: Whisper can
# echo its prompt on noise.
VOCAB_MAX_NAMES = 30
VOCAB_MAX_CHARS = 600
VOCAB_LEAD = pick("Words you may hear: Hey Claude, Notepad, Outlook, File Explorer.",
                  "Words you may hear: Hey Claude, Safari, Mail, Finder.")
# What the pill says for the voice session's notices.
VOICE_NOTICES = {
    "wake": "Listening…",
    "loading": "Still starting up. Say that again in a moment.",
    "behind": f"This {COMPUTER} fell behind and missed something. Say it again.",
}
VOICE_NOTICES["behind_wake"] = VOICE_NOTICES["behind"]
# Talk nearby sets these off too, so they don't keep popping up. Loading takes minutes on a
# first start (the model downloads); "behind" comes at once if it was surely meant for us.
LOADING_EVERY_S = 60.0
BEHIND_EVERY_S = 300.0


def menu_bar_icon() -> QIcon:
    """The same two rings as a template image: macOS uses only the shape and colours it to
    fit a light or a dark menu bar. Drawn at 1x, 2x and 3x so it stays sharp."""
    icon = QIcon()
    for scale in (1, 2, 3):
        pm = QPixmap(18 * scale, 18 * scale)
        pm.setDevicePixelRatio(scale)
        pm.fill(QColor(0, 0, 0, 0))
        p = QPainter(pm)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        pen = p.pen()
        pen.setWidthF(1.7)
        pen.setColor(QColor(0, 0, 0, 255))
        p.setPen(pen)
        p.drawEllipse(1, 4, 10, 10)
        p.drawEllipse(7, 4, 10, 10)
        p.end()
        icon.addPixmap(pm)
    icon.setIsMask(True)
    return icon


def tray_icon() -> QIcon:
    """Two overlapping rings: two riders, one line."""
    if MAC:
        return menu_bar_icon()
    pm = QPixmap(64, 64)
    pm.fill(QColor(0, 0, 0, 0))
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    pen = p.pen()
    pen.setWidth(6)
    pen.setColor(QColor("#C2573A"))
    p.setPen(pen)
    p.drawEllipse(6, 14, 34, 34)
    pen.setColor(QColor("#3B3632"))
    p.setPen(pen)
    p.drawEllipse(24, 14, 34, 34)
    p.end()
    return QIcon(pm)


class App:
    _notices: tuple[tuple[str, str], ...] = ()  # a Mac: lines still to show on the pill
    _notice_next: asyncio.TimerHandle | None = None
    _leaving: asyncio.Task[None] | None = None  # the one shutdown
    quit_ready = False  # shutdown is over: a quit from macOS may go through

    def __init__(self, cfg: Config, *, loop: asyncio.AbstractEventLoop) -> None:
        cfg = replace(cfg, hotkey=choose_hotkey(cfg.hotkey))
        self.cfg = cfg
        self.loop = loop
        self.control = Control()
        self.screen = Screen(max_edge=cfg.max_image_edge, jpeg_quality=cfg.jpeg_quality)
        # With the drawn cursor on, Claude's cursor glides on the overlay and the (hidden)
        # real one jumps straight to the target, so the real move costs nothing.
        self.cursor_hider: SystemCursorHider | None = None
        drawn = cfg.drawn_cursor
        if drawn and not cfg.dry_run:
            reset_system_cursors()  # a previous run may have died with the cursor hidden
            self.cursor_hider = SystemCursorHider()
            # A Mac may not allow it: two pointers would be worse than the real one.
            if not getattr(self.cursor_hider, "supported", True):
                self.cursor_hider, drawn = None, False
        self.real_driver = RealInputDriver(move_s=0.0 if drawn else cfg.cursor_move_s)
        self.dry_driver = DryRunDriver()
        self.inspector = ScreenInspector()
        self.guardian = Guardian(cfg.guardian, os.getpid())
        # Task history stays in memory only: what you asked for is not written to disk.
        self.composer = Composer(speed=cfg.speed)
        # The surface owns the real cursor's visibility: hidden while Claude moves the
        # pointer, back for reviews, pauses, takeovers, done, stop and quit.
        self.qt_surface = QtSurface(composer=self.composer,
                                    claude_cursor=self.cursor_hider is not None,
                                    cursor_hider=self.cursor_hider)
        self.surface = self.qt_surface
        self.qt_reviewer = QtReviewer(
            self.qt_surface.pill,
            hears=lambda: self.voice is not None and self.voice.running,
            hearing=self.hearing_words)
        self.reviewer = SpokenReviewer(self.qt_reviewer, self._say)
        self.voice: VoiceSession | None = None
        self._voice_state = "off"
        self._awake_until = 0.0  # follow-ups without "Hey Claude" until then
        self._listening_token = 0  # bumping it cancels a pending "Listening" fade
        self._notice_shown: dict[str, float] = {}  # time.monotonic(), by kind of notice
        self._submit_lock = asyncio.Lock()  # one new request is handled at a time
        self._local_running = False  # the fast lane is driving input: Stop/takeover apply
        self._interrupts = 0  # bumped by every Stop/takeover, to abandon a pending request
        self._requesting = False  # a new request is being handled: Stop applies to it
        self._request_asked = 0  # ``_interrupts`` when that request was made
        self._stopped_at = 0.0  # time.monotonic() of the last Stop: older words don't count
        self._closing = False  # quitting: nothing new may start
        self.watchdog = InputWatchdog(
            hotkey=cfg.hotkey,
            takeover_move_px=cfg.takeover_move_px,
            double_esc_s=cfg.double_esc_s,
            on_takeover=self._marshal(self.on_takeover),
            on_esc_once=self._marshal(self.on_esc_once),
            on_stop=self._marshal(self.on_stop),
            on_hotkey=self._marshal(self.on_hotkey),
            on_hotkey_error=self._marshal(self.on_hotkey_error),
            extra_hotkeys={cfg.voice.hotkey: self._marshal(self.toggle_voice)},
        )
        self.executor = Executor(
            driver=self.dry_driver if cfg.dry_run else self.real_driver,
            inspector=self.inspector,
            guardian=self.guardian,
            reviewer=self.reviewer,
            surface=self.surface,
            watch=self.watchdog,
            control=self.control,
            settings=ExecutorSettings(move_s=cfg.cursor_move_s,
                                      review_countdown_s=cfg.review_countdown_s,
                                      approvals=cfg.approvals,
                                      instant_real_cursor=drawn),
            screen=self.screen,  # wait steps end as soon as the screen settles
        )
        self.event_log = jsonl_logger()
        self.backend_note = ""
        self._key = _key_for(cfg)  # None: Claude Code if they chose that, otherwise nothing yet
        self.brain = self._make_brain(cfg, self._key)
        self._retired: set[asyncio.Task[None]] = set()  # brains being closed after a switch
        self._live = False  # connected to Claude ahead of the first task, voice as set
        self.setup: SetupWindow | None = None
        self.speed_tip = SpeedTip()
        self.speed_card: SpeedCard | None = None
        self._applying: asyncio.Task[str] | None = None  # settings being saved and switched to
        self._settling: asyncio.Task[None] | None = None  # what setup left when it closed
        self._key_due = False  # macOS' question about the key was answered while Setup was open
        self.tray_server: TrayServer | None = None  # only the tandem in the tray has one
        self.fast_lane: FastLane | None = (
            FastLane(self.real_driver, self.inspector, self.guardian,
                     run_actions=self._run_local_actions,
                     block_processes=cfg.guardian.block_processes)
            if cfg.fast_lane else None)
        self.task: asyncio.Task[TaskResult | None] | None = None
        self.tray: QSystemTrayIcon | None = None
        self.on_task_done: Callable[[TaskResult | None], None] | None = None
        self.hooks_ok = True
        self._quitting = False
        self._steering = False  # the hotkey paused a running task to add instructions

        pill = self.qt_surface.pill
        pill.stop_clicked.connect(self.on_stop)
        pill.resume_clicked.connect(self.on_resume)
        self.composer.submitted.connect(self.on_submit)
        self.composer.dismissed.connect(self.on_composer_dismissed)

    # ------------------------------------------------------------------ plumbing

    def _make_brain(self, cfg: Config, key: str | Login | None) -> Brain:
        common: dict[str, Any] = dict(
            cfg=cfg, screen=self.screen, executor=self.executor, inspector=self.inspector,
            surface=self.surface, reviewer=self.reviewer, watch=self.watchdog,
            control=self.control, event_log=self.event_log,
        )
        brain: Brain
        if key:
            from .api_brain import ApiBrain
            login = key if isinstance(key, Login) else None
            brain = ApiBrain(**common, login=login, api_key=key if isinstance(key, str) else "",
                             streamed_execution=cfg.streamed_execution)
            self.backend_note = ("Claude API (your Console login)" if login is not None
                                 else "Claude API (billed to your key)")
        else:
            self.backend_note = ("Claude Code (your own sign-in)" if cfg.backend == "cli"
                                 else "not connected yet: see Setup")
            brain = Brain(**common)
        brain.thumbnails = cfg.thumbnails
        return brain

    def _marshal(self, fn: Callable[..., Any]) -> Callable[..., None]:
        def call(*args: Any) -> None:
            self.loop.call_soon_threadsafe(fn, *args)
        return call

    @property
    def running(self) -> bool:
        return self.task is not None and not self.task.done()

    @property
    def has_claude(self) -> bool:
        """Without a login or key, Claude Code is only used by someone who asked for it by
        name."""
        return self._key is not None or self.cfg.backend == "cli"

    def start(self, *, wait_for_setup: bool = False) -> None:
        """``wait_for_setup``: the setup window is about to ask which Claude to use and
        whether to listen, so don't connect or open the microphone until it is answered."""
        try:
            self.watchdog.start()
        except OSError as exc:
            # Without the hooks tandem can't notice you taking over; Stop still works.
            self.hooks_ok = False
            if MAC:  # Accessibility isn't allowed yet: start them once it is
                log.info("input hooks wait for a permission: %s", exc)
                self.loop.call_later(PERMISSION_POLL_S, self._wait_for_hooks)
            else:
                log.exception("input hooks unavailable")
        if not self.qt_surface.capture_excluded:
            log.warning("overlay is visible to screen capture; Claude may see its own marks")
        if not wait_for_setup:
            self._go_live()

    def _wait_for_hooks(self) -> None:
        if self._closing or self.hooks_ok:
            return
        self._retry_hooks()
        if not self.hooks_ok:
            self.loop.call_later(PERMISSION_POLL_S, self._wait_for_hooks)

    def _retry_hooks(self) -> None:
        if self.hooks_ok or not permissions.granted(permissions.Permission.ACCESSIBILITY):
            return
        try:
            self.watchdog.start()
        except OSError as exc:
            log.debug("input hooks still unavailable: %s", exc)
        else:
            self.hooks_ok = True
            log.info("input hooks are on")

    def missing_permissions(self) -> list[str]:
        """What a Mac still has to allow before tandem can work, by the names System
        Settings uses. Always empty on Windows."""
        if not MAC:
            return []
        return [permissions.pane_name(p) for p in permissions.NEEDED
                if not permissions.granted(p)]

    def _needs_restart(self) -> bool:
        return MAC and permissions.needs_restart(permissions.Permission.SCREEN)

    def _not_allowed(self) -> str:
        """Why a task can't work yet on this Mac, or ""."""
        if missing := self.missing_permissions():
            names = " and ".join(missing)  # the pill cuts the end off: action first
            if self._needs_restart():
                return f"Restart tandem, or allow {names} in Setup."
            return f"Allow {names} in Setup first."
        if MAC:
            self._retry_hooks()  # allowed just now: don't wait for the next look
        return ""

    def relaunch(self) -> bool:
        """A Mac, from Setup or the menu: quit and start again, so that what was just
        allowed takes hold. False if the new one couldn't be arranged."""
        if not MAC or self._closing:
            return False
        if self.running or self._local_running:
            self.surface.narrate("Finish or stop the current task first")
            return False
        try:
            # It waits for this one to be gone, or it would find it and end.
            subprocess.Popen(
                ["/bin/sh", "-c",
                 'while kill -0 "$0" 2>/dev/null; do sleep 0.2; done; exec "$@"',
                 str(os.getpid()), *_start_command()],
                start_new_session=True, stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError:
            log.exception("couldn't arrange a restart")
            self._notify("tandem", "Couldn't restart. Quit tandem and open it again.")
            return False
        app = QApplication.instance()
        if isinstance(app, QApplication):
            self.loop.create_task(self._quit(app))
        return True

    def _notify(self, title: str, text: str) -> None:
        """A short message from tandem's icon. A Mac often drops these, so there it shows
        on the pill, a line at a time."""
        if MAC:
            for line in wrap_lines(" ".join(text.split()), theme.font(14), NOTICE_W, 8):
                if (title, line) not in self._notices:
                    self._notices += ((title, line),)
            if self._notice_next is None:
                self._next_notice()
        elif self.tray is not None:
            self.tray.showMessage(title, text)

    def _next_notice(self) -> None:
        self._notice_next = None
        if self._closing:
            return
        pill = self.qt_surface.pill
        if not self._notices:
            if pill.state is SessionState.IDLE:
                pill.set_state(SessionState.IDLE)  # it was only up for this: put it away
            return
        (title, line), self._notices = self._notices[0], self._notices[1:]
        if pill.protected_rect() is None and wording.is_terminal(pill.state):
            pill.set_state(SessionState.IDLE)  # hidden: don't bring an old task back with it
        pill.show_notice(title, line, tone="neutral")
        self._notice_next = self.loop.call_later(NOTICE_S - NOTICE_EARLY_S, self._next_notice)

    def _keys(self, spec: str) -> str:
        """A hotkey as this computer writes it."""
        return wording.hotkey_label(spec, mac=True) if MAC else spec

    def _go_live(self) -> None:
        if self._live or self._closing:
            return
        self._live = True
        if self.has_claude:
            self._warm_task = self.loop.create_task(self.brain.warm())
        if self.cfg.voice.enabled:
            self.start_voice()

    def wait_for_key(self) -> None:
        """On a Mac, a tandem that was updated may only read the stored key once the person said
        yes to macOS, which is asking them now."""
        from .mac import credentials

        if self._key is None and credentials.when_answered(self._marshal(self._key_answered)):
            self._notify("tandem", "macOS is asking whether tandem may use your API key. Type your "
                                   "Mac's password and choose Always Allow.")

    def _key_answered(self) -> None:
        self._key_due = not self._live  # Setup is open, and may be about to change all this
        if self._live and self._key is None and not self._closing:
            self.loop.create_task(self._apply({}))

    async def shutdown(self) -> None:
        self._closing = True
        self._interrupts += 1
        if self.tray_server is not None:
            self.tray_server.close()  # a new start is on its own from here
        if self.setup is not None:
            self.setup.close()
        self.stop_voice()
        if self._local_running:
            self.control.stop()
        task = self.task
        if task is not None and not task.done():
            await self.brain.stop()
            # let the task unwind before the brain it is using is closed
            done, _ = await asyncio.wait({task}, timeout=SHUTDOWN_WAIT_S)
            if not done:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
        if self._settling is not None:
            await asyncio.wait({self._settling}, timeout=SHUTDOWN_WAIT_S)
        self.watchdog.stop()
        await self.brain.close()
        if self._retired:
            await asyncio.wait(self._retired, timeout=SHUTDOWN_WAIT_S)
        self.inspector.close()
        self.real_driver.release_all()
        if clipboard.restore_pending():  # restoring now could paste it into the hung app
            log.warning("quit before your clipboard could be put back: an app tandem pasted "
                        "into has stopped responding")
        self.surface.close()

    # ------------------------------------------------------------------ setup

    def open_setup(self) -> None:
        if self._closing:
            return
        if self.running or self._local_running:  # it would land in front of Claude's work
            self.surface.narrate("Finish or stop the current task first")
            return
        self._drop_speeds()
        if self.setup is None:
            self.setup = SetupWindow(self, self.cfg)
            self.setup.closed.connect(self._setup_closed)
            self.setup.begin()
        elif self.setup.isVisible():
            self.setup.showNormal()
            self.setup.raise_()
            self.setup.activateWindow()
        # A menu bar app isn't in front just because it shows a window. (Setup hides itself
        # during a try-out task: leave it hidden.)
        if MAC and self.setup.isVisible():
            native.set_foreground(int(self.setup.winId()))

    def _setup_closed(self) -> None:
        if self.setup is not None:
            window, self.setup = self.setup, None
            self._settling = self.loop.create_task(self._after_setup(window.unsaved()))
            window.deleteLater()

    async def _after_setup(self, unsaved: Changes) -> None:
        """The window can be closed while it is saving, or with a key stored but the choice
        that goes with it not saved. Finish that, then carry on with the settings there are."""
        problem = ""
        try:
            if self._applying is not None and not self._applying.done():
                problem = await self._applying
                if not problem:
                    unsaved = {}
            if unsaved:
                while (problem := await self.apply_setup(unsaved)) == BUSY:
                    await (asyncio.wait({self.task}) if self.task is not None and self.running
                           else asyncio.sleep(0.2))
                if problem:
                    problem += (" The login or key you saved is still stored, so tandem will use "
                                "it from its next start. Open Setup again to change that.")
        except Exception as exc:
            log.exception("switching to the setup's settings failed")
            problem = f"Couldn't switch to the new settings ({type(exc).__name__})."
        if problem:
            self._notify("tandem", problem)
        self._go_live()
        if self._key_due:
            self._key_answered()

    def on_second_start(self, request: str) -> None:
        """Somebody started tandem while this one was already in the tray."""
        if request == QUIT:
            qt = QApplication.instance()
            if isinstance(qt, QApplication) and not self._closing:
                self.loop.create_task(self._quit(qt))
        elif request == SETUP:
            self.open_setup()
        elif not self._closing:
            self._notify("tandem is already running",
                         f"Press {self.hotkey_label} and tell Claude what to do.")

    def reopened(self) -> None:
        """A Mac: opened again while running (Finder, Spotlight). Show a sign of life."""
        if self._closing:
            return
        if self.setup is not None or self.missing_permissions():
            self.open_setup()
        else:
            self.on_second_start(HELLO)

    def system_quit(self, reply: Callable[[], None]) -> bool:
        """macOS asks tandem to quit. True: at once. Else shut down first, then ``reply``."""
        if self.quit_ready:
            return True

        async def answer() -> None:
            try:
                await asyncio.wait({self._shut_down_once()}, timeout=QUIT_LIMIT_S)
            finally:
                self.quit_ready = True
                reply()

        self._answering = self.loop.create_task(answer())
        return False

    def _shut_down_once(self) -> asyncio.Task[None]:
        if self._leaving is None:
            self._leaving = self.loop.create_task(self.shutdown())
        return self._leaving

    @property
    def hotkey_label(self) -> str:
        return wording.hotkey_label(self.cfg.hotkey, mac=MAC)

    async def apply_setup(self, changes: Changes) -> str:
        """Save the answers and switch to them without a restart. What is only for this run
        (speed, dry run, a replacement hotkey) stays. Returns what went wrong, or ""."""
        # A task of the app's own: closing the window must not leave the job half done.
        self._applying = self.loop.create_task(self._apply(changes))
        return await asyncio.shield(self._applying)

    async def _apply(self, changes: Changes) -> str:
        async with self._submit_lock:  # nothing starts while the brain is swapped
            if self.running or self._local_running:
                return BUSY
            try:
                await asyncio.to_thread(save_settings, changes)
                saved = await asyncio.to_thread(load)
            except ConfigError as exc:
                return f"Nothing was changed. {exc}"
            except OSError as exc:
                return f"Your settings couldn't be saved ({exc.strerror or type(exc).__name__})."
            key = await asyncio.to_thread(_key_for, saved)
            if self._closing:
                return ""
            # Nothing below waits, so it can't be left half done.
            before = voice = self.cfg.voice
            chose_voice = any(table == "voice" for table, _ in changes)
            if chose_voice:
                voice = replace(before, enabled=saved.voice.enabled,
                                mic_name=saved.voice.mic_name)
            if ("", "approvals") in changes:
                self._use_approvals(saved.approvals)
            plan = self.cfg.backend == "cli"
            self.cfg = replace(self.cfg, backend=saved.backend, voice=voice)
            switched = key != self._key or (key is None and plan != (saved.backend == "cli"))
            if switched:
                self._retire(self.brain)
                self._key = key
                self.brain = self._make_brain(self.cfg, key)
            else:  # keep the conversation; the speed it runs at is its own business
                self.brain.cfg = replace(self.brain.cfg, backend=saved.backend, voice=voice)
            if voice.mic_name != before.mic_name or not voice.enabled:
                self.stop_voice()
                self.voice = None  # a new session opens the new microphone
            if self.has_claude and (switched or not self._live):
                self._warm_task = self.loop.create_task(self.brain.warm())
            # Not when only Claude changed: they may have muted voice since it started.
            listen = voice.enabled and (chose_voice or not self._live)
            self._live = True
            if listen and (self.voice is None or not self.voice.running):
                self.start_voice()
        return ""

    def _use_approvals(self, approvals: Approvals) -> None:
        self.cfg = replace(self.cfg, approvals=approvals)
        self.brain.cfg = replace(self.brain.cfg, approvals=approvals)  # a task starts from it
        if self.setup is not None:
            self.setup.show_approvals(approvals)
        self.executor.settings = replace(self.executor.settings, approvals=approvals)

    def set_approvals(self, approvals: Approvals) -> None:
        """From the tray. Holds at once, for a task that is running too, and from now on."""
        self._use_approvals(approvals)
        self._save({("", "approvals"): approvals})

    def set_speed(self, speed: Speed) -> None:
        """From the tray or the card about speeds. Holds from the next task on."""
        self._use_speed(speed)
        self.composer.set_speed(speed)
        self.speed_tip.done()
        self._save({("", "speed"): speed})

    def _use_speed(self, speed: Speed) -> None:
        """Until tandem quits. Picked in the composer, that is all."""
        if speed != self.cfg.speed:
            self.cfg = replace(self.cfg, speed=speed)
            self.speed_tip.done()  # they know there are others
            if self.speed_card is not None:
                self.speed_card.show_speed(speed)

    def _save(self, changes: Changes) -> None:
        try:
            save_settings(changes)
        except (ConfigError, OSError) as exc:
            log.warning("couldn't save a setting: %s", exc)
            self._notify("tandem", "That holds until you quit: your settings file couldn't "
                         "be changed.")

    def _retire(self, brain: Brain) -> None:
        async def close() -> None:
            try:
                await brain.close()
            except Exception:
                log.warning("closing the previous connection to Claude failed", exc_info=True)

        task = self.loop.create_task(close())
        self._retired.add(task)
        task.add_done_callback(self._retired.discard)

    async def run_setup_task(self, task: str) -> bool:
        """Do ``task`` the way the composer would. True if Claude finished it."""
        before = self.task
        await self._submit(task)
        mine = self.task
        if mine is None or mine is before:
            return False
        await asyncio.wait({mine})  # not "await mine": closing setup must not cancel it
        if mine.cancelled():
            return False
        result = mine.result()
        return result is not None and result.ok and not result.stopped

    # ------------------------------------------------------------------ speeds

    def _command_done(self) -> None:
        """One more request is finished. After a few, say once how Claude picks its speed."""
        if self.on_task_done is not None:  # "tandem run": a single task
            return
        if self.cfg.backend == "cli":  # nobody takes over there: the card would be wrong
            return
        if self.cfg.speed != "auto":
            self.speed_tip.done()  # their settings say so: they know
        self.speed_tip.count()
        if self.speed_tip.due:
            self.loop.call_later(SPEEDS_AFTER_S, self._show_speeds)

    def _show_speeds(self) -> None:
        if (not self.speed_tip.due or self.speed_card is not None or self._closing
                or self.running or self._local_running or self._requesting
                or self.setup is not None or self.composer.isVisible()):
            return  # not now: the end of the next request tries again
        card = self.speed_card = SpeedCard(self.cfg.speed)
        card.picked.connect(self.set_speed)
        card.closed.connect(self._speeds_closed)
        card.present()
        self.loop.call_later(SPEEDS_SEEN_S, self._speeds_seen, card)

    def _speeds_seen(self, card: SpeedCard) -> None:
        if self.speed_card is card:
            self.speed_tip.done()

    def _speeds_closed(self) -> None:
        if not self._closing:  # quitting closes it too: that isn't an answer
            self.speed_tip.done()
        self._drop_speeds()

    def _drop_speeds(self) -> None:
        """Out of the way of whatever comes next. If they hardly saw it, it comes back."""
        if self.speed_card is not None:
            card, self.speed_card = self.speed_card, None
            card.hide()
            card.deleteLater()

    # ------------------------------------------------------------------ events

    def on_hotkey(self) -> None:
        if self._closing:
            return
        if self.composer.isVisible():
            self.composer.dismiss()
            return
        self._drop_speeds()
        if self.running:
            # Hotkey mid-task = "hold on, I want to add something": pause, then resume
            # when the composer is submitted or dismissed.
            if self.control.takeover("hotkey") or self.control.paused:
                self.watchdog.disarm()
                self.surface.set_state(SessionState.PAUSED, "Paused while you type")
                self._steering = True
            self.composer.set_speed(self.cfg.speed)
            self.composer.open()
        else:
            self.composer.set_speed(self.cfg.speed)
            self.composer.open()

    def on_hotkey_error(self, message: str) -> None:
        log.warning("hotkey unavailable: %s", message)
        keys = self._keys(self.cfg.hotkey)
        if MAC:  # what to do first, and without the system's own words (they are logged)
            self._notify("tandem", f"Click tandem's {TRAY} icon to start a task: {keys} is "
                         "taken.")
        else:
            self._notify("tandem", f"Hotkey {keys} is taken ({message}). "
                         f"Click the {TRAY} icon to start a task.")

    def on_submit(self, text: str, speed: Speed) -> None:
        text = text.strip()
        if not text or self._closing:
            return
        self._use_speed(speed)
        if self.running:
            self.surface.narrate(f"Noted: {text[:80]}")
            self.loop.create_task(self._steer_or_start(text, speed, self._interrupts))
            if self._steering:
                self._steering = False
                self.on_resume()
            return
        self.loop.create_task(self._submit(text, speed, self._interrupts))

    async def _submit(self, text: str, speed: str | None = None,
                      asked: int | None = None) -> None:
        """A new request: the instant local lane if it's a simple command; for
        "open X and ..." open X locally first and give Claude only the rest; else Claude.
        Requests are handled one at a time; one that finds a task started meanwhile
        becomes a steer for it."""
        if asked is None:
            asked = self._interrupts
        async with self._submit_lock:
            if asked != self._interrupts or self._closing:
                return  # stopped while it was waiting its turn
            self._requesting, self._request_asked = True, asked
            self._drop_speeds()
            self.watchdog.set_session_active(True)  # Esc works from here on
            try:
                if self.running and await self._join_running(text, asked):
                    return
                await self._submit_idle(text, speed, asked)
            finally:
                self._requesting = False
                self.watchdog.set_session_active(self.running)

    async def _join_running(self, text: str, asked: int) -> bool:
        """Hand ``text`` to the running task. False if that task ended before it could
        take it, so it should be started as a new request. True if it was dealt with
        (including dropped by a Stop)."""
        if await self._try_fast(text, mid_task=True, asked=asked):
            return True
        while self.running:
            if asked != self._interrupts and self.control.stopped:
                return True
            # steer() says no until the brain has actually begun the task: keep offering.
            if not self.control.stopped and await self.brain.steer(text):
                self.surface.narrate(f"Noted: {text[:80]}")
                return True
            await asyncio.sleep(0.05)
        return False

    async def _submit_idle(self, text: str, speed: str | None, asked: int) -> None:
        if asked != self._interrupts or self._closing:
            return
        blocked = bool(self._not_allowed())  # start_task says why and opens Setup
        lane = self.fast_lane if not self.cfg.dry_run and not blocked else None
        if lane is not None and not self.running:
            if (await self._try_fast(text, mid_task=False, asked=asked)
                    or asked != self._interrupts):
                return
            try:
                pair = await lane.open_then(text, aborted=lambda: asked != self._interrupts)
            except Exception:
                log.exception("fast lane open_then failed")
                pair = None
            if asked != self._interrupts:  # stopped or taken over while the app opened
                self.surface.set_state(SessionState.STOPPED, "Stopped")
                return
            if pair is not None:
                result, rest = pair
                self.event_log({"event": "fast_lane", "kind": "open_then", "ok": result.ok,
                                "ms": round(result.elapsed_ms)})
                if result.ok and rest:
                    # Claude starts with the app already open and in front: one turn saved.
                    text = f"({result.summary}; it is open and in front now.) {rest}"
        self.start_task(text, speed)

    async def _try_fast(self, text: str, *, mid_task: bool, asked: int | None = None) -> bool:
        """Run ``text`` through the instant lane. True if it was handled there."""
        if self.fast_lane is None or self.cfg.dry_run:
            return False
        if mid_task and (self.control.paused or self.control.stopped):
            return False  # the user has the controls: don't move windows under them
        said = self._interrupts if asked is None else asked

        def aborted() -> bool:
            return said != self._interrupts or (
                mid_task and (self.control.paused or self.control.stopped))

        try:
            result = await self.fast_lane.try_handle(text, mid_task=mid_task, aborted=aborted)
        except Exception:
            log.exception("fast lane failed; handing the request to Claude")
            return False
        if result is None or not result.handled:
            return False
        self.event_log({"event": "fast_lane", "ok": result.ok, "mid_task": mid_task,
                        "ms": round(result.elapsed_ms)})
        if said != self._interrupts:  # stopped or taken over: not an error, and no reply
            if not mid_task:
                self._listening_token += 1
                self.surface.set_state(SessionState.STOPPED, "Stopped")
            return True
        if not mid_task:
            self._listening_token += 1
            state = SessionState.DONE if result.ok else SessionState.ERROR
            self.surface.set_state(state, result.summary)
        else:
            self.surface.narrate(result.summary)
        if not mid_task and self.voice is not None and self.voice.running:
            self._wake()  # something was really done: a follow-up needs no wake word
        if not mid_task and result.ok:
            self._command_done()
        self._say(result.summary)
        return True

    async def _run_local_actions(self, raw: list[dict[str, Any]]) -> BatchOutcome:
        """Run a fast-lane action list through the same executor (Guardian included)."""
        if self.running:
            # begin_task / arm / disarm here would un-pause the brain and drop takeover
            # detection, and the executor is not safe to drive twice at once.
            raise RuntimeError("fast lane actions are not allowed while a task is running")
        # A Stop can land before we get here (window list, Start-menu scan): no input then.
        asked = self._request_asked if self._requesting else self._interrupts
        if asked != self._interrupts:
            return BatchOutcome("cancelled", "Stopped")
        steps = act.parse_actions(raw)
        with contextlib.suppress(ValueError):
            self.screen.select_monitor(self.cfg.monitor)
        # From here Stop and takeover apply to these actions (and are not wiped below).
        self._local_running = True
        try:
            frame, _ = await asyncio.to_thread(self.screen.wait_settled, quiet_s=0.05,
                                               timeout_s=0.5)
            fg_hwnd = self.inspector.foreground_hwnd()
            if asked != self._interrupts:
                return BatchOutcome("cancelled", "Stopped")
            self.control.begin_task()
            self.watchdog.set_session_active(True)
            self.watchdog.arm()
            try:
                return await self.executor.run(frame, steps,
                                               fg_hwnd_at_frame=fg_hwnd or None)
            finally:
                self.watchdog.disarm()
                self.watchdog.set_session_active(self._requesting)
                if self.control.paused:
                    self.control.begin_task()  # nothing is left to resume
                self.surface.set_state(SessionState.IDLE)  # gives the real cursor back
        finally:
            self._local_running = False

    async def _steer_or_start(self, text: str, speed: str | None,
                              asked: int | None = None) -> None:
        """Mid-task "open/switch to X" goes through the instant lane; anything else is
        queued for the running task (or submitted fresh if it ended meanwhile)."""
        if asked is None:
            asked = self._interrupts
        if asked != self._interrupts:
            return  # said before a Stop
        if self.running and await self._try_fast(text, mid_task=True, asked=asked):
            return
        if asked != self._interrupts:
            return
        # a stopped task is only unwinding: don't hand it anything, start afresh after it
        if not self.control.stopped and await self.brain.steer(text):
            return
        if asked == self._interrupts:
            await self._submit(text, speed, asked)

    def on_composer_dismissed(self) -> None:
        if self._steering:
            self._steering = False
            self.on_resume()

    def start_task(self, text: str, speed: str | None = None) -> None:
        if self.running or self._closing:
            return
        self._listening_token += 1
        if problem := self._not_allowed():
            log.warning("a permission is missing, so nothing was started")
            self.surface.set_state(SessionState.ERROR, problem)
            self._say(problem)
            if self.on_task_done is not None:
                self.on_task_done(None)
            else:
                self.open_setup()
            return
        if not self.has_claude:
            log.warning("no login or API key is stored, so nothing was sent to Claude")
            self.surface.set_state(SessionState.ERROR, NO_KEY)
            self._say(NO_KEY)
            if self.on_task_done is not None:
                self.on_task_done(None)  # "tandem run" ends here
            else:
                self.open_setup()
            return
        try:
            monitor = self.screen.select_monitor(self.cfg.monitor)
        except ValueError as exc:
            self.surface.set_state(SessionState.ERROR, f"Monitor setting: {exc}")
            if self.on_task_done is not None:
                self.on_task_done(None)
            return
        self.qt_surface.set_monitor(monitor)
        self.surface.clear_annotations()
        self._steering = False
        self.control.begin_task()
        self.watchdog.set_session_active(True)
        if not self.hooks_ok:
            self.surface.narrate("Input hooks are off: use Stop to interrupt")
        self.task = self.loop.create_task(self._run(text, speed or self.cfg.speed))

    async def _run(self, text: str, speed: str) -> TaskResult | None:
        result: TaskResult | None = None
        try:
            await self.brain.set_speed(speed)
            result = await self.brain.run_task(text)
            if result is not None and not result.stopped:
                self._command_done()
            if result is not None and result.text and not result.stopped:
                self._say(result.text)
        except Exception as exc:
            log.exception("task failed")
            self.surface.set_state(SessionState.ERROR, _friendly(exc))
            self._say(_friendly(exc))
        finally:
            self._steering = False
            if self.voice is not None and self.voice.running:
                self._wake()  # "...and save it" right after needs no "Hey Claude"
            self.watchdog.set_session_active(False)  # a first Esc for this task ends with it
            if self._requesting:  # the next request waited for this end: Esc is its now
                self.watchdog.set_session_active(True)
            self.watchdog.disarm()
            if self.on_task_done is not None:
                self.on_task_done(result)
        return result

    def on_takeover(self, how: str, *, said_at: float | None = None) -> None:
        # A takeover queued from the hook thread can land after the task finished.
        if not (self.running or self._local_running):
            if self._requesting:  # nothing to pause yet: abandon the request
                self.on_stop(said_at=said_at)
            return
        if not self.running:  # fast-lane actions: nothing to resume, so they are abandoned,
            self._interrupts += 1  # even if an earlier Stop still shows (takeover() is False)
            self._note_stop(said_at)
        elif MAC and how in ("mouse", "click", "key") and integrity.secure_desktop_active():
            # They are answering macOS' own question. Claude waits while it is there, so there is
            # nothing to take over.
            self.watchdog.arm()
            return
        if self.control.takeover(how):
            if MAC:  # a repeated key goes on until it is told to stop
                self.real_driver.taken_over()
            self.event_log({"event": "takeover", "how": how})
            self.watchdog.disarm()
            self.qt_reviewer.drop_countdown()
            self.surface.set_state(SessionState.PAUSED)

    def on_resume(self) -> None:
        if not self.running:
            return
        if self.control.paused:
            self.event_log({"event": "resume"})
            self.control.resume()
            self.watchdog.arm()
            self.surface.set_state(SessionState.THINKING)

    # ------------------------------------------------------------------ voice

    def _say(self, text: str, *, essential: bool = False) -> None:
        """Speak ``text`` in voice mode. Only ``essential`` lines (the "Listening."
        after "Hey Claude") are spoken unless voice.speak_replies is on."""
        if not (essential or self.cfg.voice.speak_replies):
            return
        if self.voice is not None and self.voice.running and text:
            text = text[:300]
            self.voice.speak(text)
            # They can answer without "Hey Claude" for a few seconds after it finishes
            # talking (about 15 characters a second for the Windows voice).
            self._wake(len(text) / 15.0)

    def _wake(self, extra_s: float = 0.0) -> None:
        self._awake_until = max(self._awake_until,
                                time.monotonic() + extra_s + self.cfg.voice.followup_window_s)

    @property
    def _awake(self) -> bool:
        return self._awake_at(None)

    def _awake_at(self, t: float | None) -> bool:
        """Whether words begun at ``t`` (monotonic; None = now) need no wake word."""
        if not self.cfg.voice.require_wake_word:
            return True
        return (time.monotonic() if t is None else t) < self._awake_until

    def _voice_vocabulary(self) -> str:
        """Prime Whisper with what this user actually says: the names of apps on this
        machine and, last, the wake phrase (helps accents and proper nouns most)."""
        names: list[str] = []
        try:
            from .fastlane import scan_start_menu
            names = list(dict.fromkeys(n for n in scan_start_menu() if len(n) <= 24))
        except Exception:
            log.debug("couldn't list the apps for the voice vocabulary", exc_info=True)
        extra = self.cfg.voice.vocabulary.strip()[:200]
        room = VOCAB_MAX_CHARS - len(VOCAB_LEAD) - len(extra) - 3
        kept: list[str] = []
        for name in names[:VOCAB_MAX_NAMES]:
            room -= len(name) + 2
            if room < 0:
                break
            kept.append(name)
        listed = ", ".join(kept) + "." if kept else ""
        return " ".join(x for x in (listed, extra, VOCAB_LEAD) if x)

    def start_voice(self) -> None:
        if self.voice is None:
            from .voice.session import VoiceSession

            self.voice = VoiceSession(
                replace(self.cfg.voice, vocabulary=self._voice_vocabulary()),
                on_utterance=self._marshal(self.on_utterance),
                on_speech_start=self._marshal(self.on_speech_start),
                on_state=self._marshal(self.on_voice_state),
                on_notice=self._marshal(self.on_voice_notice),
            )
        self.voice.start()
        self.event_log({"event": "voice", "on": True})
        hint = "Say \"Hey Claude\", then what you'd like done." \
            if self.cfg.voice.require_wake_word else "Just say what you'd like done."
        self._notify("tandem", f"Voice is on. {hint}")
        self._awake_until = 0.0

    def stop_voice(self) -> None:
        if self.voice is not None and self.voice.running:
            self.voice.stop(wait=False)  # thread joins must not stall the UI loop
            self.event_log({"event": "voice", "on": False})

    def toggle_voice(self) -> None:
        if self.voice is not None and self.voice.running:
            self.stop_voice()
            self._notify("tandem", "Voice off.")
        else:
            self.start_voice()

    def hearing_words(self) -> bool:
        """Someone is talking, or what they said is still being turned into text."""
        return self._voice_state in ("hearing", "transcribing")

    def on_voice_state(self, state: str) -> None:
        self._voice_state = state
        if self.tray is not None:
            self.tray.setToolTip(f"tandem: voice {state}")
        if state == "transcribing" and self._awake and not self.running:
            self.surface.narrate("Got it…")
        if state.startswith("error:"):
            log.warning("voice: %s", state)
            self._notify("tandem", f"Voice stopped ({state[6:][:120]})")

    def _show_listening(self, text: str = "") -> None:
        """Pop the pill up as "Listening" (woken, or speaking in the follow-up window) and
        let it fade if nothing follows."""
        if self.running or self._local_running:
            self.surface.narrate(text or "Listening…")
            return
        with contextlib.suppress(ValueError):
            self.qt_surface.set_monitor(self.screen.select_monitor(self.cfg.monitor))
        self.surface.set_state(SessionState.LISTENING, text)
        self._listening_token += 1
        token = self._listening_token
        timeout = self.cfg.voice.followup_window_s + 2.0

        def fade() -> None:
            shown = getattr(self.qt_surface, "_state", SessionState.LISTENING)
            if (token == self._listening_token and not self.running
                    and not self._local_running and shown is SessionState.LISTENING):
                self.surface.set_state(SessionState.IDLE)
        self.loop.call_later(timeout, fade)

    def on_speech_start(self) -> None:
        if self.running:
            self.surface.narrate("Listening…")
        elif self.voice is not None and self._awake:
            self._show_listening("Listening…")

    def on_voice_notice(self, kind: str) -> None:
        paused = self.running and self.control.paused
        if self._closing or paused or self.qt_reviewer.pending:
            return  # the pill has something more important to say
        now = time.monotonic()
        every = {"loading": LOADING_EVERY_S, "behind": BEHIND_EVERY_S}.get(kind, 0.0)
        if kind == "behind" and self._awake:
            every = 0.0  # in a follow-up: they are talking to us
        shown = "behind" if kind == "behind_wake" else kind
        if now - self._notice_shown.get(shown, float("-inf")) < every:
            return
        self._notice_shown[shown] = now
        self._show_listening(VOICE_NOTICES[kind])

    def _may_answer_review(self, text: str, started_at: float | None, *, yes: bool) -> bool:
        """Whether a spoken yes/no may answer the pending review: not if the review went
        up after the words began, and, unaddressed, only while it is fresh. A yes to
        something that waits for approval must be addressed to Claude: a "yes" from a video
        or someone on the phone must not pay for anything."""
        asked = self.reviewer.review_started_at
        if asked is not None and started_at is not None and asked > started_at:
            return False
        if yes and self.reviewer.review_verdict is Verdict.APPROVE:
            return strip_wake(text)[0]
        recent = asked is not None and time.monotonic() - asked <= REVIEW_ANSWER_S
        return recent or self._awake_at(started_at) or strip_wake(text)[0]

    def _saw_it_coming(self, started_at: float | None) -> bool:
        """While they only watch, a "no, no" may begin just before the card goes up. It is
        about what Claude is doing all the same, and nothing else will hold the step."""
        return (self.cfg.approvals == "watch"
                and self.reviewer.review_verdict is Verdict.REVIEW
                and started_at is not None and time.monotonic() - started_at <= REVIEW_ANSWER_S)

    def on_utterance(self, text: str, started_at: float | None = None) -> None:
        """``started_at``: time.monotonic() when the words began to be spoken."""
        if self._closing:
            return
        review_pending = bool(getattr(self.qt_reviewer, "pending", False))
        busy = self.running or self._local_running or self._requesting
        route = route_utterance(text, running=busy, paused=self.control.paused,
                                review_pending=review_pending,
                                awake=self._awake_at(started_at))
        if route.kind == "steer" and not self.running:
            route = Route("task", route.text)  # nothing to steer yet: it waits its turn
        if (review_pending and route.kind in ("approve", "decline")
                and not self._may_answer_review(text, started_at,
                                                yes=route.kind == "approve")):
            route = Route("ignore")
        if (review_pending and route.kind in ("task", "steer", "ignore") and is_refusal(text)
                and self.reviewer.review_verdict is not Verdict.HANDOFF
                and (self._may_answer_review(text, started_at, yes=False)
                     or self._saw_it_coming(started_at))):
            if route.kind == "ignore":
                route = Route("decline")
            else:  # "don't send it, change the date first": both the no and the rest count
                self.qt_reviewer.press("secondary")
        if (route.kind in ("task", "steer") and started_at is not None
                and started_at < self._stopped_at):
            route = Route("ignore")  # said before the Stop, only transcribed after it
        self.event_log({"event": "utterance", "route": route.kind, "chars": len(text)})
        if route.kind == "ignore":
            return
        if route.kind == "wake":
            self._show_listening()
            self._say("Listening.", essential=True)
            return
        # Only speech addressed to tandem re-arms the follow-up window; otherwise any talk
        # inside it would keep it open for good. (A task that runs re-arms it too.)
        if strip_wake(text)[0]:
            self._wake()
        if not self.running and route.kind == "task":
            self.surface.narrate(f"Heard: {route.text[:90]}")
        if route.kind == "stop":
            self.on_stop(said_at=started_at)
        elif route.kind == "pause":
            if not self.running:
                self.on_takeover("voice", said_at=started_at)  # halts fast-lane actions
            elif self.control.takeover("voice"):
                self.watchdog.disarm()
                self.qt_reviewer.drop_countdown()
                self.surface.set_state(SessionState.PAUSED, "Paused. Say continue when ready.")
        elif route.kind == "resume":
            self.on_resume()
        elif route.kind == "approve":
            self.qt_reviewer.press("primary")
        elif route.kind == "decline":
            self.qt_reviewer.press("secondary")
        elif route.kind == "mute":
            self.stop_voice()
        elif route.kind == "steer":
            self.surface.narrate(f"Noted: {route.text[:80]}")
            self.loop.create_task(
                self._steer_or_start(route.text, None, self._interrupts))
        elif route.kind == "task":
            self.loop.create_task(self._submit(route.text, None, self._interrupts))

    def on_esc_once(self) -> None:
        if self.running or self._local_running or self._requesting:
            skipped = self.qt_reviewer.drop_countdown()  # don't run it while they reach for the 2nd
            self.surface.narrate("Skipped that step. Press Esc again to stop" if skipped else
                                 "Press Esc again to stop")

    def _note_stop(self, said_at: float | None) -> None:
        """Words spoken before this don't start anything. A spoken "stop" counts from when it
        was said: what followed it is a new request."""
        self._stopped_at = max(self._stopped_at,
                               time.monotonic() if said_at is None else said_at)

    def on_stop(self, *, said_at: float | None = None) -> None:
        self._interrupts += 1
        self._note_stop(said_at)
        if not (self.running or self._local_running):
            if self._requesting:
                self.event_log({"event": "stop"})
                self.surface.set_state(SessionState.STOPPED, "Stopped")
            return
        if self._local_running:
            self.control.stop()  # halt the executor now; there is no brain turn to ask
            cancel = getattr(self.qt_reviewer, "cancel_pending", None)
            if callable(cancel):
                cancel()
        self.real_driver.release_all()
        self.event_log({"event": "stop"})
        self.surface.set_state(SessionState.STOPPED, "Stopping")
        if self.running:
            self.loop.create_task(self.brain.stop())

    # ------------------------------------------------------------------ tray

    def build_tray(self, app: QApplication) -> QSystemTrayIcon:
        tray = QSystemTrayIcon(tray_icon(), app)
        elevated = not MAC and integrity.own_integrity() >= integrity.RID_HIGH
        admin = " (administrator)" if elevated else ""
        keys = self._keys(self.cfg.hotkey)
        tray.setToolTip(f"tandem{admin}: {keys} to tell Claude what to do")
        menu = QMenu()

        def with_keys(name: str, spec: str) -> str:
            # A Mac's menus don't line up text after a tab.
            return f"{name}  ({self._keys(spec)})" if MAC else f"{name}\t{spec}"

        if MAC:  # only there while something is missing
            allow = menu.addAction("", self.open_setup)
            restart = menu.addAction("Restart tandem to finish setting up", self.relaunch)
        menu.addAction(with_keys("New task", self.cfg.hotkey), self.on_hotkey)
        menu.addAction("Start a fresh conversation", self._fresh_conversation)
        speed_menu = menu.addMenu("Speed")
        group = QActionGroup(speed_menu)
        speeds: dict[Speed, QAction] = {}
        for s in get_args(Speed):
            a = QAction(SPEED_NAMES[s], speed_menu, checkable=True)
            a.triggered.connect(lambda _=False, s=s: self.set_speed(s))
            group.addAction(a)
            speed_menu.addAction(a)
            speeds[s] = a
        approvals_menu = menu.addMenu("Approvals")
        ways = QActionGroup(approvals_menu)
        way: dict[Approvals, QAction] = {}
        for approvals in get_args(Approvals):
            a = QAction(wording.APPROVALS[approvals], approvals_menu, checkable=True)
            a.triggered.connect(lambda _=False, v=approvals: self.set_approvals(v))
            ways.addAction(a)
            approvals_menu.addAction(a)
            way[approvals] = a
        voice = QAction(with_keys("Voice conversation", self.cfg.voice.hotkey), menu,
                        checkable=True)
        voice.triggered.connect(lambda _=False: self.toggle_voice())
        menu.addAction(voice)
        backend = QAction(menu)
        backend.setEnabled(False)
        menu.addAction(backend)

        def refresh() -> None:  # setup, the voice hotkey and spoken "mute" change these too
            backend.setText(f"Brain: {self.backend_note}")
            voice.setChecked(self.voice is not None and self.voice.running)
            way[self.cfg.approvals].setChecked(True)
            speeds[self.cfg.speed].setChecked(True)
            at_login.setChecked(autostart.enabled())
            if MAC:
                missing = self.missing_permissions()
                allow.setText(f"Allow {' and '.join(missing)} in Setup…")
                allow.setVisible(bool(missing))
                restart.setVisible(self._needs_restart())
        at_login = QAction("Start when I log in" if MAC else "Start when I log in to Windows", menu,
                           checkable=True)
        at_login.triggered.connect(self._set_at_login)
        refresh()
        menu.aboutToShow.connect(refresh)
        dry = QAction("Dry run (show, don't touch)", menu, checkable=True)
        dry.setChecked(self.cfg.dry_run)
        dry.toggled.connect(self._set_dry_run)
        menu.addAction(dry)
        if not MAC and integrity.own_integrity() < integrity.RID_HIGH:
            menu.addAction("Restart as administrator",
                           lambda: self._restart_as_admin(app))
        menu.addSeparator()
        if autostart.available():
            menu.addAction(at_login)
        menu.addAction("Setup…", self.open_setup)
        menu.addAction("Open preferences file", lambda: _open(preferences_path(), create=True))
        menu.addAction("Open settings folder", lambda: _open(config_dir()))
        menu.addAction("Open activity log", lambda: _open(data_dir() / "logs"))
        menu.addSeparator()
        menu.addAction("Quit", lambda: self.loop.create_task(self._quit(app)))
        tray.setContextMenu(menu)
        if MAC:
            # Or Qt takes "Setup" and "Quit" for the application menu's own entries.
            for action in menu.actions():
                action.setMenuRole(QAction.MenuRole.NoRole)
        else:  # on a Mac a click opens the menu: the task box must not open under it
            tray.activated.connect(
                lambda reason: self.on_hotkey()
                if reason == QSystemTrayIcon.ActivationReason.Trigger else None)
        tray.show()
        self.tray = tray
        return tray

    def _restart_as_admin(self, app: QApplication) -> None:
        if self.running:
            self.surface.narrate("Finish or stop the current task first")
            return
        # Re-run this program the way it was started: `python -m tandem ...`, so the
        # entry-point script path in argv[0] is replaced by the module form.
        # -P: don't look for modules in the current folder, least of all as administrator.
        argv = ["-P", "-m", "tandem", *sys.argv[1:]]
        if self.tray_server is not None:
            self.tray_server.close()  # or the new one would find this one and end
        if integrity.relaunch_as_admin(argv):
            self.loop.create_task(self._quit(app))
            return
        if self.tray_server is not None and self.tray_server.claim():
            self.tray_server.serve(self._marshal(self.on_second_start))
        if self.tray is not None:
            self.tray.showMessage("tandem", "Couldn't restart as administrator (was the "
                                  "Windows prompt declined?).")

    def _fresh_conversation(self) -> None:
        if self.running:
            self.surface.narrate("Finish or stop the current task first")
            return
        self.loop.create_task(self.brain.new_conversation())

    def _set_at_login(self, on: bool) -> None:
        if not autostart.set_enabled(on):
            where = " You can in System Settings, under General, Login Items." if MAC else ""
            self._notify("tandem", f"{SYSTEM} didn't let tandem change that.{where}")

    def _set_dry_run(self, on: bool) -> None:
        self.executor.driver = self.dry_driver if on else self.real_driver

    async def _quit(self, app: QApplication) -> None:
        if self._quitting:
            return
        self._quitting = True
        try:
            await self._shut_down_once()
        finally:
            self.quit_ready = True
            if MAC:  # quit() would ask macOS, which asks tandem all over again
                app.exit(0)
            else:
                app.quit()


def _key_for(cfg: Config) -> str | Login | None:
    """The browser login or API key to use. None: they chose Claude Code themselves, or there
    is neither yet. With "auto" the login comes first, then a key they stored; an env var alone
    never gets billed."""
    if cfg.backend == "cli":
        return None
    if cfg.backend == "auto" and (login := saved_login()) is not None:
        return login
    return load_api_key(allow_env=cfg.backend == "api")


def _start_command() -> list[str]:
    """What starts tandem again, with Setup open."""
    exe = Path(sys.executable)
    if getattr(sys, "frozen", False):
        bundle = next((p for p in exe.parents if p.suffix == ".app"), None)
        if bundle is not None:  # through macOS, so permissions are tandem's own
            return ["/usr/bin/open", "-n", str(bundle), "--args", "setup"]
        return [str(exe), "setup"]
    return [str(exe), "-P", "-m", "tandem", "setup"]


def already_running(*, setup: bool, asked: bool) -> str:
    if setup:
        return "tandem is already running" + (
            "; its setup window opens now." if asked else
            pick(" as administrator: open Setup from its icon next to the clock.",
                 ": open Setup from its icon in the menu bar."))
    where = pick("next to the clock", "in the menu bar")
    return (f"tandem is already running: look for its icon {where}. To start it with "
            "other options, quit that one first.")


def choose_hotkey(wanted: str) -> str:
    """The configured hotkey, or the first free fallback if the default is taken."""
    if hotkey_free(wanted) or wanted != DEFAULT_HOTKEY:
        return wanted
    for alt in HOTKEY_FALLBACKS:
        if hotkey_free(alt):
            log.info("hotkey %s is taken by another app; using %s", wanted, alt)
            return alt
    return wanted


def _friendly(exc: Exception) -> str:
    text = str(exc) or type(exc).__name__
    low = text.lower()
    if MAC and not permissions.granted(permissions.Permission.SCREEN):
        return "Can't see the screen. Allow Screen Recording for tandem in Setup."
    if "bitblt" in low or "screenshoterror" in low:
        return "Can't see the screen. Is it locked?"
    if "not logged in" in low or "login" in low or "authentication" in low or "401" in low:
        return "Claude isn't signed in. Run `claude` once in a terminal and log in."
    if "cli" in low and ("not found" in low or "no such file" in low):
        return "Couldn't start Claude Code. Is it installed?"
    return text[:200]


def _open(path: Any, *, create: bool = False) -> None:
    p = Path(path)
    if create and not p.exists():
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("# Things Claude should always keep in mind when driving this computer\n",
                     encoding="utf-8")
    elif not p.exists():
        p.mkdir(parents=True, exist_ok=True)
    if MAC:  # -t: a .md file may have no app of its own, so use the text editor
        subprocess.Popen(["/usr/bin/open", *(["-t"] if p.is_file() else []), str(p)])
    else:
        os.startfile(str(p))  # type: ignore[attr-defined,unused-ignore]


class _FreezeWatch:
    """Decides, from the detector thread, whether the loop's silence is a freeze."""

    def __init__(self, limit_s: float, interval_s: float,
                 secure_desktop: Callable[[], bool]) -> None:
        self.limit_s = limit_s
        self.interval_s = interval_s
        self._secure_desktop = secure_desktop
        self._excused_until = 0.0  # silence before this moment doesn't count
        self._reported_beat: float | None = None  # the tick the last report was about

    def check(self, now: float, slept: float, beat: float) -> float | None:
        """Seconds stalled if this is a new freeze worth reporting, else None."""
        # Our own sleep overshooting badly means the machine was suspended; and a UAC
        # prompt's secure desktop stalls the UI without anything being wrong.
        if slept > 3 * self.interval_s or self._secure_desktop():
            self._excused_until = now
            return None
        stalled = now - max(beat, self._excused_until)
        if stalled <= self.limit_s or beat == self._reported_beat:
            return None
        self._reported_beat = beat  # once per episode: until the loop ticks again
        return stalled


def _start_freeze_detector(loop: asyncio.AbstractEventLoop, *, limit_s: float = 5.0) -> None:
    """If the UI/asyncio loop stops ticking for ``limit_s``, write every thread's stack to
    crash.log (once per freeze) so a hang explains itself."""
    import faulthandler
    import threading

    beat = [time.monotonic()]

    def tick() -> None:
        beat[0] = time.monotonic()
        loop.call_later(0.5, tick)

    loop.call_soon(tick)

    freeze = _FreezeWatch(limit_s, 1.0, integrity.secure_desktop_active)

    def watch() -> None:
        while True:
            before = time.monotonic()
            time.sleep(freeze.interval_s)
            now = time.monotonic()
            stalled = freeze.check(now, now - before, beat[0])
            if stalled is not None:
                log.error("the app has been unresponsive for %.0f s; thread stacks follow in "
                          "crash.log", stalled)
                path = data_dir() / "logs" / "crash.log"
                with path.open("a", encoding="utf-8") as fh:
                    fh.write(f"\n=== unresponsive for {stalled:.0f}s at {time.ctime()} ===\n")
                    faulthandler.dump_traceback(file=fh, all_threads=True)

    threading.Thread(target=watch, name="tandem-freeze-detector", daemon=True).start()


def run_app(cfg: Config, *, task: str | None = None, exit_when_done: bool = False,
            setup: bool = False, greet: bool = True) -> int:
    import qasync

    prepare_process()
    events = None
    if MAC:
        from .mac import appevents

        events = appevents.install()  # before QApplication, which then asks it
    qt = QApplication.instance() or QApplication(sys.argv)
    assert isinstance(qt, QApplication)
    qt.setQuitOnLastWindowClosed(False)
    if MAC:
        qt.setApplicationName("tandem")
    server = None
    if not exit_when_done:  # a single task may run next to the one in the tray
        server = TrayServer()
        if not server.claim():
            asked = task is None and ask_running(SETUP if setup else HELLO)
            print(already_running(setup=setup, asked=bool(asked)))
            return 0 if task is None else 1
    loop = qasync.QEventLoop(qt)
    asyncio.set_event_loop(loop)

    with contextlib.suppress(OSError):  # pictures a crash may have left behind
        cli_files.sweep(Brain.workdir())
    setup = setup or (task is None and not is_done())
    app = App(cfg, loop=loop)
    # A Mac that lost a permission (or never gave it) is shown Setup, but not at login.
    setup = setup or (task is None and greet and bool(app.missing_permissions()))
    if events is not None:
        events.on_quit = lambda: app.system_quit(appevents.reply)
        events.on_reopen = app._marshal(app.reopened)
    app.start(wait_for_setup=setup)
    app.build_tray(qt)
    if MAC:
        app.wait_for_key()
    if server is not None:
        app.tray_server = server
        server.serve(app._marshal(app.on_second_start))
    _start_freeze_detector(loop)
    if cfg.backend != "cli":
        loop.call_later(PRELOAD_AFTER_S, sdk.preload)

    if task:
        if exit_when_done:
            def finish(_: TaskResult | None) -> None:
                QTimer.singleShot(4000, lambda: loop.create_task(app._quit(qt)))
            app.on_task_done = finish
        QTimer.singleShot(0, lambda: app.start_task(task))
    elif setup:
        QTimer.singleShot(0, app.open_setup)
    elif greet:
        app._notify("tandem", f"Press {app._keys(app.cfg.hotkey)} and tell Claude what to do.")
    QTimer.singleShot(0, say_ready)  # after the window above, if there is one

    with loop:
        loop.run_forever()
    return 0
