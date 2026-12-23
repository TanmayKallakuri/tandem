"""Other apps' windows on a Mac, against a small make-believe Mac: a window server, Accessibility
and running apps that share the same windows."""

from __future__ import annotations

import contextlib
import sys
from types import SimpleNamespace

import pytest

from . import mac_fakes

OK, NO_VALUE, BUSY, UNSUPPORTED, DENIED = 0, -25212, -25204, -25205, -25211
AX_NAMES = {
    "kAXCloseButtonAttribute": "AXCloseButton", "kAXEnabledAttribute": "AXEnabled",
    "kAXFocusedWindowAttribute": "AXFocusedWindow", "kAXFrontmostAttribute": "AXFrontmost",
    "kAXMainAttribute": "AXMain", "kAXMainWindowAttribute": "AXMainWindow",
    "kAXMinimizeButtonAttribute": "AXMinimizeButton", "kAXMinimizedAttribute": "AXMinimized",
    "kAXPositionAttribute": "AXPosition", "kAXPressAction": "AXPress", "kAXRaiseAction": "AXRaise",
    "kAXSizeAttribute": "AXSize", "kAXTitleAttribute": "AXTitle",
    "kAXWindowsAttribute": "AXWindows", "kAXZoomButtonAttribute": "AXZoomButton",
    "kAXValueCGPointType": 1, "kAXValueCGSizeType": 2, "kAXErrorSuccess": OK,
    "kAXErrorNoValue": NO_VALUE, "kAXErrorCannotComplete": BUSY,
}
ME = 999
SCREEN = (0, 25, 1440, 815)  # beside menu bar and Dock


class Win:
    """One window; as an Accessibility element it is the object itself."""

    def __init__(self, id, app, title, box=(100, 100, 800, 600), **state):
        self.id, self.app, self.title, self.box = id, app, title, box
        self.ax_title = state.pop("ax_title", title)
        self.layer, self.alpha = state.pop("layer", 0), state.pop("alpha", 1.0)
        self.minimized = state.pop("minimized", False)
        self.elsewhere = state.pop("elsewhere", False)  # on another Space
        self.kept = state.pop("kept", False)  # closed or a background tab: not in Accessibility
        self.loose = state.pop("loose", False)  # on screen, but not in Accessibility
        self.full_screen, self.fixed = state.pop("full_screen", False), state.pop("fixed", False)
        self.one_size = state.pop("one_size", False)  # it can be moved, though
        self.buttons = {n: SimpleNamespace(window=self, name=n, enabled=True)
                        for n in ("AXCloseButton", "AXMinimizeButton", "AXZoomButton")}
        assert not state

    @property
    def on_screen(self):
        return not (self.minimized or self.elsewhere or self.kept or self.app.hidden)


class App:
    def __init__(self, mac, pid, path, name, policy=0):
        self.mac, self.pid, self.path, self.name, self.policy = mac, pid, path, name, policy
        self.hidden = self.activates = False
        self.listens = True  # to activateWithOptions
        self.misses = 0  # how many times AXFrontmost gets lost
        self.shown_at = None  # when it is done with showing itself
        self.error = OK  # what Accessibility says about it
        self.focus = None
        self.attributes = {}

    def bundleURL(self):
        return SimpleNamespace(path=lambda: self.path) if self.path.endswith(".app") else None

    def executableURL(self):
        return SimpleNamespace(path=lambda: self.path)

    def localizedName(self):
        return self.name

    def activationPolicy(self):
        return self.policy

    def processIdentifier(self):
        return self.pid

    def isHidden(self):
        if self.shown_at is not None and self.mac.clock >= self.shown_at:
            self.hidden = False
        return self.hidden

    def unhide(self):
        self.shown_at = self.mac.clock + self.mac.slide_s

    def activateWithOptions_(self, options):
        assert options == 0
        self.mac.did.append(("activate", self.pid))
        if self.listens:
            self.mac.bring(self)
        return True


