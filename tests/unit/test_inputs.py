import ctypes
import threading

import pytest

from tandem import inputs
from tandem.inputs import (
    EXT,
    INPUT,
    DryRunDriver,
    is_extended,
    normalize_absolute,
    parse_combo,
    vk_of,
)


def test_input_struct_size():
    assert ctypes.sizeof(INPUT) == 40


@pytest.mark.parametrize(
    ("combo", "vks"),
    [
        ("Return", [0x0D]),
        ("enter", [0x0D]),
        ("TAB", [0x09]),
        ("Escape", [0x1B]),
        ("esc", [0x1B]),
        ("BackSpace", [0x08]),
        ("space", [0x20]),
        ("ctrl+c", [0x11, 0x43]),
        ("Control_L+A", [0xA2, 0x41]),
        ("alt+F4", [0x12, 0x73]),
        ("ctrl+shift+Escape", [0x11, 0x10, 0x1B]),
        ("f24", [0x87]),
        ("1", [0x31]),
        ("KP_0", [0x60]),
        ("KP_9", [0x69]),
        ("minus", [0xBD]),
        ("ctrl+plus", [0x11, 0xBB]),
        ("ctrl++", [0x11, 0xBB]),
        ("Shift_R+a", [0xA1, 0x41]),
        ("Caps_Lock", [0x14]),
        ("Pause", [0x13]),
    ],
)
def test_parse_combo_plain(combo, vks):
    assert [vk_of(c) for c in parse_combo(combo)] == vks


@pytest.mark.parametrize(
    "name",
    ["Delete", "Del", "Insert", "Home", "End", "Page_Up", "Prior", "PageUp", "Page_Down",
     "Next", "PageDown", "Up", "Down", "Left", "Right", "Control_R", "Alt_R", "super",
     "win", "cmd", "meta", "Super_L", "KP_Enter", "Print", "Menu"],
)  # fmt: skip
def test_extended_keys(name):
    (code,) = parse_combo(name)
    assert is_extended(code)
    assert code & EXT


@pytest.mark.parametrize("name", ["Return", "Tab", "a", "F5", "ctrl", "shift", "KP_5"])
def test_not_extended(name):
    assert not any(is_extended(c) for c in parse_combo(name))


def test_kp_enter_shares_vk_with_return():
    assert vk_of(parse_combo("KP_Enter")[0]) == vk_of(parse_combo("Return")[0]) == 0x0D


def test_aliases_agree():
    assert parse_combo("Page_Up") == parse_combo("Prior") == parse_combo("pageup")
    assert parse_combo("ctrl") == parse_combo("control") == parse_combo("Control")
    assert parse_combo("super") == parse_combo("win") == parse_combo("cmd")
    assert parse_combo("apostrophe") == parse_combo("quote")
    assert parse_combo("equal") == parse_combo("plus")


def test_single_punctuation_char_uses_layout():
    codes = parse_combo(",")
    assert vk_of(codes[-1]) == 0xBC


@pytest.mark.parametrize("bad", ["Blorp", "ctrl+Blorp", "", "  ", "ctrl+"])
def test_unknown_raises(bad):
    with pytest.raises(ValueError):
        parse_combo(bad)


def test_unknown_names_the_key():
    with pytest.raises(ValueError, match="Blorp"):
        parse_combo("ctrl+Blorp")


SCREEN_SINGLE = (0, 0, 1920, 1080)
SCREEN_NEG = (-1920, -200, 4480, 1440)  # monitor to the left and above the primary


def test_normalize_edges():
    assert normalize_absolute((0, 0), SCREEN_SINGLE) == (0, 0)
    assert normalize_absolute((1919, 1079), SCREEN_SINGLE) == (
        (1919 * 65536 + 1919) // 1920,
        (1079 * 65536 + 1079) // 1080,
    )
    nx, ny = normalize_absolute((1919, 1079), SCREEN_SINGLE)
    assert 0 <= nx <= 65535 and 0 <= ny <= 65535


def test_normalize_negative_origin():
    assert normalize_absolute((-1920, -200), SCREEN_NEG) == (0, 0)
    nx, ny = normalize_absolute((2559, 1239), SCREEN_NEG)
    assert nx <= 65535 and ny <= 65535 and nx > 65000 and ny > 65000
    # origin of the primary monitor sits proportionally inside the desktop
    nx, ny = normalize_absolute((0, 0), SCREEN_NEG)
    assert abs(nx - 65536 * 1920 / 4480) <= 2
    assert abs(ny - 65536 * 200 / 1440) <= 2


def test_normalize_clamps_outside():
    assert normalize_absolute((-99999, -99999), SCREEN_NEG) == (0, 0)
    assert normalize_absolute((99999, 99999), SCREEN_NEG) == normalize_absolute(
        (2559, 1239), SCREEN_NEG
    )


