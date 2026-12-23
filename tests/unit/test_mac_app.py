"""What the app does differently on a Mac, run here with stand-ins for macOS."""

from __future__ import annotations

import asyncio
import sys
from enum import StrEnum
from types import SimpleNamespace

import pytest

from tandem import app as app_mod
from tandem.contracts import SessionState
from tandem.ui import wording

from .mac_fakes import load
from .test_app_review import make_app


class Permission(StrEnum):
    ACCESSIBILITY = "accessibility"
    SCREEN = "screen"
    MICROPHONE = "microphone"


@pytest.fixture
def mac(monkeypatch):
    """A Mac that has allowed what is in ``allowed``."""
    allowed = {Permission.ACCESSIBILITY, Permission.SCREEN}
    perms = SimpleNamespace(
        Permission=Permission, allowed=allowed, restart=False,
        NEEDED=(Permission.ACCESSIBILITY, Permission.SCREEN), granted=lambda p: p in allowed,
        pane_name=lambda p: {"accessibility": "Accessibility", "screen": "Screen Recording",
                             "microphone": "Microphone"}[p])
    perms.needs_restart = lambda p: perms.restart
    monkeypatch.setattr(app_mod, "MAC", True)
    monkeypatch.setattr(app_mod, "permissions", perms, raising=False)
    return perms


def test_hotkeys_read_as_the_keyboard_says():
    assert wording.hotkey_label("ctrl+shift+space", mac=True) == "Control+Shift+Space"
    assert wording.hotkey_label("cmd+alt+j", mac=True) == "Command+Option+J"
    assert wording.hotkey_label("ctrl+alt+space", mac=False) == "Ctrl+Alt+Space"


async def test_a_task_without_permissions_points_to_setup(mac, monkeypatch):
    mac.allowed.clear()
    app = make_app()
    opened = []
    monkeypatch.setattr(app, "open_setup", lambda: opened.append(1))
    app.cfg = app_mod.Config(voice=app.cfg.voice)
    app._say = lambda text: None
    said = []
    app.surface.set_state = lambda state, text="": said.append((state, text))
    app.start_task("open Mail")
    assert opened == [1] and app.task is None
    state, text = said[-1]
    assert state is SessionState.ERROR and "Accessibility and Screen Recording" in text


async def test_the_fast_lane_waits_for_permissions(mac, monkeypatch):
    mac.allowed.remove(Permission.ACCESSIBILITY)
    app = make_app()
    tried, started = [], []

    async def try_handle(text, **kw):
        tried.append(text)

    app.fast_lane = SimpleNamespace(try_handle=try_handle)
    monkeypatch.setattr(app, "start_task", lambda text, speed=None: started.append(text))
    await app._submit_idle("open Mail", None, 0)
    assert tried == [] and started == ["open Mail"]


async def test_the_hooks_start_once_accessibility_is_allowed(mac):
    mac.allowed.remove(Permission.ACCESSIBILITY)
    app = make_app()
    calls = []
    app.watchdog = SimpleNamespace(start=lambda: calls.append("start"),
                                   stop=lambda: calls.append("stop"))
    app.loop = SimpleNamespace(call_later=lambda s, f: calls.append("later"))
    app.hooks_ok = False
    app._wait_for_hooks()
    assert calls == ["later"] and not app.hooks_ok
    mac.allowed.add(Permission.ACCESSIBILITY)
    app._wait_for_hooks()
    assert calls == ["later", "start"] and app.hooks_ok


class Loop:
    """Keeps what was put off, for the test to run."""

    def __init__(self):
        self.later = []

    def call_later(self, delay, fn):
        self.later.append(fn)
        return fn

    def run(self):
        while self.later:
            self.later.pop(0)()


def pill_app():
    qt = pytest.importorskip("PySide6.QtWidgets")
    qt.QApplication.instance() or qt.QApplication([])
    from tandem.ui.pill import Pill

    app = make_app()
    app.qt_surface.pill = Pill()
    app.loop = Loop()
    return app, app.qt_surface.pill


def gone(pill):
    pill._finish_leave() if pill._leaving_t0 is not None else None
    return not pill.isVisible()


