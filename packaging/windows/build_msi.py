"""Build dist/tandem-<version>-windows-x64.msi from a commit: py -3.13 build_msi.py [commit]

The .msi holds its own Python, every package and Anthropic's ant tool, so installing needs no
Python, pip, administrator or internet. Everything in it comes from the commit (default HEAD) or
from a download that is checked against a checksum written here or in requirements.txt.

Needs, on the PC that builds: Python 3.13 (64-bit), Git, the .NET SDK and the internet.
"""

from __future__ import annotations

import argparse
import email.parser
import getpass
import hashlib
import io
import json
import marshal
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import tomllib
import urllib.request
import zipfile
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from build_package import (  # noqa: E402
    DIST,
    PRIVATE_WORDS,
    REPO,
    build_wheel,
    check_locked,
    git,
    private_words,
)

# python.org publishes this checksum on the release page of 3.13.17.
PYTHON_URL = "https://www.python.org/ftp/python/3.13.17/python-3.13.17-embed-amd64.zip"
PYTHON_SHA256 = "9e35319bffedab8b36ad44d8f377cb4f1733bcec257a0b6d04d94f01486ddb38"
ANT_VERSION = "2.23.0"
ANT_URL = ("https://github.com/anthropics/anthropic-cli/releases/download/"
           f"v{ANT_VERSION}/ant_{ANT_VERSION}_windows_amd64.zip")
ANT_ZIP_SHA256 = "f7939f540bcba336a404c1655629ace58bc4e4ac555174d5bbc7435ff815f014"
ANT_EXE_SHA256 = "bc8f6ce96d9bdd42f41c743d38b564bb20c772a73dc473e0f84649855317105f"

# Stays the same for good: it is how a newer package finds the one to replace.
UPGRADE_CODE = "{6F1B7A52-3C9D-4E8A-9B0F-2D54C7A1E963}"
PUBLISHER = "Tanmay Kallakuri"
CSC = Path(os.environ.get("SYSTEMROOT", r"C:\Windows"),
           r"Microsoft.NET\Framework64\v4.0.30319\csc.exe")

ANTHROPIC_ZIP = "anthropic.zip"
# Leaves about 100 of Windows' 260 characters for "C:\\Users\\<name>\\...\\tandem-app\\".
MAX_PATH_IN_APP = 160
LEFT_OUT = ("av",)  # its wheel carries GPL libraries; msi/av_stub.py stands in
# All of PySide6 that tandem loads. check_msi.ps1 loads every file kept here.
PYSIDE_KEPT = (
    "__init__.py", "_config.py", "_git_pyside_version.py", "support/",
    "QtCore.pyd", "QtGui.pyd", "QtWidgets.pyd",
    "Qt6Core.dll", "Qt6Gui.dll", "Qt6Widgets.dll", "pyside6.abi3.dll",
    "plugins/platforms/qwindows.dll", "plugins/platforms/qoffscreen.dll",
    "plugins/styles/qmodernwindowsstyle.dll",
)
SHIBOKEN_KEPT = ("__init__.py", "_config.py", "_git_shiboken_module_version.py",
                 "Shiboken.pyd", "shiboken6.abi3.dll")
# Microsoft's Visual C++ runtime, for PCs that don't have it. The wheel of PySide6 ships these;
# vcruntime140*.dll already comes with Python.
VC_RUNTIME = ("msvcp140.dll", "msvcp140_1.dll", "msvcp140_2.dll", "vcomp140.dll")  # vcomp: dxcam
# Licence texts for what arrives without one, kept in packaging/windows/licences.
TEXTS_FOR = {
    "ctranslate2": ("ctranslate2.txt", "ctranslate2-third-party.txt", "intel-openmp.txt",
                    "intel-mkl.txt"),
    "tokenizers": ("tokenizers.txt",),
    "sounddevice": ("portaudio.txt",),
    "webrtcvad-wheels": ("webrtc.txt",),
    "pyside6-essentials": ("LGPL-3.0.txt", "GPL-3.0.txt"),
    "shiboken6": ("LGPL-3.0.txt", "GPL-3.0.txt"),
}


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def download(url: str, checksum: str) -> bytes:
    cached = DIST / "cache" / url.rsplit("/", 1)[1]
    if cached.is_file() and sha256(cached.read_bytes()) == checksum:
        return cached.read_bytes()
    print(f"downloading {url}", flush=True)
    with urllib.request.urlopen(url, timeout=120) as answer:
        data = answer.read()
    if sha256(data) != checksum:
        raise SystemExit(f"{cached.name} is not the file we expect: {sha256(data)}")
    cached.parent.mkdir(parents=True, exist_ok=True)
    cached.write_bytes(data)
    return data