@pytest.mark.parametrize("screen", [SCREEN_SINGLE, SCREEN_NEG, (0, 0, 7680, 2160), (-100, 5, 3, 3)])
def test_normalize_round_trips_every_pixel(screen):
    left, top, w, h = screen
    for x in range(left, left + w, max(1, w // 997)):
        nx, _ = normalize_absolute((x, top), screen)
        assert left + (nx * w) // 65536 == x
    for y in range(top, top + h, max(1, h // 997)):
        _, ny = normalize_absolute((left, y), screen)
        assert top + (ny * h) // 65536 == y


def test_ease_out_cubic():
    assert inputs.ease_out_cubic(0) == 0
    assert inputs.ease_out_cubic(1) == 1
    assert inputs.ease_out_cubic(0.5) > 0.5
    assert inputs.ease_out_cubic(-1) == 0
    assert inputs.ease_out_cubic(2) == 1


def test_dry_run_records_and_tracks_cursor():
    d = DryRunDriver(start=(5, 5))
    assert d.cursor_position() == (5, 5)
    d.move((10, 20), duration_s=0.1)
    assert d.cursor_position() == (10, 20)
    d.click((30, 40), button="left", count=2, modifiers="ctrl")
    assert d.cursor_position() == (30, 40)
    d.click(None, button="right", count=1, modifiers=None)
    assert d.cursor_position() == (30, 40)
    d.button(down=True)
    d.drag((1, 2), (3, 4), modifiers=None, duration_s=0.2)
    assert d.cursor_position() == (3, 4)
    d.scroll((7, 8), direction="down", amount=3, modifiers=None)
    d.type_text("hello")
    d.key("ctrl+a", repeat=2)
    d.hold_key("shift", duration_s=1.0, cancel=threading.Event())
    d.release_all()
    assert len(d.calls) == 10
    assert all(isinstance(c, str) and c for c in d.calls)
    assert "click left x2" in d.calls[1]
    assert "ctrl" in d.calls[1]
    assert "'hello'" in d.calls[6]
    assert d.calls[-1] == "release_all"


def test_dry_run_type_text_returns_detail():
    d = inputs.DryRunDriver()
    assert d.type_text("hello") == "typed 5 characters"


def _paste_driver(monkeypatch, pressed):
    from tandem.win import clipboard

    def fake_paste(text, send_paste, **kw):
        send_paste()
        return True

    monkeypatch.setattr(clipboard, "paste_text", fake_paste)
    d = inputs.WinInputDriver()
    d.key = lambda combo, *, repeat: pressed.append(combo)  # type: ignore[method-assign]
    return d


def test_type_text_paste_path_describes_itself(monkeypatch):
    pressed: list[str] = []
    d = _paste_driver(monkeypatch, pressed)
    assert d.type_text("x" * 20) == "pasted 20 characters"
    assert pressed == ["ctrl+v"]


@pytest.mark.parametrize("text", ["Full name here\t\n", "\tDelete the account", "one field\ttwo"])
def test_a_tab_is_never_typed_unjudged(monkeypatch, text):
    from tandem.win import clipboard

    monkeypatch.setattr(clipboard, "paste_text", lambda *a, **kw: False)
    monkeypatch.setattr(inputs, "_send", lambda events: pytest.fail("typed it"))
    with pytest.raises(RuntimeError, match="a step of its own"):
        inputs.WinInputDriver().type_text(text)


def test_type_text_paste_rechecks_cancel_before_ctrl_v(monkeypatch):
    pressed: list[str] = []
    d = _paste_driver(monkeypatch, pressed)
    cancel = threading.Event()
    from tandem.win import clipboard

    def fake_paste(text, send_paste, **kw):
        cancel.set()  # the user grabbed the mouse while the clipboard was being set up
        send_paste()
        return True

    monkeypatch.setattr(clipboard, "paste_text", fake_paste)
    with pytest.raises(inputs.InputCancelled):
        d.type_text("x" * 20, cancel=cancel)
    assert pressed == []


def test_trailing_newline_is_pasted_without_it_then_enter_pressed(monkeypatch):
    """Chrome's address bar ignores a pasted line break: 'youtube.com\\n' must paste the URL
    and then press a real Return key."""
    from tandem import inputs
    from tandem.win import clipboard

    pasted: list[str] = []
    keys: list[tuple[str, int]] = []

    def fake_paste(text, send_paste, **_kw):
        pasted.append(text)
        return True

    monkeypatch.setattr(clipboard, "paste_text", fake_paste)
    monkeypatch.setattr("tandem.win.windows.foreground_hwnd", lambda: 5)
    d = inputs.WinInputDriver(move_s=0)
    monkeypatch.setattr(d, "key", lambda combo, repeat=1: keys.append((combo, repeat)))
    detail = d.type_text("youtube.com\n")
    assert pasted == ["youtube.com"] and keys == [("Return", 1)]
    assert "Enter" in detail
    pasted.clear()
    keys.clear()
    d.type_text("line one\nline two of the poem")  # inner breaks stay pasted text
    assert pasted == ["line one\nline two of the poem"] and keys == []


def test_enter_is_not_pressed_if_another_window_took_the_focus_during_the_paste(monkeypatch):
    front = [5]
    monkeypatch.setattr("tandem.win.windows.foreground_hwnd", lambda: front[0])
    pressed: list[str] = []
    d = _paste_driver(monkeypatch, pressed)
    from tandem.win import clipboard

    def dialog_pops_up(text, send_paste, **kw):
        send_paste()
        front[0] = 6
        return True

    monkeypatch.setattr(clipboard, "paste_text", dialog_pops_up)
    with pytest.raises(RuntimeError, match="Enter was not pressed"):
        d.type_text("a message to send\n")
    assert pressed == ["ctrl+v"]
    assert d.type_text("no line break at the end") == "pasted 24 characters"
