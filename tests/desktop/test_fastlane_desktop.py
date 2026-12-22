"""Fast lane against the real desktop. Enumeration is read-only; nothing is activated."""

from __future__ import annotations

import os

import pytest

pytestmark = [
    pytest.mark.desktop,
    pytest.mark.skipif(os.environ.get("TANDEM_DESKTOP") != "1",
                       reason="reads the real desktop; set TANDEM_DESKTOP=1"),
]


def test_enumerate_real_windows_read_only():
    from tandem.win import windows

    wins = windows.list_windows(include_own=True)
    assert len(wins) >= 1
    assert all(w.title for w in wins)
    assert any(w.process for w in wins)
    assert all(isinstance(w.hwnd, int) and w.hwnd for w in wins)


def test_resolver_runs_on_real_windows_without_acting():
    from tandem import fastlane
    from tandem.win import windows

    wins = windows.list_windows(include_own=True)
    names = [w.process or w.title for w in wins]
    alone = [w for w, n in zip(wins, names, strict=True) if n and names.count(n) == 1]
    if not alone:
        pytest.skip("no app with exactly one window is open")
    found = [fastlane.resolve_window(w.process or w.title, wins) for w in alone]
    assert all(hit is None or hit in wins for hit in found)
    assert any(found), [w.process for w in alone]


def test_activation_round_trip():
    """Flips focus for under a second: another window forward, then the original back."""
    from tandem.win import windows

    original = windows.foreground_hwnd()
    wins = windows.list_windows()
    cands = [w for w in wins if not w.elevated and not w.minimized and w.hwnd != original
             and w.process in ("explorer", "notepad")]
    if not cands or not original:
        pytest.skip("no File Explorer / Notepad window to activate, or no foreground window")
    other = cands[0]
    try:
        assert windows.activate(other.hwnd)
        assert windows.foreground_hwnd() == other.hwnd
    finally:
        if windows.exists(original):
            windows.activate(original)
    if windows.exists(original) and not any(w.hwnd == original and w.elevated for w in wins):
        assert windows.foreground_hwnd() == original
