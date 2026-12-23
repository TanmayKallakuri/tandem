"""Build dist/tandem-<version>-macos-<processor>.dmg, on a Mac, from the repository's top folder:

    python -m pip install --require-hashes --only-binary :all: -r packaging/mac/lock.txt
    python packaging/mac/build_app.py

The app brings its own Python and every package, so people need nothing else. It is for the kind
of processor of the Mac that builds it. Needs Python 3.13 from python.org (others are often made
for the newest macOS only), Apple's command line tools and Git.

The app is signed "ad hoc": macOS can tell whether it was changed, but not who made it, so people
have to allow it themselves. With an Apple developer account, name its certificate in
TANDEM_SIGN_IDENTITY ("Developer ID Application: ..."), and the profile that `xcrun notarytool
store-credentials` made in TANDEM_NOTARY_PROFILE.
"""

from __future__ import annotations

import argparse
import contextlib
import getpass
import json
import marshal
import os
import platform
import plistlib
import re
import shutil
import subprocess
import sys
import sysconfig
import tempfile
import time
import tomllib
from collections.abc import Iterable, Iterator
from importlib import metadata
from itertools import batched
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
WINDOWS = REPO / "packaging" / "windows"
sys.path[:0] = [str(HERE), str(WINDOWS)]
import app_contents as contents  # noqa: E402
import make_icon  # noqa: E402
from build_msi import TEXTS_FOR, readable, sha256  # noqa: E402
from build_package import PRIVATE_WORDS, git, private_words  # noqa: E402

DIST = REPO / "dist"
PROCESSORS = {"arm64": "Apple silicon (M1 or newer)", "x86_64": "an Intel processor"}
# Licence texts for what arrives without one. The Mac's ctranslate2 has other code inside.
TEXTS = {name: [WINDOWS / "licences" / text for text in texts]
         for name, texts in TEXTS_FOR.items()} | {
    "ctranslate2": [WINDOWS / "licences" / "ctranslate2.txt",
                    HERE / "licences" / "ctranslate2-third-party.txt"]}
MACH_O = (b"\xcf\xfa\xed\xfe", b"\xca\xfe\xba\xbe")  # one processor, several
# PySide6's own files say they need macOS 26, but their wheel says 14. Qt's files are right.
WRONG_ABOUT_MACOS = re.compile(r"/(PySide6|shiboken6)/[^/]*\.abi3\.[^/]*$")
OUR_FILES = ("Contents/Info.plist", "Contents/Resources/licences/README.txt", "Read me.txt")
GPL_LIBRARIES = re.compile(r"(^|/)(av|libx26[45]|libav(codec|format|filter|util))[./]")


def run(*command: object, timeout: float = 600, **options: Any) -> str:
    done = subprocess.run([str(c) for c in command], stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                          errors="replace", timeout=timeout, **options)
    if done.returncode:
        raise SystemExit(f"{Path(str(command[0])).name} failed ({done.returncode}):\n"
                         f"{done.stdout[-4000:]}")
    return done.stdout


def files_of(folder: Path) -> list[str]:
    """Every file once: the app is full of links from one of its folders to another."""
    return sorted(p.relative_to(folder).as_posix() for p in folder.rglob("*")
                  if p.is_file() and not p.is_symlink())


def programs(app: Path) -> list[Path]:
    """Every file with machine code in it."""
    found = []
    for name in files_of(app):
        with (app / name).open("rb") as file:
            if file.read(4) in MACH_O:
                found.append(app / name)
    return found


def made_for(program: Path) -> list[tuple[str, tuple[int, int]]]:
    """(processor, oldest macOS) of each of its halves."""
    from macholib.mach_o import CPU_TYPE_NAMES, LC_BUILD_VERSION, LC_VERSION_MIN_MACOSX
    from macholib.MachO import MachO

    found = []
    for half in MachO(str(program)).headers:
        oldest = 0
        for load, command, _ in half.commands:
            if load.cmd == LC_BUILD_VERSION:
                oldest = command.minos
            elif load.cmd == LC_VERSION_MIN_MACOSX:
                oldest = command.version
        found.append((CPU_TYPE_NAMES.get(half.header.cputype, "?").lower(),
                      (oldest >> 16, oldest >> 8 & 255)))
    return found


