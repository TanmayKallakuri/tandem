"""Accessibility queries on a Mac: what is under the pointer, what has focus, what is in front.

The twin of `tandem.inspect`, down to its names for controls: the Guardian's rules are written
in them. A question waits for the app it is about, so the slow ones run on ONE worker thread.
Public methods block (up to ``timeout_s``) and never raise: a hung app, a vanished control or
a missing permission yields None / an empty result.
"""

from __future__ import annotations

import contextlib
import ctypes
import logging
import os
import threading
import time
from collections import deque
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, TypeVar

import AppKit
import ApplicationServices as Ax
import objc
import Quartz

from ..contracts import Point, Rect, TargetInfo
from ..guardian import starts_programs
from ..outline import (
    INTERACTIVE,
    OUTLINE_BUDGET_S,
    OUTLINE_MAX_DEPTH,
    format_header,
    format_line,
)
from .apps import process_of

log = logging.getLogger(__name__)

T = TypeVar("T")

ANSWER_S = 0.6  # how long an app may take over one question (macOS would wait six seconds)
QUICK_S = 0.25  # the same for `foreground`, which the main thread waits for
SILENT_S = 2.0  # an app that didn't answer `foreground` isn't asked again for this long
WAKE_S = 3.0  # a browser says what is in its pages about two seconds after it is asked to
WEB_WAIT_S = 0.7
HIT_AGAIN_S = 0.04

# --------------------------------------------------------------------------- pure pieces

_KINDS = {
    "AXButton": "Button", "AXMenuButton": "Button", "AXDisclosureTriangle": "Button",
    "AXColorWell": "Button", "AXDockItem": "Button", "AXSortButton": "Button",
    "AXPopUpButton": "ComboBox", "AXComboBox": "ComboBox",
    "AXCheckBox": "CheckBox", "AXRadioButton": "RadioButton",
    "AXTextField": "Edit", "AXTextArea": "Edit", "AXSecureTextField": "Edit",
    "AXDateField": "Edit", "AXTimeField": "Edit", "AXDateTimeArea": "Edit",
    "AXLink": "Hyperlink", "AXMenuItem": "MenuItem", "AXMenuBarItem": "MenuItem",
    "AXStaticText": "Text", "AXHeading": "Text", "AXImage": "Image", "AXGroup": "Group",
    "AXRadioGroup": "Group", "AXSlider": "Slider", "AXIncrementor": "Spinner",
    "AXRow": "ListItem", "AXCell": "DataItem", "AXOutline": "Tree", "AXTable": "Table",
    "AXGrid": "Table", "AXList": "List", "AXWebArea": "Document", "AXWindow": "Window",
    "AXSheet": "Window", "AXDrawer": "Window", "AXPopover": "Window", "AXTabGroup": "Tab",
    "AXToolbar": "ToolBar", "AXMenu": "Menu", "AXMenuBar": "MenuBar", "AXScrollArea": "Pane",
    "AXSplitGroup": "Pane", "AXBrowser": "Pane", "AXApplication": "Pane",
    "AXLayoutArea": "Pane", "AXScrollBar": "ScrollBar", "AXProgressIndicator": "ProgressBar",
    "AXHelpTag": "ToolTip", "AXSplitter": "Separator", "AXValueIndicator": "Thumb",
}
_KINDS_BY_SUBROLE = {
    "AXTabButton": "TabItem", "AXToggle": "Button", "AXOutlineRow": "TreeItem",
    "AXTableRow": "DataItem", "AXTextLink": "Hyperlink",
}
_PASSWORD = "AXSecureTextField"


def control_type(role: str, subrole: str = "") -> str:
    """What Windows calls this kind of control: ``AXButton`` is a "ButtonControl"."""
    return (_KINDS_BY_SUBROLE.get(subrole) or _KINDS.get(role, "Custom")) + "Control"


_BOXES = frozenset({"EditControl", "ComboBoxControl", "DocumentControl"})
_VALUE_MAX = 4000
_NAME_MAX = 2000  # what tells a mailbox from a page is at the end of a window's title
_CLICKABLE = frozenset({"ButtonControl", "SplitButtonControl", "HyperlinkControl",
                        "MenuItemControl", "TabItemControl", "CheckBoxControl",
                        "RadioButtonControl"})
_ROWS = frozenset({"ListItemControl", "TreeItemControl", "DataItemControl"})
_LABEL_ROLES = frozenset({"AXStaticText", "AXHeading", "AXImage", "AXGroup"})
_FILE_ROLES = frozenset({"AXTextField", "AXImage", "AXCell"})  # what a file in a list is made of
_CLICKABLE_ROLES = frozenset(r for r in _KINDS if control_type(r) in _CLICKABLE)
_WINDOW_ROLES = frozenset({"AXWindow", "AXSheet", "AXDrawer"})
_TITLE_BAR = {"AXCloseButton": "Close", "AXMinimizeButton": "Minimize", "AXZoomButton": "Zoom",
              "AXFullScreenButton": "Full screen"}
