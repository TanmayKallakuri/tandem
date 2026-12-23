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

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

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


def locked(line: str) -> tuple[str, list[str]]:
    """A line of requirements.txt with the checksums of the files it may mean, and what that
    package needs itself."""
    wanted = line.partition("#")[0].strip()
    name, version = PIN.match(wanted).groups()  # type: ignore[union-attr]
    with urllib.request.urlopen(f"https://pypi.org/pypi/{name}/{version}/json", timeout=60) as r:
        about = json.load(r)
    files, needs = about["urls"], about["info"]["requires_dist"] or []
    sums = sorted(f["digests"]["sha256"] for f in files
                  if f["packagetype"] == "bdist_wheel" and fits(f["filename"]))
    if not sums:
        raise SystemExit(f"{name} {version} has no ready-made file for a Mac")
    return " \\\n    ".join([wanted, *(f"--hash=sha256:{s}" for s in sums)]), needs


def missing(lines: list[str], needs: list[list[str]], machine: str) -> set[str]:
    """What a package on the list needs on this kind of Mac, and the list doesn't have. pip
    would refuse to go on there."""
    mac = {"sys_platform": "darwin", "platform_system": "Darwin", "os_name": "posix",
           "platform_machine": machine, "python_version": "3.13", "python_full_version": "3.13.17",
           "implementation_name": "cpython", "platform_python_implementation": "CPython",
           "platform_release": "24.0.0", "extra": ""}
    pins = [(Requirement(line.partition("#")[0]), wants)
            for line, wants in zip(lines, needs, strict=True)]
    here = {canonicalize_name(pin.name): (str(pin.specifier)[2:], wants) for pin, wants in pins
            if pin.marker is None or pin.marker.evaluate(mac)}
    lacking = set()
    for name, (_, wants) in here.items():
        for want in map(Requirement, wants):
            if want.marker is not None and not want.marker.evaluate(mac):
                continue
            version = here.get(canonicalize_name(want.name), ("", None))[0]
            if not version or not want.specifier.contains(version, prereleases=True):
                lacking.add(f"{want.name}{want.specifier} (for {name}, on {machine})")
    return lacking


def main() -> None:
    lines = [line for line in (HERE / "requirements.txt").read_text("ascii").splitlines()
             if PIN.match(line)]
    with ThreadPoolExecutor() as several:
        done, needs = zip(*several.map(locked, lines), strict=True)
    if lacking := missing(lines, needs, "arm64") | missing(lines, needs, "x86_64"):
        raise SystemExit("\n  ".join(["requirements.txt lacks:", *sorted(lacking)]))
    (HERE / "lock.txt").write_text(
        "# Made by lock_requirements.py from requirements.txt.\n" + "\n".join(done) + "\n",
        "ascii", newline="\n")
    print(f"lock.txt: {len(done)} packages")


if __name__ == "__main__":
    main()