def run(*command: object, **options: object) -> None:
    subprocess.run([str(c) for c in command], check=True, **options)  # type: ignore[call-overload]


def checkout(commit: str, to: Path) -> Path:
    """The committed packaging files."""
    archive = git("archive", "--format=tar", commit, "packaging/windows", "LICENSE")
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        tar.extractall(to, filter="data")
    return to / "packaging" / "windows"


def add_packages(source: Path, site: Path, work: Path, commit: str) -> None:
    wanted = [line for line in (source / "requirements.txt").read_text("ascii").splitlines()
              if line.split("==")[0] not in LEFT_OUT]
    listed = work / "requirements.txt"
    listed.write_text("\n".join(wanted) + "\n", "ascii")
    pip = [sys.executable, "-I", "-m", "pip", "install", "--quiet", "--disable-pip-version-check",
           "--no-compile", "--no-deps", "--target", site]
    # --no-deps: the list is already complete, and pip must not fetch what we leave out.
    run(*pip, "--require-hashes", "--only-binary", ":all:", "-r", listed)
    run(*pip, "--no-index", "--upgrade", build_wheel(work, commit))


def keep_only(folder: Path, kept: tuple[str, ...]) -> None:
    missing = [name for name in kept if not (folder / name).exists()]
    if missing:
        raise SystemExit(f"{folder.name} no longer has {missing}: look at what tandem loads")
    for path in sorted(folder.rglob("*"), reverse=True):
        name = path.relative_to(folder).as_posix()
        if path.is_dir():
            if not any(path.iterdir()):
                path.rmdir()
        elif not any(name == k or (k.endswith("/") and name.startswith(k)) for k in kept):
            path.unlink()


def prune(runtime: Path) -> None:
    """Take out what tandem can never load."""
    site = runtime / "Lib" / "site-packages"
    for name in VC_RUNTIME:
        shutil.copy2(site / "PySide6" / name, runtime / name)
    keep_only(site / "PySide6", PYSIDE_KEPT)
    keep_only(site / "shiboken6", SHIBOKEN_KEPT)
    for folder in ("bin", "Scripts"):  # command line shortcuts that point at the building PC
        shutil.rmtree(site / folder, ignore_errors=True)
    for path in sorted(site.rglob("*"), reverse=True):
        if path.is_dir() and path.name in ("tests", "__pycache__"):
            shutil.rmtree(path)
        elif path.is_file() and (
            path.suffix in (".pyi", ".lib", ".h", ".hpp", ".pxd", ".pyx")
            or (path.parent.suffix == ".dist-info"
                and path.name in ("RECORD", "INSTALLER", "REQUESTED", "direct_url.json"))):
            path.unlink()
    portaudio = site / "_sounddevice_data" / "portaudio-binaries"
    keep_only(portaudio, ("README.md", "libportaudio64bit.dll"))
    (site / "uiautomation" / "bin" / "UIAutomationClient_VC140_X86.dll").unlink()  # 32-bit
    # For NVIDIA cards only; the optional NVIDIA files bring their own.
    (site / "ctranslate2" / "cudnn64_9.dll").unlink()


def add_licences(source: Path, stage: Path) -> None:
    texts, out = source / "licences", stage / "licences"
    site = stage / "runtime" / "Lib" / "site-packages"
    rows = []
    for info in sorted(site.glob("*.dist-info")):
        meta = email.parser.Parser().parsestr((info / "METADATA").read_text("utf-8"))
        name = meta["Name"].lower().replace("_", "-")
        declared = (meta["License-Expression"] or (meta["License"] or "").split("\n")[0][:60]
                    or next((c.split(" :: ")[-1] for c in meta.get_all("Classifier", [])
                             if c.startswith("License ::")), ""))
        if name == "tandem":
            continue
        found = [p for p in info.rglob("*") if p.is_file()
                 and re.match(r"(licen[cs]e|copying|notice|authors)", p.name, re.IGNORECASE)
                 and p.name != "LicenseRef-Qt-Commercial.txt"]
        if name == "onnxruntime":
            found = [site / "onnxruntime" / n for n in ("LICENSE", "ThirdPartyNotices.txt")]
        found += [texts / n for n in TEXTS_FOR.get(name, ())]
        if not found:
            raise SystemExit(f"No licence text for {name}: add one to packaging/windows/licences")
        folder = out / name
        folder.mkdir(parents=True)
        for file in found:
            shutil.copyfile(file, folder / file.name)
        rows.append(f"  {name} {meta['Version']}  ({declared or 'see its folder'})")
    for name, file in (("python", stage / "runtime" / "LICENSE.txt"),
                       ("tandem", source.parents[1] / "LICENSE"),
                       ("ant", texts / "ant-third-party.txt")):
        (out / name).mkdir(parents=True, exist_ok=True)
        shutil.copyfile(file, out / name / file.name)
    (out / "README.txt").write_text(
        (source / "msi" / "LICENCES.txt").read_text("utf-8") + "\n".join(rows) + "\n",
        "utf-8", newline="\r\n")