class Mac:
    def __init__(self):
        self.windows: list[Win] = []  # topmost first
        self.apps: dict[int, App] = {}
        self.front: App | None = None
        self.did: list[tuple] = []
        self.numbers = True  # whether _AXUIElementGetWindow is there
        self.clock = self.slide_s = 0.0  # how long the way to another Space takes

    def app(self, pid, path, name, policy=0):
        self.apps[pid] = App(self, pid, path, name, policy)
        return self.apps[pid]

    def win(self, *a, **k):
        self.windows.append(Win(*a, **k))
        return self.windows[-1]

    def bring(self, app):
        self.front = app
        if not self.slide_s:
            self.arrive()
        self.windows.sort(key=lambda w: w.app is not app)

    def arrive(self):
        for w in app_windows(self, self.front):
            w.elsewhere = False

    def sleep(self, seconds):
        self.clock += seconds
        if self.clock >= self.slide_s and self.front:
            self.arrive()

    # ---- window server

    def rows(self, windows):
        return [{"n": w.id, "p": w.app.pid, "o": w.app.name, "l": w.layer, "a": w.alpha,
                 "b": w.box, **({"t": w.title} if w.title is not None else {})} for w in windows]

    def copy_info(self, option, relative_to):
        assert option & 16 and relative_to == 0
        return self.rows([w for w in self.windows if w.on_screen or not option & 1])

    def describe(self, ids):
        assert isinstance(ids, tuple)
        return self.rows([w for w in self.windows if w.id in ids])

    # ---- accessibility

    def read(self, element, attribute, _none):
        if isinstance(element, App):
            return self.read_app(element, attribute)
        if not isinstance(element, Win):
            return (OK, element.enabled) if attribute == "AXEnabled" else (UNSUPPORTED, None)
        found = {"AXTitle": element.ax_title, "AXMinimized": element.minimized,
                 "AXPosition": element.box[:2], "AXSize": element.box[2:],
                 "AXMain": element.app.focus is element, "AXFullScreen": element.full_screen,
                 **element.buttons}
        return (OK, found[attribute]) if found.get(attribute) is not None else (NO_VALUE, None)

    def read_app(self, app, attribute):
        if app.error != OK:
            return app.error, None
        if attribute == "AXWindows":
            return OK, tuple(w for w in app_windows(self, app)
                             if not (w.elsewhere or w.kept or w.loose))
        if attribute in ("AXFocusedWindow", "AXMainWindow"):
            return (OK, app.focus) if app.focus else (NO_VALUE, None)
        found = app.attributes.get(attribute)
        return (OK, found) if found is not None else (UNSUPPORTED, None)

    def write(self, element, attribute, value):
        name = element.pid if isinstance(element, App) else element.id
        if isinstance(element, App) and element.error != OK:
            return element.error
        self.did.append((attribute, name, value))
        if attribute == "AXFrontmost":
            if element.misses or element.hidden:
                element.misses = max(0, element.misses - 1)
            else:
                self.bring(element)
        elif isinstance(element, App):
            element.attributes[attribute] = value
        elif attribute == "AXMinimized":
            if element.fixed:
                return UNSUPPORTED
            element.minimized = value
        elif not (element.fixed or (element.one_size and attribute == "AXSize")):
            x, y, w, h = element.box
            element.box = (*value, w, h) if attribute == "AXPosition" else (x, y, *value)
        return OK

    def perform(self, element, action):
        if isinstance(element, Win):
            assert action == "AXRaise"
            self.did.append((action, element.id))
            element.app.focus = element
            self.windows.remove(element)
            self.windows.insert(0, element)
            return OK
        self.did.append((action, element.window.id, element.name))
        if element.name == "AXMinimizeButton":
            element.window.minimized = True
        if (action, element.name) == ("AXZoomWindow", "AXZoomButton"):
            element.window.box = SCREEN
        return OK


def app_windows(mac, app):
    return [w for w in mac.windows if w.app is app]


@pytest.fixture
def mac():
    return Mac()


