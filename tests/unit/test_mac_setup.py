"""The setup window as a Mac shows it, with macOS' answers made up."""

from __future__ import annotations

import importlib
import os
import sys
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QLabel

import tandem.ui
from tandem.ui import setup_window as windows_window
from tandem.ui.setup_parts import Button, Choice
from tests.unit import mac_fakes, test_setup_window
from tests.unit.test_setup_window import PC, idle, shown

from .marks import windows_only

UNDECIDED, RESTRICTED, DENIED, AUTHORIZED = range(4)
qapp = test_setup_window.qapp


class MacOS:
    """What macOS has been told to allow, and what tandem asked of it."""

    def __init__(self) -> None:
        self.control = self.screen = False
        self.mic = UNDECIDED
        self.asked: list[str] = []
        self.opened: list[str] = []
        self.in_front = False  # tandem is
        self.hides = 0

    def frameworks(self) -> dict[str, SimpleNamespace]:
        def ask(what: str) -> None:
            self.asked.append(what)

        def hide(_sender: None) -> None:
            self.in_front, self.hides = False, self.hides + 1

        space = SimpleNamespace(openURL_=lambda url: self.opened.append(url) or True)
        app = SimpleNamespace(isActive=lambda: self.in_front, hide_=hide)
        return {
            "AppKit": SimpleNamespace(
                NSWorkspace=SimpleNamespace(sharedWorkspace=lambda: space),
                NSApplication=SimpleNamespace(sharedApplication=lambda: app)),
            "ApplicationServices": SimpleNamespace(
                AXIsProcessTrusted=lambda: self.control, kAXTrustedCheckOptionPrompt="prompt",
                AXIsProcessTrustedWithOptions=lambda options: ask("control")),
            "objc": SimpleNamespace(  # AVFoundation, see avf.py
                loadBundle=lambda *_a, **_kw: None, registerMetaDataForSelector=lambda *_a: None,
                lookUpClass=lambda _name: SimpleNamespace(
                    authorizationStatusForMediaType_=lambda kind: self.mic,
                    requestAccessForMediaType_completionHandler_=lambda kind, then: ask("mic"))),
            "Foundation": SimpleNamespace(
                NSURL=SimpleNamespace(URLWithString_=lambda url: url),
                NSBundle=SimpleNamespace(mainBundle=lambda: SimpleNamespace(
                    bundleIdentifier=lambda: None))),
            "Quartz": SimpleNamespace(
                CGPreflightScreenCaptureAccess=lambda: self.screen,
                CGRequestScreenCaptureAccess=lambda: ask("screen")),
        }


def as_on_a_mac(monkeypatch, macos: MacOS):
    """The window and onboarding, imported again with the words and pages of a Mac."""
    monkeypatch.delitem(sys.modules, "tandem.names")
    with pytest.MonkeyPatch.context() as only_now:
        only_now.setattr(sys, "platform", "darwin")
        monkeypatch.setattr(tandem, "names", importlib.import_module("tandem.names"))
    mac_fakes.load(monkeypatch, "front", AppKit=macos.frameworks()["AppKit"])
    mac_fakes.load(monkeypatch, "permissions", **macos.frameworks())
    for package, name in ((tandem, "onboarding"), (tandem.ui, "setup_window")):
        monkeypatch.setattr(package, name, getattr(package, name))  # put back afterwards
        monkeypatch.delitem(sys.modules, f"{package.__name__}.{name}")
        importlib.import_module(f"{package.__name__}.{name}")
    return tandem.ui.setup_window


class Mac(PC):
    """The PC of the other tests, as a Mac."""

    hotkey_label = "Control+Shift+Space"

    def __init__(self, sw, macos: MacOS, **known):
        super().__init__(**known)
        self.sw, self.macos = sw, macos
        self.relaunches, self.relaunched = True, 0

    def relaunch(self):
        self.relaunched += 1
        return self.relaunches

    async def open(self, page=None, saved=None):
        return await super().open(self.sw.WELCOME if page is None else page, saved)


@pytest.fixture
def macos():
    return MacOS()


