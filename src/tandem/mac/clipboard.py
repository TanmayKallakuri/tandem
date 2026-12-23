"""Paste text through the clipboard without losing what the person had there.

The Mac's twin of `win/clipboard.py`, with the same promises. Everything on the clipboard is
copied out first, item by item and type by type, and put back after the paste. If any of it
can't be copied faithfully (files an app has only promised, something still on another device,
data its app no longer delivers, over 64 MB, or reading takes over a second), or if macOS would
ask the person before letting tandem look, the clipboard is left alone and the caller types
instead. If the person copies something themselves meanwhile, that stays.

tandem's text is marked so that clipboard managers skip it, and it stays on this Mac instead of
going to the person's other devices.

An app that is busy when cmd+v arrives reads the clipboard late. Restoring too early would make
it paste what the person had there (a password, perhaps), so the restore waits until the app
answers again. If that takes more than a few seconds PasteUnclear is raised, and the restore
happens in the background whenever the app wakes up or closes.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import objc
from AppKit import (
    NSPasteboard,
    NSPasteboardAccessBehaviorAlwaysDeny,
    NSPasteboardAccessBehaviorAsk,
    NSPasteboardContentsCurrentHostOnly,
    NSPasteboardItem,
    NSPasteboardTypeString,
    NSRunningApplication,
    NSWorkspace,
)
from ApplicationServices import (
    AXUIElementCopyAttributeValue,
    AXUIElementCreateApplication,
    AXUIElementSetMessagingTimeout,
    kAXErrorCannotComplete,
)

log = logging.getLogger(__name__)

# What clipboard managers look for (nspasteboard.org).
CONCEALED = "org.nspasteboard.ConcealedType"
TRANSIENT = "org.nspasteboard.TransientType"

REMOTE = "com.apple.is-remote-clipboard"  # copied on another device: reading it is a download
# Types that stand for data the app that copied it has yet to write.
_PROMISES = ("com.apple.pasteboard.promised", "Apple files promise", "NSPromiseContents")

_MAX_SAVE_BYTES = 64 * 1024 * 1024
_MAX_READ_S = 1.0  # apps may only make their data when it is read
_RESTORE_BUDGET_S = 2.0
_BUSY_BUDGET_S = 3.0  # how long a busy app gets to answer before we call the paste unclear
_WAKE_POLL_S = 0.5  # how often to look whether an unresponsive app is back
_BUSY_AFTER_S = 0.05  # an app that takes longer than this to answer was busy

Saved = list[list[tuple[str, bytes]]]  # the items, each with its types in order


class PasteUnclear(RuntimeError):
    """The target stopped responding, so what it pasted (or will paste) is unknown."""


# ------------------------------------------------------------------ the clipboard itself


def _asks_first(pasteboard: Any) -> bool:
    """Whether macOS (15.4 or newer) would stop and ask the person before we may read."""
    behavior = getattr(pasteboard, "accessBehavior", None)
    return behavior is not None and behavior() in (
        NSPasteboardAccessBehaviorAsk, NSPasteboardAccessBehaviorAlwaysDeny)


def _save(pasteboard: Any) -> Saved | None:
    """All of the clipboard, or None if some of it could not be put back as it was."""
    items = pasteboard.pasteboardItems()
    overall = [str(t) for t in pasteboard.types() or ()]  # some have a plain name only here
    if items is None or (overall and not len(items)):
        return None
    types = [[str(t) for t in item.types()] for item in items]
    if any(t == REMOTE or t.startswith(_PROMISES) for of in (overall, *types) for t in of):
        return None
    if any(types) and _asks_first(pasteboard):
        return None
    saved: Saved = []
    total = 0
    began = time.perf_counter()
    for item, of_item in zip(items, types, strict=True):
        copy: list[tuple[str, bytes]] = []
        for kind in of_item:
            data = item.dataForType_(kind)
            if data is None or time.perf_counter() - began > _MAX_READ_S:
                return None
            total += len(data)
            if total > _MAX_SAVE_BYTES:
                return None
            copy.append((kind, bytes(data)))
        saved.append(copy)
    return saved


def _put(pasteboard: Any, contents: Saved) -> tuple[bool, int]:
    """Replace what is on the clipboard: (whether it worked, the change count that is ours)."""
    items = []
    for of_item in contents:
        item = NSPasteboardItem.alloc().init()
        for kind, data in of_item:
            if not item.setData_forType_(data, kind):
                log.warning("the clipboard didn't take something of type %s", kind)
        items.append(item)
    count = int(pasteboard.prepareForNewContentsWithOptions_(NSPasteboardContentsCurrentHostOnly))
    return not items or bool(pasteboard.writeObjects_(items)), count


def _restore(saved: Saved, count: int) -> None:
    """Restore with retries (up to ~2 s). Leaves the clipboard alone if the person copied
    something since ``count``."""
    # They copied it once already: clipboard managers needn't note it a second time.
    if saved and all(kind != TRANSIENT for kind, _ in saved[0]):
        saved = [[*saved[0], (TRANSIENT, b"")], *saved[1:]]
    deadline = time.monotonic() + _RESTORE_BUDGET_S
    delay = 0.02
    with objc.autorelease_pool():
        pasteboard = NSPasteboard.generalPasteboard()
        while True:
            if pasteboard.changeCount() != count:
                log.info("clipboard changed while pasting; keeping the user's new content")
                return
            done, count = _put(pasteboard, saved)
            if done:
                return
            if time.monotonic() >= deadline:
                log.warning("could not restore the clipboard after pasting")
                return
            time.sleep(delay)
            delay = min(delay * 2, 0.2)


# ------------------------------------------------------------------ the app that pastes


def _front_app() -> int:
    app = NSWorkspace.sharedWorkspace().frontmostApplication()
    return int(app.processIdentifier()) if app is not None else 0


def _gone(pid: int) -> bool:
    app = NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
    return app is None or bool(app.isTerminated())


def _target_caught_up(pid: int, settle_s: float) -> bool:
    """Wait for the app to handle events again. False if it still doesn't."""
    if pid <= 0 or pid == os.getpid():
        return True
    with objc.autorelease_pool():
        app = AXUIElementCreateApplication(pid)
        AXUIElementSetMessagingTimeout(app, _BUSY_BUDGET_S)
        t0 = time.monotonic()
        # Apps answer this on the thread that also handles their keys.
        error, _ = AXUIElementCopyAttributeValue(app, "AXFrontmost", None)
        took = time.monotonic() - t0
        # An app that can't be asked at all fails with the same error, but at once.
        if error == kAXErrorCannotComplete and took > _BUSY_BUDGET_S * 0.9:
            return _gone(pid)
    if took > _BUSY_AFTER_S:
        time.sleep(settle_s)  # it was busy: the cmd+v is only being handled now
    return True


