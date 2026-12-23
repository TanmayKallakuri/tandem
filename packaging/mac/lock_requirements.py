"""Write down exactly which files the Mac app may be made of: py -3.13 lock_requirements.py

Asks PyPI for the checksums of every package in requirements.txt and writes them to lock.txt.
Nothing else is installed on the Mac that builds the app, so a file that is added or replaced later
doesn't reach anybody through tandem. Run it, on any computer, when requirements.txt changes.
"""

from __future__ import annotations

import json
import re
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
PIN = re.compile(r"([\w.-]+)==([\w.]+)")


def fits(wheel: str) -> bool:
    """Whether Python 3.13 on a Mac may install it."""
    python, abi, system = wheel.removesuffix(".whl").rsplit("-", 3)[1:]
    if not (system == "any" or system.startswith("macosx_")):
        return False
    return any(
        (tag in ("py3", "cp313") and abi in ("none", "cp313", "abi3"))
        or (abi == "abi3" and tag.startswith("cp3") and int(tag[3:]) <= 13)
        for tag in python.split("."))


def locked(line: str) -> str:
    """A line of requirements.txt with the checksums of the files it may mean."""
    wanted = line.partition("#")[0].strip()
    name, version = PIN.match(wanted).groups()  # type: ignore[union-attr]
    with urllib.request.urlopen(f"https://pypi.org/pypi/{name}/{version}/json", timeout=60) as r:
        files = json.load(r)["urls"]
    sums = sorted(f["digests"]["sha256"] for f in files
                  if f["packagetype"] == "bdist_wheel" and fits(f["filename"]))
    if not sums:
        raise SystemExit(f"{name} {version} has no ready-made file for a Mac")
    return " \\\n    ".join([wanted, *(f"--hash=sha256:{s}" for s in sums)])


def main() -> None:
    lines = [line for line in (HERE / "requirements.txt").read_text("ascii").splitlines()
             if PIN.match(line)]
    with ThreadPoolExecutor() as several:
        done = list(several.map(locked, lines))
    (HERE / "lock.txt").write_text(
        "# Made by lock_requirements.py from requirements.txt.\n" + "\n".join(done) + "\n",
        "ascii", newline="\n")
    print(f"lock.txt: {len(done)} packages")


if __name__ == "__main__":
    main()