@pytest.mark.parametrize("before", [SessionState.IDLE, SessionState.DONE, SessionState.ERROR])
def test_a_message_leaves_the_pill_as_it_found_it(mac, before):
    app, pill = pill_app()
    if before is not SessionState.IDLE:  # a task that ended, its pill since closed
        pill.set_state(before)
        pill._finish_leave()
    app._notify("tandem", "Voice off.")
    assert pill.isVisible() and pill._notice.text == "Voice off."
    assert [b.id for b in pill._buttons] == []
    app.loop.run()
    assert gone(pill)


def test_a_message_does_not_take_a_running_task_down(mac):
    app, pill = pill_app()
    app._notify("tandem", "Voice off.")
    pill.set_state(SessionState.THINKING)
    app.loop.run()
    assert pill.isVisible() and pill._leaving_t0 is None
    pill.close()


def test_long_and_following_messages_are_all_shown_whole(mac):
    from PySide6.QtGui import QFontMetricsF

    app, pill = pill_app()
    shown = []
    real = pill.show_notice
    pill.show_notice = lambda title, text, *, tone: (shown.append(text),
                                                     real(title, text, tone=tone))
    long = ("Couldn't switch to the new settings. The login or key you saved is still stored, "
            "so tandem will use it from its next start. Open Setup again to change that.")
    app._notify("tandem", long)
    app._notify("tandem", "Voice is on.")
    assert len(shown) == 1  # the next one waits its turn
    app.loop.run()
    assert " ".join(shown) == f"{long} Voice is on."
    metrics = QFontMetricsF(app_mod.theme.font(14))
    assert all(metrics.horizontalAdvance(line) <= app_mod.NOTICE_W + 1 for line in shown)
    assert gone(pill)


def test_a_taken_hotkey_says_what_to_do_first(mac):
    app = make_app()
    said = []
    app._notify = lambda title, text: said.append(text)
    app.on_hotkey_error("ctrl+shift+space: registration failed")
    assert said[0].startswith("Click tandem's") and "registration" not in said[0]


def test_setup_hidden_for_a_try_out_stays_hidden(mac, monkeypatch):
    app = make_app()
    raised, visible = [], [False]
    monkeypatch.setattr(app_mod, "native", SimpleNamespace(set_foreground=raised.append))
    app.setup = SimpleNamespace(isVisible=lambda: visible[0], winId=lambda: 7,
                                showNormal=lambda: None, raise_=lambda: None,
                                activateWindow=lambda: None)
    app.open_setup()
    assert raised == []
    visible[0] = True
    app.open_setup()
    assert raised == [7]


def test_a_login_item_that_cannot_change_says_where(mac, monkeypatch):
    app = make_app()
    said = []
    app._notify = lambda title, text: said.append(text)
    monkeypatch.setattr(app_mod.autostart, "set_enabled", lambda on: False)
    app._set_at_login(True)
    assert "Login Items" in said[0]


def test_opening_tandem_again_shows_a_sign_of_life(mac, monkeypatch):
    app = make_app()
    did = []
    monkeypatch.setattr(app, "open_setup", lambda: did.append("setup"))
    monkeypatch.setattr(app, "on_second_start", did.append)
    app.reopened()
    mac.allowed.clear()
    app.reopened()
    assert did == [app_mod.HELLO, "setup"]


def test_the_menu_bar_icon_is_a_sharp_template(mac):
    qt = pytest.importorskip("PySide6.QtWidgets")
    qt.QApplication.instance() or qt.QApplication([])
    icon = app_mod.tray_icon()
    assert icon.isMask()
    assert {s.width() for s in icon.availableSizes()} >= {18, 36}


async def test_the_menu_on_a_mac(mac, monkeypatch):
    qt = pytest.importorskip("PySide6.QtWidgets")
    application = qt.QApplication.instance() or qt.QApplication([])
    monkeypatch.setattr(app_mod, "choose_hotkey", lambda wanted: "ctrl+shift+space")
    monkeypatch.setattr(app_mod, "load_api_key", lambda *, allow_env=False: None)
    monkeypatch.setattr(app_mod.autostart, "available", lambda: True)
    monkeypatch.setattr(app_mod.autostart, "enabled", lambda: False)
    app = app_mod.App(app_mod.Config(drawn_cursor=False), loop=asyncio.get_running_loop())
    app.build_tray(application)
    menu = app.tray.contextMenu()
    menu.aboutToShow.emit()
    texts = [a.text() for a in menu.actions()]
    assert "New task  (Control+Shift+Space)" in texts and "Start when I log in" in texts
    assert not any("\t" in t or "administrator" in t for t in texts)
    assert not [a for a in menu.actions() if a.isVisible() and "Allow" in a.text()]
    mac.allowed.remove(Permission.SCREEN)
    menu.aboutToShow.emit()
    assert [a.text() for a in menu.actions() if a.isVisible() and "Allow" in a.text()] == [
        "Allow Screen Recording in Setup…"]
    app.tray.hide()


