"""What tandem reads from other apps on a Mac, against a make-believe one: a window server, and
apps whose controls are plain objects with Accessibility attributes."""

from __future__ import annotations

import contextlib
import threading
import time
from types import SimpleNamespace

import pytest

from tandem.contracts import TargetInfo
from tandem.guardian import starts_programs

from . import mac_fakes

FAILURE, INVALID, BUSY, UNSUPPORTED, DENIED, NO_VALUE = (
    -25200, -25202, -25204, -25205, -25211, -25212)
POINT, SIZE, ERROR = 1, 2, 5
ME = 999
SCREEN = (0, 0, 1440, 900)


def ident(p):
    return p


class Value:
    """An AXValue: a point, a size, or the reason why there is none."""

    def __init__(self, kind, inner):
        self.kind, self.inner = kind, inner


class El:
    """A control. Attributes are written without the "AX"; a number is an error."""

    def __init__(self, role, *children, box=(0, 0, 10, 10), pid=50, **attributes):
        self.pid, self.box, self.dead = pid, box, 0
        self.attributes = {"AXRole": role, "AXChildren": list(children),
                           **{f"AX{k}": v for k, v in attributes.items()}}
        if box:
            x0, y0, x1, y1 = box
            self.attributes["AXPosition"] = Value(POINT, SimpleNamespace(x=x0, y=y0))
            self.attributes["AXSize"] = Value(SIZE, SimpleNamespace(width=x1 - x0,
                                                                    height=y1 - y0))
        for child in children:
            child.attributes["AXParent"] = self

    def get(self, name):
        if self.dead:
            return self.dead, None
        found = self.attributes.get(name)
        if isinstance(found, int) and found < 0:
            return found, None
        return (UNSUPPORTED if name not in self.attributes else NO_VALUE if found is None
                else 0), found

    def everything(self):
        yield self
        for child in self.attributes["AXChildren"]:
            yield from child.everything()


class App(El):
    def __init__(self, mac, pid, path, *windows):
        super().__init__("AXApplication", *windows, box=None, pid=pid)
        self.path, self.set, self.asked = path, [], 0
        for window in windows:
            for el in window.everything():
                el.pid = pid
                el.attributes.setdefault("AXWindow", window)
        if windows:
            self.attributes["AXFocusedWindow"] = windows[0]
        mac.apps[pid] = self


class Mac:
    def __init__(self):
        self.apps, self.windows = {}, []
        self.front = self.workspace_front = 0
        self.process_manager = True
        self.focus = None  # what the system-wide element says
        self.hits = []  # what is under the pointer, asked again and again
        self.trusted = True
        self.secure_pid = None
        self.key_window = None
        self.many = True  # whether several attributes can be asked at once
        self.system = El("AXSystemWide", box=None)
        self.system.get = self._system
        self.timeouts = []

    def _system(self, name):
        if not self.trusted:
            return DENIED, None
        if isinstance(self.focus, int):
            return self.focus, None
        return (0, self.focus) if self.focus is not None else (NO_VALUE, None)

    def window(self, id, pid, box=(100, 100, 900, 700), layer=0, title="", alpha=1.0):
        self.windows.append({
            "number": id, "pid": pid, "layer": layer, "title": title, "alpha": alpha,
            "bounds": {"X": box[0], "Y": box[1], "Width": box[2] - box[0],
                       "Height": box[3] - box[1]}})

    # ---- Accessibility

    def ask(self, el, name, _none):
        return el.get(name) if self.trusted else (DENIED, None)

    def ask_many(self, el, names, options, _none):
        if not self.trusted or el.dead:
            return el.dead or DENIED, None
        if not self.many:
            return FAILURE, None
        answers = [el.get(n) for n in names]
        return 0, [Value(ERROR, code) if code else v for code, v in answers]

    def hit(self, root, x, y, _none):
        if not self.trusted:
            return DENIED, None
        if root is self.system:
            el = self.hits.pop(0) if len(self.hits) > 1 else self.hits[0] if self.hits else None
        else:
            root.asked += 1
            el = root.attributes.get("hit")
        if isinstance(el, int):
            return el, None
        return (0, el) if el is not None else (NO_VALUE, None)

    def put(self, el, name, value):
        el.set.append((name, value))
        answer = el.attributes.get("answer", 0)
        if answer != BUSY:
            el.attributes[name] = value
        return answer

    def process(self, pid):
        app = self.apps.get(pid)
        if app is None:
            return None
        url = SimpleNamespace(path=lambda: app.path)
        bundled = app.path.endswith((".app", ".xpc"))
        return SimpleNamespace(bundleURL=lambda: url if bundled else None,
                               executableURL=lambda: url)

    def displays(self, p, n, *_):
        return (0, [7], 1) if 0 <= p[0] < SCREEN[2] and 0 <= p[1] < SCREEN[3] else (0, [], 0)