# ------------------------------------------------------------------------- before the build


def check_pins(project: dict[str, Any], requirements: str, machine: str) -> dict[str, str]:
    """The app is made from requirements.txt, so that must cover pyproject.toml. Returns it."""
    pins = contents.pinned(requirements, machine)
    for need in project["dependencies"]:
        need, _, marker = need.partition(";")
        if "win32" in marker:
            continue
        name, _, version = need.partition("==")
        name = re.split(r"[<>=~!\[; ]", name)[0].lower()
        if name not in pins or (version and pins[name] != version):
            raise SystemExit(f"{need} is not in packaging/mac/requirements.txt")
    return pins


def check_installed(pins: dict[str, str]) -> None:
    wrong = []
    for name, version in pins.items():
        try:
            here = metadata.version(name)
        except metadata.PackageNotFoundError:
            here = "nothing"
        if here != version:
            wrong.append(f"{name}: {here} instead of {version}")
    if wrong:
        raise SystemExit("\n  ".join(["Install packaging/mac/lock.txt first:", *wrong]))


def built_from() -> str:
    """The commit, and whether anything was changed since."""
    commit = git("rev-parse", "HEAD").decode().strip()
    changed = git("status", "--porcelain", "--", "src", "packaging", "pyproject.toml", "LICENSE")
    return f"{commit}+changes" if changed.strip() else commit


# ------------------------------------------------------------------------- the app


def freeze(work: Path, version: str, machine: str, requirements: str) -> Path:
    icon, settings, stand_in = work / "tandem.icns", work / "settings.json", work / "stand-in"
    make_icon.write(str(icon))
    stand_in.mkdir()
    shutil.copyfile(WINDOWS / "msi" / "av_stub.py", stand_in / "av_stub.py")
    settings.write_text(json.dumps({
        "version": version, "machine": machine, "icon": str(icon), "src": str(REPO / "src"),
        "stand_in": str(stand_in), "shipped": list(contents.shipped(requirements)),
    }), "utf-8")
    print("putting the app together (some minutes)", flush=True)
    said = run(sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "--distpath",
               work / "made", "--workpath", work / "build", HERE / "tandem.spec", "--", settings,
               timeout=2400, cwd=work,
               env=os.environ | {"PYINSTALLER_CONFIG_DIR": str(work / "cache"),
                                 "PYTHONHASHSEED": "1"})
    print(*(line for line in said.splitlines() if "WARNING" in line), sep="\n")
    return work / "made" / "tandem.app"


def licence_files(name: str) -> list[Path]:
    """Of a package that is installed here."""
    if name.startswith("pyobjc"):  # one project, and only some of its parts bring the text
        name = "pyobjc-framework-cocoa"
    package = metadata.distribution(name)
    found = [Path(str(package.locate_file(file))) for file in package.files or ()
             if re.match(r"(licen[cs]e|copying|notice|authors|thirdpartynotices)", file.name, re.I)
             and file.suffix not in (".py", ".pyi", ".pyc")
             and file.name != "LicenseRef-Qt-Commercial.txt"
             and (file.parts[0].endswith(".dist-info") or len(file.parts) == 2)]
    return found + TEXTS.get(name, [])


def add_licences(app: Path, requirements: str) -> None:
    out = app / "Contents" / "Resources" / "licences"
    rows = []
    for name, version in contents.shipped(requirements).items():
        about = metadata.metadata(name)
        declared = (about.get("License-Expression")
                    or (about.get("License") or "").split("\n")[0][:60]
                    or next((c.split(" :: ")[-1] for c in about.get_all("Classifier") or []
                             if c.startswith("License ::")), ""))
        copy_texts(name, licence_files(name), out / name)
        rows.append(f"  {name} {version}  ({declared or 'see its folder'})")
    copy_texts("pyinstaller", licence_files("pyinstaller"), out / "pyinstaller")
    copy_texts("python", [Path(sysconfig.get_path("stdlib"), "LICENSE.txt")], out / "python")
    copy_texts("tandem", [REPO / "LICENSE"], out / "tandem")
    (out / "README.txt").write_text(
        (HERE / "LICENCES.txt").read_text("utf-8") + "\n".join(rows) + "\n", "utf-8")