async def test_a_quit_from_macos_shuts_down_first(monkeypatch):
    app = make_app()
    app.loop = asyncio.get_running_loop()
    steps = []

    async def shutdown():
        steps.append("shutdown")

    monkeypatch.setattr(app, "shutdown", shutdown)
    assert not app.system_quit(lambda: steps.append("reply"))
    await app._answering
    assert steps == ["shutdown", "reply"]
    assert app.system_quit(lambda: steps.append("again")) and len(steps) == 2


async def test_tandems_own_quit_does_not_ask_macos_again(mac, monkeypatch):
    app = make_app()
    app.loop = asyncio.get_running_loop()
    app._quitting = False

    async def shutdown():
        pass

    monkeypatch.setattr(app, "shutdown", shutdown)
    ended = []
    await app._quit(SimpleNamespace(exit=ended.append, quit=lambda: ended.append("quit")))
    assert ended == [0]


def test_the_delegate_puts_a_quit_off_and_answers_a_reopen(monkeypatch):
    class NSObject:
        def __init_subclass__(cls, protocols=()):
            pass

        @classmethod
        def alloc(cls):
            return cls()

        def init(self):
            return self

    did = []
    nsapp = SimpleNamespace(setDelegate_=did.append,
                            replyToApplicationShouldTerminate_=did.append)
    appkit = SimpleNamespace(NSObject=NSObject, NSTerminateNow=1, NSTerminateLater=2,
                             NSApplication=SimpleNamespace(sharedApplication=lambda: nsapp))
    events = load(monkeypatch, "appevents", AppKit=appkit,
                  objc=SimpleNamespace(protocolNamed=lambda name: name))
    delegate = events.install()
    assert did == [delegate]
    assert delegate.applicationShouldTerminate_(None) == 1  # no app yet: nothing to wait for
    delegate.on_quit = lambda: False
    delegate.on_reopen = lambda: did.append("reopen")
    assert delegate.applicationShouldTerminate_(None) == 2
    assert delegate.applicationShouldHandleReopen_hasVisibleWindows_(None, False)
    events.reply()
    assert did[1:] == ["reopen", True]
    monkeypatch.setattr(events.os, "_exit", did.append)
    monkeypatch.setattr(events.logging, "shutdown", lambda: None)
    delegate.applicationWillTerminate_(None)
    assert did[-1] == 0


def test_relaunch_waits_for_this_one_and_opens_the_bundle(monkeypatch):
    monkeypatch.setattr(app_mod.sys, "executable", "/Applications/tandem.app/Contents/MacOS/tandem")
    monkeypatch.setattr(app_mod.sys, "frozen", True, raising=False)
    command = app_mod._start_command()
    assert command[0] == "/usr/bin/open" and command[-2:] == ["--args", "setup"]
    assert command[2].endswith("tandem.app")
    monkeypatch.setattr(app_mod, "MAC", False)
    assert not make_app().relaunch()  # Windows never does


def test_no_drawn_pointer_where_the_real_one_cant_be_hidden(mac, monkeypatch):
    qt = pytest.importorskip("PySide6.QtWidgets")
    qt.QApplication.instance() or qt.QApplication([])
    monkeypatch.setattr(app_mod, "choose_hotkey", lambda wanted: wanted)
    monkeypatch.setattr(app_mod, "load_api_key", lambda *, allow_env=False: None)
    monkeypatch.setattr(app_mod, "reset_system_cursors", lambda: True)
    monkeypatch.setattr(app_mod, "SystemCursorHider", lambda: SimpleNamespace(supported=False))
    loop = asyncio.new_event_loop()
    try:
        app = app_mod.App(app_mod.Config(), loop=loop)
    finally:
        loop.close()
    assert app.cursor_hider is None and not app.executor.settings.instant_real_cursor