def add_ant(stage: Path) -> None:
    with zipfile.ZipFile(io.BytesIO(download(ANT_URL, ANT_ZIP_SHA256))) as archive:
        program = archive.read("ant.exe")
        if sha256(program) != ANT_EXE_SHA256:
            raise SystemExit("ant.exe is not the file we expect")
        (stage / "tools").mkdir()
        (stage / "tools" / "ant.exe").write_bytes(program)
        (stage / "licences" / "ant").mkdir(parents=True, exist_ok=True)
        for name in ("LICENSE", "LICENSE-MIT"):
            (stage / "licences" / "ant" / name).write_bytes(archive.read(name))


def build_launcher(source: Path, stage: Path, work: Path, version: str, icon: Path) -> None:
    code = (source / "msi" / "launcher.cs").read_text("utf-8")
    (work / "launcher.cs").write_text(code.replace("{UPGRADE_CODE}", UPGRADE_CODE), "utf-8")
    details = {"Title": "tandem", "Product": "tandem", "Company": PUBLISHER,
               "Copyright": PUBLISHER, "Description": "tandem", "Version": f"{version}.0",
               "FileVersion": f"{version}.0", "InformationalVersion": version}
    (work / "details.cs").write_text("using System.Reflection;\n" + "".join(
        f'[assembly: Assembly{key}("{value}")]\n' for key, value in details.items()), "utf-8")
    run(CSC, "/nologo", "/target:winexe", "/platform:x64", "/optimize+", "/utf8output",
        "/codepage:65001", f"/out:{stage / 'tandem.exe'}", f"/win32icon:{icon}",
        f"/win32manifest:{source / 'msi' / 'launcher.manifest'}",
        "/reference:System.Windows.Forms.dll", "/reference:System.Drawing.dll",
        work / "launcher.cs", work / "details.cs")


def files_of(folder: Path) -> list[str]:
    return sorted((p.relative_to(folder).as_posix() for p in folder.rglob("*") if p.is_file()),
                  key=str.lower)


def write_file_list(stage: Path) -> None:
    """What tandem.exe checks before it starts anything."""
    lines = []
    for name in files_of(stage):
        # Qt is LGPL: people may put their own build of it in place, so only its presence counts.
        swappable = re.search(r"/(PySide6|shiboken6)/.*\.(dll|pyd)$", name)
        size = "*" if swappable else str((stage / name).stat().st_size)
        lines.append(f"{size}\t{name}".replace("/", "\\"))
    (stage / "files.txt").write_text("\n".join(lines) + "\n", "utf-8", newline="\r\n")


def pack_anthropic(runtime: Path) -> None:
    """The compiled files of Anthropic's library in one archive that Python loads them from.
    There are 3,700, and Windows checks each file it hasn't seen before: loading them one by
    one made the first start slow. (Their names also passed 260 characters for some people.)"""
    folder = runtime / "Lib" / "site-packages" / "anthropic"
    with zipfile.ZipFile(runtime / ANTHROPIC_ZIP, "w", zipfile.ZIP_STORED) as archive:
        for path in [folder, *sorted(folder.rglob("*"))]:
            name = path.relative_to(folder.parent).as_posix()
            stamp = (2026, 1, 1, 0, 0, 0)  # the same commit gives the same archive
            if path.is_dir():  # Python 3.13 finds a folder without __init__ only if it is listed
                archive.writestr(zipfile.ZipInfo(f"{name}/", stamp), b"")
            elif path.suffix != ".py":
                archive.writestr(zipfile.ZipInfo(name, stamp), path.read_bytes())
    shutil.rmtree(folder)


