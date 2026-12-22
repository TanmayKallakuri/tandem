import time

import pytest

from tandem import watchdog
from tandem.config import Config
from tandem.watchdog import InputWatchdog, WatchLogic, parse_hotkey

ESC = 0x1B


def make(px=40, esc=0.5) -> WatchLogic:
    return WatchLogic(px, esc)


def armed(origin=(100, 100), **kw) -> WatchLogic:
    lg = make(**kw)
    lg.arm(origin)
    return lg


def test_injected_ignored_entirely():
    lg = armed()
    lg.set_session_active(True)
    assert lg.on_mouse_move(900, 900, True, 1.0) == []
    assert lg.on_mouse_button(True, 2.0) == []
    assert lg.on_key_down(0x41, True, 3.0) == []
    assert lg.on_key_down(ESC, True, 4.0) == []
    assert lg.on_key_down(ESC, True, 4.1) == []
    assert lg.last_physical_input == 0.0


def test_physical_updates_last_input_even_when_disarmed():
    lg = make()
    lg.on_mouse_move(1, 1, False, 5.0)
    assert lg.last_physical_input == 5.0
    lg.on_key_down(0x41, False, 6.0)
    assert lg.last_physical_input == 6.0
    lg.on_mouse_button(False, 7.0)
    assert lg.last_physical_input == 7.0


def test_disarmed_no_takeover():
    lg = make()
    assert lg.on_mouse_move(0, 0, False, 1) == []
    assert lg.on_mouse_move(999, 999, False, 2) == []
    assert lg.on_mouse_button(False, 3) == []
    assert lg.on_key_down(0x41, False, 4) == []


def test_mouse_threshold():
    lg = armed()
    assert lg.on_mouse_move(100, 100, False, 1) == []
    assert lg.on_mouse_move(140, 100, False, 2) == []  # exactly 40: not > 40
    assert lg.on_mouse_move(141, 100, False, 3) == ["takeover:mouse"]


def test_mouse_threshold_is_euclidean():
    lg = armed()
    assert lg.on_mouse_move(130, 130, False, 1) == ["takeover:mouse"]  # ~42.4


def test_unknown_origin_first_move_sets_it():
    lg = make()
    lg.arm()
    assert lg.on_mouse_move(500, 500, False, 1) == []
    assert lg.origin == (500, 500)
    assert lg.on_mouse_move(520, 500, False, 2) == []
    assert lg.on_mouse_move(600, 500, False, 3) == ["takeover:mouse"]


def test_once_per_arm_then_rearm():
    lg = armed()
    assert lg.on_mouse_move(500, 500, False, 1) == ["takeover:mouse"]
    assert lg.on_mouse_move(900, 900, False, 2) == []
    assert lg.on_mouse_button(False, 3) == []
    assert lg.on_key_down(0x41, False, 4) == []
    lg.arm((0, 0))
    assert lg.on_key_down(0x41, False, 5) == ["takeover:key"]
    assert lg.on_key_down(0x42, False, 6) == []


def test_click_takeover():
    lg = armed()
    assert lg.on_mouse_button(False, 1) == ["takeover:click"]
    assert lg.on_mouse_button(False, 2) == []


def test_key_takeover():
    lg = armed()
    assert lg.on_key_down(0x41, False, 1) == ["takeover:key"]


@pytest.mark.parametrize("vk", [0x10, 0x11, 0x12, 0x5B, 0x5C, 0xA0, 0xA1, 0xA2, 0xA3, 0xA4, 0xA5])
def test_modifiers_are_not_takeover(vk):
    lg = armed()
    assert lg.on_key_down(vk, False, 1) == []
    assert lg.last_physical_input == 1
    assert lg.on_key_down(0x41, False, 2) == ["takeover:key"]  # still armed


def test_disarm_stops_reporting():
    lg = armed()
    lg.disarm()
    assert lg.on_mouse_button(False, 1) == []