def frameworks(mac):
    ax = SimpleNamespace(
        AXUIElementRef=El, AXValueRef=Value, kAXErrorSuccess=0, kAXErrorNoValue=NO_VALUE,
        kAXErrorCannotComplete=BUSY, kAXErrorInvalidUIElement=INVALID,
        kAXErrorAPIDisabled=DENIED, kAXErrorAttributeUnsupported=UNSUPPORTED,
        kAXErrorNotImplemented=-25208, kAXValueTypeAXError=ERROR,
        AXUIElementCreateSystemWide=lambda: mac.system,
        AXUIElementCreateApplication=lambda pid: mac.apps[pid],
        AXUIElementSetMessagingTimeout=lambda el, s: mac.timeouts.append((el, s)),
        AXUIElementCopyAttributeValue=mac.ask, AXUIElementCopyMultipleAttributeValues=mac.ask_many,
        AXUIElementCopyElementAtPosition=mac.hit, AXUIElementSetAttributeValue=mac.put,
        AXUIElementGetPid=lambda el, _: (0, el.pid), AXIsProcessTrusted=lambda: mac.trusted,
        AXValueGetType=lambda v: v.kind, AXValueGetValue=lambda v, kind, _: (True, v.inner),
    )
    if mac.process_manager:
        ax.GetFrontProcess = lambda _: (0, ("serial", mac.front))
        ax.GetProcessPID = lambda serial, _: (0, serial[1])
    running = SimpleNamespace(
        runningApplicationWithProcessIdentifier_=mac.process,
        currentApplication=lambda: SimpleNamespace(isActive=lambda: mac.front == ME))
    workspace = SimpleNamespace(frontmostApplication=lambda: SimpleNamespace(
        processIdentifier=lambda: mac.workspace_front))
    clicked = SimpleNamespace(windowNumberAtPoint_belowWindowWithWindowNumber_=lambda p, below: 0)
    appkit = SimpleNamespace(
        NSRunningApplication=running, NSWindow=clicked, NSWindowStyleMaskNonactivatingPanel=128,
        NSWorkspace=SimpleNamespace(sharedWorkspace=lambda: workspace),
        NSApplicationActivationPolicyRegular=0,
        NSApp=lambda: SimpleNamespace(keyWindow=lambda: mac.key_window, isActive=lambda: False))
    keys = {"kCGWindowNumber": "number", "kCGWindowOwnerPID": "pid", "kCGWindowLayer": "layer",
            "kCGWindowName": "title", "kCGWindowAlpha": "alpha", "kCGWindowBounds": "bounds"}
    area = SimpleNamespace(origin=SimpleNamespace(x=0.0, y=0.0),
                           size=SimpleNamespace(width=1440.0, height=900.0))
    quartz = SimpleNamespace(
        **keys, kCGWindowListOptionOnScreenOnly=1, kCGNullWindowID=0,
        CGWindowListCopyWindowInfo=lambda options, _: list(mac.windows),
        CGGetDisplaysWithPoint=mac.displays, CGDisplayBounds=lambda d: area,
        CGMainDisplayID=lambda: 7,
        CGSessionCopyCurrentDictionary=lambda: (
            {"kCGSSessionSecureInputPID": mac.secure_pid} if mac.secure_pid else {}))
    foundation = SimpleNamespace(NSBundle=None, NSDictionary=None, NSFileManager=None,
                                 NSLocale=None)
    return {"ApplicationServices": ax, "AppKit": appkit, "Quartz": quartz,
            "Foundation": foundation,
            "objc": SimpleNamespace(autorelease_pool=contextlib.nullcontext)}


@pytest.fixture
def mac():
    return Mac()


@pytest.fixture
def make(mac, monkeypatch):
    """Starts an inspector on the make-believe Mac, as late as the test likes."""
    made = []

    def start(**kwargs):
        monkeypatch.setattr("os.getpid", lambda: ME)
        module = mac_fakes.load(monkeypatch, "inspect", **frameworks(mac))
        monkeypatch.setattr(module, "HIT_AGAIN_S", 0.0)
        monkeypatch.setattr(module, "WEB_WAIT_S", 0.3)
        monkeypatch.setattr(module, "WAKE_S", 0.2)
        inspector = module.AxInspector(**kwargs)
        inspector.module = module
        made.append(inspector)
        return inspector

    yield start
    for inspector in made:
        inspector.close()


def mail(mac, *controls, path="/Applications/Mail.app", title="Inbox", pid=50, **window):
    """An app in front with one window."""
    app = App(mac, pid, path, El("AXWindow", *controls, Title=title, box=(100, 100, 900, 700),
                                 **{"Subrole": "AXStandardWindow", **window}))
    mac.window(pid * 10, pid, title=title)
    mac.front = pid
    return app


# --------------------------------------------------------------------------- names for things


@pytest.mark.parametrize(("role", "subrole", "want"), [
    ("AXButton", "", "ButtonControl"),
    ("AXTextField", "AXSecureTextField", "EditControl"),
    ("AXTextArea", "", "EditControl"),
    ("AXLink", "", "HyperlinkControl"),
    ("AXWebArea", "", "DocumentControl"),
    ("AXPopUpButton", "", "ComboBoxControl"),
    ("AXMenuBarItem", "", "MenuItemControl"),
    ("AXRadioButton", "AXTabButton", "TabItemControl"),
    ("AXCheckBox", "AXToggle", "ButtonControl"),
    ("AXRow", "AXOutlineRow", "TreeItemControl"),
    ("AXSheet", "", "WindowControl"),
    ("AXSomethingNew", "", "CustomControl"),
])
def test_roles_have_windows_names(make, role, subrole, want):
    assert make().module.control_type(role, subrole) == want


