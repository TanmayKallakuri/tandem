"""UI Automation queries: what is under the pointer, what has focus, what is in front.

UIA is COM, and COM objects belong to the thread that made them, so every call runs on ONE
dedicated worker thread. Public methods block (up to ``timeout_s``) and never raise: a hung
app or a COM error yields None / an empty result.
"""

from __future__ import annotations

import ctypes
import logging
import threading
import time
from collections import deque
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from ctypes import wintypes
from dataclasses import replace
from typing import Any, TypeVar

from .contracts import Point, Rect, TargetInfo
from .guardian import starts_programs
from .win import integrity

log = logging.getLogger(__name__)

T = TypeVar("T")

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
OUTLINE_MAX_DEPTH = 14
OUTLINE_BUDGET_S = 1.2
OUTLINE_NAME_MAX = 60

INTERACTIVE = frozenset(
    {
        "Button", "SplitButton", "Edit", "ComboBox", "CheckBox", "RadioButton", "Hyperlink",
        "MenuItem", "ListItem", "TabItem", "TreeItem", "Slider", "Spinner", "DataItem",
        "Document",
    }
)

# --------------------------------------------------------------------------- pure pieces

_BOXES = frozenset({"EditControl", "ComboBoxControl", "DocumentControl"})
_VALUE_MAX = 4000


def _class_of(hwnd: int) -> str:
    user32 = ctypes.WinDLL("user32")
    name = ctypes.create_unicode_buffer(64)
    user32.GetClassNameW(wintypes.HWND(hwnd), name, 64)
    return name.value


def _value(ctrl: Any) -> str | None:
    """What is in a text box, or None if it won't say."""
    import uiautomation as auto

    for pattern, read in ((auto.PatternId.ValuePattern, lambda p: p.Value),
                          (auto.PatternId.TextPattern,
                           lambda p: p.DocumentRange.GetText(_VALUE_MAX))):
        try:
            found = ctrl.GetPattern(pattern)
            if found is not None:
                return str(read(found))[:_VALUE_MAX]
        except Exception as exc:
            log.debug("couldn't read a text box: %s", type(exc).__name__)
    return None


_LABELS = frozenset({"TextControl", "ImageControl", "GroupControl"})
_CLICKABLE = frozenset({"ButtonControl", "SplitButtonControl", "HyperlinkControl",
                        "MenuItemControl", "TabItemControl", "CheckBoxControl",
                        "RadioButtonControl"})


def clickable(ctrl: Any, up: int = 3) -> Any:
    """The button a click on ``ctrl`` presses: web pages put a label or an icon inside it,
    and that is what sits under the pointer."""
    at = ctrl
    for _ in range(up):
        if at.ControlTypeName not in _LABELS:
            break
        at = at.GetParentControl()
        if at is None:
            break
        if at.ControlTypeName in _CLICKABLE:
            return at if at.Name else ctrl  # a nameless button: its label says more
    return ctrl


_process_cache: dict[int, str] = {}
_process_lock = threading.Lock()


def process_name_for(pid: int) -> str:
    """Lowercase exe name of ``pid`` ('' if unknown or inaccessible). Cached by pid."""
    if pid <= 0:
        return ""
    with _process_lock:
        cached = _process_cache.get(pid)
    if cached is not None:
        return cached
    name = _query_process_name(pid)
    if name:  # don't cache failures: the pid may just be momentarily inaccessible
        with _process_lock:
            _process_cache[pid] = name
    return name


def _query_process_name(pid: int) -> str:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return ""
    try:
        size = wintypes.DWORD(1024)
        buf = ctypes.create_unicode_buffer(size.value)
        if not kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return ""
        return buf.value.replace("/", "\\").rsplit("\\", 1)[-1].lower()
    finally:
        kernel32.CloseHandle(handle)