def copy_texts(name: str, texts: list[Path], folder: Path) -> None:
    if not texts or not all(text.is_file() for text in texts):
        raise SystemExit(f"No licence text for {name}: add one to packaging/mac/licences")
    folder.mkdir(parents=True)
    for text in texts:
        target = folder / text.name
        for parent in text.parents:  # some bring more of the same name, for code inside them
            if not target.exists():
                break
            target = target.with_name(f"{parent.name}-{target.name}")
        shutil.copyfile(text, target)


def check_contents(app: Path, machine: str) -> None:
    """What would make it fail on other people's Macs, or must not be handed out."""
    wrong = [f"{p.relative_to(app)}: points to nothing" for p in app.rglob("*")
             if p.is_symlink() and not p.exists()]
    names = files_of(app)
    wrong += [f"{name}: GPL" for name in names if GPL_LIBRARIES.search(name)]
    wrong += [f"{need}: missing" for need in (
        "QtCore.abi3.so", "QtGui.abi3.so", "QtWidgets.abi3.so", "libqcocoa.dylib",
        "libqmacstyle.dylib", "libportaudio.dylib") if not any(n.endswith(f"/{need}")
                                                                for n in names)]
    allowed = tuple(int(part) for part in contents.MINIMUM_MACOS.split("."))
    for program in programs(app):
        name = program.relative_to(app).as_posix()
        for processor, oldest in made_for(program):
            if processor != machine:
                wrong.append(f"{name}: for {processor}")
            if oldest > allowed and not WRONG_ABOUT_MACOS.search(name):
                wrong.append(f"{name}: needs macOS {oldest[0]}.{oldest[1]}")
    if wrong:
        raise SystemExit("\n  ".join(["The app is not right:", *wrong]))


# ------------------------------------------------------------------------- signing


def sign(app: Path, identity: str, work: Path) -> None:
    """From the inside out: each library, the frameworks around some of them, then the app."""
    options: list[object] = ["--force", "--sign", identity or "-"]
    main: list[object] = []
    if identity:
        # Apple only notarizes apps with the "hardened runtime". Without a certificate it would
        # keep the app from loading its own libraries, because nobody vouches for them.
        rights = work / "rights.plist"
        rights.write_bytes(plistlib.dumps({
            "com.apple.security.device.audio-input": True,
            "com.apple.security.cs.allow-unsigned-executable-memory": True,  # ctypes, PyObjC
        }))
        options += ["--timestamp", "--options", "runtime"]
        main += ["--entitlements", rights]
    else:
        options += ["--timestamp=none"]
    run("/usr/bin/xattr", "-cr", app)
    frameworks = sorted((p for p in app.rglob("*.framework") if p.is_dir() and not p.is_symlink()),
                        key=lambda p: -len(p.parts))
    started_by_people = app / "Contents" / "MacOS" / "tandem"
    loose = [p for p in programs(app) if p != started_by_people
             and not any(f in p.parents for f in frameworks)]
    for some in batched(loose, 40, strict=False):
        run("/usr/bin/codesign", *options, *some)
    for framework in frameworks:
        run("/usr/bin/codesign", *options, framework)
    run("/usr/bin/codesign", *options, *main, app)
    verify(app)


def verify(app: Path) -> None:
    run("/usr/bin/codesign", "--verify", "--deep", "--strict", "--verbose=2", app)
    # A signature beside a file instead of in it gets lost when people copy or zip the app.
    if "com.apple.cs." in run("/usr/bin/xattr", "-r", app):
        raise SystemExit("Some signatures are only in extended attributes")


def notarize(dmg: Path, profile: str) -> None:
    said = run("/usr/bin/xcrun", "notarytool", "submit", dmg, "--keychain-profile", profile,
               "--wait", "--timeout", "40m", timeout=3000)
    if "status: Accepted" not in said:
        raise SystemExit(f"Apple did not notarize it:\n{said}")
    run("/usr/bin/xcrun", "stapler", "staple", dmg)


# ------------------------------------------------------------------------- the disk image