def test_programs_are_called_what_their_app_is_called(mac, make):
    App(mac, 1, "/Applications/Google Chrome.app")
    App(mac, 2, "/Applications/\u200eWhatsApp.app")
    App(mac, 3, "/usr/local/bin/Alacritty")
    name = make().module.process_name_for
    assert [name(1), name(2), name(3)] == ["google chrome", "whatsapp", "alacritty"]
    assert name(1) == "google chrome"  # cached
    assert name(0) == name(-5) == ""


def test_which_browser_is_inside_an_app(tmp_path, make):
    def app(name, *inside):
        for path in inside:
            (tmp_path / name / "Contents" / path).mkdir(parents=True)
        return str(tmp_path / name)

    engine = make().module.web_engine
    assert engine(app("Slack.app", "Frameworks/Electron Framework.framework")) == "electron"
    helper = "Helpers/Google Chrome Helper (Renderer).app"
    assert engine(app("Google Chrome.app", "Frameworks/Google Chrome Framework.framework/"
                                           f"Versions/140.0/{helper}")) == "chromium"
    assert engine(app("Firefox.app", "MacOS/XUL")) == "gecko"
    assert engine(app("Mail.app", "Frameworks/Something.framework")) == ""
    assert engine("/nowhere") == ""


# --------------------------------------------------------------------------- the pointer


def test_target_at_describes_the_control(mac, make):
    send = El("AXButton", Description="Send", Identifier="sendMessage", box=(200, 150, 260, 180))
    mail(mac, send, title="New Message")
    mac.hits = [send]
    assert make().target_at((210, 160)) == TargetInfo(
        name="Send", control_type="ButtonControl", automation_id="sendMessage",
        process_name="mail", process_id=50, window_title="New Message",
        bounds=(200, 150, 260, 180))


def test_a_click_on_a_label_is_judged_by_the_button_around_it(mac, make):
    icon = El("AXImage")
    words = El("AXStaticText", Value="Pay now")
    prose = El("AXStaticText", Value="Hello")
    mail(mac, El("AXButton", El("AXGroup", icon), words), El("AXWebArea", prose, Title="Page"))
    insp = make()
    for hit, want in ((icon, ("ButtonControl", "Pay now")), (words, ("ButtonControl", "Pay now")),
                      (prose, ("TextControl", "Hello"))):
        mac.hits = [hit]
        info = insp.target_at((1, 1))
        assert (info.control_type, info.name) == want


def test_a_nameless_button_says_less_than_its_label(mac, make):
    icon = El("AXImage", Description="paper plane")
    button = El("AXButton", icon)
    button.attributes["AXChildren"] = []  # it doesn't admit to having one
    mail(mac, button)
    mac.hits = [icon]
    assert make().target_at((1, 1)).name == "paper plane"


def test_a_file_in_finder_is_named_by_its_row(mac, make):
    icon, name = El("AXImage", Description="document"), El("AXTextField", Value="setup.command")
    row = El("AXRow", El("AXCell", icon, name), El("AXCell", El("AXStaticText", Value="4 KB")),
             Subrole="AXOutlineRow")
    mail(mac, row, path="/System/Library/CoreServices/Finder.app", title="Downloads")
    mac.hits = [name]
    info = make().target_at((1, 1))
    assert (info.control_type, info.name) == ("TreeItemControl", "setup.command")


@pytest.mark.parametrize("part", ["cell", "text"])
def test_every_column_of_a_file_in_finder_is_that_file(mac, make, part):
    size = El("AXStaticText", Value="4 KB")
    cell = El("AXCell", size, Description="4 KB")
    row = El("AXRow", El("AXCell", El("AXTextField", Value="setup.command")), cell,
             Subrole="AXOutlineRow")
    finder = mail(mac, row, path="/System/Library/CoreServices/Finder.app", title="Downloads")
    mac.hits = [cell if part == "cell" else size]
    insp = make()
    info = insp.target_at((1, 1))
    assert (info.control_type, info.name) == ("TreeItemControl", "setup.command")
    finder.path = "/Applications/Numbers.app"  # elsewhere a cell is a thing of its own
    insp.module._path_cache.clear()
    assert insp.target_at((1, 1)).name == "4 KB"


def test_a_file_in_finders_columns_says_its_name_differently(mac, make):
    name = El("AXTextField", Value="setup.command", Filename="setup.command",
              box=(200, 200, 300, 220))
    secret = El("AXTextField", Subrole="AXSecureTextField", Filename="no", box=(1, 1, 2, 2))
    area = (110, 110, 800, 600)
    mail(mac, El("AXList", El("AXGroup", name, box=area), box=area), secret,
         path="/System/Library/CoreServices/Finder.app", title="Downloads")
    insp = make()
    mac.hits = [name]
    info = insp.target_at((1, 1))
    assert (info.control_type, info.name) == ("EditControl", "setup.command")
    mac.hits = [secret]
    assert insp.target_at((1, 1)).name == ""
    assert 'Edit "setup.command"' in insp.outline(max_nodes=9, to_frame=ident)


