"""Try the built disk image the way a person would, on a throw-away Mac:

    python packaging/mac/check_app.py [dist/tandem-....dmg] [--speech]

Opens the image, copies the app out, looks at what is in it, starts it, takes a picture, quits it.
One line per check: ok, FAIL or skip. Pictures and logs go to out/. The app uses this Mac's own
tandem settings, so it doesn't run while another tandem does. --speech also downloads the speech
model (500 MB) and lets the app write down a spoken sentence.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import plistlib
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
sys.path.insert(0, str(HERE))
import app_contents as contents  # noqa: E402

OUT = REPO / "out"
LOGS = Path.home() / "Library" / "Application Support" / "tandem" / "logs"
MOST_BYTES = 600_000_000  # of the app; the image may have half of that
START_S, QUIT_S = 60, 30
BAD_LINE = re.compile(r"^Traceback|uncaught error|\bCRITICAL\b|Fatal Python error|ImportError"
                      r"|ModuleNotFoundError|\bunresponsive\b", re.MULTILINE)
# On a Mac where nobody has allowed Accessibility yet: tandem logs it and waits.
NOT_ALLOWED_YET = re.compile(r"^Traceback.*\n(  .*\n)+OSError: .*Accessibility is off$",
                             re.MULTILINE)
DRAW_AN_ICON = ("from AppKit import NSWorkspace; NSWorkspace.sharedWorkspace()"
                ".iconForFile_('/System/Applications/TextEdit.app').TIFFRepresentation()")
failed: list[str] = []


def check(good: bool, what: str, why: str = "") -> bool:
    print(f"{'ok  ' if good else 'FAIL'} {what}{f': {why}' if why else ''}", flush=True)
    if not good:
        failed.append(what)
    return good


def ask(*command: object, timeout: float = 120) -> tuple[int, str]:
    """(exit code, everything it said). Never hangs."""
    try:
        done = subprocess.run([str(c) for c in command], stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=timeout,
                              text=True, encoding="utf-8", errors="replace", cwd="/")
    except subprocess.TimeoutExpired as exc:
        said = exc.stdout or b""  # bytes, whatever was asked for
        text = said.decode("utf-8", "replace") if isinstance(said, bytes) else said
        return -1, f"no end after {timeout:.0f} s\n{text}"
    return done.returncode, done.stdout


def last(text: str, lines: int = 15) -> str:
    return "\n".join(text.strip().splitlines()[-lines:])


@contextmanager
def opened(dmg: Path) -> Iterator[Path]:
    """The image's folder, while it is open."""
    where = Path(tempfile.mkdtemp(prefix="tandem-image-"))
    code, said = ask("/usr/bin/hdiutil", "attach", dmg, "-readonly", "-nobrowse", "-mountpoint",
                     where, timeout=300)
    if code:
        raise SystemExit(f"FAIL the image doesn't open: {last(said)}")
    try:
        yield where
    finally:
        for _ in range(5):
            if ask("/usr/bin/hdiutil", "detach", where)[0] == 0:
                break
            time.sleep(3)


def running(program: Path) -> list[int]:
    """Process ids of the programs with this path."""
    _, said = ask("/bin/ps", "-axww", "-o", "pid=,comm=")
    rows = (line.strip().split(None, 1) for line in said.splitlines())
    path = str(program).removeprefix("/private")  # /var is a link to /private/var
    return [int(row[0]) for row in rows if len(row) == 2 and row[1].endswith(path)]


def on_screen() -> list[tuple[str, int]]:
    """(program, process id) of every window there is to see."""
    from Quartz import (
        CGWindowListCopyWindowInfo,
        kCGNullWindowID,
        kCGWindowListOptionOnScreenOnly,
        kCGWindowOwnerName,
        kCGWindowOwnerPID,
    )

    windows = CGWindowListCopyWindowInfo(kCGWindowListOptionOnScreenOnly, kCGNullWindowID)
    return [(w.get(kCGWindowOwnerName, ""), w[kCGWindowOwnerPID]) for w in windows or ()]


def picture(name: str) -> None:
    code, said = ask("/usr/sbin/screencapture", "-x", OUT / name, timeout=30)
    if code or not (OUT / name).is_file():
        print(f"skip picture {name}: {last(said, 2)}")


# --------------------------------------------------------------------------- the checks


