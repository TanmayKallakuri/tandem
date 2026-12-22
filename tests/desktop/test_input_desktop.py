import os
import threading
import time

import pytest

from tandem.inputs import WinInputDriver
from tandem.watchdog import InputWatchdog

pytestmark = [
    pytest.mark.desktop,
    pytest.mark.skipif(os.environ.get("TANDEM_DESKTOP") != "1", reason="set TANDEM_DESKTOP=1"),
]


def test_injected_move_is_not_a_takeover():
    taken: list[str] = []
    errors: list[str] = []
    wd = InputWatchdog(
        hotkey="ctrl+alt+f23",
        takeover_move_px=10,
        double_esc_s=0.5,
        on_takeover=taken.append,
        on_esc_once=lambda: None,
        on_stop=lambda: None,
        on_hotkey=lambda: None,
        on_hotkey_error=errors.append,
    )
    drv = WinInputDriver(move_s=0.05)
    wd.start()
    try:
        wd.arm()
        x, y = drv.cursor_position()
        target = (x + 200, y + 100)
        drv.move(target, duration_s=0.2)
        drv.move(target, duration_s=0)
        time.sleep(0.2)
        assert abs(drv.cursor_position()[0] - target[0]) <= 1
        assert abs(drv.cursor_position()[1] - target[1]) <= 1
        assert taken == []
        drv.move((x, y), duration_s=0)
    finally:
        wd.stop()


def test_release_all_leaves_nothing_held():
    drv = WinInputDriver()
    try:
        drv.button(down=True)
        drv._key_down(0xA4 | 0)  # left alt, via the tracked path
        keys, buttons = drv.held
        assert buttons == {"left"} and keys
        drv.release_all()
        assert drv.held == (frozenset(), frozenset())
    finally:
        drv.release_all()


def test_hold_key_cancel_releases():
    drv = WinInputDriver()
    cancel = threading.Event()
    cancel.set()
    drv.hold_key("shift", duration_s=5.0, cancel=cancel)
    assert drv.held == (frozenset(), frozenset())