def test_what_is_typed_in_a_box_is_not_its_name(mac, make):
    label = El("AXStaticText", Value="Card number")
    box = El("AXTextField", Value="4111 1111", TitleUIElement=label)
    bare = El("AXTextField", Value="private", PlaceholderValue="Search")
    mail(mac, label, box, bare)
    insp = make()
    mac.hits = [box]
    assert insp.target_at((1, 1)).name == "Card number"
    mac.hits = [bare]
    info = insp.target_at((1, 1))
    assert info.name == "Search" and info.value is None
    assert "private" not in repr(info)


def test_a_page_in_safari_belongs_to_safari(mac, make):
    link = El("AXLink", Title="Unsubscribe")
    app = mail(mac, link, path="/Applications/Safari.app")
    App(mac, 51, "/System/WebKit.framework/XPCServices/com.apple.WebKit.WebContent.xpc")
    link.pid = 51
    mac.hits = [link]
    insp = make()
    assert insp.target_at((1, 1)).process_name == "safari"
    link.attributes["AXWindow"] = None  # it won't say whose window it is in
    info = insp.target_at((1, 1))
    assert (info.process_name, info.process_id) == ("safari", app.pid)


def test_our_overlay_is_not_what_gets_clicked(mac, make):
    send = El("AXButton", Title="Send")
    app = mail(mac, send)
    app.attributes["hit"] = send
    ours = App(mac, ME, "/Applications/tandem.app")
    mac.windows.insert(0, dict(mac.windows[0], number=1, pid=ME, layer=25, bounds={
        "X": 0, "Y": 0, "Width": 1440, "Height": 900}))
    mac.hits = [ours]
    assert make().target_at((300, 300)).name == "Send"


def test_our_own_window_is_ours(mac, make):
    mail(mac, El("AXButton", Title="Send"))
    ours = App(mac, ME, "/Applications/tandem.app")
    mac.windows.insert(0, dict(mac.windows[0], number=1, pid=ME, layer=25, bounds={
        "X": 200, "Y": 200, "Width": 300, "Height": 60}))
    mac.hits = [ours]
    info = make().target_at((300, 220))
    assert info.process_id == ME and info.bounds == (200, 200, 500, 260)


def test_macos_knows_best_which_window_a_click_hits(mac, make, monkeypatch):
    send = El("AXButton", Title="Send")
    mail(mac, send).attributes["hit"] = send
    ours = App(mac, ME, "/Applications/tandem.app")
    mac.windows.insert(0, dict(mac.windows[0], number=1, pid=ME, layer=25, bounds={
        "X": 200, "Y": 200, "Width": 300, "Height": 60}))
    mac.hits = [ours]
    insp = make()
    asked = []

    def number(p, below):
        asked.append((p, below))
        return 500

    monkeypatch.setattr(insp.module.AppKit.NSWindow,
                        "windowNumberAtPoint_belowWindowWithWindowNumber_", number)
    assert insp.target_at((300, 220)).name == "Send"
    assert asked == [((300, 680.0), 0)]  # AppKit counts from the bottom


def test_an_app_that_describes_nothing_is_still_an_app(mac, make):
    mail(mac, path="/Applications/Some Game.app", title="Level 3").attributes["hit"] = None
    mac.hits = [NO_VALUE]
    assert make().target_at((300, 300)) == TargetInfo(
        control_type="PaneControl", process_name="some game", process_id=50,
        window_title="Level 3", bounds=(100, 100, 900, 700))


def test_a_hung_app_is_unknown(mac, make):
    app = mail(mac)
    app.attributes["hit"] = BUSY
    mac.hits = [BUSY]
    assert make().target_at((300, 300)) is None
    assert app.asked == 2  # a passing error gets a second try


def test_a_passing_error_gets_a_second_try(mac, make):
    send = El("AXButton", Title="Send")
    mail(mac, send).attributes["hit"] = BUSY
    mac.hits = [BUSY, send]
    assert make().target_at((300, 300)).name == "Send"


def test_nothing_is_known_without_the_permission(mac, make):
    send = El("AXButton", Title="Send")
    mail(mac, send)
    mac.hits, mac.focus, mac.trusted = [send], send, False
    insp = make()
    assert insp.target_at((300, 300)) is None
    assert insp.focused() is None
    assert insp.outline(max_nodes=5, to_frame=ident) == ""
    front = insp.foreground()  # the window server says this much to everybody
    assert (front.process_name, front.window_title) == ("mail", "Inbox")
    assert insp.foreground_hwnd() == 500


def test_apps_that_answer_only_one_question_at_a_time(mac, make):
    send = El("AXButton", Title="Send", Help=FAILURE)
    mail(mac, send)
    mac.hits, mac.many = [send], False
    assert make().target_at((300, 300)).name == "Send"


# --------------------------------------------------------------------------- the keyboard


def test_focused_text_box(mac, make):
    mac.focus = El("AXTextField", Description="Subject", Value="secret plans")
    mail(mac, mac.focus)
    info = make().focused()
    assert (info.control_type, info.name, info.is_password, info.value) == (
        "EditControl", "Subject", False, None)


@pytest.mark.parametrize("attributes", [{"Subrole": "AXSecureTextField"}, {}])
def test_password_fields(mac, make, attributes):
    role = "AXTextField" if attributes else "AXSecureTextField"
    mac.focus = El(role, Description="Password", Value="•••", **attributes)
    mail(mac, mac.focus)
    info = make().focused()
    assert info.is_password and info.control_type == "EditControl" and info.value is None