def look_at_image(image: Path) -> None:
    names = {p.name for p in image.iterdir()}
    check({"tandem.app", "Applications", "Read me.txt"} <= names, "the image has all three",
          ", ".join(sorted(names)))
    link = image / "Applications"
    check(link.is_symlink() and os.readlink(link) == "/Applications", "the link to Applications")


def look_at_app(app: Path, version: str, machine: str) -> None:
    from build_app import files_of, made_for, programs

    info = plistlib.loads((app / "Contents" / "Info.plist").read_bytes())
    wanted = contents.info_plist(version) | {
        "CFBundleIdentifier": contents.APP_ID, "CFBundleShortVersionString": version,
        "CFBundleExecutable": "tandem", "CFBundleName": "tandem", "CFBundlePackageType": "APPL"}
    wrong = {k: info.get(k) for k, v in wanted.items() if info.get(k) != v}
    check(not wrong, "Info.plist", str(wrong or ""))
    check((app / "Contents" / "Resources" / info["CFBundleIconFile"]).is_file(), "the icon")

    code, said = ask("/usr/bin/codesign", "--verify", "--deep", "--strict", "--verbose=2", app)
    check(code == 0, "the signature", "" if code == 0 else last(said))
    _, said = ask("/usr/bin/codesign", "--display", "--verbose=2", app)
    print(*("     " + line for line in said.splitlines()
            if line.startswith(("Identifier", "Signature", "Authority", "TeamIdentifier"))),
          sep="\n")
    _, said = ask("/usr/sbin/spctl", "--assess", "--type", "execute", "--verbose=2", app)
    print(f"     what macOS says to a download of it: {last(said, 2)}")

    code_files = programs(app)
    foreign = [p.name for p in code_files if {who for who, _ in made_for(p)} != {machine}]
    check(bool(code_files) and not foreign, f"{len(code_files)} files with code, all for {machine}",
          ", ".join(foreign[:5]))
    names = files_of(app)
    size = sum((app / name).stat().st_size for name in names)
    check(size < MOST_BYTES, "its size", f"{size / 1e6:.0f} MB in {len(names)} files")
    ours = [str(REPO).encode(), str(Path.home() / "tandem").encode()]
    told = [name for name in names if any(o in (app / name).read_bytes() for o in ours)]
    check(not told, "no folder of the Mac that built it", ", ".join(told[:5]))
    licences = app / "Contents" / "Resources" / "licences"
    check((licences / "README.txt").is_file() and (licences / "pyside6-essentials").is_dir(),
          "the licences")


def use_commands(program: Path, version: str, speech: bool) -> None:
    code, said = ask(program, "--version", timeout=90)
    check(code == 0 and f"tandem {version}" in said, "tandem --version", last(said, 3))
    more = [OUT / "spoken.wav"] if speech else []
    if speech:
        ask("/usr/bin/say", "-v", "Samantha", "-o", more[0], "--file-format=WAVE",
            "--data-format=LEI16@16000", "Open the calculator please")
        speech = check(more[0].is_file(), "a spoken sentence to try")
    code, said = ask(program, "--check-libraries", *(more if speech else []),
                     timeout=900 if speech else 240)
    check(code == 0, "every library loads", last(
        said if code else "\n".join(x for x in said.splitlines() if x.startswith("heard")), 40))
    if speech:
        check("calculator" in said.lower().rpartition("heard")[2], "it writes down what is said")
    code, said = ask(program, "doctor", timeout=180)
    (OUT / "doctor.txt").write_text(said, "utf-8")
    # 1: it ran, but for example the Mac's owner hasn't allowed Screen Recording.
    check(code in (0, 1) and f"tandem {version}" in said and not BAD_LINE.search(said),
          f"tandem doctor (code {code})", "\n" + last(said, 12))