_FLOATING = frozenset({"AXSheet", "AXDrawer", "AXPopover", "AXMenu"})  # beyond their window
_DIALOGS = frozenset({"AXDialog", "AXSystemDialog"})
# These show their value, so it says what they are. A text box's value is somebody's text.
_SHOWS_VALUE = frozenset({"AXStaticText", "AXHeading", "AXPopUpButton", "AXMenuButton"})
# Boxes around other things: they don't count as a level of the outline.
_WRAPPERS = frozenset({"Group", "Custom", "Pane"})
# What a browser says is there while it hasn't said what is in the page.
_VAGUE = frozenset({"WindowControl", "PaneControl", "GroupControl", "DocumentControl",
                    "CustomControl"})
# These take the keyboard without becoming the frontmost app.
_PANELS = frozenset({"spotlight", "securityagent", "coreautha"})
# And the login window with a question so high up: whether to shut down (see integrity.py).
_ASKED_AT = 1000
# So do these, but they also have windows that just stay open: "Raycast Notes".
_LAUNCHERS = ("alfred", "raycast", "launchbar", "quicksilver")
# And these, which ask macOS' own questions: "... is an app downloaded from the internet".
_ASKING = frozenset({"coreservicesuiagent", "usernotificationcenter", "universalaccessauthwarn"})


def web_engine(path: str) -> str:
    """Which browser is inside this app: they only describe their pages when asked to, each in
    its own way. "" for every other app."""
    contents = Path(path, "Contents")
    frameworks = contents / "Frameworks"
    try:
        if (frameworks / "Electron Framework.framework").exists():
            return "electron"
        if (frameworks / "Chromium Embedded Framework.framework").exists() or any(
                frameworks.glob("*.framework/Versions/*/Helpers/*Helper (Renderer).app")):
            return "chromium"
        if (contents / "MacOS" / "XUL").exists():
            return "gecko"
    except OSError as exc:
        log.debug("couldn't look into an app: %s", exc)
    return ""


def _overlap(a: Rect, b: Rect) -> Rect | None:
    x0, y0, x1, y1 = max(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), min(a[3], b[3])
    return (x0, y0, x1, y1) if x1 > x0 and y1 > y0 else None


def _area(r: Rect) -> int:
    return max(0, r[2] - r[0]) * max(0, r[3] - r[1])


def _inside(p: Point, r: Rect) -> bool:
    return r[0] <= p[0] < r[2] and r[1] <= p[1] < r[3]


# --------------------------------------------------------------------------- programs

_path_cache: dict[int, str] = {}
_path_lock = threading.Lock()


def _path_of(pid: int) -> str:
    """The app (or the program file) ``pid`` runs, '' if unknown. Cached by pid."""
    if pid <= 0:
        return ""
    with _path_lock:
        cached = _path_cache.get(pid)
    if cached is not None:
        return cached
    path = _query_path(pid)
    if path:  # don't cache failures: the app may only just be starting
        with _path_lock:
            _path_cache[pid] = path
    return path


def _query_path(pid: int) -> str:
    app = AppKit.NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
    url = (app.bundleURL() or app.executableURL()) if app is not None else None
    return str(url.path() or "") if url is not None else _query_program_file(pid)


def _query_program_file(pid: int) -> str:
    libproc = ctypes.CDLL("/usr/lib/libproc.dylib")
    libproc.proc_pidpath.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
    libproc.proc_pidpath.restype = ctypes.c_int
    buf = ctypes.create_string_buffer(4096)  # PROC_PIDPATHINFO_MAXSIZE
    if libproc.proc_pidpath(pid, buf, len(buf)) <= 0:
        return ""
    return os.fsdecode(buf.value)


def process_name_for(pid: int) -> str:
    """The .app's file name without ".app", lowercase ('' if unknown)."""
    return process_of(_path_of(pid))


# --------------------------------------------------------------------------- windows


@dataclass(frozen=True)
class _Window:
    """A window as the window server knows it. That can't hang, whatever its app does."""

    id: int
    pid: int
    layer: int  # 0: ordinary windows; menus, panels and the Dock are above, the desktop below
    title: str  # "" without the Screen Recording permission
    bounds: Rect


def _on_screen() -> list[_Window]:
    """Every window on the screen, the front one first."""
    found = Quartz.CGWindowListCopyWindowInfo(
        Quartz.kCGWindowListOptionOnScreenOnly, Quartz.kCGNullWindowID)
    out = []
    for w in found or ():
        box = w.get(Quartz.kCGWindowBounds)
        if box is None or float(w.get(Quartz.kCGWindowAlpha, 1.0)) <= 0:
            continue
        x, y = float(box["X"]), float(box["Y"])
        out.append(_Window(
            id=int(w[Quartz.kCGWindowNumber]),
            pid=int(w[Quartz.kCGWindowOwnerPID]),
            layer=int(w.get(Quartz.kCGWindowLayer, 0)),
            title=str(w.get(Quartz.kCGWindowName) or ""),
            bounds=(round(x), round(y), round(x + float(box["Width"])),
                    round(y + float(box["Height"]))),
        ))
    return out