@pytest.mark.parametrize("many", [True, False])
def test_unknown_when_the_password_flag_cannot_be_read(mac, make, many):
    mac.focus = El("AXTextField", Title="Email", Subrole=FAILURE)
    mail(mac, mac.focus)
    mac.many = many
    assert make().focused() is None  # not "an ordinary field"


def test_the_app_is_asked_when_the_system_does_not_know(mac, make):
    box = El("AXTextArea", Description="Message")
    app = mail(mac, box)
    app.attributes["AXFocusedUIElement"] = box
    mac.focus = BUSY
    assert make().focused().name == "Message"


def test_with_nothing_focused_the_window_is(mac, make):
    mail(mac)
    info = make().focused()
    assert (info.control_type, info.name) == ("WindowControl", "Inbox")


def test_a_password_field_nobody_describes_is_noticed(mac, make):
    page = El("AXWebArea", Title="Sign in")
    app = mail(mac, page, path="/Applications/Google Chrome.app")
    insp = make()
    for vague in (None, page):  # only the window has it, or the page as a whole
        mac.focus, mac.secure_pid = vague, None
        assert not insp.focused().is_password
        mac.secure_pid = app.pid
        assert insp.focused().is_password
    mac.focus, app.dead = None, BUSY
    info = insp.focused()
    assert info.is_password and info.process_name == "google chrome"


@pytest.mark.parametrize("role", ["AXTextArea", "AXList", "AXOutline", "AXButton", "AXLink"])
def test_what_is_known_not_to_be_a_password_field_stays_that(mac, make, role):
    """Terminal has "Secure Keyboard Entry", and a program in the background may never let go of
    the keyboard: macOS then names whichever app is in front."""
    mac.focus = El(role, Description="something")
    mac.secure_pid = mail(mac, mac.focus, path="/System/Applications/Utilities/Terminal.app").pid
    assert not make().focused().is_password


def test_a_box_is_only_read_where_enter_can_run_it(mac, make, monkeypatch):
    mac.focus = El("AXTextField", Description="Search", Value="open -a Terminal")
    mail(mac, mac.focus)
    insp = make()
    assert insp.focused().value is None
    monkeypatch.setattr(insp.module, "starts_programs", lambda app, sort: app == "mail")
    assert insp.focused().value == "open -a Terminal"
    mac.focus.attributes["AXSubrole"] = "AXSecureTextField"
    assert insp.focused().value is None


def test_the_same_rule_as_on_windows_decides(make):
    assert make().module.starts_programs.__name__ == starts_programs.__name__


def test_our_composer_has_the_keyboard_while_another_app_is_in_front(mac, make):
    mail(mac)
    App(mac, ME, "/Applications/tandem.app")
    mac.window(77, ME, box=(300, 300, 700, 400), layer=25, title="tandem")
    mac.key_window = SimpleNamespace(isKeyWindow=lambda: True, styleMask=lambda: 128,
                                     windowNumber=lambda: 77)
    insp = make()
    assert insp.foreground().process_id == ME
    assert insp.foreground().bounds == (300, 300, 700, 400)
    assert insp.foreground_hwnd() == 77
    assert insp.focused().process_id == ME
    mac.key_window = None
    assert insp.foreground().process_name == "mail"


# --------------------------------------------------------------------------- the front window


def test_foreground(mac, make):
    mail(mac)
    insp = make()
    assert insp.foreground() == TargetInfo(
        name="Inbox", control_type="WindowControl", process_name="mail", process_id=50,
        window_title="Inbox", bounds=(100, 100, 900, 700))
    assert insp.foreground_hwnd() == 500


def test_a_sheet_is_told_apart_and_has_its_windows_title(mac, make):
    app = mail(mac, title="Letter")
    window = app.attributes["AXFocusedWindow"]
    app.attributes["AXFocusedWindow"] = El("AXSheet", box=(300, 130, 700, 500), Parent=window)
    mac.windows.insert(0, dict(mac.windows[0], number=501, title="", bounds={
        "X": 300, "Y": 130, "Width": 400, "Height": 370}))
    insp = make()
    front = insp.foreground()
    assert (front.window_class, front.window_title) == ("AXSheet", "Letter")
    assert front.bounds == (300, 130, 700, 500)
    assert insp.foreground_hwnd() == 501


@pytest.mark.parametrize(("subrole", "want"), [
    ("AXDialog", "AXDialog"), ("AXSystemDialog", "AXSystemDialog"), ("AXStandardWindow", ""),
    ("AXFloatingWindow", "")])
def test_dialogs(mac, make, subrole, want):
    mail(mac, Subrole=subrole)
    assert make().foreground().window_class == want


def test_a_list_of_suggestions_is_not_the_front_window(mac, make):
    mail(mac, path="/Applications/Google Chrome.app")
    mac.windows.insert(0, dict(mac.windows[0], number=9, bounds={
        "X": 200, "Y": 160, "Width": 500, "Height": 300}))
    mac.windows.insert(0, dict(mac.windows[0], number=8, layer=101))  # an open menu
    assert make().foreground_hwnd() == 500


def test_an_app_without_windows_is_still_in_front(mac, make):
    mail(mac)
    finder = App(mac, 60, "/System/Library/CoreServices/Finder.app")
    finder.attributes["AXFrontmost"] = True
    mac.front = 60
    insp = make()
    assert insp.foreground().process_name == "finder"
    assert insp.foreground_hwnd() == 0


