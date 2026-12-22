"""Clipboard borrow logic with the Win32 layer faked (the real clipboard is never touched)."""

from __future__ import annotations

import ctypes
import threading
from types import SimpleNamespace

import pytest

from tandem.win import clipboard as cb

TEXT, OEM, LOCALE, UNI = 1, 7, 16, 13
BMP, DIB, PAL, DIBV5 = 2, 8, 9, 17
HTML = 0xC0A0  # a registered format


@pytest.mark.parametrize("formats,expect", [
    ([], (True, [])),
    ([UNI], (True, [UNI])),
    ([TEXT, UNI, OEM, LOCALE], (True, [UNI])),  # Windows re-synthesises the rest
    ([UNI, HTML, TEXT], (True, [UNI, HTML])),
    ([TEXT], (True, [TEXT])),  # no unicode: nothing synthesises it, so keep it
    ([OEM, LOCALE], (True, [OEM, LOCALE])),
    ([DIB, BMP, PAL, DIBV5], (True, [DIB, DIBV5])),
    ([BMP, DIB], (True, [DIB])),
    ([DIBV5, BMP], (True, [DIBV5])),
    ([BMP], (False, [])),  # a bitmap with no DIB: would be dropped
    ([PAL, UNI], (False, [])),
    ([UNI, 3], (False, [])),  # metafile picture
    ([UNI, 14], (False, [])),  # enhanced metafile
    ([UNI, 0x80], (False, [])),
    ([UNI, 0x8E], (False, [])),
    ([UNI, 0x8F], (True, [UNI, 0x8F])),
    ([UNI, 0x200], (False, [])),
    ([UNI, 0x3FF], (False, [])),
    ([UNI, 0x400], (True, [UNI, 0x400])),
    ([HTML, UNI, DIB], (True, [HTML, UNI, DIB])),  # original order kept
])
def test_plan_snapshot(formats, expect):
    assert cb.plan_snapshot(formats) == expect


class FakeUser32:
    def __init__(self, seq_after_write: int = 5, open_failures: int = 0) -> None:
        self.seq = 1
        self.open_failures = open_failures
        self.opens = 0
        self.closes = 0

    def OpenClipboard(self, hwnd):
        self.opens += 1
        if self.open_failures > 0:
            self.open_failures -= 1
            return False
        return True

    def CloseClipboard(self):
        self.closes += 1
        return True

    def GetClipboardSequenceNumber(self):
        return self.seq

    # the app being pasted into: how long it takes to answer, or None if it never does
    answers_after = 0.0
    window_alive = True
    fails_with = 0
    front = 77
    asleep = frozenset()  # windows that don't answer, whatever ``answers_after`` says

    def GetForegroundWindow(self):
        return self.front

    def IsWindow(self, hwnd):
        return self.window_alive

    def SendMessageTimeoutW(self, hwnd, msg, w, lp, flags, timeout_ms, result):
        assert hwnd in (77, 88)
        if self.answers_after is None or hwnd in self.asleep:
            if self.fails_with:
                ctypes.set_last_error(self.fails_with)
            return 0
        self.clock["t"] += self.answers_after
        return 1

    clock = {"t": 0.0}  # noqa: RUF012


@pytest.fixture
def rig(monkeypatch):
    u = FakeUser32()
    r = SimpleNamespace(u=u, restored=[], write_ok=True, borrowable=True, later=[],
                        saved=[(UNI, b"old\0\0")])
    monkeypatch.setattr(cb, "_u", u)
    monkeypatch.setattr(cb, "_snapshot_open", lambda: (r.borrowable, r.saved))

    def write(text, *, private):
        r.written = text
        if r.write_ok:
            u.seq = 2
        return r.write_ok

    def restore(saved):
        r.restored.append(saved)
        return True

    monkeypatch.setattr(cb, "_write_text", write)
    monkeypatch.setattr(cb, "_restore_open", restore)
    monkeypatch.setattr(cb.time, "sleep", lambda s: None)
    monkeypatch.setattr(cb, "_in_background", lambda work: r.later.append(work), raising=False)
    monkeypatch.setattr(cb, "_owed", None, raising=False)
    return r