def _shows_nothing(pid: int) -> bool:
    """No window on the screen, not even one still fading in. False if nobody knows."""
    found = Quartz.CGWindowListCopyWindowInfo(
        Quartz.kCGWindowListOptionOnScreenOnly, Quartz.kCGNullWindowID)
    return bool(found) and all(int(w[Quartz.kCGWindowOwnerPID]) != pid for w in found)


def _usable(w: _Window) -> bool:
    """Not one of the slivers and helper windows apps keep around."""
    x0, y0, x1, y1 = w.bounds
    return w.layer >= 0 and x1 - x0 >= 40 and y1 - y0 >= 40


def _screen_at(p: Point) -> Rect | None:
    _, displays, _ = Quartz.CGGetDisplaysWithPoint((p[0], p[1]), 1, None, None)
    if not displays:
        return None
    b = Quartz.CGDisplayBounds(displays[0])
    return (round(b.origin.x), round(b.origin.y), round(b.origin.x + b.size.width),
            round(b.origin.y + b.size.height))


def _clicked_number(p: Point) -> int:
    """The window macOS would give a click at ``p`` to, whichever app's it is, or 0."""
    top = Quartz.CGDisplayBounds(Quartz.CGMainDisplayID()).size.height  # AppKit counts upwards
    return int(AppKit.NSWindow.windowNumberAtPoint_belowWindowWithWindowNumber_(
        (p[0], top - p[1]), 0))


def _window_at(p: Point) -> _Window | None:
    """The window a click at ``p`` goes to, for when Accessibility can't say."""
    here = [w for w in _on_screen() if _inside(p, w.bounds)]
    number = _clicked_number(p)
    if (hit := next((w for w in here if w.id == number), None)) is not None:
        return hit
    screen = _screen_at(p)
    for w in here:
        # Something above all windows and as large as the screen lets clicks through: our own
        # overlay, the Dock's window, screen effects.
        covered = _overlap(w.bounds, screen) if screen and w.layer > 0 else None
        if not (screen and covered and _area(covered) >= 0.9 * _area(screen)):
            return w
    return None


def _own_key_window() -> int:
    """Our window that has the keyboard, or 0. Our panels get it without tandem becoming the
    frontmost app."""
    app = AppKit.NSApp()
    key = app.keyWindow() if app is not None else None
    if key is None or not key.isKeyWindow():
        return 0
    floats = key.styleMask() & AppKit.NSWindowStyleMaskNonactivatingPanel
    return int(key.windowNumber()) if floats or app.isActive() else 0


def _said_front() -> int:
    """The app macOS says is in front. NSWorkspace hears about a change from the main run loop,
    which may be busy or missing, so the older call goes first."""
    try:
        failed, serial = Ax.GetFrontProcess(None)
        if not failed:
            failed, pid = Ax.GetProcessPID(serial, None)
            if not failed and pid > 0:
                return int(pid)
    except Exception as exc:  # gone from a later macOS
        log.debug("no front process: %s", exc)
    app = AppKit.NSWorkspace.sharedWorkspace().frontmostApplication()
    return int(app.processIdentifier()) if app is not None else 0


def _secure_input_pid() -> int:
    """The app in front while any program keeps the keyboard to itself, or 0. That is what a
    password field does, but some programs in the background never let go of it again."""
    session = Quartz.CGSessionCopyCurrentDictionary()
    return int(session.get("kCGSSessionSecureInputPID") or 0) if session is not None else 0


# --------------------------------------------------------------------------- questions


class _NoAnswer(Exception):
    """The app is hung or gone, the control has vanished, or the permission is missing."""


_GONE = frozenset({Ax.kAXErrorCannotComplete, Ax.kAXErrorInvalidUIElement,
                   Ax.kAXErrorAPIDisabled})
# "There is none", which is an answer.
_NONE_THERE = frozenset({Ax.kAXErrorSuccess, Ax.kAXErrorNoValue, Ax.kAXErrorAttributeUnsupported,
                         Ax.kAXErrorNotImplemented})
# The password rule rests on these: if they can't be read, the control is unknown.
_VITAL = frozenset({"AXRole", "AXSubrole"})

_NAMING = ("AXTitle", "AXDescription", "AXTitleUIElement", "AXPlaceholderValue", "AXHelp")
_ABOUT = ("AXRole", "AXSubrole", *_NAMING, "AXPosition", "AXSize", "AXIdentifier",
          "AXDOMIdentifier", "AXWindow")
_OUTLINED = ("AXRole", "AXSubrole", *_NAMING, "AXPosition", "AXSize", "AXChildren")
_WINDOWED = ("AXRole", "AXSubrole", "AXTitle", "AXPosition", "AXSize")


def _checked(name: str, code: int, value: Any) -> Any:
    if code in _GONE or (code not in _NONE_THERE and name in _VITAL):
        raise _NoAnswer(f"{name}: {code}")
    return None if code else _plain(name, value)