def stage_app(source: Path, work: Path, commit: str, version: str) -> tuple[Path, Path]:
    """The folder as it will be installed, and the icon."""
    stage = work / "stage"
    runtime = stage / "runtime"
    with zipfile.ZipFile(io.BytesIO(download(PYTHON_URL, PYTHON_SHA256))) as archive:
        archive.extractall(runtime)
    # With this file Python looks nowhere else: no other packages, settings or PYTHON... variables.
    (runtime / "python313._pth").write_text(
        f"python313.zip\n{ANTHROPIC_ZIP}\n.\nLib\\site-packages\n", "ascii")
    site = runtime / "Lib" / "site-packages"
    add_packages(source, site, work, commit)
    prune(runtime)
    (site / "av").mkdir()
    shutil.copyfile(source / "msi" / "av_stub.py", site / "av" / "__init__.py")
    shutil.copyfile(source / "msi" / "tandem_start.py", site / "tandem_start.py")
    # comtypes keeps the code it generates here, if the folder is there.
    (site / "comtypes" / "gen").mkdir(exist_ok=True)
    (site / "comtypes" / "gen" / "__init__.py").write_text("# comtypes.gen\n", "ascii")
    add_ant(stage)
    add_licences(source, stage)
    # Compiled here, with made-up paths, so that nothing is written after installing and no
    # folder of this PC ends up inside.
    python = runtime / "python.exe"
    compile_all = [python, "-I", "-m", "compileall", "-q", "-j", "2", "--invalidation-mode",
                   "unchecked-hash", "-s", stage, "-p", "tandem-app"]
    run(*compile_all, "-b", site / "anthropic")
    pack_anthropic(runtime)
    run(*compile_all, site)
    icon = work / "tandem.ico"
    run(python, "-I", "-B", source / "msi" / "make_icon.py", icon)
    build_launcher(source, stage, work, version, icon)
    write_file_list(stage)
    return stage, icon


def build_msi(source: Path, stage: Path, icon: Path, work: Path, version: str) -> Path:
    tool = source / "msi"
    run("dotnet", "tool", "restore", cwd=tool)
    msi = work / f"tandem-{version}-windows-x64.msi"
    run("dotnet", "wix", "build", tool / "tandem.wxs", "-arch", "x64", "-pdbtype", "none",
        "-d", f"Version={version}", "-d", f"UpgradeCode={UPGRADE_CODE}",
        "-d", f"Stage={stage}", "-d", f"Icon={icon}", "-intermediatefolder", work / "obj",
        "-o", msi, cwd=tool)
    return msi


def unpack(msi: Path, to: Path) -> Path:
    """What the .msi would put on a PC, without installing it. Returns tandem's folder."""
    log = to.parent / "unpack.log"
    for _ in range(60):
        done = subprocess.run(f'msiexec.exe /a "{msi}" /qn TARGETDIR="{to}" /l*v "{log}"',
                              check=False)
        if done.returncode != 1618:  # Windows does one installation at a time
            break
        time.sleep(5)
    found = list(to.rglob("tandem.exe"))
    if done.returncode or len(found) != 1:
        said = log.read_text("utf-16", errors="replace") if log.is_file() else ""
        why = [line for line in said.splitlines()
               if re.search(r"Error \d{4}|return value 3|^Info \d{4}", line)]
        raise SystemExit("\n".join(
            [*why[:8], f"msiexec could not unpack the .msi (code {done.returncode})"]))
    return found[0].parent


def readable(code: Any) -> str:
    """Every name and text in compiled Python. The instructions between them look like an email
    address now and then."""
    if hasattr(code, "co_consts"):
        return readable((code.co_filename, code.co_names, code.co_varnames, code.co_consts))
    if isinstance(code, tuple | frozenset):
        return "\n".join(map(readable, code))
    return code.decode("utf-8", "replace") if isinstance(code, bytes) else str(code)