def test_paste_restores_after_sending(rig):
    sent = []
    assert cb.paste_text("a\nb", lambda: sent.append(1), settle_s=0)
    assert sent == [1] and rig.written == "a\r\nb"
    assert rig.restored == [rig.saved]


def test_not_borrowable_types_instead_and_touches_nothing(rig):
    rig.borrowable = False
    sent = []
    assert cb.paste_text("x", lambda: sent.append(1), settle_s=0) is False
    assert sent == [] and rig.restored == []


def test_write_failure_restores_immediately(rig):
    rig.write_ok = False
    sent = []
    assert cb.paste_text("x", lambda: sent.append(1), settle_s=0) is False
    assert sent == [] and rig.restored == [rig.saved]


def test_user_copy_during_paste_is_not_overwritten(rig):
    def user_copies():
        rig.u.seq += 1

    assert cb.paste_text("x", user_copies, settle_s=0)
    assert rig.restored == []


def test_restore_runs_when_send_paste_raises(rig):
    def boom():
        raise RuntimeError("cancelled")

    with pytest.raises(RuntimeError, match="cancelled"):
        cb.paste_text("x", boom, settle_s=0)
    assert rig.restored == [rig.saved]


def test_restore_retries_opening_the_clipboard(rig):
    def busy_after_paste():
        rig.u.open_failures = 3

    assert cb.paste_text("x", busy_after_paste, settle_s=0)
    assert rig.restored == [rig.saved]


def test_restore_gives_up_with_a_warning(rig, monkeypatch, caplog):
    clock = {"t": 0.0}
    monkeypatch.setattr(cb.time, "monotonic", lambda: clock["t"])
    monkeypatch.setattr(cb.time, "sleep", lambda s: clock.__setitem__("t", clock["t"] + s))

    def busy_forever():
        rig.u.open_failures = 10**6

    with caplog.at_level("WARNING"):
        assert cb.paste_text("x", busy_forever, settle_s=0)
    assert rig.restored == []
    assert "could not restore" in caplog.text
    assert 2.0 <= clock["t"] < 2.5


def test_a_busy_app_gets_time_to_paste_before_the_restore(rig, monkeypatch):
    """It reads the clipboard late: restoring at once would paste the user's old content."""
    clock = {"t": 0.0}
    slept: list[tuple[float, int]] = []
    rig.u.clock = clock
    rig.u.answers_after = 1.5
    monkeypatch.setattr(cb.time, "monotonic", lambda: clock["t"])
    monkeypatch.setattr(cb.time, "sleep", lambda s: slept.append((s, len(rig.restored))))
    assert cb.paste_text("x", lambda: None, settle_s=0.4)
    assert slept == [(0.4, 0), (0.4, 0)]  # settled again after it answered, then restored
    assert rig.restored == [rig.saved]


@pytest.mark.parametrize("leftover", [0, cb.ERROR_ACCESS_DENIED])
def test_an_app_that_stops_responding_makes_the_paste_unclear(rig, leftover):
    """An error left behind by some earlier call says nothing about this app."""
    ctypes.set_last_error(leftover)
    rig.u.answers_after = None
    with pytest.raises(cb.PasteUnclear, match="stopped responding"):
        cb.paste_text("x", lambda: None, settle_s=0)
    # Its ctrl+v is still waiting: put back now, the user's old content (perhaps a password)
    # would be what it pastes when it wakes.
    assert rig.restored == []
    rig.u.answers_after = 0.0
    rig.later[0]()
    assert rig.restored == [rig.saved]


def test_the_late_restore_waits_for_the_app(rig, monkeypatch):
    rig.u.answers_after = None
    with pytest.raises(cb.PasteUnclear):
        cb.paste_text("x", lambda: None, settle_s=0)
    naps = []

    def nap(s):
        naps.append(len(rig.restored))
        if len(naps) == 5:
            rig.u.answers_after = 0.0

    monkeypatch.setattr(cb.time, "sleep", nap)
    rig.later[0]()
    assert len(naps) >= 5 and not any(naps) and rig.restored == [rig.saved]