def _plain(name: str, value: Any) -> Any:
    """Points and sizes unwrapped; an error in the place of a value is None, or raises."""
    if not isinstance(value, Ax.AXValueRef):
        return value
    kind = Ax.AXValueGetType(value)
    _, inner = Ax.AXValueGetValue(value, kind, None)
    if kind == Ax.kAXValueTypeAXError:
        return _checked(name, int(inner) or Ax.kAXErrorNoValue, None)
    return inner


def _ask(el: Any, name: str) -> Any:
    """One attribute, None if it has none. Raises _NoAnswer."""
    code, value = Ax.AXUIElementCopyAttributeValue(el, name, None)
    return _checked(name, code, value)


def _maybe(el: Any, name: str) -> Any:
    """One attribute that is only nice to have."""
    try:
        return _ask(el, name)
    except _NoAnswer:
        return None


def _read(el: Any, names: Sequence[str]) -> dict[str, Any]:
    """Several attributes in one question. Raises _NoAnswer."""
    code, values = Ax.AXUIElementCopyMultipleAttributeValues(el, list(names), 0, None)
    if code in _GONE:
        raise _NoAnswer(f"attributes: {code}")
    if code or values is None or len(values) != len(names):
        return {n: _ask(el, n) for n in names}
    return {n: _plain(n, v) for n, v in zip(names, values, strict=True)}


def _text(value: Any) -> str:
    return " ".join(value[:_NAME_MAX].split()) if isinstance(value, str) else ""


def _element(value: Any) -> Any | None:
    return value if isinstance(value, Ax.AXUIElementRef) else None


def _elements(value: Any) -> list[Any]:
    if value is None or isinstance(value, str):
        return []
    try:
        return [v for v in value if isinstance(v, Ax.AXUIElementRef)]
    except TypeError:
        return []


def _pid(el: Any) -> int:
    code, pid = Ax.AXUIElementGetPid(el, None)
    return 0 if code else int(pid)


def _rect(asked: dict[str, Any]) -> Rect | None:
    at: Any = asked.get("AXPosition")
    size: Any = asked.get("AXSize")
    try:
        return (round(at.x), round(at.y), round(at.x + size.width), round(at.y + size.height))
    except (AttributeError, OverflowError, ValueError):  # none, or infinite
        return None


def _hit(root: Any, p: Point) -> tuple[Any | None, int]:
    code, el = Ax.AXUIElementCopyElementAtPosition(root, float(p[0]), float(p[1]), None)
    return (None if code else _element(el)), code


def _said_name(el: Any, asked: dict[str, Any], role: str) -> str:
    """What a control calls itself, or what the label next to it says."""
    for said in ("AXTitle", "AXDescription"):
        if name := _text(asked[said]):
            return name
    if role in _SHOWS_VALUE and (name := _text(_maybe(el, "AXValue"))):
        return name
    if name := _TITLE_BAR.get(_text(asked["AXSubrole"]), ""):
        return name
    label = _element(asked["AXTitleUIElement"])
    if label is None:
        return ""
    return _text(_maybe(label, "AXValue")) or _text(_maybe(label, "AXTitle"))


def _hint(asked: dict[str, Any]) -> str:
    return _text(asked["AXPlaceholderValue"]) or _text(asked["AXHelp"])


def _file_name(el: Any) -> str:
    """The file this stands for: in Finder's columns nothing else says so."""
    return _text(_maybe(el, "AXFilename"))


def _words_in(el: Any, asked: dict[str, Any], role: str, subrole: str) -> str:
    """What something in a row or a button adds to its name. In Finder and Mail the names in a
    list are text boxes."""
    if _PASSWORD in (role, subrole):
        return ""
    name = _said_name(el, asked, role) if role in _LABEL_ROLES or role == "AXTextField" else ""
    return name or (_text(_maybe(el, "AXValue")) if role == "AXTextField" else "")


def _content(el: Any, *, row: bool) -> str:
    """The words in a button, link or row that has no name of its own. What a row begins with is
    the file, the title or the sender; the rest is about it."""
    words: list[str] = []
    queue = deque(_elements(_maybe(el, "AXChildren"))[:12])
    for _ in range(12):
        if not queue or len(words) == (1 if row else 4):
            break
        node = queue.popleft()
        try:
            asked = _read(node, ("AXRole", "AXSubrole", *_NAMING, "AXChildren"))
        except _NoAnswer:
            continue
        role, subrole = _text(asked["AXRole"]), _text(asked["AXSubrole"])
        if row and role == "AXImage":
            continue
        if word := _words_in(node, asked, role, subrole):
            words.append(word)
        else:
            queue.extend(_elements(asked["AXChildren"])[:12])
    return " ".join(words)[:_NAME_MAX]


def _around(el: Any, through: frozenset[str], wanted: frozenset[str], up: int = 3) -> Any | None:
    """The nearest ``wanted`` thing around ``el`` with nothing but ``through`` in between."""
    for _ in range(up):
        el = _element(_maybe(el, "AXParent"))
        if el is None:
            return None
        role = _text(_maybe(el, "AXRole"))
        if role in wanted:
            return el
        if role not in through:
            return None
    return None