@pytest.fixture
def sw(monkeypatch, macos, qapp):
    sw = as_on_a_mac(monkeypatch, macos)
    monkeypatch.setattr(test_setup_window, "sw", sw)
    for name in ("Hearing", "KeyCheck", "Mic", "PlanState", "PlanStatus"):
        monkeypatch.setattr(test_setup_window, name, getattr(sw, name))
    monkeypatch.setattr(sw, "LOOK_AT_IT_S", 0)
    return sw


def allow(macos: MacOS, w=None) -> None:
    macos.control = macos.screen = True
    if w is not None:
        w._look_at_access()


# ------------------------------------------------------------------ the page itself


@windows_only
def test_windows_has_no_such_page():
    assert windows_window.LET_IN == -1 and not windows_window.MAC
    assert windows_window.STOPS == ("Welcome", "Claude", "Approvals", "Voice", "Try it", "Done")


async def test_the_page_comes_right_after_the_welcome(sw, macos):
    w = await Mac(sw, macos).open()
    assert w.pages.count() == len(sw.STOPS) == 7
    w.go_next()
    assert w.page == sw.LET_IN == sw.WELCOME + 1
    w.go_next()
    assert w.page == sw.CLAUDE


async def test_a_button_asks_once_and_then_opens_system_settings(sw, macos):
    w = await Mac(sw, macos).open(sw.LET_IN)
    row = w.access[sw.Permission.SCREEN]
    assert row.button.text() == "Allow" and not row._hint and not shown(w.reopen_box)
    row.button.click()
    row.button.click()  # impatient
    await idle(w)
    assert macos.asked == ["screen"] and macos.opened == []
    assert row.button.text() == "Open Settings" and "switch on tandem" in row._hint
    assert shown(w.reopen_box)
    row.button.click()
    assert macos.asked == ["screen"] and macos.opened[0].endswith("?Privacy_ScreenCapture")


async def test_a_switch_that_is_flipped_shows_within_a_second(sw, macos):
    w = await Mac(sw, macos).open(sw.LET_IN)
    w.show()
    assert w._look.isActive() and w._look.interval() <= 1000
    assert w.next.text() == "Do this later" and w.next.isEnabled()
    row = w.access[sw.Permission.ACCESSIBILITY]
    macos.control = True
    w._look.timeout.emit()
    assert row.allowed and not shown(row.button)
    assert "see your screen" in w.access_note.text() and "mouse" not in w.access_note.text()
    macos.screen = True
    w._look.timeout.emit()
    assert "all tandem needs" in w.access_note.text() and w.next.text() == "Next"
    macos.screen = False  # taken back
    w._look.timeout.emit()
    assert not w.access[sw.Permission.SCREEN].allowed and w.next.text() == "Do this later"
    w.hide()
    assert not w._look.isActive()
    w.close()


async def test_enter_does_the_next_thing(sw, macos):
    w = await Mac(sw, macos).open(sw.LET_IN)
    w.show()
    assert w.focusWidget() is w.access[sw.Permission.SCREEN].button
    macos.screen = True
    w._look_at_access()
    assert w.focusWidget() is w.access[sw.Permission.ACCESSIBILITY].button
    allow(macos, w)
    assert w.focusWidget() is w.next
    w.close()


async def test_reopening(sw, macos):
    pc = Mac(sw, macos)
    w = await pc.open(sw.LET_IN)
    w.access[sw.Permission.SCREEN].button.click()
    await idle(w)
    pc.relaunches = False
    w.reopen.click()
    assert pc.relaunched == 1 and shown(w.problem)
    pc.relaunches = True
    w.reopen.click()
    assert pc.relaunched == 2 and not w.reopen.isEnabled()


@pytest.mark.parametrize(("again", "screen", "control", "page"), [
    (False, False, False, "WELCOME"), (False, True, False, "LET_IN"),
    (False, True, True, "LET_IN"), (True, True, True, "WELCOME"), (True, False, True, "LET_IN"),
])
async def test_it_opens_where_macos_left_them(sw, macos, again, screen, control, page):
    if again:
        sw.onboarding.mark_done()
    macos.screen, macos.control = screen, control
    w = await Mac(sw, macos).open()
    w.begin()
    await idle(w)
    assert w.page == getattr(sw, page)
    w.close()


# ------------------------------------------------------------------ without it