@pytest.mark.parametrize("at_login", [True, False])
def test_a_login_launch_starts_quietly(monkeypatch, at_login):
    from tandem import __main__ as cli
    from tandem import mac as package

    item = SimpleNamespace(launched_at_login=lambda: at_login)
    monkeypatch.setitem(sys.modules, "tandem.mac.autostart", item)
    monkeypatch.setattr(package, "autostart", item, raising=False)
    monkeypatch.setattr(cli, "MAC", True)
    monkeypatch.setattr(cli, "_install_crash_reporting", lambda logdir: None)
    seen = {}
    monkeypatch.setattr(app_mod, "run_app", lambda cfg, **kw: seen.update(kw) or 0)
    assert cli.main(["-psn_0_1"]) == 0
    assert seen == {"setup": False, "greet": not at_login}


@pytest.fixture
def driven(mac, monkeypatch):
    """An app in the middle of a task; ``asking``: macOS shows a password prompt."""
    app = make_app()
    did: list[str] = []
    app.task = SimpleNamespace(done=lambda: False)
    app.watchdog = SimpleNamespace(arm=lambda: did.append("arm"), disarm=lambda: did.append("off"))
    app.real_driver = SimpleNamespace(taken_over=lambda: did.append("release"))
    app.qt_reviewer = SimpleNamespace(drop_countdown=lambda: None)
    state = SimpleNamespace(app=app, did=did, asking=False)
    monkeypatch.setattr(app_mod, "integrity",
                        SimpleNamespace(secure_desktop_active=lambda: state.asking))
    return state


@pytest.mark.parametrize("how", ["mouse", "click", "key"])
def test_answering_macos_own_question_is_not_taking_over(driven, how):
    driven.asking = True
    driven.app.on_takeover(how)
    assert not driven.app.control.paused and driven.did == ["arm"]
    driven.asking = False
    driven.app.on_takeover(how)
    assert driven.app.control.paused


def test_the_hotkey_takes_over_even_then(driven):
    driven.asking = True
    driven.app.on_takeover("hotkey")
    assert driven.app.control.paused


def test_taking_over_lets_go_of_every_key(driven):
    """"BackSpace x100" would otherwise go on in whatever they just clicked."""
    driven.app.on_takeover("mouse")
    assert driven.did == ["release", "off"]


async def test_a_key_macos_asks_about_is_used_once_they_said_yes(mac, monkeypatch):
    app = make_app()
    calls, applied, said = [], [], []

    async def apply(changes):
        applied.append(changes)

    monkeypatch.setitem(sys.modules, "tandem.mac.credentials", SimpleNamespace(
        when_answered=lambda call: calls.append(call) or True))
    monkeypatch.setattr("tandem.mac.credentials", sys.modules["tandem.mac.credentials"],
                        raising=False)
    monkeypatch.setattr(app, "_apply", apply)
    app._notify = lambda title, text: said.append(text)
    app.loop, app._key, app._live = asyncio.get_running_loop(), None, True
    app.wait_for_key()
    assert "Always Allow" in said[0] and applied == []
    calls[0]()
    await asyncio.sleep(0.02)
    assert applied == [{}]


async def test_a_yes_to_the_key_while_setup_is_open_counts_when_it_closes(mac, monkeypatch):
    app = make_app()
    applied = []

    async def apply(changes):
        applied.append(changes)

    monkeypatch.setattr(app, "_apply", apply)
    monkeypatch.setattr(app, "_go_live", lambda: setattr(app, "_live", True))
    app.loop, app._key, app._live, app._applying = asyncio.get_running_loop(), None, False, None
    app._key_answered()
    await asyncio.sleep(0.02)
    assert applied == []
    await app._after_setup({})
    await asyncio.sleep(0.02)
    assert applied == [{}] and not app._key_due


def test_a_mac_without_the_permission_yet_is_no_error(mac, monkeypatch, caplog):
    app = make_app()

    def start():
        raise OSError("Accessibility is off")

    app.watchdog = SimpleNamespace(start=start)
    app.qt_surface = SimpleNamespace(capture_excluded=True)
    app.loop = SimpleNamespace(call_later=lambda *a: None)
    with caplog.at_level("INFO"):
        app.start(wait_for_setup=True)
    assert not app.hooks_ok and [r.levelname for r in caplog.records] == ["INFO"]
    assert "Traceback" not in caplog.text