def scan(app: Path, msi: Path, work: Path, words: dict[str, str], ci: bool) -> list[str]:
    """What must not be published, looked for in every file, the .pyc files and the .msi itself.

    Other people's files come unchanged from checksummed downloads and may name whom they like,
    so there only traces of the building PC are looked for. What we wrote or built gets all."""
    builder = {
        "build folder": re.escape(str(work)),
        "repository folder": re.escape(str(REPO)),
    }
    if not ci:  # a build server's own name is all over other people's compiled files
        builder |= {"home folder": re.escape(str(Path.home())),
                    "user name": re.escape(getpass.getuser())}
    ours = builder | words | {
        "user name": re.escape(getpass.getuser()),
        "home path": r"[a-z]:[\\/]+users[\\/]",
        "API key": r"sk-ant-[a-z0-9_\-]{8,}",
        "email address": r"[a-z0-9._%+\-]+@[a-z0-9\-]+(\.[a-z0-9\-]+)*\.[a-z]{2,}",
    }
    compiled = {k: re.compile(v, re.IGNORECASE) for k, v in ours.items()}
    names = files_of(app)
    own = {n for n in names if re.search(
        r"(^|/)(tandem\.exe|tandem_start[^/]*|licences/README\.txt)$"
        r"|site-packages/(tandem|tandem-[^/]*|av)/", n)}
    # The .msi and files.txt list every file: other people's file names are no finding there.
    theirs = sorted({part for n in set(names) - own for part in n.split("/")
                     if any(compiled[w].search(part) for w in words)}, key=len, reverse=True)
    found = []
    # The .msi as published, not the copy msiexec unpacked: that one gets this user's name in it.
    # Its database is readable as it is; the files in it are compressed, and checked unpacked.
    for name, path in [*((n, app / n) for n in names), (msi.name, msi)]:
        listing = path == msi or name == "files.txt"
        body = path.read_bytes()
        texts = [name, body.decode("utf-8", errors="replace"),
                 body.decode("utf-16-le", errors="replace"),
                 body[1:].decode("utf-16-le", errors="replace")]
        if listing:
            for part in theirs:
                texts = [t.replace(part, " ") for t in texts]
        for label, pattern in compiled.items():
            if name not in own and not listing and label not in builder:
                continue
            if path == msi and label == "email address":
                continue  # compressed bytes look like one now and then
            looked = texts
            if label == "email address" and name in own and name.endswith(".pyc"):
                looked = [name, readable(marshal.loads(body[16:]))]
            if any(pattern.search(t) for t in looked):
                found.append(f"{name}: {label}")
    return found


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("commit", nargs="?", default="HEAD")
    ap.add_argument("--version", help="of the .msi, instead of the one in pyproject.toml")
    ap.add_argument("--private-words", type=Path, default=PRIVATE_WORDS)
    ap.add_argument("--no-private-words", action="store_true",
                    help="for a build server, which has no list: say so out loud")
    ap.add_argument("--out", type=Path, default=DIST)
    args = ap.parse_args()
    if sys.version_info[:2] != (3, 13) or sys.maxsize < 2**32:
        raise SystemExit("Build with 64-bit Python 3.13: the packages are chosen by it.")
    if args.no_private_words:
        words = {}
        print("NOT CHECKING for private words (--no-private-words). Don't publish this build "
              "from a PC that has private things on it.", flush=True)
    else:
        words = private_words(args.private_words)

    commit = git("rev-parse", "--verify", f"{args.commit}^{{commit}}").decode().strip()
    project = tomllib.loads(git("show", f"{commit}:pyproject.toml").decode("utf-8"))["project"]
    version = args.version or project["version"]
    if not re.fullmatch(r"\d+\.\d+\.\d+", version):
        raise SystemExit(f"An .msi version is three numbers, not {version!r}")
    check_locked(project, *(git("show", f"{commit}:packaging/windows/{name}").decode("ascii")
                            for name in ("requirements.txt", "requirements-gpu.txt")))
    name = f"tandem-{version}-windows-x64.msi"
    for stale in (args.out / name, args.out / "msi.json"):
        stale.unlink(missing_ok=True)  # a failed build must not leave one that looks like this

    with tempfile.TemporaryDirectory(prefix="tm-", ignore_cleanup_errors=True) as tmp:
        work = Path(tmp).resolve()
        source = checkout(commit, work / "commit")
        stage, icon = stage_app(source, work, commit, version)
        msi = build_msi(source, stage, icon, work, version)
        image = work / "i"  # short: an .msi can't write paths over 260 characters
        app = unpack(msi, image)
        if files_of(app) != files_of(stage):
            raise SystemExit("The .msi does not hold the files that were put in.")
        if problems := scan(app, msi, work, words, args.no_private_words):
            print("Not written. These must not be published:", *problems, sep="\n  ")
            return 1
        data = msi.read_bytes()
        files = files_of(stage)
        longest = max(map(len, files))
        if longest > MAX_PATH_IN_APP:
            raise SystemExit(f"A file's path is {longest} characters: too long for some PCs")
        installed = sum((stage / f).stat().st_size for f in files)
        args.out.mkdir(parents=True, exist_ok=True)
        (args.out / name).write_bytes(data)
    info = {"name": "tandem", "version": version, "file": name, "size_bytes": len(data),
            "sha256": sha256(data), "installed_bytes": installed, "files": len(files),
            "commit": commit, "signed": False}
    (args.out / "msi.json").write_text(json.dumps(info, indent=2) + "\n", "utf-8")
    (args.out / "msi-files.txt").write_text("\n".join(files) + "\n", "utf-8")
    print(json.dumps(info, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