# ------------------------------------------------------------------ pasting


def paste_text(text: str, send_paste: Callable[[], None], *, settle_s: float = 0.4) -> bool:
    """Put ``text`` on the clipboard, press paste, then put back what was there.

    Returns False (having changed nothing) if the clipboard holds content we can't save
    faithfully; the caller should type instead. If ``send_paste`` raises, the clipboard is
    still restored and the exception propagates. Raises PasteUnclear if the target stops
    responding; the restore then follows once it is back.
    """
    with _paste_lock, objc.autorelease_pool():
        return _paste(text, send_paste, settle_s)


def _paste(text: str, send_paste: Callable[[], None], settle_s: float) -> bool:
    asleep: list[int] = []  # apps from earlier pastes that still have to handle their cmd+v
    pasteboard = NSPasteboard.generalPasteboard()
    before = pasteboard.changeCount()
    saved: Saved | None
    owed = _take_owed(before)
    if owed is not None:
        saved, asleep = owed.saved, owed.waiting  # the clipboard holds our own text now
    else:
        saved = _save(pasteboard)
    if saved is None or pasteboard.changeCount() != before:
        return False
    plain = text.replace("\r\n", "\n").encode("utf-8", errors="replace")
    written, count = _put(pasteboard, [[(NSPasteboardTypeString, plain),
                                        (CONCEALED, b""), (TRANSIENT, b"")]])
    if not written or pasteboard.changeCount() != count:
        _give_back(_Owed(saved, count, asleep, settle_s))
        return False
    target = _front_app()
    try:
        send_paste()
        time.sleep(settle_s)  # the target reads the clipboard while handling cmd+v
        caught_up = _target_caught_up(target, settle_s)
    except BaseException:
        _give_back(_Owed(saved, count, asleep, settle_s))
        raise
    asleep = [pid for pid in asleep if pid != target] + ([] if caught_up else [target])
    _give_back(_Owed(saved, count, asleep, settle_s))
    if not caught_up:
        raise PasteUnclear("the app stopped responding during the paste, so it is unclear "
                           "what arrived; look before going on")
    return True


# ------------------------------------------------------------------ the late restore


@dataclass(frozen=True, eq=False)
class _Owed:
    """The user's clipboard, still to be put back once the apps in ``waiting`` have pasted."""

    saved: Saved
    count: int
    waiting: list[int]
    settle_s: float


_owed: _Owed | None = None
# Held for a whole paste and for a whole late restore: in between the two, a paste would
# take our own text for the user's. Everything that touches _owed holds it.
_paste_lock = threading.Lock()


def _in_background(work: Callable[[], None]) -> None:
    threading.Thread(target=work, name="tandem-clipboard", daemon=True).start()


def _give_back(owed: _Owed) -> None:
    """Restore now, or once every app that still has to paste is awake again."""
    global _owed
    if not owed.waiting:
        _restore(owed.saved, owed.count)
        return
    _owed = owed
    log.info("an app stopped responding during a paste; restoring the clipboard later")
    _in_background(lambda: _settle(owed))


def restore_pending() -> bool:
    """The user's clipboard has yet to be put back (and won't be if tandem quits now)."""
    return _owed is not None


def _take_owed(count: int) -> _Owed | None:
    """Take over a pending restore, if the clipboard still holds the text we put there."""
    global _owed
    owed, _owed = _owed, None
    return owed if owed is not None and owed.count == count else None


def _settle(owed: _Owed) -> None:
    global _owed
    for pid in owed.waiting:
        while not _target_caught_up(pid, owed.settle_s):
            if _owed is not owed:
                return  # another paste took this over
            time.sleep(_WAKE_POLL_S)
    time.sleep(owed.settle_s)  # it answers before it gets to the cmd+v in its queue
    with _paste_lock:
        if _owed is owed:
            _owed = None
            _restore(owed.saved, owed.count)