async def test_no_task_is_offered_that_cannot_work(sw, macos):
    pc = Mac(sw, macos)
    w = await pc.open(sw.TRY)
    assert not any(row.isEnabled() for row in w.rows) and shown(w.to_access)
    w.rows[0].click()
    assert pc.ran == [] and "can't see your screen or use" in w.own_task.text()
    w.to_access.click()
    assert w.page == sw.LET_IN
    allow(macos, w)
    w.go_next()
    assert w.page == sw.TRY and all(row.isEnabled() for row in w.rows)
    assert not shown(w.to_access) and "Control+Shift+Space" in w.own_task.text()


async def test_the_last_page_does_not_say_all_is_set_when_it_is_not(sw, macos):
    w = await Mac(sw, macos).open(sw.DONE)
    assert w.done_title.text() == "One thing is left." and "Setup" in w.done_text.text()
    allow(macos, w)
    assert w.done_title.text() == "You're set." and "Control+Shift+Space" in w.done_text.text()


# ------------------------------------------------------------------ out of Claude's way


async def test_the_first_task_starts_with_another_app_in_front(sw, macos, monkeypatch):
    allow(macos)
    pc = Mac(sw, macos)
    w = await pc.open(sw.TRY)
    w.show()
    macos.in_front = True
    did: list[str] = []

    async def work(_task):
        did.append("tandem has the keyboard" if macos.in_front or w.isVisible() else "works")
        return True

    monkeypatch.setattr(pc, "run_setup_task", work)
    monkeypatch.setattr(sw.native, "raise_topmost", lambda handle: did.append(
        "raised" if w.isVisible() and handle == int(w.winId()) else "raised too early"))
    w.rows[0].click()
    await idle(w)
    assert did == ["works", "raised"] and w.page == sw.DONE and macos.hides == 1
    w.close()


@pytest.mark.parametrize("in_front", [True, False])
async def test_closing_it_puts_the_app_before_tandem_in_front(sw, macos, qapp, in_front):
    w = await Mac(sw, macos).open()
    w.show()
    macos.in_front = in_front
    w.close()
    assert macos.hides == 0  # not while the window is still there
    qapp.processEvents()
    assert macos.hides == int(in_front) and not macos.in_front


async def test_only_our_own_ring_shows_where_the_keyboard_is(sw, macos):
    w = await Mac(sw, macos).open()
    for button in w.findChildren(Button):
        assert not button.testAttribute(Qt.WidgetAttribute.WA_MacShowFocusRect), button.text()


# ------------------------------------------------------------------ the microphone


async def test_macos_is_asked_for_the_microphone_when_they_choose_to_talk(sw, macos):
    pc = Mac(sw, macos)
    w = await pc.open(sw.VOICE)
    assert "mic" not in macos.asked
    w.talk.setChecked(True)
    await idle(w)
    assert macos.asked == ["mic"] and "" not in pc.opened  # nothing is opened before they answer
    assert "Choose Allow" in w.mic_note.text() and not shown(w.mic_settings)
    macos.mic = AUTHORIZED
    w._look_at_access()
    await idle(w)
    assert pc.opened[-1] == "" and "Say something" in w.mic_note.text()


async def test_macos_is_not_asked_when_they_have_moved_on(sw, macos):
    w = await Mac(sw, macos).open(sw.VOICE)
    w.talk.setChecked(True)
    w._show_page(sw.APPROVALS)  # before the look at the permission is back
    await idle(w)
    assert macos.asked == [] and not w._mic_shut


@pytest.mark.parametrize("answer", [DENIED, RESTRICTED])
async def test_a_refused_microphone_leads_to_system_settings(sw, macos, answer):
    macos.mic = answer
    pc = Mac(sw, macos)
    w = await pc.open(sw.VOICE)
    w.talk.setChecked(True)
    await idle(w)
    assert "doesn't let tandem" in w.mic_note.text() and w.mic_note._role == "danger"
    assert shown(w.mic_settings)
    w.mic_settings.click()
    assert macos.opened[0].endswith("?Privacy_Microphone") and w.next.isEnabled()
    w.type_only.setChecked(True)
    assert not w._mic_shut and not shown(w.mic_box)


