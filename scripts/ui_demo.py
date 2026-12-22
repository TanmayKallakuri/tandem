"""Walk every tandem surface through its states, so a person can look at them.

    .venv\\Scripts\\python scripts\\ui_demo.py                 watch it on the primary monitor
    .venv\\Scripts\\python scripts\\ui_demo.py --monitor 2     ...on another monitor (mss numbering)
    .venv\\Scripts\\python scripts\\ui_demo.py --shots DIR     also save screenshots of each state

--shots turns off capture exclusion for this run only (TANDEM_UI_CAPTURABLE=1), because
the whole point of exclusion is that screenshots can't see these windows. Use
TANDEM_UI_THEME=light|dark to force a palette.

It does not move the mouse or type anywhere. The composer step does take keyboard focus
for a few seconds and then hands it back to the window you were in.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("--shots", type=Path, help="save PNG screenshots of each state here")
    ap.add_argument("--monitor", type=int, default=0, help="mss monitor number (0 = primary)")
    ap.add_argument("--pace", type=float, default=1.0, help="multiply every pause by this")
    return ap.parse_args()


ARGS = parse_args()
if ARGS.shots:
    os.environ["TANDEM_UI_CAPTURABLE"] = "1"

import mss  # noqa: E402
import mss.tools  # noqa: E402
import qasync  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from tandem.contracts import MonitorInfo, Rect, Review, SessionState, Verdict  # noqa: E402
from tandem.ui import native  # noqa: E402
from tandem.ui.bridge import QtSurface  # noqa: E402
from tandem.ui.composer import Composer  # noqa: E402
from tandem.ui.reviewer import QtReviewer  # noqa: E402

HISTORY = [
    "Find the cheapest nonstop to Austin on the 14th and hold it, don't book",
    "Rename the screenshots in Downloads by the date they were taken",
    "Book a table for two at Nopa on Friday around 7",
]
TASK = "Move every invoice PDF from Downloads into Finance/2026 and rename them by vendor"


def pick_monitor(index: int) -> MonitorInfo:
    with mss.MSS() as sct:
        mons = sct.monitors[1:]
    prim = next((i for i, m in enumerate(mons) if m["left"] == 0 and m["top"] == 0), 0)
    i = (index - 1) if 1 <= index <= len(mons) else prim
    m = mons[i]
    return MonitorInfo(i + 1, m["left"], m["top"], m["width"], m["height"], i == prim)


class Shooter:
    def __init__(self, out: Path | None) -> None:
        self.out = out
        if out:
            out.mkdir(parents=True, exist_ok=True)
        self.saved: list[Path] = []

    async def grab(self, name: str, rect: Rect | None, pad: int = 40) -> None:
        if self.out is None or rect is None:
            return
        x0, y0, x1, y1 = rect[0] - pad, rect[1] - pad, rect[2] + pad, rect[3] + pad
        path = self.out / f"{name}.png"

        def work() -> None:
            with mss.MSS() as sct:
                shot = sct.grab({"left": x0, "top": y0, "width": x1 - x0, "height": y1 - y0})
                mss.tools.to_png(shot.rgb, shot.size, output=str(path))

        await asyncio.to_thread(work)
        self.saved.append(path)
        print(f"  saved {path}")


async def demo(app: QApplication) -> None:
    mon = pick_monitor(ARGS.monitor)
    shots = Shooter(ARGS.shots)
    pace = ARGS.pace

    async def pause(s: float) -> None:
        await asyncio.sleep(s * pace)

    composer = Composer(history=list(HISTORY))
    surface = QtSurface(composer=composer)
    reviewer = QtReviewer(surface.pill)
    surface.set_monitor(mon)
    pill = surface.pill
    L, T, W, H = mon.left, mon.top, mon.width, mon.height

    def at(fx: float, fy: float) -> tuple[int, int]:
        return (L + round(W * fx), T + round(H * fy))

    def pill_rect() -> Rect | None:
        return native.window_rect(int(pill.winId()))

    print(f"monitor {mon.index}: {mon.rect}; capture exclusion "
          f"{'OFF (screenshots)' if ARGS.shots else 'on'}")
    surface.pulse(at(0.5, 0.5), "click")  # let the overlays settle
    await pause(0.6)

    print("composer")
    from tandem.ui.dpi import map_for_rect, qt_screen_maps

    m = map_for_rect(qt_screen_maps(), mon.rect)
    composer.open(m, next((s for s in app.screens() if m and s.name() == m.name), None))
    composer.editor.setPlainText(TASK)
    await pause(0.8)
    await shots.grab("01-composer", native.window_rect(int(composer.winId())))
    composer.editor.clear()
    composer._history_sel = 0
    composer._set_history(True)
    await pause(0.6)
    await shots.grab("02-composer-recent", native.window_rect(int(composer.winId())))
    composer._set_history(False)
    composer.editor.setPlainText(TASK)
    composer.set_speed("careful")
    await pause(0.6)
    composer.submit()
    await pause(0.5)

    print("thinking")
    surface.set_state(SessionState.THINKING)
    await pause(1.4)
    await shots.grab("03-thinking", pill_rect())
    surface.narrate("I'll start in Downloads and look for anything that reads like an invoice.")
    await pause(1.2)

    print("acting + pulses")
    surface.set_state(SessionState.ACTING)
    surface.narrate("Opening Downloads and sorting by type so the PDFs sit together")
    surface.show_step("left_click at (412, 88)")
    surface.pulse(at(0.22, 0.30), "click")
    await pause(0.12)
    await shots.grab("04-pulse-click", (*at(0.22, 0.30), *at(0.22, 0.30)), pad=130)
    await pause(0.5)
    surface.show_step("type 'invoice'")
    surface.pulse(at(0.40, 0.22), "type")
    await pause(0.15)
    await shots.grab("05-pulse-type", (*at(0.40, 0.22), *at(0.40, 0.22)), pad=130)
    await pause(0.5)
    surface.show_step("scroll down x5 at (640, 420)")
    surface.pulse(at(0.55, 0.45), "scroll")
    await pause(0.2)
    await shots.grab("06-pulse-scroll", (*at(0.55, 0.45), *at(0.55, 0.45)), pad=130)
    surface.pulse(at(0.62, 0.40), "move")
    await pause(0.6)
    surface.narrate("Found 14 PDFs whose names or first page mention an invoice number, a "
                    "vendor and an amount due; moving them now, oldest first, then renaming "
                    "each one so the vendor name comes first")
    surface.show_step("left_click_drag from (220, 340) to (980, 610) holding shift")
    await pause(0.6)
    await shots.grab("07-acting-long-text", pill_rect())

    print("annotations")
    c = at(0.30, 0.42)
    surface.annotate([
        {"type": "circle", "center": list(c), "radius": round(H * 0.045),
         "note": "This is the invoice folder"},
        {"type": "arrow", "from": list(at(0.56, 0.20)), "to": list(at(0.36, 0.38)),
         "note": "Drag files here"},
        {"type": "box", "rect": [*at(0.52, 0.50), *at(0.80, 0.62)],
         "note": "These three are duplicates, I'll skip them"},
        {"type": "label", "at": list(at(0.10, 0.66)), "text": "Sorted by vendor, A to Z"},
        {"type": "label", "at": list(at(0.985, 0.08)), "text": "Clamped at the screen edge",
         "note": "A label placed past the right edge stays on screen"},
        {"type": "squiggle", "at": [0, 0]},  # rejected, logged, everything else still draws
    ])
    await pause(1.2)
    await shots.grab("08-annotations", mon.rect, pad=0)
    surface.clear_annotations()
    await pause(0.5)

    print("review countdown")
    surface.set_state(SessionState.REVIEWING)
    task = asyncio.ensure_future(reviewer.ask(
        Review(Verdict.REVIEW, "Clicking Send emails the invoice summary to 3 people in "
               "Finance, including two outside your team"),
        "left_click 'Send' in outlook.exe", countdown_s=5.0 * pace))
    await pause(1.6)
    await shots.grab("09-review-countdown", pill_rect())
    print("  ->", (await task).value, "(countdown ran out)")
    surface.set_state(SessionState.ACTING)
    await pause(0.8)

    print("approve")
    surface.set_state(SessionState.REVIEWING)
    task = asyncio.ensure_future(reviewer.ask(
        Review(Verdict.APPROVE, "This pays $1,240.00 to Northwind Supply from your card "
               "ending 4417"),
        "left_click 'Pay now' in chrome.exe", countdown_s=5.0))
    await pause(1.2)
    await shots.grab("10-approve", pill_rect())
    await pause(1.2)
    pill.activate("primary")
    print("  ->", (await task).value, "(clicked Approve)")
    surface.set_state(SessionState.ACTING)
    await pause(0.8)

    print("handoff")
    surface.set_state(SessionState.WAITING)
    task = asyncio.ensure_future(reviewer.ask(
        Review(Verdict.HANDOFF, "sign in to your bank"), "type into the password field",
        countdown_s=5.0))
    await pause(1.2)
    await shots.grab("11-handoff", pill_rect())
    await pause(1.2)
    pill.activate("primary")
    print("  ->", (await task).value, "(clicked Done)")

    print("paused")
    surface.set_state(SessionState.PAUSED)
    await pause(1.0)
    await shots.grab("12-paused", pill_rect())
    await pause(0.8)

    print("blocked notice")
    surface.set_state(SessionState.ACTING)
    print("  ->", (await reviewer.ask(Review(Verdict.BLOCK, "Claude doesn't drive password "
                                             "managers"), "left_click in 1password.exe",
                                      countdown_s=4.0)).value)
    await pause(0.8)
    await shots.grab("13-blocked", pill_rect())
    await pause(1.0)

    print("step aside")
    rect = surface.protected_rects()
    if rect:
        r = rect[0]
        surface.step_aside(((r[0] + r[2]) // 2, (r[1] + r[3]) // 2))
        await pause(0.8)
        print("  pill now at", surface.protected_rects())
        await shots.grab("14-stepped-aside", pill_rect())
    await pause(0.8)

    print("done / stopped / error")
    surface.set_state(SessionState.DONE, "Moved 14 invoices into Finance/2026 and renamed "
                      "them by vendor")
    await pause(1.0)
    await shots.grab("15-done", pill_rect())
    await pause(0.8)
    surface.set_state(SessionState.STOPPED)
    await pause(1.0)
    await shots.grab("16-stopped", pill_rect())
    await pause(0.8)
    surface.set_state(SessionState.ERROR, "Couldn't reach Claude. Check your connection.")
    await pause(1.0)
    await shots.grab("17-error", pill_rect())
    await pause(1.2)
    surface.set_state(SessionState.IDLE)
    await pause(0.6)
    print("idle; every surface hidden:",
          not pill.isVisible() and not any(o.isVisible() for o in surface.overlays))
    if shots.saved:
        print(f"{len(shots.saved)} screenshots in {ARGS.shots}")
    surface.close()
    composer.close()


def main() -> int:
    app = QApplication(sys.argv)
    loop = qasync.QEventLoop(app)
    asyncio.set_event_loop(loop)
    with loop:
        loop.run_until_complete(demo(app))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