@pytest.fixture
def windows(mac, monkeypatch):
    def rect(box, _none):
        if not box:
            return False, None
        x, y, w, h = box
        return True, SimpleNamespace(origin=SimpleNamespace(x=x, y=y),
                                     size=SimpleNamespace(width=w, height=h))

    def value(raw, kind, _none):
        return True, (SimpleNamespace(x=raw[0], y=raw[1]) if kind == 1
                      else SimpleNamespace(width=raw[0], height=raw[1]))

    workspace = SimpleNamespace(frontmostApplication=lambda: mac.front,
                                runningApplications=lambda: list(mac.apps.values()))
    module = mac_fakes.load(
        monkeypatch, "windows",
        objc=SimpleNamespace(autorelease_pool=contextlib.nullcontext, pyobjc_id=lambda e: e),
        Foundation=SimpleNamespace(NSBundle=None, NSDictionary=None, NSFileManager=None,
                                   NSLocale=None),
        AppKit=SimpleNamespace(
            NSApplicationActivationPolicyRegular=0, NSApplicationActivationPolicyProhibited=2,
            NSRunningApplication=SimpleNamespace(
                runningApplicationWithProcessIdentifier_=mac.apps.get),
            NSWorkspace=SimpleNamespace(sharedWorkspace=lambda: workspace)),
        ApplicationServices=SimpleNamespace(
            **AX_NAMES, AXUIElementCopyAttributeValue=mac.read,
            AXUIElementCreateApplication=lambda pid: mac.apps[pid],
            AXUIElementPerformAction=mac.perform, AXUIElementSetAttributeValue=mac.write,
            AXUIElementSetMessagingTimeout=lambda e, s: OK,
            AXValueCreate=lambda kind, pair: pair, AXValueGetValue=value),
        Quartz=SimpleNamespace(
            CGRectMakeWithDictionaryRepresentation=rect, CGWindowListCopyWindowInfo=mac.copy_info,
            CGWindowListCreateDescriptionFromArray=mac.describe, kCGNullWindowID=0,
            kCGWindowListOptionAll=0, kCGWindowListOptionOnScreenOnly=1,
            kCGWindowListExcludeDesktopElements=16, kCGWindowAlpha="a", kCGWindowBounds="b",
            kCGWindowLayer="l", kCGWindowName="t", kCGWindowNumber="n", kCGWindowOwnerName="o",
            kCGWindowOwnerPID="p"))
    monkeypatch.setattr(module, "_number",
                        lambda e: e.id if mac.numbers and isinstance(e, Win) else 0)
    native = SimpleNamespace(monitor_at=lambda p: SimpleNamespace(
        rect=(0, 0, 1440, 900), work=(0, 25, 1440, 840)))
    monkeypatch.setitem(sys.modules, "tandem.mac.native", native)
    monkeypatch.setattr(module, "open_bundle", lambda path: mac.did.append(("open", path)))
    monkeypatch.setattr(module.os, "getpid", lambda: ME)
    for limit in ("_ANSWER_S", "_SHOW_WAIT_S", "_RESIZE_WAIT_S"):
        monkeypatch.setattr(module, limit, 0.03)
    return module


@pytest.fixture
def chrome(mac):
    return mac.app(10, "/Applications/Google Chrome.app", "Google Chrome")


@pytest.fixture
def notes(mac):
    return mac.app(20, "/System/Applications/Notes.app", "Notizen")


def ids(found):
    return [w.hwnd for w in found]


# ------------------------------------------------------------------------------ the list

def test_the_list_is_topmost_first_and_names_the_app_two_ways(mac, windows, chrome, notes):
    mac.win(1, notes, "Einkauf")
    mac.win(2, chrome, "Inbox")
    found = windows.list_windows()
    assert ids(found) == [1, 2]
    assert (found[0].process, found[0].app, found[0].title) == ("notes", "Notizen", "Einkauf")
    assert (found[1].pid, found[1].aumid, found[1].minimized, found[1].elevated) == (
        10, None, False, False)


def test_menus_overlays_and_our_own_windows_are_not_listed(mac, windows, chrome):
    me = mac.app(ME, "/Applications/tandem.app", "tandem", policy=1)
    agent = mac.app(30, "/System/Library/CoreServices/Agent.app", "Agent", policy=2)
    mac.win(1, me, "Setup")
    mac.win(2, chrome, "a menu", layer=101)
    mac.win(3, chrome, "invisible", alpha=0)
    mac.win(4, agent, "something")
    mac.win(5, chrome, "Inbox")
    assert ids(windows.list_windows()) == [5]
    assert ids(windows.list_windows(include_own=True)) == [1, 5]


def test_untitled_windows_count_only_when_accessibility_knows_them(mac, windows, chrome):
    mac.win(1, chrome, "")
    mac.win(2, chrome, None, loose=True)  # a tooltip
    mac.win(3, chrome, None, ax_title="Inbox")
    assert {w.hwnd: w.title for w in windows.list_windows()} == {1: "Google Chrome", 3: "Inbox"}


def test_minimized_and_hidden_windows_follow_the_ones_you_see(mac, windows, chrome, notes):
    mac.win(1, notes, "Einkauf", minimized=True)
    mac.win(2, chrome, "Inbox")
    mail = mac.app(30, "/System/Applications/Mail.app", "Mail")
    mac.win(3, mail, "Posteingang")
    mail.hidden = True
    found = windows.list_windows()
    assert ids(found) == [2, 1, 3]
    assert [w.minimized for w in found] == [False, True, False]