def test_esc_is_never_takeover():
    lg = armed()
    lg.session_active = False
    assert lg.on_key_down(ESC, False, 1) == []
    lg.set_session_active(True)
    assert lg.on_key_down(ESC, False, 2) == ["esc_once"]
    assert lg.on_mouse_button(False, 3) == ["takeover:click"]  # still armed afterwards


def test_esc_ignored_without_session():
    lg = armed()
    assert lg.on_key_down(ESC, False, 1) == []
    assert lg.on_key_down(ESC, False, 1.1) == []
    assert lg.last_physical_input == 1.1


def test_double_esc_within_window_stops_then_resets():
    lg = make(esc=0.5)
    lg.set_session_active(True)
    assert lg.on_key_down(ESC, False, 10.0) == ["esc_once"]
    assert lg.on_key_down(ESC, False, 10.4) == ["stop"]
    assert lg.on_key_down(ESC, False, 10.5) == ["esc_once"]  # reset: counts as a first press
    assert lg.on_key_down(ESC, False, 10.9) == ["stop"]


def test_double_esc_boundary_and_outside():
    lg = make(esc=0.5)
    lg.set_session_active(True)
    assert lg.on_key_down(ESC, False, 10.0) == ["esc_once"]
    assert lg.on_key_down(ESC, False, 10.5) == ["stop"]  # inclusive
    assert lg.on_key_down(ESC, False, 20.0) == ["esc_once"]
    assert lg.on_key_down(ESC, False, 20.51) == ["esc_once"]  # too slow; new first press
    assert lg.on_key_down(ESC, False, 20.6) == ["stop"]


def test_injected_esc_does_not_pair_with_physical():
    lg = make()
    lg.set_session_active(True)
    assert lg.on_key_down(ESC, False, 1.0) == ["esc_once"]
    assert lg.on_key_down(ESC, True, 1.1) == []
    assert lg.on_key_down(ESC, False, 1.2) == ["stop"]


def test_session_inactive_clears_pending_esc():
    lg = make()
    lg.set_session_active(True)
    lg.on_key_down(ESC, False, 1.0)
    lg.set_session_active(False)
    lg.set_session_active(True)
    assert lg.on_key_down(ESC, False, 1.1) == ["esc_once"]


def test_an_esc_while_a_request_becomes_a_task_still_counts():
    lg = make()
    lg.set_session_active(True)
    assert lg.on_key_down(ESC, False, 1.0) == ["esc_once"]
    lg.set_session_active(True)  # the request is a task now
    assert lg.on_key_down(ESC, False, 1.1) == ["stop"]


def test_there_is_time_to_read_the_hint_between_two_escs():
    lg = make(esc=Config().double_esc_s)
    lg.set_session_active(True)
    assert lg.on_key_down(ESC, False, 10.0) == ["esc_once"]  # "Press Esc again to stop"
    assert lg.on_key_down(ESC, False, 12.0) == ["stop"]


def test_every_task_gets_fresh_hooks():
    wd = InputWatchdog(
        hotkey="f24", takeover_move_px=40, double_esc_s=0.5,
        on_takeover=lambda _r: None, on_esc_once=lambda: None, on_stop=lambda: None,
        on_hotkey=lambda: None, on_hotkey_error=lambda _m: None,
    )  # fmt: skip
    made: list[list[int]] = []
    removed: list[int] = []
    wd._install_hooks = lambda: made.append([len(made) * 2 + 1, len(made) * 2 + 2]) or made[-1]
    unhook = watchdog._user32.UnhookWindowsHookEx
    watchdog._user32.UnhookWindowsHookEx = removed.append
    try:
        wd.start()
        wd.set_session_active(True)
        wd.set_session_active(True)  # the same task
        for _ in range(100):
            if len(removed) == 2:
                break
            time.sleep(0.01)
        assert made == [[1, 2], [3, 4]] and removed == [1, 2]
        wd._install_hooks = lambda: [9]  # Windows refuses one of them: the old pair stays
        assert wd._renew_hooks([3, 4]) == [3, 4] and removed == [1, 2, 9]
    finally:
        wd.stop()
        watchdog._user32.UnhookWindowsHookEx = unhook
    assert removed == [1, 2, 9, 3, 4]