async def test_a_microphone_that_only_counts_after_reopening(sw, macos):
    macos.mic = UNDECIDED
    pc = Mac(sw, macos)
    w = await pc.open(sw.VOICE)
    w.talk.setChecked(True)
    await idle(w)
    assert "Choose Allow" in w.mic_note.text() and not shown(w.mic_reopen)
    macos.mic = DENIED  # and stays so for this tandem, even if they switch it on now
    w._look_at_access()
    assert "or reopen tandem" in w.mic_note.text()
    assert shown(w.mic_settings) and shown(w.mic_reopen)
    pc.relaunches = False
    w.mic_reopen.click()
    assert pc.relaunched == 1 and shown(w.problem) and w.mic_reopen.isEnabled()
    pc.relaunches = True
    w.mic_reopen.click()
    assert pc.relaunched == 2 and not w.mic_reopen.isEnabled()
    macos.mic = AUTHORIZED  # it counted at once after all
    w._look_at_access()
    assert not shown(w.mic_settings) and not shown(w.mic_reopen)


# ------------------------------------------------------------------ words


def words(w) -> str:
    said = [x.text() for x in w.findChildren(QLabel)]
    said += [f"{x.text()} {x._body}" for x in w.findChildren(Choice)]
    return "\n".join([*said, *(x.text() for x in w.rows)])


@pytest.mark.parametrize("stored", [True, False])
async def test_nothing_speaks_of_windows(sw, macos, stored):
    pc = Mac(sw, macos, stored=stored, check=sw.KeyCheck.OK, stores=False)
    pc.mics = []
    macos.mic = AUTHORIZED
    w = await pc.open(sw.CLAUDE)
    said = ""
    for page in range(len(sw.STOPS)):
        w._show_page(page)
        w.talk.setChecked(page == sw.VOICE)
        await idle(w)
        said += words(w)
    w.use_key.setChecked(True)
    if not stored:
        w.key.setText(test_setup_window.KEY)
        w.save_key()
        await idle(w)
        assert "Your Mac's Keychain didn't accept" in w.key_note.text()
    else:
        assert "saved in your Mac's Keychain." in w.key_note.text()
    pc.windows_agrees = False
    w.at_login.click()
    assert "Login Items" in w.problem.text()
    said += words(w) + "".join([*sw.LOGIN_PROBLEMS.values(), *sw.KEY_PROBLEMS.values(),
                                sw.LOGGED_OUT_HERE, sw.LOGIN_STAYS, sw.plan_line(None),
                                *(sw.plan_line(sw.PlanStatus(s)) for s in sw.PlanState)])
    for word in ("Windows", " PC", "tray", "clock", "Notepad", "NVIDIA", "PowerShell",
                 "Credential"):
        assert word not in said, word
    assert "menu bar" in said and "TextEdit" in said and "this Mac" in said


# ------------------------------------------------------------------ what this Mac has


def _dev(name, inputs=1):
    return {"name": name, "hostapi": 0, "max_input_channels": inputs}


def test_microphones(sw):
    ob = sw.onboarding
    apis = [{"name": "Core Audio", "default_input_device": 2}]
    devices = [_dev("Speakers", 0), _dev("Jürgens AirPods"), _dev("MacBook Mikrofon")]
    assert ob.list_mics(devices, apis) == [
        ob.Mic("Mac's default (MacBook Mikrofon)", ""),
        *(ob.Mic(name, name) for name in ("Jürgens AirPods", "MacBook Mikrofon"))]
    assert ob.list_mics(devices[:1], [{"name": "Core Audio", "default_input_device": -1}]) == []


def test_a_mac_listens_with_its_processor(sw):
    assert sw.onboarding.hearing() is sw.Hearing.CPU


def test_claude_code_is_found_without_the_terminals_path(sw, tmp_path, monkeypatch):
    ob = sw.onboarding
    monkeypatch.setattr(ob.importlib.util, "find_spec", lambda _name: None)
    monkeypatch.setattr(ob, "_INSTALLED", (".local/bin", ".claude/local"))  # not this PC's own
    monkeypatch.setattr(ob.Path, "home", lambda: tmp_path)
    monkeypatch.setenv("PATH", "")
    assert ob.find_claude() is None
    exe = tmp_path / ".claude" / "local" / "claude"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"")
    assert ob.find_claude() == str(exe)
    assert ob.login_command("/Users/x/My Apps/claude") == "'/Users/x/My Apps/claude' auth login"