def start_and_quit(app: Path, program: Path) -> None:
    log, crash = LOGS / "tandem.log", LOGS / "crash.log"
    before = {f: f.stat().st_size if f.is_file() else 0
              for f in (log, crash, LOGS / "startup.log")}

    def new(file: Path) -> str:
        if not file.is_file():
            return ""
        return file.read_bytes()[before[file]:].decode("utf-8", "replace")

    if ask(sys.executable, "-c", DRAW_AN_ICON, timeout=30)[0]:
        # GitHub's macOS 26 for Intel is like that: every program that wants an icon hangs.
        print("note: macOS draws no icons on this Mac, so what comes next may fail through no "
              "fault of tandem")
    begun = time.monotonic()
    code, said = ask("/usr/bin/open", app)
    if not check(code == 0, "it opens", last(said)):
        return
    while not (pids := running(program)) and time.monotonic() - begun < START_S:
        time.sleep(0.5)
    if not check(bool(pids), "it runs", f"after {time.monotonic() - begun:.1f} s"):
        print(last(new(LOGS / "startup.log"), 40))
        return
    time.sleep(5)
    picture("app-started.png")
    time.sleep(10)
    picture("app-later.png")
    pids = running(program)
    check(len(pids) == 1, "it still runs after 15 s", f"processes: {pids}")

    ask("/usr/bin/open", app)  # what people do who don't see it in the menu bar
    time.sleep(5)
    check(running(program) == pids, "opening it again starts no second one")
    check(any(pid in pids for _, pid in on_screen()), "there is something of it to see")
    picture("app-opened-again.png")

    if pids:
        quit_it(pids[0], program)
    for file in before:
        text = new(file)
        (OUT / file.name).write_text(text, "utf-8")
        text = NOT_ALLOWED_YET.sub("", text)
        found = re.search(r"\S", text) if file.name == "startup.log" else BAD_LINE.search(text)
        check(found is None, f"nothing bad in {file.name}",
              last(text[found.start():][:3000], 30) if found else "")


def break_the_settings(app: Path, program: Path) -> None:
    """Somebody who opens the app and can't get it has to be told why."""
    settings = LOGS.parent / "config.toml"
    if settings.exists():
        print("skip a broken settings file: this Mac has one of its own")
        return

    settings.write_text('hotkey = "ctrl+shift+space\n', "utf-8")
    try:
        ask("/usr/bin/open", app)
        until = time.monotonic() + START_S
        shown = False
        while not shown and time.monotonic() < until:
            time.sleep(0.5)
            shown = "UserNotificationCenter" in (name for name, _ in on_screen())
        time.sleep(1)
        picture("app-broken-settings.png")
        check(shown, "a broken settings file is said on the screen")
    finally:
        settings.unlink()
        for mine in running(program):
            ask("/bin/kill", "-9", mine)


def quit_it(pid: int, program: Path) -> None:
    """Ask it the way macOS does when someone logs out."""
    from AppKit import NSRunningApplication

    app = NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
    asked = app is not None and app.terminate()
    until = time.monotonic() + QUIT_S
    while running(program) and time.monotonic() < until:
        time.sleep(0.5)
    left = running(program)
    check(asked and not left, "it quits when macOS asks", f"still there: {left}" if left else "")
    for mine in left:
        ask("/bin/kill", "-9", mine)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("dmg", nargs="?", type=Path)
    ap.add_argument("--speech", action="store_true")
    args = ap.parse_args()
    folder = args.dmg.resolve().parent if args.dmg else REPO / "dist"
    told = json.loads((folder / "mac.json").read_text("utf-8"))
    dmg = args.dmg.resolve() if args.dmg else folder / told["file"]
    OUT.mkdir(exist_ok=True)

    data = dmg.read_bytes()
    check(hashlib.sha256(data).hexdigest() == told["sha256"] and len(data) == told["size_bytes"],
          "the image is the one mac.json is about", f"{len(data) / 1e6:.0f} MB")
    check(len(data) < MOST_BYTES / 2, "its download size")

    place = Path(tempfile.mkdtemp(prefix="tandem-app-")).resolve()
    app, program = place / "tandem.app", place / "tandem.app" / "Contents" / "MacOS" / "tandem"
    try:
        with opened(dmg) as image:
            look_at_image(image)
            code, said = ask("/usr/bin/ditto", image / "tandem.app", app, timeout=300)
        if not check(code == 0, "the app can be copied out", last(said)):
            return 1
        look_at_app(app, told["version"], platform.machine())
        use_commands(program, told["version"], args.speech)
        _, others = ask("/usr/bin/pgrep", "-fl", "tandem.app/Contents/MacOS/tandem")
        if others.strip():
            print("skip starting it: another tandem is running")
        else:
            start_and_quit(app, program)
            break_the_settings(app, program)
    finally:
        shutil.rmtree(place, ignore_errors=True)
    print("all good" if not failed else f"{len(failed)} failed: " + "; ".join(failed))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