def test_the_late_restore_keeps_what_the_user_copied_meanwhile(rig):
    rig.u.answers_after = None
    with pytest.raises(cb.PasteUnclear):
        cb.paste_text("x", lambda: None, settle_s=0)
    rig.u.seq += 1
    rig.u.window_alive = False
    rig.later[0]()
    assert rig.restored == []


def test_a_second_paste_takes_over_the_late_restore(rig):
    """tandem's own text is on the clipboard: what goes back is still the user's."""
    users = rig.saved
    rig.u.answers_after = None
    with pytest.raises(cb.PasteUnclear):
        cb.paste_text("x", lambda: None, settle_s=0)
    rig.u.answers_after = 0.0
    rig.saved = [(UNI, b"tandem's own text")]
    assert cb.paste_text("y", lambda: None, settle_s=0)
    for work in rig.later:
        work()  # the first one has nothing left to do
    assert rig.restored == [users]


def _cancelled():
    raise RuntimeError("the user pressed Stop")


@pytest.mark.parametrize("second", ["works", "cancelled", "write fails"])
def test_nothing_is_put_back_while_an_earlier_app_still_has_to_paste(rig, second):
    users = rig.saved
    rig.u.asleep = {77}
    with pytest.raises(cb.PasteUnclear):
        cb.paste_text("x", lambda: None, settle_s=0)
    rig.u.front = 88  # another app, wide awake
    rig.saved = [(UNI, b"tandem's own text")]
    rig.write_ok = second != "write fails"
    if second == "cancelled":
        with pytest.raises(RuntimeError):
            cb.paste_text("y", _cancelled, settle_s=0)
    else:
        assert cb.paste_text("y", lambda: None, settle_s=0) is rig.write_ok
    assert rig.restored == []  # 77 would paste the user's old content
    rig.u.asleep = frozenset()
    for work in rig.later:
        work()
    assert rig.restored == [users]


def test_an_app_that_answers_gets_time_to_paste_before_the_restore(rig, monkeypatch):
    rig.u.answers_after = None
    with pytest.raises(cb.PasteUnclear):
        cb.paste_text("x", lambda: None, settle_s=0.4)
    rig.u.answers_after = 0.0
    naps = []
    monkeypatch.setattr(cb.time, "sleep", lambda s: naps.append((s, len(rig.restored))))
    rig.later[0]()
    assert (0.4, 0) in naps and rig.restored == [rig.saved]


def test_a_paste_during_the_late_restore_waits_for_it(rig, monkeypatch):
    """In between, it would take tandem's own text for the user's and lose theirs."""
    rig.u.answers_after = None
    with pytest.raises(cb.PasteUnclear):
        cb.paste_text("x", lambda: None, settle_s=0)
    rig.u.answers_after = 0.0
    order = []
    restore = cb._restore

    def next_paste():
        cb.paste_text("y", lambda: order.append("pasted"), settle_s=0)

    def slow_restore(saved, seq):
        monkeypatch.setattr(cb, "_restore", restore)
        paste = threading.Thread(target=next_paste)
        paste.start()
        paste.join(0.2)  # gets as far as it can
        order.append("restored")
        restore(saved, seq)
        threads.append(paste)

    threads = []
    monkeypatch.setattr(cb, "_restore", slow_restore)
    rig.later[0]()
    threads[0].join(5)
    assert order == ["restored", "pasted"]


def test_quitting_can_tell_that_a_restore_is_still_owed(rig):
    assert not cb.restore_pending()
    rig.u.answers_after = None
    with pytest.raises(cb.PasteUnclear):
        cb.paste_text("x", lambda: None, settle_s=0)
    assert cb.restore_pending()
    rig.u.answers_after = 0.0
    rig.later[0]()
    assert not cb.restore_pending()


def test_a_window_we_may_not_message_is_not_a_hung_one(rig):
    rig.u.answers_after = None
    rig.u.fails_with = cb.ERROR_ACCESS_DENIED
    assert cb.paste_text("x", lambda: None, settle_s=0)


def test_a_window_that_closed_after_the_paste_is_not_unclear(rig):
    rig.u.answers_after = None
    rig.u.window_alive = False
    assert cb.paste_text("x", lambda: None, settle_s=0)