def lay_out(store: Path, items: dict[str, tuple[int, int]]) -> None:
    """How the window of the disk image looks, written the way Finder would: no Finder needed."""
    from ds_store import DSStore

    with DSStore.open(str(store), "w+") as d:
        d["."]["vSrn"] = ("long", 1)
        d["."]["bwsp"] = {
            "WindowBounds": "{{300, 200}, {640, 400}}", "SidebarWidth": 180,
            "ShowStatusBar": False, "ShowTabView": False, "ShowToolbar": False,
            "ShowPathbar": False, "ShowSidebar": False, "ContainerShowSidebar": False,
            "PreviewPaneVisibility": False,
        }
        d["."]["icvp"] = {
            "viewOptionsVersion": 1, "backgroundType": 0, "backgroundColorRed": 1.0,
            "backgroundColorGreen": 1.0, "backgroundColorBlue": 1.0, "gridOffsetX": 0.0,
            "gridOffsetY": 0.0, "gridSpacing": 100.0, "arrangeBy": "none", "textSize": 13.0,
            "iconSize": 112.0, "labelOnBottom": True, "showIconPreview": False,
            "showItemInfo": False, "scrollPositionX": 0.0, "scrollPositionY": 0.0,
        }
        d["."]["icvl"] = (b"type", b"icnv")
        for name, where in items.items():
            d[name]["Iloc"] = where


def make_dmg(app: Path, dmg: Path, work: Path, version: str, machine: str) -> None:
    disk = work / "disk"
    disk.mkdir()
    run("/usr/bin/ditto", app, disk / "tandem.app")
    (disk / "Applications").symlink_to("/Applications")
    (disk / "Read me.txt").write_text(read_me(version, machine), "ascii")
    lay_out(disk / ".DS_Store", {"tandem.app": (170, 150), "Applications": (470, 150),
                                 "Read me.txt": (320, 290)})
    for tries_left in reversed(range(5)):
        try:
            run("/usr/bin/hdiutil", "create", "-volname", "tandem", "-srcfolder", disk, "-fs",
                "HFS+", "-format", "ULFO", "-ov", dmg)
            break
        except (SystemExit, subprocess.TimeoutExpired):  # now and then "Resource busy"
            if not tries_left:
                raise
            time.sleep(10)
    run("/usr/bin/hdiutil", "verify", dmg)


def read_me(version: str, machine: str) -> str:
    text = (HERE / "Read me.txt").read_text("ascii")
    return text.replace("{VERSION}", version).replace("{PROCESSOR}", PROCESSORS[machine])


# ------------------------------------------------------------------------- what must not get out


def python_modules(program: Path) -> Iterator[tuple[str, bytes]]:
    """The compiled Python inside the app's program, which holds it all in one archive."""
    from PyInstaller.archive.readers import CArchiveReader

    archive = CArchiveReader(str(program))
    for name, (*_, kind) in archive.toc.items():
        if kind == "z":
            modules = archive.open_embedded_archive(name)
            for module in modules.toc:
                yield module, modules.extract(module, raw=True) or b""
        else:
            yield name, archive.extract(name)


def without_licence(modules: Iterable[str], requirements: str) -> set[str]:
    """Packages that came in although requirements.txt doesn't list them for the app."""
    known = set(contents.shipped(requirements))
    makers = metadata.packages_distributions()
    return {maker for name in {module.split(".")[0] for module in modules}
            for maker in makers.get(name, ())
            if maker.lower().replace("_", "-") not in known} - {"tandem", "pyinstaller"}


def is_ours(name: str) -> bool:
    return name in OUR_FILES or re.match(
        r"(tandem|tandem_start|app_contents|av_stub)(\.|$)", name) is not None


def texts_of(body: bytes) -> bytes:
    """The readable part, if this is compiled Python."""
    if body[:1] in (b"c", b"\xe3"):  # how marshal begins one
        with contextlib.suppress(ValueError, EOFError, TypeError):
            return readable(marshal.loads(body)).encode("utf-8", "replace")
    return body