def test_background_tabs_and_closed_windows_are_left_out(mac, windows, chrome):
    mac.win(1, chrome, "Inbox")
    mac.win(2, chrome, "a closed window", kept=True)
    assert ids(windows.list_windows()) == [1]


def test_an_app_that_is_only_on_another_space_is_listed_last(mac, windows, chrome, notes):
    mac.win(1, notes, "Einkauf", elsewhere=True)
    mac.win(2, notes, "tiny", (0, 0, 20, 20), elsewhere=True)
    mac.win(3, chrome, "Inbox")
    assert ids(windows.list_windows()) == [3, 1]


def test_without_accessibility_what_is_on_screen_is_still_listed(mac, windows, chrome, notes):
    chrome.error = notes.error = DENIED
    mac.win(1, notes, "Einkauf")
    mac.win(2, chrome, "Inbox")
    assert ids(windows.list_windows()) == [1, 2]


def test_a_program_without_a_bundle_has_its_own_name(mac, windows):
    mac.win(1, mac.app(40, "/usr/local/bin/Thing", "Thing"), "Window")
    mac.win(2, SimpleNamespace(pid=41, name="Ghost", hidden=False), "Window")
    assert [w.process for w in windows.list_windows()] == ["thing", "ghost"]


def test_an_invisible_mark_in_a_name_is_dropped(mac, windows):
    mac.win(1, mac.app(40, "/Applications/\u200eWhatsApp.app", "\u200eWhatsApp"), "Chats")
    (w,) = windows.list_windows()
    assert (w.process, w.app) == ("whatsapp", "WhatsApp")


# ------------------------------------------------------------------------ the one in front

def test_the_window_in_front_is_the_one_with_the_keyboard(mac, windows, chrome):
    mac.win(1, chrome, "Inbox")
    chrome.focus = mac.win(2, chrome, "Settings")
    assert windows.foreground_hwnd() == 0
    mac.front = chrome
    assert windows.foreground_hwnd() == 2
    mac.numbers = False
    mac.windows[1].box = (5, 5, 400, 300)
    assert windows.foreground_hwnd() == 2


def test_an_app_in_front_without_a_window_has_none(mac, windows, notes):
    mac.win(1, notes, "Einkauf")
    mac.front = notes  # the desktop, for one, belongs to Finder
    assert windows.foreground_hwnd() == 0
    notes.error = DENIED  # can't be asked: then the topmost one of that app
    assert windows.foreground_hwnd() == 1


def test_window_pid_and_exists(mac, windows, chrome):
    mac.win(1, chrome, "Inbox")
    assert windows.window_pid(1) == 10 and windows.exists(1)
    for gone in (2, 0, -1, 2**40):
        assert windows.window_pid(gone) == 0 and not windows.exists(gone)


# ------------------------------------------------------------------------------- activate

def test_activate_raises_that_window_and_its_app(mac, windows, chrome, notes):
    mac.win(1, notes, "Einkauf")
    mac.win(2, chrome, "Inbox")
    mac.win(3, chrome, "GitHub")
    mac.front = notes
    assert windows.activate(3)
    assert mac.did == [("AXRaise", 3), ("AXFrontmost", 10, True)]
    assert mac.front is chrome and mac.windows[0].id == 3


def test_activate_takes_a_window_out_of_the_dock_and_shows_a_hidden_app(mac, windows, chrome):
    mac.win(1, chrome, "Inbox", minimized=True)
    chrome.hidden = True
    assert windows.activate(1)
    assert not mac.windows[0].minimized and not chrome.hidden


def test_without_accessibility_the_app_is_asked(mac, windows, chrome, notes, monkeypatch):
    mac.win(1, notes, "Einkauf")
    mac.win(2, chrome, "Inbox")
    mac.front, chrome.error = notes, DENIED
    monkeypatch.setattr(windows, "_wait", lambda reached, s: bool(reached()))
    assert windows.activate(2)
    assert mac.did == [("activate", 10)] and mac.front is chrome