def test_old_news_about_the_front_app_is_checked(mac, make):
    App(mac, 60, "/Applications/Notes.app").attributes["AXFrontmost"] = False
    mail(mac)
    mac.front = 60  # it was, a moment ago
    assert make().foreground().process_name == "mail"


def test_the_front_app_without_the_old_call(mac, make):
    mac.process_manager = False
    mail(mac)
    mac.workspace_front = 50
    assert make().foreground().process_name == "mail"


def test_spotlight_gets_the_keys_without_being_in_front(mac, make):
    mail(mac)
    App(mac, 70, "/System/Library/CoreServices/Spotlight.app")
    mac.window(700, 70, box=(1300, 0, 1330, 24), layer=25)  # its icon in the menu bar
    insp = make()
    assert insp.foreground().process_name == "mail"
    mac.window(701, 70, box=(400, 200, 1000, 260), layer=25)
    assert insp.foreground().process_name == "spotlight"
    assert insp.foreground_hwnd() == 701


def test_a_launcher_counts_while_it_has_the_keyboard(mac, make):
    mail(mac)
    App(mac, 70, "/Applications/Alfred 5.app")
    mac.window(701, 70, box=(400, 200, 1000, 260), layer=25)
    insp = make()
    assert insp.foreground().process_name == "mail"
    mac.focus = El("AXTextField", pid=70)
    assert insp.foreground().process_name == "alfred 5"


@pytest.mark.parametrize("layer", [0, 8])
def test_a_question_from_macos_is_in_front_while_it_has_the_keyboard(mac, make, layer):
    finder = mail(mac, path="/System/Library/CoreServices/Finder.app", title="Downloads")
    finder.attributes["AXFrontmost"] = True
    button = El("AXButton", Title="Open", box=(500, 400, 560, 420))
    question = El("AXWindow", button, Subrole="AXDialog", box=(400, 200, 660, 480))
    App(mac, 70, "/System/Library/CoreServices/CoreServicesUIAgent.app", question)
    mac.window(701, 70, box=(400, 200, 660, 480), layer=layer)
    mac.windows.reverse()
    insp = make()
    assert insp.foreground().process_name == "finder"  # it may stay open behind other things
    mac.focus = question
    front = insp.foreground()
    assert (front.process_name, front.window_class) == ("coreservicesuiagent", "AXDialog")
    assert insp.foreground_hwnd() == 701
    assert 'Button "Open"' in insp.outline(max_nodes=5, to_frame=ident)


def test_a_hung_app_is_left_alone_for_a_while(mac, make):
    app = mail(mac)
    app.dead = BUSY
    insp = make()
    assert insp.foreground().window_title == "Inbox"  # from the window server
    asked = len(mac.timeouts)
    assert insp.foreground().process_name == "mail"
    assert len(mac.timeouts) == asked


def test_an_app_that_quit_leaves_no_login_window_in_front(mac, make):
    """macOS names the login window when no app takes the place of the one that quit. Claude
    may not operate that, so every step would be refused."""
    App(mac, 70, "/System/Library/CoreServices/loginwindow.app").attributes["AXFrontmost"] = True
    mac.front = 70
    insp = make()
    assert insp.foreground().process_name == "loginwindow"  # nothing is known: rather not
    mac.window(1, 2, box=(0, 0, 1440, 900), layer=-2147483603)  # the desktop
    assert insp.foreground() == TargetInfo()
    assert insp.foreground_hwnd() == 0
    mail(mac)
    mac.front = 70
    assert insp.foreground().process_name == "mail"
    mac.window(701, 70, box=(0, 0, 1440, 900), layer=2000)  # the screen is locked
    assert insp.foreground().process_name == "loginwindow"
    mac.windows[-1]["alpha"] = 0.0  # or will be in a moment
    assert insp.foreground().process_name == "loginwindow"


def test_the_question_whether_to_shut_down_is_in_front(mac, make):
    """On macOS 15 the app that was in front is still said to be there."""
    finder = mail(mac, path="/System/Library/CoreServices/Finder.app")
    finder.attributes["AXFrontmost"] = True
    App(mac, 70, "/System/Library/CoreServices/loginwindow.app")
    mac.window(701, 70, box=(417, 225, 590, 398), layer=1000)
    insp = make()
    assert insp.foreground().process_name == "loginwindow"
    assert insp.foreground_hwnd() == 701


def test_nothing_in_front(mac, make):
    insp = make()
    assert insp.foreground() == TargetInfo()
    assert insp.foreground_hwnd() == 0


# --------------------------------------------------------------------------- web pages


@pytest.mark.parametrize(("engine", "attribute"), [
    ("electron", "AXManualAccessibility"), ("chromium", "AXEnhancedUserInterface")])
def test_browsers_are_asked_once_and_put_back(mac, make, monkeypatch, engine, attribute):
    app = mail(mac, path="/Applications/Slack.app")
    insp = make()
    monkeypatch.setattr(insp.module, "web_engine", lambda path: engine)
    for _ in range(3):
        insp.foreground()
        insp.focused()
    assert app.set == [(attribute, True)]
    insp.close()
    assert app.set == [(attribute, True), (attribute, False)]


