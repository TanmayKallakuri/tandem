from __future__ import annotations

import os
import time
from types import SimpleNamespace

import pytest

from tandem.contracts import TargetInfo
from tandem.inspect import (
    UiaInspector,
    format_header,
    format_line,
    process_name_for,
)


def ident(p):
    return p


def test_format_line_identity_mapping():
    assert format_line("Button", "Send", (100, 200, 180, 240), ident) == \
        'Button "Send" @ (140, 220) size 80x40'


def test_format_line_scaled_mapping():
    half = lambda p: (p[0] // 2, p[1] // 2)  # noqa: E731
    assert format_line("Edit", "Search", (100, 200, 300, 240), half) == \
        'Edit "Search" @ (100, 110) size 100x20'


def test_format_line_unnamed_and_cleaned_names():
    assert format_line("Edit", "", (0, 0, 10, 10), ident) == "Edit @ (5, 5) size 10x10"
    line = format_line("Button", 'Say "hi"\n  now', (0, 0, 10, 10), ident)
    assert line.startswith("Button \"Say 'hi' now\"")
    long = format_line("Button", "x" * 200, (0, 0, 10, 10), ident)
    assert "…" in long and len(long) < 100


def test_format_line_min_size_one():
    assert format_line("Button", "a", (5, 5, 5, 5), ident).endswith("size 1x1")


def test_format_header():
    assert format_header("Inbox", "outlook.exe") == 'Window "Inbox" (outlook.exe)'
    assert format_header("", "") == 'Window "" (unknown)'


def test_process_name_for_own_pid():
    name = process_name_for(os.getpid())
    assert name.endswith(".exe") and name == name.lower()
    assert "python" in name
    assert process_name_for(os.getpid()) == name  # cached path


def test_process_name_for_bad_pids():
    assert process_name_for(0) == ""
    assert process_name_for(-5) == ""
    assert process_name_for(4_000_000_000) == ""


def test_timeout_returns_default_without_raising():
    insp = UiaInspector(timeout_s=0.05)
    try:
        t0 = time.monotonic()
        assert insp._run(lambda: time.sleep(0.5) or "late", "default") == "default"
        assert time.monotonic() - t0 < 0.4
    finally:
        insp.close()


def test_exception_returns_default():
    insp = UiaInspector()
    try:
        def boom() -> int:
            raise OSError("COM exploded")

        assert insp._run(boom, 7) == 7
    finally:
        insp.close()


def test_calls_run_on_one_dedicated_thread():
    import threading

    insp = UiaInspector()
    try:
        ids = {insp._run(threading.get_ident, 0) for _ in range(5)}
        assert len(ids) == 1 and threading.get_ident() not in ids
    finally:
        insp.close()


def test_after_close_returns_defaults():
    insp = UiaInspector()
    insp.close()
    assert insp.target_at((1, 1)) is None
    assert insp.focused() is None
    assert insp.foreground() == TargetInfo()
    assert insp.foreground_hwnd() == 0
    assert insp.outline(max_nodes=5, to_frame=ident) == ""


class _Focused:
    ProcessId, Name, ControlTypeName, AutomationId = 0, "Email", "EditControl", ""
    BoundingRectangle = None

    def __init__(self, password=False):
        self._password = password

    def GetTopLevelControl(self):
        return None

    @property
    def IsPassword(self):
        if isinstance(self._password, Exception):
            raise self._password
        return self._password


def _focus_returns(monkeypatch, *answers):
    import uiautomation as auto

    left = list(answers)

    def focused():
        answer = left.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(auto, "GetFocusedControl", focused)
    monkeypatch.setattr("tandem.inspect.time.sleep", lambda s: None)


def test_focused_retries_a_passing_com_error(monkeypatch):
    _focus_returns(monkeypatch, OSError("busy"), _Focused(password=True))
    insp = UiaInspector()
    try:
        info = insp.focused()
        assert info is not None and info.is_password
    finally:
        insp.close()


def test_focused_is_unknown_when_the_password_flag_cannot_be_read(monkeypatch):
    broken = _Focused(password=OSError("gone"))
    _focus_returns(monkeypatch, broken, broken)
    insp = UiaInspector()
    try:
        assert insp.focused() is None  # not "an ordinary field"
    finally:
        insp.close()


class Ctrl:
    def __init__(self, kind, name="", parent=None):
        self.ControlTypeName, self.Name, self.parent = kind, name, parent

    def GetParentControl(self):
        return self.parent


def test_a_click_on_a_label_is_judged_by_the_button_around_it():
    from tandem.inspect import clickable

    pay = Ctrl("ButtonControl", "Pay now")
    icon = Ctrl("ImageControl", "", Ctrl("GroupControl", "", pay))
    assert clickable(icon) is pay
    assert clickable(pay) is pay
    text = Ctrl("TextControl", "Pay", Ctrl("ButtonControl", ""))
    assert clickable(text) is text  # a nameless button says less than its label
    prose = Ctrl("TextControl", "Hello", Ctrl("DocumentControl", "Page", pay))
    assert clickable(prose) is prose
    assert clickable(Ctrl("TextControl", "x")).Name == "x"


class Pattern:
    def __init__(self, value=None, text=None):
        self.Value = value
        self.DocumentRange = type("R", (), {"GetText": lambda _self, n: text})()


@pytest.mark.parametrize(("process", "password", "patterns", "want"), [
    ("searchhost.exe", False, {"ValuePattern": Pattern(value="cmd /c x")}, "cmd /c x"),
    ("searchhost.exe", False, {"TextPattern": Pattern(text="cmd /c x")}, "cmd /c x"),
    ("searchhost.exe", False, {}, None),
    ("searchhost.exe", True, {"ValuePattern": Pattern(value="secret")}, None),
    ("chrome.exe", False, {"ValuePattern": Pattern(value="private")}, None),
])
def test_a_box_is_only_read_where_enter_can_run_it(monkeypatch, process, password, patterns, want):
    import uiautomation as auto

    names = {auto.PatternId.ValuePattern: "ValuePattern", auto.PatternId.TextPattern: "TextPattern"}
    ctrl = SimpleNamespace(IsPassword=password, GetPattern=lambda i: patterns.get(names[i]))
    monkeypatch.setattr(auto, "GetFocusedControl", lambda: ctrl)
    insp = UiaInspector()
    try:
        monkeypatch.setattr(insp, "_info", lambda c: TargetInfo(
            name="Search", control_type="EditControl", process_name=process))
        monkeypatch.setattr(insp, "foreground_hwnd", lambda: 0)
        assert insp.focused().value == want
    finally:
        insp.close()
