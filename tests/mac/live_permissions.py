"""On a real Mac: what permissions.py says and opens, and the setup window as people see it.

    python tests/mac/live_permissions.py        pictures go to out/
"""

from __future__ import annotations

import asyncio
import os
import platform
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "src")]
OUT = ROOT / "out"
TIME_LIMIT_S = 240
failed = False


def line(what: str, name: str, detail: object = "") -> None:
    global failed
    failed = failed or what == "FAIL"
    print(what, name, detail, flush=True)


def give_up() -> None:
    """Something hangs: say where the main thread is, then end."""
    seen = ""
    try:
        seen = subprocess.run(["/usr/bin/sample", str(os.getpid()), "1", "-mayDie"],
                              capture_output=True, text=True, timeout=30).stdout
    except (OSError, subprocess.SubprocessError) as exc:
        seen = f"and can't be looked into: {type(exc).__name__}"
    finally:  # or it would hold the Mac for hours
        line("FAIL", "it hangs", "\n".join(seen.splitlines()[:90]))
        os._exit(1)


def picture(name: str) -> None:
    subprocess.run(["/usr/sbin/screencapture", "-x", str(OUT / f"{name}.png")], timeout=20)


def titles(owner_pid: int) -> list[str]:
    from Quartz import (
        CGWindowListCopyWindowInfo,
        kCGNullWindowID,
        kCGWindowListOptionOnScreenOnly,
    )

    return [str(w.get("kCGWindowName") or "")
            for w in CGWindowListCopyWindowInfo(kCGWindowListOptionOnScreenOnly, kCGNullWindowID)
            if w.get("kCGWindowOwnerPID") == owner_pid]


def in_front() -> str:
    from AppKit import NSWorkspace

    app = NSWorkspace.sharedWorkspace().frontmostApplication()
    if app is None:
        return ""
    return "tandem" if app.processIdentifier() == os.getpid() else str(app.localizedName())


def windows_from_the_top() -> list[str]:
    from Quartz import (
        CGWindowListCopyWindowInfo,
        kCGNullWindowID,
        kCGWindowListOptionOnScreenOnly,
    )

    return ["tandem" if w.get("kCGWindowOwnerPID") == os.getpid() else str(w["kCGWindowOwnerName"])
            for w in CGWindowListCopyWindowInfo(kCGWindowListOptionOnScreenOnly, kCGNullWindowID)
            if w.get("kCGWindowLayer") == 0]


def answers() -> None:
    from tandem.mac import permissions as pm

    for p in pm.Permission:
        ms = []
        for _ in range(5):  # the first time loads things
            t = time.perf_counter()
            may = pm.granted(p)
            ms.append((time.perf_counter() - t) * 1000)
        line("ok" if min(ms[1:]) < 50 else "FAIL", f"granted({p})",
             f"{may}, {ms[0]:.1f} ms, then {min(ms[1:]):.1f} ms at best")
        line("ok" if pm.needs_restart(p) is False else "FAIL", f"needs_restart({p})")
    line("ok" if pm.all_needed_granted() == all(map(pm.granted, pm.NEEDED)) else "FAIL",
         "all_needed_granted", pm.all_needed_granted())


def settings_pages() -> None:
    from tandem.mac import permissions as pm

    for limit_s, p in zip((45, 12, 12), pm.Permission, strict=True):  # it starts slowly
        pm.open_settings(p)
        seen: list[str] = []
        until = time.monotonic() + limit_s
        while time.monotonic() < until and pm.pane_name(p) not in seen:
            time.sleep(0.5)
            pid = subprocess.run(["/usr/bin/pgrep", "-x", "System Settings"],
                                 capture_output=True, text=True, timeout=10).stdout.split()
            seen = titles(int(pid[0])) if pid else []
        time.sleep(1)
        picture(f"settings-{p}")
        named = any(seen)  # without Screen Recording other apps' windows have no names
        line("ok" if pm.pane_name(p) in seen else "FAIL" if named else "skip",
             f"open_settings({p})", f"{seen}, wanted {pm.pane_name(p)!r}")
    subprocess.run(["/usr/bin/killall", "System Settings"], capture_output=True)


async def window() -> None:
    from tests.unit.test_setup_window import PC, idle

    from tandem.mac import permissions as pm
    from tandem.ui import setup_window as sw

    may: set[pm.Permission] = set()
    pm.granted = lambda p: p in may  # type: ignore[assignment]
    pc = PC()
    pc.mics = [sw.Mic("Mac's default (MacBook Pro Microphone)", ""), sw.Mic("AirPods", "AirPods")]
    w = await pc.open()
    w.begin()

    async def look(name: str) -> None:
        await asyncio.wait_for(idle(w), 20)
        await asyncio.sleep(0.8)
        picture(f"setup-{name}")
        need = w.layout().minimumSize().height()
        line("ok" if need <= sw.HEIGHT else "FAIL", f"{name} fits", f"{need} of {sw.HEIGHT}")

    line("ok" if w.page == sw.WELCOME else "FAIL", "opens on the welcome page")
    line("ok" if w.winId() else "FAIL", "has a window")
    await look("welcome")
    line("ok" if w.isActiveWindow() else "FAIL", "takes the keyboard when it opens")
    w._show_page(sw.LET_IN)
    await look("access")
    pm._asked.update(pm.NEEDED)
    w._again = True
    w._sync_access()
    await look("access-fullest")
    subprocess.run(["/usr/bin/open", "-a", "Calculator"])
    await asyncio.sleep(3)
    may.add(pm.Permission.ACCESSIBILITY)
    until = time.monotonic() + 3
    while time.monotonic() < until and not w.access[pm.Permission.ACCESSIBILITY].allowed:
        await asyncio.sleep(0.05)
    line("ok" if w.access[pm.Permission.ACCESSIBILITY].allowed else "FAIL",
         "notices a flipped switch by itself")
    await look("access-half")
    line("ok" if w.isActiveWindow() else "FAIL", "comes forward again when something is allowed")
    subprocess.run(["/usr/bin/killall", "Calculator"], capture_output=True)
    may.update(pm.NEEDED)
    w._look_at_access()
    await look("access-done")
    for name, page in (("claude", sw.CLAUDE), ("approvals", sw.APPROVALS), ("try", sw.TRY),
                       ("done", sw.DONE)):
        w._show_page(page)
        await look(name)
    may.add(pm.Permission.MICROPHONE)
    w._show_page(sw.VOICE)
    w.talk.setChecked(True)
    for kind in sw.Hearing:
        w._hearing = kind
        w._sync_voice_notes()
    w._hearing = sw.Hearing.CPU
    w._sync_voice_notes()
    await look("voice")
    may.discard(pm.Permission.MICROPHONE)
    await refused_microphone(w, look)
    await first_task(w, pc)