# --------------------------------------------------------------------------- inspector


@dataclass
class _Line:
    """A line of the outline. Rows and buttons often get their name from what is in them."""

    kind: str
    name: str
    hint: str
    bounds: Rect
    file: bool = False  # a row in Finder: every column of it is about the one file


@dataclass(frozen=True)
class _FocusedWindow:
    title: str
    sort: str  # "AXSheet", "AXDialog", "AXSystemDialog", or "" for an ordinary window
    bounds: Rect | None


class AxInspector:
    def __init__(self, timeout_s: float = 1.5) -> None:
        self._timeout_s = timeout_s
        self._closed = False
        self._own_pid = os.getpid()
        self._system = Ax.AXUIElementCreateSystemWide()
        # Set on the system-wide element, it goes for every question this process asks.
        Ax.AXUIElementSetMessagingTimeout(self._system, ANSWER_S)
        self._silent: dict[int, float] = {}  # pid -> until when `foreground` leaves it alone
        self._engines: dict[int, tuple[str, float]] = {}  # pid -> its browser, and since when
        self._switched: list[tuple[int, str]] = []  # what to switch off again
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="tandem-ax")

    # ------------------------------------------------------------------ plumbing

    def _run(self, fn: Callable[[], T], default: T, timeout_s: float | None = None) -> T:
        try:
            fut = self._pool.submit(self._pooled, fn)
        except RuntimeError:  # closed
            return default
        try:
            return fut.result(timeout=self._timeout_s if timeout_s is None else timeout_s)
        except FutureTimeout:
            fut.cancel()
            log.warning("Accessibility call timed out")
            return default
        except Exception as exc:
            log.debug("Accessibility call failed: %s", exc)
            return default

    @staticmethod
    def _pooled(fn: Callable[[], T]) -> T:
        with objc.autorelease_pool():  # only the main thread has one of its own
            return fn()

    def close(self) -> None:
        self._closed = True
        self._pool.shutdown(wait=False, cancel_futures=True)
        while self._switched:
            pid, attribute = self._switched.pop()
            with contextlib.suppress(Exception):
                Ax.AXUIElementSetAttributeValue(self._quick(pid), attribute, False)

    @staticmethod
    def _quick(pid: int) -> Any:
        app = Ax.AXUIElementCreateApplication(pid)
        Ax.AXUIElementSetMessagingTimeout(app, QUICK_S)
        return app

    # ------------------------------------------------------------------ web pages

    def _wake(self, pid: int) -> str:
        """Which browser is in this app, "" for none. Browsers, and apps made of web pages,
        leave out what is in the page until somebody asks for it.

        AXEnhancedUserInterface also makes an app animate every change of its windows'
        size, so Electron gets its own switch and `close` puts both back."""
        if pid in self._engines:
            return self._engines[pid][0]
        if self._closed or pid == self._own_pid or not Ax.AXIsProcessTrusted():
            return ""
        engine = web_engine(_path_of(pid))
        self._engines[pid] = (engine, time.monotonic())
        if engine:
            app = Ax.AXUIElementCreateApplication(pid)
            _maybe(app, "AXRole")  # Chrome and Firefox start on it at this question already
            attribute = ("AXManualAccessibility" if engine == "electron"
                         else "AXEnhancedUserInterface")
            if not _maybe(app, attribute):  # else VoiceOver or another helper needs it
                if Ax.AXUIElementSetAttributeValue(
                        app, attribute, True) == Ax.kAXErrorCannotComplete:
                    del self._engines[pid]  # still starting: ask again next time
                else:  # some versions do it and still answer with another error
                    self._switched.append((pid, attribute))
        return engine

    def _wake_soon(self, pid: int) -> None:
        if pid not in self._engines and pid != self._own_pid:
            with contextlib.suppress(RuntimeError):  # closed
                self._pool.submit(self._pooled, lambda: self._wake(pid))

    def _still_waking(self, pid: int) -> float:
        """How many seconds this app may still need before it can describe its pages."""
        engine, since = self._engines.get(pid, ("", 0.0))
        return max(0.0, since + WAKE_S - time.monotonic()) if engine else 0.0

    # ------------------------------------------------------------------ the window in front

    def _front(self, windows: list[_Window]) -> int:
        """The app that gets the keys."""
        if _own_key_window():
            return self._own_pid
        for w in windows:
            if not _usable(w):
                continue
            name = process_name_for(w.pid)
            if w.layer > 0 and name in _PANELS:
                return w.pid
            if w.layer >= _ASKED_AT and name == "loginwindow":
                return w.pid
            if (name in _ASKING or (w.layer > 0 and name.startswith(_LAUNCHERS))) and (
                    self._has_focus(w.pid)):
                return w.pid
        said = _said_front()
        if process_name_for(said) == "loginwindow" and _shows_nothing(said):
            said = 0  # the app in front has quit and none took its place (see integrity.py)
        top = next((w.pid for w in windows if w.layer == 0 and _usable(w)), 0)
        if not said or not top or said == top:
            return said or top
        # Either it has no window open (Finder often doesn't) or the news is old. It knows.
        if said == self._own_pid:
            active = AppKit.NSRunningApplication.currentApplication().isActive()
        else:
            active = self._ask_quickly(said, lambda app: _ask(app, "AXFrontmost"))
        return top if active is not None and not active else said

    def _has_focus(self, pid: int) -> bool:
        el = _element(_maybe(self._system, "AXFocusedUIElement"))
        return el is not None and _pid(el) == pid

    def _ask_quickly(self, pid: int, question: Callable[[Any], T]) -> T | None:
        """Ask an app something from the main thread: not for long, and not our own, which
        couldn't answer meanwhile."""
        if pid == self._own_pid or self._silent.get(pid, 0.0) > time.monotonic():
            return None
        try:
            return question(self._quick(pid))
        except _NoAnswer as exc:
            log.debug("no quick answer: %s", exc)
            self._silent[pid] = time.monotonic() + SILENT_S
            return None

    def _focused_window(self, pid: int) -> _FocusedWindow | None:
        def look(app: Any) -> _FocusedWindow | None:
            el = (_element(_ask(app, "AXFocusedWindow"))
                  or _element(_ask(app, "AXMainWindow")))
            if el is None:
                return None
            Ax.AXUIElementSetMessagingTimeout(el, QUICK_S)
            asked = _read(el, _WINDOWED)
            role, subrole = _text(asked["AXRole"]), _text(asked["AXSubrole"])
            title = _text(asked["AXTitle"])
            sheet = role == "AXSheet"
            if sheet and not title and (parent := _element(_maybe(el, "AXParent"))):
                title = _text(_maybe(parent, "AXTitle"))
            return _FocusedWindow(
                title, role if sheet else subrole if subrole in _DIALOGS else "", _rect(asked))

        return self._ask_quickly(pid, look)

    @staticmethod
    def _pick(pid: int, windows: list[_Window],
              focused: Callable[[], _FocusedWindow | None]) -> _Window | None:
        """The app's front window. A list of suggestions is a window too, in front of the one
        that has the keyboard, so with several the app is asked which one that is."""
        own = [w for w in windows if w.pid == pid and _usable(w)]
        own = [w for w in own if w.layer == 0] or own
        if len(own) > 1 and (said := focused()) is not None and said.bounds is not None:
            for w in own:
                if all(abs(a - b) <= 2 for a, b in zip(w.bounds, said.bounds, strict=True)):
                    return w
        return own[0] if own else None

    def _hwnd(self) -> int:
        if number := _own_key_window():
            return number
        windows = _on_screen()
        pid = self._front(windows)
        window = self._pick(pid, windows, lambda: self._focused_window(pid))
        return window.id if window is not None else 0

    def _foreground(self) -> TargetInfo:
        windows = _on_screen()
        pid = self._front(windows)
        if not pid:
            return TargetInfo()
        self._wake_soon(pid)
        said = self._focused_window(pid)
        number = _own_key_window() if pid == self._own_pid else 0
        window = (next((w for w in windows if w.id == number), None)
                  or self._pick(pid, windows, lambda: said))
        title = (said.title if said else "") or (window.title if window else "")
        return TargetInfo(
            name=title,
            control_type="WindowControl",
            process_name=process_name_for(pid),
            process_id=pid,
            window_title=title,
            bounds=(said.bounds if said else None) or (window.bounds if window else None),
            window_class=said.sort if said else "",
        )

    # ------------------------------------------------------------------ worker-side

    def _program(self, pid: int, kind: str = "PaneControl", window: _Window | None = None,
                 name: str = "") -> TargetInfo:
        """All there is to say about an app that doesn't describe what is in its windows."""
        return TargetInfo(
            name=name, control_type=kind, process_name=process_name_for(pid), process_id=pid,
            window_title=window.title if window else "",
            bounds=window.bounds if window else None)

    def _owner(self, el: Any, window: Any | None) -> int:
        """The app whose window this is in. A page in Safari and a Save dialog are drawn by
        helpers of their own."""
        pid = _pid(window if window is not None else el)
        if ".xpc" in _path_of(pid):
            return self._front(_on_screen()) or pid
        return pid

    def _info(self, el: Any) -> TargetInfo:
        asked = _read(el, _ABOUT)
        role, subrole = _text(asked["AXRole"]), _text(asked["AXSubrole"])
        if not role:
            raise _NoAnswer("no role")
        kind = control_type(role, subrole)
        window = el if role in _WINDOW_ROLES else _element(asked["AXWindow"])
        name = _said_name(el, asked, role)
        if not name and (kind in _CLICKABLE or kind in _ROWS):
            name = _content(el, row=kind in _ROWS)
        pid = self._owner(el, window)
        return TargetInfo(
            name=name or _hint(asked),
            control_type=kind,
            automation_id=_text(asked["AXIdentifier"]) or _text(asked["AXDOMIdentifier"]),
            is_password=_PASSWORD in (role, subrole),
            process_name=process_name_for(pid),
            process_id=pid,
            window_title=_text(_maybe(window, "AXTitle")) if window is not None else "",
            bounds=_rect(asked),
        )

    def _clicked(self, el: Any) -> TargetInfo:
        """What a click on ``el`` acts on: the button around a label or an icon, and the row
        around a file's name."""
        role = _text(_maybe(el, "AXRole"))
        if role in _LABEL_ROLES:
            button = _around(el, _LABEL_ROLES, _CLICKABLE_ROLES)
            if button is not None and (info := self._info(button)).name:
                return info  # a nameless button: its label says more
        info = self._info(el)
        nameless = role in _FILE_ROLES and not info.name
        # In Finder a double click on the date or the size opens the file too.
        in_finder = info.process_name == "finder" and role in _FILE_ROLES | _LABEL_ROLES
        if info.is_password or not (nameless or in_finder):
            return info
        row = _around(el, frozenset({"AXCell", "AXGroup"}), frozenset({"AXRow"}))
        if row is not None and (around := self._info(row)).name:
            return around
        return replace(info, name=_file_name(el)) if nameless else info

    def _patiently(self, look: Callable[[], TargetInfo | None]) -> TargetInfo | None:
        """No answer means the user gets asked, so a passing error gets a second try. A browser
        that was only just asked to describe its pages gets a moment to do it; "a page" isn't
        what gets clicked, so after that it counts as no answer."""
        deadline = time.monotonic() + WEB_WAIT_S
        failed = 0
        while True:
            try:
                info = look()
            except _NoAnswer as exc:
                log.debug("no answer: %s", exc)
                info = None
            if info is None:
                failed += 1
                if failed == 2:
                    return None
                time.sleep(0.05)
            elif (info.control_type in _VAGUE and not info.is_password
                  and self._still_waking(info.process_id)):
                if time.monotonic() >= deadline:
                    return None
                time.sleep(0.1)
            else:
                return info

    def _look_at(self, p: Point) -> TargetInfo | None:
        root = self._system
        el, code = _hit(root, p)
        if el is None or _pid(el) == self._own_pid:
            # Our own overlay is over everything, and some apps only answer when asked directly.
            window = _window_at(p)
            if window is None:
                return None
            if window.pid == self._own_pid:
                return self._program(window.pid, "WindowControl", window, name="tandem")
            root = Ax.AXUIElementCreateApplication(window.pid)
            el, code = _hit(root, p)
            if el is None:
                if code in _NONE_THERE:
                    return self._program(window.pid, window=window)
                raise _NoAnswer(f"nothing at that point: {code}")
        if self._wake(_pid(el)):
            # The first answer is a browser's guess; by now it has looked.
            time.sleep(HIT_AGAIN_S)
            again, _ = _hit(root, p)
            if again is not None and _pid(again) != self._own_pid:
                el = again
        return self._clicked(el)

    def _target_at(self, p: Point) -> TargetInfo | None:
        return self._patiently(lambda: self._look_at(p))

    def _look_at_focus(self) -> TargetInfo | None:
        front = self._front(_on_screen())
        if front == self._own_pid:
            return self._program(front, "WindowControl", name="tandem")
        # The system knows about panels like Spotlight; but for some apps it has no answer.
        el = _element(_maybe(self._system, "AXFocusedUIElement"))
        if el is None:
            if not front:
                return None
            app = Ax.AXUIElementCreateApplication(front)
            self._wake(front)
            el = (_element(_ask(app, "AXFocusedUIElement"))
                  or _element(_ask(app, "AXFocusedWindow")))
            if el is None:
                return self._program(front)
        pid = _pid(el)
        if pid == self._own_pid:
            return self._program(pid, "WindowControl", name="tandem")
        self._wake(pid)
        return self._info(el)

    def _focused(self) -> TargetInfo | None:
        info = self._patiently(self._look_at_focus)
        if (info is not None and not info.is_password and info.control_type in _BOXES
                and starts_programs(info.process_name, self.foreground().window_class)):
            info = replace(info, value=self._value())
        if info is not None and (info.is_password or info.control_type not in _VAGUE):
            return info
        # Only a page or a window, or no idea: it may well be a password field in there that has
        # the keyboard. A list or a button is known not to be one.
        secret = _secure_input_pid()
        if secret and info is None:
            info = self._program(secret)
        if secret and info is not None and info.process_id == secret:
            info = replace(info, is_password=True)
        return info

    def _value(self) -> str | None:
        """What is in the focused text box, or None if it won't say."""
        el = _element(_maybe(self._system, "AXFocusedUIElement"))
        if el is None:
            app = Ax.AXUIElementCreateApplication(self._front(_on_screen()))
            el = _element(_maybe(app, "AXFocusedUIElement"))
        value = _maybe(el, "AXValue") if el is not None else None
        return str(value)[:_VALUE_MAX] if isinstance(value, str) else None

    def _outline(self, max_nodes: int, to_frame: Callable[[Point], Point]) -> str:
        fg = self._foreground()
        if not fg.process_id or fg.process_id == self._own_pid:
            return ""
        app = Ax.AXUIElementCreateApplication(fg.process_id)
        self._wake(fg.process_id)
        root = (_element(_maybe(app, "AXFocusedWindow"))
                or _element(_maybe(app, "AXMainWindow")))
        if root is None:
            return ""
        time.sleep(min(self._still_waking(fg.process_id), self._timeout_s))
        deadline = time.monotonic() + OUTLINE_BUDGET_S
        lines: list[_Line] = []
        # Each with its depth, the part of the screen it can be seen in, and the nameless row
        # or button, or the file, it is in.
        queue: deque[tuple[Any, int, Rect | None, _Line | None]] = deque(
            [(root, 0, fg.bounds, None)])
        skipped = 0
        out_of_time = False
        while queue:
            el, depth, seen, nameless = queue.popleft()
            if time.monotonic() > deadline:
                out_of_time = True
                break
            try:
                asked = _read(el, _OUTLINED)
            except _NoAnswer as exc:
                log.debug("outline skipped a node: %s", exc)
                continue
            role, subrole = _text(asked["AXRole"]), _text(asked["AXSubrole"])
            kind = control_type(role, subrole).removesuffix("Control")
            bounds = _rect(asked)
            if role in _FLOATING:
                seen = None
            if depth > 0 and bounds is not None and _area(bounds):
                shown = _overlap(bounds, seen) if seen else bounds
                if shown is None:
                    continue  # scrolled out of sight, with everything in it
                if role == "AXScrollArea":
                    seen = shown
                words = ""
                part = (nameless is not None and nameless.file
                        and role in _FILE_ROLES | _LABEL_ROLES)
                if nameless is not None and not nameless.file:
                    # A cell that is most of its row, like in every sidebar: one line for both.
                    whole = role == "AXCell" and _area(bounds) > _area(nameless.bounds) / 2
                    words = (_said_name(el, asked, role) if whole
                             else _words_in(el, asked, role, subrole))
                if nameless is not None and words:
                    nameless.name = f"{nameless.name} {words}".strip()[:_NAME_MAX]
                    if role == "AXCell":
                        nameless = None  # what is in it only says the same again
                elif kind in INTERACTIVE and not part:
                    name, hint = _said_name(el, asked, role), _hint(asked)
                    file = False
                    if role == "AXTextField" and subrole != _PASSWORD and not (name or hint):
                        name = _file_name(el)
                    elif (role == "AXRow" and not name and fg.process_name == "finder"
                          and len(lines) < max_nodes):
                        name = _content(el, row=True)
                        file = bool(name)
                    line = _Line(kind, name, hint, bounds, file)
                    # A cell without a name is only a part of its row.
                    if (kind != "Document" or name) and (role != "AXCell" or name):
                        if len(lines) >= max_nodes:
                            skipped += 1
                        else:
                            lines.append(line)
                        nameless = (line if file or not (name or kind in ("Edit", "Document"))
                                    else None)
            if depth < OUTLINE_MAX_DEPTH:
                below = depth + (depth == 0 or kind not in _WRAPPERS)
                queue.extend((c, below, seen, nameless) for c in self._parts(el, role, asked))
        out = [format_header(fg.window_title, fg.process_name)]
        out += [format_line(x.kind, x.name or x.hint, x.bounds, to_frame) for x in lines]
        if skipped:
            out.append(f"… ({skipped} more not listed)")
        elif out_of_time:
            out.append("… (more not listed)")
        return "\n".join(out)

    @staticmethod
    def _parts(el: Any, role: str, asked: dict[str, Any]) -> list[Any]:
        """What is in it; of a long list only the rows in sight."""
        if role in ("AXTable", "AXOutline", "AXList"):
            for attribute in ("AXVisibleRows", "AXVisibleChildren"):
                if rows := _elements(_maybe(el, attribute)):
                    return rows
        return _elements(asked["AXChildren"])

    # ------------------------------------------------------------------ public API

    def target_at(self, p: Point) -> TargetInfo | None:
        return self._run(lambda: self._target_at(p), None)

    def focused(self) -> TargetInfo | None:
        return self._run(self._focused, None)

    def foreground(self) -> TargetInfo:
        # The window server answers for a frozen app too, and the app itself is only asked for
        # a moment, so this runs inline instead of queueing behind the worker.
        if self._closed:
            return TargetInfo()
        try:
            return self._pooled(self._foreground)
        except Exception as exc:
            log.debug("no foreground: %s", exc)
            return TargetInfo()

    def foreground_hwnd(self) -> int:
        """The CGWindowID of the front window, 0 if the app in front has none open."""
        if self._closed:
            return 0
        try:
            return self._pooled(self._hwnd)
        except Exception as exc:
            log.debug("no front window: %s", exc)
            return 0

    def outline(self, *, max_nodes: int, to_frame: Callable[[Point], Point]) -> str:
        return self._run(
            lambda: self._outline(max_nodes, to_frame),
            "",
            timeout_s=OUTLINE_BUDGET_S + self._timeout_s + 0.5,
        )