def test_activate_says_so_when_nothing_helps(mac, windows, chrome, notes, monkeypatch):
    mac.win(1, notes, "Einkauf")
    mac.win(2, chrome, "Inbox")
    mac.front, chrome.listens = notes, False
    monkeypatch.setattr(windows, "_make_frontmost", lambda app: None)
    monkeypatch.setattr(windows, "_wait", lambda reached, s: bool(reached()))
    assert windows.activate(2) is False
    assert mac.did[-1] == ("open", "/Applications/Google Chrome.app")
    assert windows.activate(77) is False


def test_activate_goes_to_another_space(mac, windows, chrome, notes):
    mac.win(1, notes, "Einkauf")
    mac.win(2, chrome, "Inbox", elsewhere=True)
    mac.front = notes
    assert windows.activate(2) and mac.front is chrome


def test_the_slide_to_another_space_is_waited_for(mac, windows, chrome, notes, monkeypatch):
    mac.win(1, notes, "Einkauf")
    w = mac.win(2, chrome, "Inbox", elsewhere=True)
    mac.front, chrome.focus, mac.slide_s = notes, w, 1.2  # the app says it has the keyboard
    monkeypatch.setattr(windows, "time", SimpleNamespace(monotonic=lambda: mac.clock,
                                                         sleep=mac.sleep))
    assert windows.activate(2) and w.on_screen
    assert mac.did == [("AXFrontmost", 10, True)]


def test_a_hidden_app_is_brought_forward_once_it_shows_itself(
        mac, windows, chrome, notes, monkeypatch):
    mac.win(1, notes, "Einkauf")
    mac.win(2, chrome, "Inbox")
    mac.front, chrome.hidden, mac.slide_s = notes, True, 0.4
    monkeypatch.setattr(windows, "_SHOW_WAIT_S", 1)
    monkeypatch.setattr(windows, "time", SimpleNamespace(monotonic=lambda: mac.clock,
                                                         sleep=mac.sleep))
    assert windows.activate(2)
    assert mac.did == [("AXRaise", 2), ("AXFrontmost", 10, True)]


def test_a_lost_request_is_made_again(mac, windows, chrome, notes, monkeypatch):
    mac.win(1, notes, "Einkauf")
    mac.win(2, chrome, "Inbox")
    mac.front, chrome.listens, chrome.misses = notes, False, 1
    monkeypatch.setattr(windows, "_wait", lambda reached, s: bool(reached()))
    assert windows.activate(2) and mac.front is chrome
    assert [d[0] for d in mac.did if d[0] != "AXRaise"] == ["AXFrontmost", "activate",
                                                            "AXFrontmost"]


def test_activate_looks_once_more_at_the_end(mac, windows, chrome, notes, monkeypatch):
    mac.win(1, notes, "Einkauf")
    w = mac.win(2, chrome, "Inbox", elsewhere=True)
    other = mac.win(3, chrome, "a palette on top")
    mac.front, chrome.focus, mac.slide_s = notes, other, 9

    def too_late(reached, seconds):
        assert not reached()
        if mac.did[-1][0] == "open":
            w.elsewhere, chrome.focus = False, w
        return False

    monkeypatch.setattr(windows, "_wait", too_late)
    assert windows.activate(2)


# --------------------------------------------------------------- minimize, maximize, close

def test_minimize(mac, windows, chrome):
    w = mac.win(1, chrome, "Inbox")
    assert windows.minimize(1) and w.minimized
    full = mac.win(2, chrome, "Film", full_screen=True)
    assert windows.minimize(2) is False and not full.minimized
    own_way = mac.win(3, chrome, "Player", fixed=True)
    assert windows.minimize(3) and own_way.minimized
    own_way.minimized, own_way.buttons["AXMinimizeButton"].enabled = False, False
    assert windows.minimize(3) is False


def test_maximize_fills_the_screen_and_brings_it_forward(mac, windows, chrome):
    w = mac.win(1, chrome, "Inbox", minimized=True)
    assert windows.maximize(1)
    assert w.box == SCREEN and not w.minimized and mac.front is chrome
    mac.did.clear()
    assert windows.maximize(1)  # already as big as it gets
    assert not any(what in ("AXSize", "AXPosition") for what, *_ in mac.did)


def test_maximize_never_uses_full_screen(mac, windows, chrome):
    fixed = mac.win(1, chrome, "Inbox", fixed=True)
    assert windows.maximize(1) and fixed.box == SCREEN
    assert ("AXZoomWindow", 1, "AXZoomButton") in mac.did
    assert not any(d[0] in ("AXPress", "AXFullScreen") for d in mac.did)
    film = mac.win(2, chrome, "Film", full_screen=True)
    assert windows.maximize(2) and film.full_screen and film.box != SCREEN