async def refused_microphone(w: Any, look: Any) -> None:
    from tandem.mac import permissions as pm

    status, pm.avf.microphone = pm.avf.microphone, lambda: pm.avf.DENIED
    pm._asked.add(pm.Permission.MICROPHONE)
    w._mic_shut = True
    w._sync_mic_note()
    await look("voice-refused")
    line("ok" if w.mic_settings.isVisible() and w.mic_reopen.isVisible() else "FAIL",
         "offers System Settings and to reopen")
    pm.avf.microphone, w._mic_shut = status, False


async def first_task(w: Any, pc: Any) -> None:
    """Who is in front while Claude works, when Setup is back, and once it's closed."""
    from tandem.contracts import SessionState
    from tandem.host import native
    from tandem.ui import setup_window as sw
    from tandem.ui.bridge import QtSurface
    from tandem.ui.composer import Composer

    composer = Composer(speed="auto")
    surface = QtSurface(composer=composer)

    async def work(_task: str) -> bool:
        await asyncio.sleep(1)
        line("ok" if in_front() not in ("", "tandem") else "FAIL",
             "another app is in front for Claude", in_front())
        surface.set_state(SessionState.ACTING, "Opening TextEdit")
        await asyncio.sleep(1)
        pill = native._own(int(surface.pill.winId()))
        line("ok" if pill is not None and pill.isVisible() and in_front() != "tandem" else "FAIL",
             "the pill shows and leaves it there", in_front())
        subprocess.run(["/usr/bin/open", "-a", "TextEdit", str(OUT / "note.txt")], timeout=20)
        await asyncio.sleep(3)
        surface.set_state(SessionState.IDLE)
        return True

    (OUT / "note.txt").write_text("something\n" * 40)
    pc.run_setup_task = work
    w._show_page(sw.TRY)
    w._come_forward()
    await asyncio.sleep(1)
    line("ok" if in_front() == "tandem" else "FAIL", "Setup is in front before", in_front())
    w.rows[0].click()
    until = time.monotonic() + 30
    while w._trying and time.monotonic() < until:
        await asyncio.sleep(0.1)
    await asyncio.sleep(1)
    picture("setup-after-the-task")
    seen = windows_from_the_top()
    line("ok" if w.page == sw.DONE and seen[:1] == ["tandem"] and in_front() == "TextEdit"
         else "FAIL", "its last page lies on top, the keyboard stays where it was",
         f"{seen}, in front: {in_front()}")
    w._come_forward()
    await asyncio.sleep(1)
    line("ok" if in_front() == "tandem" else "FAIL", "and it can come forward", in_front())
    w.close()
    await asyncio.sleep(1)
    line("ok" if in_front() == "TextEdit" else "FAIL", "closed: the other app is in front",
         in_front())
    composer.open()
    await asyncio.sleep(1)
    line("ok" if composer.isVisible() and native.foreground_window() == int(composer.winId())
         and in_front() == "TextEdit" else "FAIL",
         "the composer still gets the keyboard afterwards", in_front())
    picture("setup-composer-afterwards")
    composer.dismiss()
    surface.close()
    subprocess.run(["/usr/bin/killall", "TextEdit"], capture_output=True)


def main() -> int:
    OUT.mkdir(exist_ok=True)
    print(platform.mac_ver()[0], platform.machine(), flush=True)
    limit = threading.Timer(TIME_LIMIT_S, give_up)
    limit.daemon = True
    limit.start()
    parts = {"answers": answers, "settings": settings_pages}
    for name, part in parts.items():
        try:
            part()
        except Exception:
            line("FAIL", name, traceback.format_exc())
    try:
        import tandem.host  # noqa: F401
    except ImportError as exc:
        line("skip", "setup window", f"another part is missing: {exc}")
        return int(failed)
    import qasync
    from PySide6.QtWidgets import QApplication

    from tandem.host import prepare_process

    prepare_process()
    app = QApplication([])
    app.setQuitOnLastWindowClosed(False)  # as tandem does
    try:
        with qasync.QEventLoop(app) as loop:  # as tandem itself does
            loop.run_until_complete(window())
    except Exception:
        line("FAIL", "setup window", traceback.format_exc())
    app.quit()
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