def test_parse_hotkey():
    assert parse_hotkey("ctrl+alt+space") == (0x2 | 0x1, 0x20)
    assert parse_hotkey("Win+Shift+F9") == (0x8 | 0x4, 0x78)
    assert parse_hotkey("f12") == (0, 0x7B)
    for bad in ["", "ctrl+alt", "bogus+a", "ctrl+Blorp"]:
        with pytest.raises(ValueError):
            parse_hotkey(bad)


def test_register_hotkeys_failure_isolated_and_named():
    from tandem.watchdog import MOD_NOREPEAT, register_hotkeys

    calls = []
    errors = []

    def reg(hid, mods, vk):
        calls.append((hid, mods, vk))
        return hid != 2

    plan = [(1, "ctrl+alt+space", "ctrl+alt+space"), (2, "ctrl+alt+v", "ctrl+alt+v"),
            (3, "bogus+x", "bogus+x"), (4, "f9", "f9")]  # fmt: skip
    ok = register_hotkeys(plan, reg, errors.append)
    assert ok == [1, 4]
    assert [c[0] for c in calls] == [1, 2, 4]  # bad spec never reaches register
    assert all(c[1] & MOD_NOREPEAT for c in calls)
    assert len(errors) == 2
    assert errors[0].startswith("ctrl+alt+v:")
    assert errors[1].startswith("bogus+x:")


def test_register_hotkeys_error_callback_exception_swallowed():
    from tandem.watchdog import register_hotkeys

    def boom(_msg):
        raise RuntimeError("x")

    assert register_hotkeys([(1, "a", "a"), (2, "f9", "f9")], lambda *_: False, boom) == []


def test_watchdog_plan_and_callbacks_distinct_ids():
    hits = []
    wd = InputWatchdog(
        hotkey="ctrl+alt+space", takeover_move_px=40, double_esc_s=0.5,
        on_takeover=lambda _r: None, on_esc_once=lambda: None, on_stop=lambda: None,
        on_hotkey=lambda: hits.append("main"), on_hotkey_error=lambda _m: None,
        extra_hotkeys={"ctrl+alt+v": lambda: hits.append("voice"), "f9": lambda: hits.append("f9")},
    )  # fmt: skip
    plan = wd._hotkey_plan()
    assert len({p[0] for p in plan}) == 3
    assert [p[2] for p in plan] == ["ctrl+alt+space", "ctrl+alt+v", "f9"]
    for cb in wd._hotkey_callbacks().values():
        cb()
    assert sorted(hits) == ["f9", "main", "voice"]


def test_watchdog_without_extras_is_unchanged():
    wd = InputWatchdog(
        hotkey="f9", takeover_move_px=40, double_esc_s=0.5,
        on_takeover=lambda _r: None, on_esc_once=lambda: None, on_stop=lambda: None,
        on_hotkey=lambda: None, on_hotkey_error=lambda _m: None,
    )  # fmt: skip
    assert len(wd._hotkey_plan()) == 1


def test_leaving_a_card_only_ignores_movement():
    lg = WatchLogic(12, 0.5)
    lg.arm((0, 0), moves=False)
    assert lg.on_mouse_move(500, 500, False, 1.0) == []
    assert lg.on_key_down(0x41, False, 1.1) == ["takeover:key"]
    lg.arm((0, 0), moves=False)
    assert lg.on_mouse_button(False, 1.2) == ["takeover:click"]
    lg.arm((0, 0))
    assert lg.on_mouse_move(500, 500, False, 1.3) == ["takeover:mouse"]