def scan(files: Iterable[tuple[str, bytes]], words: dict[str, str], work: Path,
         ci: bool) -> list[str]:
    """What must not be published. Other people's files come unchanged from PyPI and may name
    whom they like, so there only traces of this Mac are looked for. Ours get all."""
    builder = {"build folder": re.escape(str(work)), "repository folder": re.escape(str(REPO))}
    if not ci:  # a build server's own name is all over other people's compiled files
        builder |= {"home folder": re.escape(str(Path.home())) + r"(?![\w-])"}
    ours = builder | words | {
        "home path": r"([a-z]:[\\/]+users[\\/]|/users/\w)",
        "API key": r"sk-ant-[a-z0-9_\-]{8,}",
        "email address": r"[a-z0-9._%+\-]+@[a-z0-9\-]+(\.[a-z0-9\-]+)*\.[a-z]{2,}",
    }
    if not ci:
        ours |= {"user name": re.escape(getpass.getuser())}
    compiled = {k: re.compile(v.encode(), re.IGNORECASE) for k, v in ours.items()}
    found = []
    for name, body in files:
        body = body.replace(contents.PUBLISHER.encode(), b"")
        for label, pattern in compiled.items():
            if label not in builder and not is_ours(name):
                continue
            looked = texts_of(body) if label == "email address" else body
            if pattern.search(name.encode() + b"\n" + looked):
                found.append(f"{name}: {label}")
    return found


# ------------------------------------------------------------------------- all of it


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--private-words", type=Path, default=PRIVATE_WORDS)
    ap.add_argument("--no-private-words", action="store_true",
                    help="for a build server, which has no list: say so out loud")
    ap.add_argument("--out", type=Path, default=DIST)
    args = ap.parse_args()
    if sys.platform != "darwin" or sys.version_info[:2] != (3, 13):
        raise SystemExit("Build on a Mac, with Python 3.13: the packages are chosen by it.")
    if args.no_private_words:
        words = {}
        print("NOT CHECKING for private words (--no-private-words). Don't publish this build "
              "from a Mac that has private things on it.", flush=True)
    else:
        words = private_words(args.private_words)

    machine = platform.machine()
    identity = os.environ.get("TANDEM_SIGN_IDENTITY", "")
    profile = os.environ.get("TANDEM_NOTARY_PROFILE", "")
    project = tomllib.loads((REPO / "pyproject.toml").read_text("utf-8"))["project"]
    requirements = (HERE / "requirements.txt").read_text("ascii")
    check_installed(check_pins(project, requirements, machine))
    version = project["version"]
    name = f"tandem-{version}-macos-{machine}.dmg"
    for stale in (args.out / name, args.out / "mac.json"):
        stale.unlink(missing_ok=True)  # a failed build must not leave one that looks like this

    with tempfile.TemporaryDirectory(prefix="tm-", ignore_cleanup_errors=True) as tmp:
        work = Path(tmp).resolve()
        app = freeze(work, version, machine, requirements)
        add_licences(app, requirements)
        check_contents(app, machine)
        sign(app, identity, work)
        files = files_of(app)
        python = list(python_modules(app / "Contents" / "MacOS" / "tandem"))
        if extra := without_licence((name for name, _ in python), requirements):
            print("WARNING: in the app without a licence text:", *sorted(extra), flush=True)
        everything = [*((f, (app / f).read_bytes()) for f in files), *python,
                      ("Read me.txt", read_me(version, machine).encode())]
        if problems := scan(everything, words, work, args.no_private_words):
            print("Not written. These must not be published:", *problems, sep="\n  ")
            return 1
        dmg = work / name
        make_dmg(app, dmg, work, version, machine)
        if identity:
            run("/usr/bin/codesign", "--force", "--timestamp", "--sign", identity, dmg)
        if identity and profile:
            notarize(dmg, profile)
        installed = sum((app / f).stat().st_size for f in files)
        data = dmg.read_bytes()
        args.out.mkdir(parents=True, exist_ok=True)
        (args.out / name).write_bytes(data)
    info = {"name": "tandem", "version": version, "file": name, "size_bytes": len(data),
            "sha256": sha256(data), "installed_bytes": installed, "files": len(files),
            "commit": built_from(), "signed": bool(identity),
            "notarized": bool(identity and profile)}
    (args.out / "mac.json").write_text(json.dumps(info, indent=2) + "\n", "utf-8")
    (args.out / "mac-files.txt").write_text("\n".join(files) + "\n", "utf-8")
    print(json.dumps(info, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