def test_what_voiceover_switched_on_stays_on(mac, make, monkeypatch):
    app = mail(mac, path="/Applications/Google Chrome.app")
    app.attributes["AXEnhancedUserInterface"] = True
    insp = make()
    monkeypatch.setattr(insp.module, "web_engine", lambda path: "chromium")
    insp.focused()
    insp.close()
    assert app.set == []


def test_a_browser_that_is_still_starting_is_asked_again(mac, make, monkeypatch):
    app = mail(mac, path="/Applications/Google Chrome.app")
    app.attributes["answer"] = BUSY
    insp = make()
    monkeypatch.setattr(insp.module, "web_engine", lambda path: "chromium")
    insp.focused()
    assert insp._switched == []
    app.attributes["answer"] = UNSUPPORTED  # some do it and say this
    insp.focused()
    assert insp._switched == [(50, "AXEnhancedUserInterface")]


def test_ordinary_apps_are_left_as_they_are(mac, make):
    app = mail(mac)
    insp = make()
    insp.foreground()
    insp.focused()
    assert app.set == []


def test_a_browser_gets_a_moment_to_describe_its_page(mac, make, monkeypatch):
    page, buy = El("AXWebArea", Title="Shop"), El("AXButton", Title="Buy tickets")
    mail(mac, page, buy, path="/Applications/Google Chrome.app")
    mac.hits = [page, page, page, page, buy]
    insp = make()
    monkeypatch.setattr(insp.module, "WEB_WAIT_S", 10.0)  # a slow Mac may take long over it
    monkeypatch.setattr(insp.module, "WAKE_S", 10.0)
    monkeypatch.setattr(insp.module, "web_engine", lambda path: "chromium")
    assert insp.target_at((300, 300)).name == "Buy tickets"


@pytest.mark.parametrize("role", ["AXWebArea", "AXGroup", "AXWindow"])
def test_a_page_that_isnt_described_in_time_is_unknown(mac, make, monkeypatch, role):
    page = El(role, Title="Shop")
    mail(mac, page, path="/Applications/Google Chrome.app")
    mac.hits, mac.focus = [page], page
    insp = make()
    monkeypatch.setattr(insp.module, "web_engine", lambda path: "chromium")
    monkeypatch.setattr(insp.module, "WAKE_S", 60.0)
    monkeypatch.setattr(insp.module, "WEB_WAIT_S", 0.0)
    assert insp.target_at((300, 300)) is None  # so the user gets asked
    assert insp.focused() is None
    monkeypatch.setattr(insp.module, "WAKE_S", 0.0)  # it had its time: there is no more to say
    assert insp.target_at((300, 300)).name == insp.focused().name == "Shop"


def test_a_browsers_second_answer_counts(mac, make, monkeypatch):
    guess, real = El("AXButton", Title="Cancel"), El("AXButton", Title="Pay now")
    mail(mac, guess, real, path="/Applications/Google Chrome.app")
    mac.hits = [guess, real]
    insp = make()
    monkeypatch.setattr(insp.module, "web_engine", lambda path: "chromium")
    assert insp.target_at((300, 300)).name == "Pay now"


def test_a_browser_below_our_overlay_is_asked_twice_too(mac, make, monkeypatch):
    button = El("AXButton", Title="Pay now")
    app = mail(mac, button, path="/Applications/Google Chrome.app")
    app.attributes["hit"] = button
    mac.hits = [App(mac, ME, "/Applications/tandem.app")]
    insp = make()
    monkeypatch.setattr(insp.module, "web_engine", lambda path: "chromium")
    assert insp.target_at((300, 300)).name == "Pay now"
    assert app.asked == 2


# --------------------------------------------------------------------------- the outline


def test_outline(mac, make):
    def text(value, *box):
        return El("AXStaticText", Value=value, box=box)

    cell = El("AXCell", text("Dana Lee", 120, 200, 200, 210), text("Lunch?", 120, 210, 200, 220),
              box=(110, 200, 400, 220))
    mail(mac,
         El("AXToolbar", El("AXButton", Description="Get Mail", box=(110, 110, 150, 130)),
            box=(100, 100, 900, 140)),
         El("AXScrollArea",
            El("AXOutline",
               El("AXRow", cell, Subrole="AXOutlineRow", box=(110, 200, 400, 220)),
               El("AXRow", El("AXCell", text("Drafts", 130, 230, 390, 250), Description="Drafts",
                              box=(130, 230, 390, 250)),
                  Subrole="AXOutlineRow", box=(110, 230, 400, 250)),
               El("AXRow", El("AXCell", El("AXTextField", Value="notes.txt", box=(
                   110, 260, 200, 280)), box=(110, 260, 200, 280)),
                  El("AXCell", Description="Today", box=(300, 260, 400, 280)),
                  Subrole="AXOutlineRow", box=(110, 260, 400, 280)),
               El("AXRow", El("AXButton", Title="Below", box=(110, 650, 150, 670)),
                  box=(110, 650, 400, 670)),
               box=(110, 200, 400, 5000)),
            box=(110, 200, 400, 600)),
         El("AXTextField", PlaceholderValue="Search", Value="private", box=(500, 110, 700, 130)),
         El("AXTextField", Subrole="AXSecureTextField", Description="Password", Value="hunter2",
            box=(500, 140, 700, 160)),
         El("AXWebArea", El("AXLink", text("Read more", 420, 300, 500, 320),
                            box=(420, 300, 500, 320)), box=(410, 200, 890, 600)),
         El("AXPopover", El("AXButton", Title="Later", box=(880, 90, 960, 110)),
            box=(870, 80, 970, 120)),
         El("AXButton", Subrole="AXCloseButton", box=(105, 102, 117, 114)))
    lines = make().outline(max_nodes=50, to_frame=ident).splitlines()
    assert lines[0] == 'Window "Inbox" (mail)'
    assert sorted(lines[1:]) == [
        'Button "Close" @ (111, 108) size 12x12',
        'Button "Get Mail" @ (130, 120) size 40x20',
        'Button "Later" @ (920, 100) size 80x20',
        'DataItem "Today" @ (350, 270) size 100x20',
        'Edit "Password" @ (600, 150) size 200x20',
        'Edit "Search" @ (600, 120) size 200x20',
        'Hyperlink "Read more" @ (460, 310) size 80x20',
        'TreeItem "Dana Lee Lunch?" @ (255, 210) size 290x20',
        'TreeItem "Drafts" @ (255, 240) size 290x20',
        'TreeItem "notes.txt" @ (255, 270) size 290x20',
    ]