def test_a_full_screen_window_accessibility_does_not_know_is_as_big_as_it_gets(
        mac, windows, chrome):
    mac.win(1, chrome, "Film", (0, 0, 1440, 900), loose=True)
    assert windows.maximize(1) and mac.front is chrome
    assert mac.did == [("AXFrontmost", 10, True)]
    assert windows.minimize(1) is False


def test_a_window_that_reaches_behind_the_dock_is_done_when_it_fits(mac, windows, chrome):
    w = mac.win(1, chrome, "Inbox", (0, 25, 1440, 875))
    assert windows.maximize(1) and w.box == SCREEN
    assert not any(d[0] == "AXZoomWindow" for d in mac.did)


def test_a_window_that_is_almost_in_place_is_put_there(mac, windows, chrome):
    w = mac.win(1, chrome, "Inbox", (0, 40, 1440, 815))
    assert windows.maximize(1) and w.box == SCREEN
    assert not any(d[0] == "AXZoomWindow" for d in mac.did)


@pytest.mark.parametrize("sort", ["fixed", "one_size"])
def test_a_window_that_cannot_grow_stays_where_it_was(mac, windows, chrome, sort):
    w = mac.win(1, chrome, "Inbox", (600, 300, 230, 408), **{sort: True})
    w.buttons["AXZoomButton"].enabled = False
    assert windows.maximize(1) is False
    assert w.box == (600, 300, 230, 408)


def test_animated_resizing_is_off_only_meanwhile(mac, windows, chrome):
    mac.win(1, chrome, "Inbox")
    chrome.attributes["AXEnhancedUserInterface"] = True
    assert windows.maximize(1)
    switched = [d[2] for d in mac.did if d[0] == "AXEnhancedUserInterface"]
    assert switched == [False, True]


def test_close_presses_the_red_button(mac, windows, chrome):
    mac.win(1, chrome, "Inbox")
    assert windows.close(1)
    assert mac.did == [("AXPress", 1, "AXCloseButton")]


def test_close_leaves_our_own_and_blocked_windows_alone(mac, windows, chrome):
    mac.win(1, mac.app(ME, "/Applications/tandem.app", "tandem"), "Setup")
    w = mac.win(2, chrome, "Inbox")
    w.buttons["AXCloseButton"].enabled = False  # a dialog of its own is open
    assert not windows.close(1) and not windows.close(2) and not windows.close(77)
    assert mac.did == []


@pytest.mark.parametrize("error", [DENIED, BUSY])
def test_nothing_is_touched_without_accessibility_or_an_answer(mac, windows, chrome, error):
    mac.win(1, chrome, "Inbox")
    chrome.error = error
    assert not windows.minimize(1) and not windows.maximize(1) and not windows.close(1)
    assert mac.did == []


def test_an_app_that_has_just_started_is_asked_again(mac, windows, chrome, monkeypatch):
    mac.win(1, chrome, "Inbox")
    chrome.error = BUSY
    monkeypatch.setattr(windows, "_ANSWER_S", 1)
    monkeypatch.setattr(windows.time, "sleep", lambda s: setattr(chrome, "error", OK))
    assert windows.close(1)


# --------------------------------------------------- without the undocumented number function

def test_without_numbers_place_and_title_find_the_window(mac, windows, chrome):
    mac.numbers = False
    mac.win(1, chrome, "Inbox")
    mac.win(2, chrome, "GitHub")  # same place
    mac.win(3, chrome, "Mail", (5, 5, 300, 300), ax_title="Mail - Personal")
    for hwnd in (2, 3):
        mac.did.clear()
        assert windows.close(hwnd) and mac.did == [("AXPress", hwnd, "AXCloseButton")]


def test_without_numbers_an_unsure_match_touches_nothing(mac, windows, chrome):
    mac.numbers = False
    mac.win(1, chrome, None, ax_title="Inbox")
    mac.win(2, chrome, None, ax_title="GitHub")
    assert windows.close(2) is False and mac.did == []


def test_the_number_function_may_be_missing(windows, monkeypatch):
    windows._number_function.cache_clear()
    monkeypatch.setattr(windows.ctypes, "CDLL", lambda path: SimpleNamespace())
    assert windows._number_function() is None
    windows._number_function.cache_clear()
