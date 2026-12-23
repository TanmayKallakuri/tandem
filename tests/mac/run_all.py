"""Every try-out on a real Mac, one after the other: ``python tests/mac/run_all.py [name ...]``.

Each ``live_*.py`` runs in a process of its own with a time limit. What it printed and what it
left in out/ ends up in out/<name>/. The exit code is 1 if anything failed. On a throw-away Mac
(CI is set, as GitHub does) each one starts with the apps of the others closed.
"""

from __future__ import annotations

import argparse
import contextlib
import os
import shutil
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
FIRST = "live_permissions"  # nothing else means much without them
LAST = "live_whole"  # the longest, and it needs all the others
LIMIT_S = 300.0  # only for one that hangs: they end themselves, live_permissions after 240 s
LEFT_OPEN = ("TextEdit", "Calculator", "Activity Monitor", "System Settings", "Safari",
             "Google Chrome", "CoreServicesUIAgent")  # the last one asks about downloads


@dataclass(frozen=True)
class Outcome:
    name: str
    code: int | None  # None: it didn't end in time
    seconds: float
    lines: tuple[str, ...]

    def count(self, word: str) -> int:
        return sum(line.split(maxsplit=1)[:1] == [word] for line in self.lines)

    @property
    def skipped(self) -> list[str]:
        return [line.split(maxsplit=1)[1] for line in self.lines if line.startswith("skip ")]

    @property
    def result(self) -> str:
        if self.code is None:
            return "TIME"
        if self.code or self.count("FAIL"):
            return "FAIL"
        if self.count("ok"):
            return "ok"
        return "skip" if self.count("skip") else "FAIL"  # it checked nothing at all


def scripts(folder: Path, only: list[str]) -> list[Path]:
    """In the order they run. ``only`` takes names with or without "live_" and ".py"."""
    wanted = {"live_" + name.removesuffix(".py").removeprefix("live_") for name in only}
    found = [p for p in folder.glob("live_*.py") if not wanted or p.stem in wanted]
    if missing := wanted - {p.stem for p in found}:
        raise SystemExit(f"no such script: {', '.join(sorted(missing))}")
    return sorted(found, key=lambda p: (p.stem != FIRST, p.stem == LAST, p.stem))


def clean_up() -> None:
    """What earlier scripts left on the screen gets in the way of the next one. Never on a Mac
    that belongs to someone: their open apps are none of our business."""
    if sys.platform != "darwin" or not os.environ.get("CI"):
        return
    for how in ("-TERM", "-KILL"):
        subprocess.run(["/usr/bin/killall", how, *LEFT_OPEN], capture_output=True, check=False)
        time.sleep(1)
    with contextlib.suppress(Exception):  # without Accessibility they stay
        _close_finder_windows()


def _close_finder_windows() -> None:
    from AppKit import NSRunningApplication
    from ApplicationServices import (
        AXUIElementCopyAttributeValue,
        AXUIElementCreateApplication,
        AXUIElementPerformAction,
        AXUIElementSetMessagingTimeout,
    )

    def value(element: Any, name: str) -> Any:
        return AXUIElementCopyAttributeValue(element, name, None)[1]

    for app in NSRunningApplication.runningApplicationsWithBundleIdentifier_("com.apple.finder"):
        finder = AXUIElementCreateApplication(app.processIdentifier())
        AXUIElementSetMessagingTimeout(finder, 2.0)
        for window in value(finder, "AXWindows") or ():
            if (button := value(window, "AXCloseButton")) is not None:
                AXUIElementPerformAction(button, "AXPress")


def _end(process: subprocess.Popen[bytes]) -> None:
    """The script and whatever it started itself."""
    if sys.platform == "win32":
        process.kill()
    else:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
    process.wait()


def _stamps(out: Path) -> dict[Path, tuple[int, int]]:
    return {p: (p.stat().st_mtime_ns, p.stat().st_size) for p in out.iterdir() if p.is_file()}


def run(script: Path, root: Path, limit_s: float) -> Outcome:
    out = root / "out"
    mine = out / script.stem.removeprefix("live_")
    mine.mkdir(parents=True, exist_ok=True)
    before = _stamps(out)
    env = {**os.environ, "PYTHONUNBUFFERED": "1", "PYTHONUTF8": "1",
           "PYTHONPATH": os.pathsep.join(
               p for p in (str(root / "src"), os.environ.get("PYTHONPATH")) if p)}
    started = time.monotonic()
    code: int | None
    with (mine / "output.txt").open("wb") as said:
        process = subprocess.Popen([sys.executable, str(script)], cwd=root, env=env,
                                   stdin=subprocess.DEVNULL, stdout=said,
                                   stderr=subprocess.STDOUT, start_new_session=True)
        try:
            code = process.wait(limit_s)
        except subprocess.TimeoutExpired:
            _end(process)
            code = None
    seconds = time.monotonic() - started
    for path, stamp in _stamps(out).items():
        if before.get(path) != stamp:
            shutil.move(str(path), str(mine / path.name))
    text = (mine / "output.txt").read_text(encoding="utf-8", errors="replace")
    return Outcome(script.stem.removeprefix("live_"), code, seconds, tuple(text.splitlines()))


def table(outcomes: list[Outcome]) -> str:
    rows = [("part", "result", "ok", "FAIL", "skip", "time")]
    rows += [(o.name, o.result, str(o.count("ok")), str(o.count("FAIL")), str(o.count("skip")),
              f"{o.seconds:.0f} s") for o in outcomes]
    widths = [max(len(row[i]) for row in rows) for i in range(len(rows[0]))]
    return "\n".join("  ".join(cell.ljust(width) for cell, width in zip(row, widths, strict=True))
                     .rstrip() for row in rows)


def main() -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("names", nargs="*", help="only these, for example: screen whole")
    parser.add_argument("--limit", type=float, default=LIMIT_S, help="seconds for each script")
    args = parser.parse_args()
    outcomes = []
    for script in scripts(HERE, args.names):
        print(f"\n== {script.stem}", flush=True)
        clean_up()
        outcome = run(script, ROOT, args.limit)
        print("\n".join(outcome.lines), flush=True)
        if outcome.code is None:
            print(f"FAIL {outcome.name} was still running after {args.limit:.0f} s", flush=True)
        outcomes.append(outcome)
    report = "\n".join([table(outcomes), *(f"not checked in {o.name}: {what}"
                                           for o in outcomes for what in o.skipped)])
    (ROOT / "out" / "table.txt").write_text(report + "\n", encoding="utf-8")
    print(f"\n{report}", flush=True)
    return int(any(o.result in ("FAIL", "TIME") for o in outcomes) or not outcomes)


if __name__ == "__main__":
    sys.exit(main())