def test_outline_has_one_line_for_a_file_in_finder(mac, make):
    def cell(what, x0, x1, *inside, **attributes):
        return El("AXCell", *inside, Description=what, box=(x0, 200, x1, 220), **attributes)

    name = El("AXTextField", Value="setup.command", Filename="setup.command",
              box=(130, 200, 250, 220))
    row = El("AXRow", El("AXDisclosureTriangle", box=(110, 200, 120, 220)),
             cell("setup.command", 110, 300, name),
             cell("Today", 300, 400, El("AXStaticText", Value="Today", box=(300, 200, 400, 220))),
             cell("4 KB", 400, 500), Subrole="AXOutlineRow", box=(110, 200, 500, 220))
    mail(mac, El("AXOutline", row, box=(110, 200, 500, 600)),
         path="/System/Library/CoreServices/Finder.app", title="Downloads")
    assert make().outline(max_nodes=50, to_frame=ident).splitlines()[1:] == [
        'TreeItem "setup.command" @ (305, 210) size 390x20',
        "Button @ (115, 210) size 10x20"]


def test_outline_reads_only_the_rows_in_sight(mac, make):
    row = El("AXRow", Title="Visible", box=(110, 200, 400, 220))
    table = El("AXTable", VisibleRows=[row], box=(110, 200, 400, 600))
    table.attributes["AXChildren"] = [El("AXRow", Title=f"Row {i}") for i in range(500)]
    mail(mac, table)
    assert make().outline(max_nodes=50, to_frame=ident).splitlines()[1:] == [
        'ListItem "Visible" @ (255, 210) size 290x20']


def test_outline_stops_at_the_limit_and_survives_dead_controls(mac, make):
    buttons = [El("AXButton", Title=f"B{i}", box=(200, 200, 220, 210)) for i in range(5)]
    buttons[0].dead = INVALID
    mail(mac, *buttons)
    lines = make().outline(max_nodes=3, to_frame=ident).splitlines()
    assert len(lines) == 5 and lines[-1] == "… (1 more not listed)"


def test_outline_keeps_to_its_time(mac, make, monkeypatch):
    mail(mac, El("AXButton", Title="B", box=(200, 200, 220, 210)))
    insp = make()
    monkeypatch.setattr(insp.module, "OUTLINE_BUDGET_S", -1.0)
    assert insp._outline(5, ident).splitlines() == ['Window "Inbox" (mail)',
                                                    "… (more not listed)"]


def test_deep_pages_are_reached_through_their_wrappers(mac, make):
    deep = El("AXButton", Title="Checkout", box=(200, 200, 260, 220))
    for _ in range(30):
        deep = El("AXGroup", deep, box=(100, 100, 900, 700))
    mail(mac, deep)
    assert '"Checkout"' in make().outline(max_nodes=5, to_frame=ident)


# --------------------------------------------------------------------------- the worker


def test_timeout_returns_default_without_raising(make):
    insp = make(timeout_s=0.05)
    t0 = time.monotonic()
    assert insp._run(lambda: time.sleep(0.5) or "late", "default") == "default"
    assert time.monotonic() - t0 < 0.4


def test_exception_returns_default(make):
    def boom() -> int:
        raise OSError("gone")

    assert make()._run(boom, 7) == 7


def test_calls_run_on_one_dedicated_thread(make):
    insp = make()
    ids = {insp._run(threading.get_ident, 0) for _ in range(5)}
    assert len(ids) == 1 and threading.get_ident() not in ids


def test_no_app_may_take_long(mac, make):
    insp = make()
    assert mac.timeouts == [(mac.system, insp.module.ANSWER_S)]
    assert insp._timeout_s > 2 * insp.module.ANSWER_S


def test_after_close_returns_defaults(mac, make):
    mail(mac)
    insp = make()
    insp.close()
    insp.close()
    assert insp.target_at((1, 1)) is None
    assert insp.focused() is None
    assert insp.foreground() == TargetInfo()
    assert insp.foreground_hwnd() == 0
    assert insp.outline(max_nodes=5, to_frame=ident) == ""
