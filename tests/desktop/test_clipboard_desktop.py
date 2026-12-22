"""Clipboard borrow-and-restore on the real clipboard (no keystrokes are sent)."""

from __future__ import annotations

import os

import pytest

pytestmark = [
    pytest.mark.desktop,
    pytest.mark.skipif(os.environ.get("TANDEM_DESKTOP") != "1",
                       reason="touches the real clipboard; set TANDEM_DESKTOP=1"),
]


def test_paste_text_restores_every_saved_format():
    from tandem.win import clipboard as cb

    ok, before = cb.snapshot()
    if not ok:
        pytest.skip("clipboard holds content tandem would not borrow")
    seen: list[str] = []

    def fake_paste() -> None:
        with cb._Opened() as opened:
            assert opened
            seen.append(cb._read_text())

    assert cb.paste_text("tandem probe\nsecond line", fake_paste, settle_s=0.0)
    assert seen == ["tandem probe\r\nsecond line"]
    ok2, after = cb.snapshot()
    assert ok2 and sorted(after) == sorted(before)