def format_line(
    kind: str, name: str, bounds: Rect, to_frame: Callable[[Point], Point]
) -> str:
    """``Button "Send" @ (cx, cy) size WxH`` with centre and size in frame space."""
    x0, y0, x1, y1 = bounds
    cx, cy = to_frame(((x0 + x1) // 2, (y0 + y1) // 2))
    fx0, fy0 = to_frame((x0, y0))
    fx1, fy1 = to_frame((x1, y1))
    w, h = max(1, abs(fx1 - fx0)), max(1, abs(fy1 - fy0))
    clean = " ".join(name.replace('"', "'").split())
    if len(clean) > OUTLINE_NAME_MAX:
        clean = clean[: OUTLINE_NAME_MAX - 1] + "…"
    label = f'{kind} "{clean}"' if clean else kind
    return f"{label} @ ({cx}, {cy}) size {w}x{h}"


def format_header(title: str, process_name: str) -> str:
    clean = " ".join(title.replace('"', "'").split())
    return f'Window "{clean}" ({process_name or "unknown"})'


def _rect_of(ctrl_rect: Any) -> Rect:
    return (int(ctrl_rect.left), int(ctrl_rect.top), int(ctrl_rect.right), int(ctrl_rect.bottom))


# --------------------------------------------------------------------------- inspector


def _init_com() -> None:
    import uiautomation as auto

    auto.Logger.SetLogFile("")  # or it writes window names to a file in the current folder
    auto.InitializeUIAutomationInCurrentThread()


class UiaInspector:
    def __init__(self, timeout_s: float = 1.5) -> None:
        self._timeout_s = timeout_s
        self._pool = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="tandem-uia", initializer=_init_com
        )

    # ------------------------------------------------------------------ plumbing

    def _run(self, fn: Callable[[], T], default: T, timeout_s: float | None = None) -> T:
        try:
            fut = self._pool.submit(fn)
        except RuntimeError:  # closed
            return default
        try:
            return fut.result(timeout=self._timeout_s if timeout_s is None else timeout_s)
        except FutureTimeout:
            fut.cancel()
            log.warning("UIA call timed out")
            return default
        except Exception as exc:  # COM errors, vanished elements
            log.debug("UIA call failed: %s", exc)
            return default

    def close(self) -> None:
        self._closed = True
        self._pool.shutdown(wait=False, cancel_futures=True)

    # ------------------------------------------------------------------ worker-side

    @staticmethod
    def _info(ctrl: Any, *, with_top_title: bool = True) -> TargetInfo:
        pid = int(ctrl.ProcessId)
        title = ""
        if with_top_title:
            try:
                top = ctrl.GetTopLevelControl()
                title = top.Name if top is not None else ""
            except Exception:
                title = ""
        try:
            password = bool(ctrl.IsPassword)
        except Exception:
            password = False
        try:
            bounds: Rect | None = _rect_of(ctrl.BoundingRectangle)
        except Exception:
            bounds = None
        return TargetInfo(
            name=ctrl.Name or "",
            control_type=ctrl.ControlTypeName or "",
            automation_id=ctrl.AutomationId or "",
            is_password=password,
            process_name=process_name_for(pid),
            process_id=pid,
            window_title=title or "",
            bounds=bounds,
            elevated=integrity.is_above_us(pid),
        )

    def _target_at(self, p: Point) -> TargetInfo | None:
        import uiautomation as auto

        # No answer means the user gets asked, so a passing COM error gets a second try.
        for last_try in (False, True):
            try:
                ctrl = auto.ControlFromPoint(p[0], p[1])
                if ctrl is not None:
                    return self._info(clickable(ctrl))
            except Exception:
                if last_try:
                    raise
            if not last_try:
                time.sleep(0.05)
        return None

    def _focused(self) -> TargetInfo | None:
        import uiautomation as auto

        # The password rule rests on this answer, so a passing COM error gets a second try
        # and an unreadable IsPassword counts as "unknown", never as "not a password".
        for last_try in (False, True):
            try:
                ctrl = auto.GetFocusedControl()
                if ctrl is not None:
                    password = bool(ctrl.IsPassword)
                    info = replace(self._info(ctrl), is_password=password)
                    if (not password and info.control_type in _BOXES
                            and starts_programs(info.process_name,
                                                _class_of(self.foreground_hwnd()))):
                        info = replace(info, value=_value(ctrl))
                    return info
            except Exception:
                if last_try:
                    raise
            if not last_try:
                time.sleep(0.05)
        return None

    @staticmethod
    def _hwnd() -> int:
        user32 = ctypes.WinDLL("user32")
        user32.GetForegroundWindow.restype = wintypes.HWND
        return int(user32.GetForegroundWindow() or 0)

    def _foreground(self) -> TargetInfo:
        hwnd = self._hwnd()
        if not hwnd:
            return TargetInfo()
        user32 = ctypes.WinDLL("user32")
        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(wintypes.HWND(hwnd), ctypes.byref(pid))
        length = user32.GetWindowTextLengthW(wintypes.HWND(hwnd))
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(wintypes.HWND(hwnd), buf, length + 1)
        rect = wintypes.RECT()
        bounds: Rect | None = None
        if user32.GetWindowRect(wintypes.HWND(hwnd), ctypes.byref(rect)):
            bounds = (rect.left, rect.top, rect.right, rect.bottom)
        return TargetInfo(
            name=buf.value,
            control_type="WindowControl",
            process_name=process_name_for(int(pid.value)),
            process_id=int(pid.value),
            window_title=buf.value,
            bounds=bounds,
            elevated=integrity.is_above_us(int(pid.value)),
            window_class=_class_of(hwnd),
        )

    def _outline(self, max_nodes: int, to_frame: Callable[[Point], Point]) -> str:
        import uiautomation as auto

        hwnd = self._hwnd()
        root = auto.ControlFromHandle(hwnd) if hwnd else None
        if root is None:
            return ""
        deadline = time.monotonic() + OUTLINE_BUDGET_S
        fg = self._foreground()
        lines = [format_header(fg.window_title or root.Name or "", fg.process_name)]
        queue: deque[tuple[Any, int]] = deque([(root, 0)])
        listed = 0
        skipped = 0
        out_of_time = False
        while queue:
            ctrl, depth = queue.popleft()
            if time.monotonic() > deadline:
                out_of_time = True
                break
            try:
                if depth > 0:
                    kind = (ctrl.ControlTypeName or "").removesuffix("Control")
                    if kind in INTERACTIVE and not ctrl.IsOffscreen:
                        r = ctrl.BoundingRectangle
                        name = ctrl.Name or ""
                        if r.right > r.left and r.bottom > r.top and (
                            kind != "Document" or name
                        ):
                            if listed >= max_nodes:
                                skipped += 1
                            else:
                                lines.append(format_line(kind, name, _rect_of(r), to_frame))
                                listed += 1
                if depth < OUTLINE_MAX_DEPTH:
                    queue.extend((c, depth + 1) for c in ctrl.GetChildren())
            except Exception as exc:
                log.debug("outline skipped a node: %s", exc)
        if skipped:
            lines.append(f"… ({skipped} more not listed)")
        elif out_of_time:
            lines.append("… (more not listed)")
        return "\n".join(lines)

    # ------------------------------------------------------------------ public API

    def target_at(self, p: Point) -> TargetInfo | None:
        return self._run(lambda: self._target_at(p), None)

    def focused(self) -> TargetInfo | None:
        return self._run(self._focused, None)

    def foreground(self) -> TargetInfo:
        # Plain Win32 (GetWindowText reads the cached caption, it can't hang on a frozen
        # app), so it runs inline instead of queueing behind UIA calls on the worker.
        if getattr(self, "_closed", False):
            return TargetInfo()
        try:
            return self._foreground()
        except Exception:
            return TargetInfo()

    def foreground_hwnd(self) -> int:
        if getattr(self, "_closed", False):
            return 0
        try:
            return self._hwnd()
        except Exception:
            return 0

    def outline(self, *, max_nodes: int, to_frame: Callable[[Point], Point]) -> str:
        return self._run(
            lambda: self._outline(max_nodes, to_frame),
            "",
            timeout_s=OUTLINE_BUDGET_S + self._timeout_s + 0.5,
        )
