"""Build dist/tandem-<version>-windows.zip from a commit: py -3.13 build_package.py [commit]

Everything in it comes from the commit (default HEAD), so commit first.
"""

from __future__ import annotations

import getpass
import hashlib
import io
import json
import re
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import venv
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
DIST = HERE / "dist"
SHIPPED = ("Install tandem.cmd", "install.ps1", "Uninstall tandem.cmd", "uninstall.ps1",
           "README.txt", "requirements.txt", "requirements-gpu.txt")
PRIVATE_WORDS = HERE / "private-words.txt"  # one pattern a line, not in Git: it would tell


def git(*args: str) -> bytes:
    return subprocess.run(["git", "-C", str(REPO), *args], check=True, capture_output=True).stdout


def build_wheel(work: Path, commit: str) -> Path:
    # Only committed files get in: no caches, egg-info or half-finished edits.
    stage = work / "source"
    archive = git("archive", "--format=tar", commit, "pyproject.toml", "src", "README.md",
                  "LICENSE")
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        tar.extractall(stage, filter="data")
    for path in (stage / "src").rglob("*"):
        if path.is_file() and path.suffix != ".py":
            raise SystemExit(f"Unexpected non-Python file, decide whether to ship it: {path.name}")

    venv.create(work / "venv", with_pip=True)
    python = str(work / "venv" / "Scripts" / "python.exe")
    # The tools that make the wheel could change what is in it, so they are locked as well.
    subprocess.run([python, "-m", "pip", "install", "--quiet", "--disable-pip-version-check",
                    "--require-hashes", "--only-binary", ":all:", "-r",
                    str(HERE / "requirements-build.txt")], check=True)
    out = work / "wheel"
    subprocess.run([python, "-I", "-m", "build", "--no-isolation", "--wheel", "--outdir",
                    str(out), str(stage)], check=True, stdout=subprocess.DEVNULL)
    (wheel,) = out.glob("*.whl")
    return wheel


def members(data: bytes, prefix: str = ""):
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        for name in archive.namelist():
            body = archive.read(name)
            yield prefix + name, body
            if name.endswith(".whl"):
                yield from members(body, f"{prefix}{name}!")


def check_locked(project: dict, base: str, gpu: str) -> None:
    """The installer only takes what is in the two lists, so they must cover pyproject.toml."""
    for wanted, lines in ((project["dependencies"], base),
                          (project["optional-dependencies"]["gpu"], gpu)):
        locked = dict(line.split(" ")[0].split("==") for line in lines.splitlines())
        for need in wanted:
            need, _, marker = need.partition(";")
            if "darwin" in marker:  # the Mac's: packaging/mac/requirements.txt
                continue
            name, _, version = need.partition("==")
            name = re.split(r"[<>=~!\[; ]", name)[0].lower()
            if name not in locked or (version and locked[name] != version):
                raise SystemExit(f"{need} is not locked: run lock_requirements.py and commit")


def private_words(path: Path = PRIVATE_WORDS) -> dict[str, str]:
    if not path.is_file():
        raise SystemExit(f"{path.name} is missing: list what must never be published")
    words = filter(None, path.read_text("utf-8").splitlines())
    return {f"private word {n}": word for n, word in enumerate(words, 1)}


def scan(data: bytes) -> list[str]:
    patterns = {
        **private_words(),
        "user name": re.escape(getpass.getuser()),
        "home path": r"[a-z]:[\\/]+users[\\/]",
        "API key": r"sk-ant-[a-z0-9_\-]{8,}",
        "email address": r"[a-z0-9._%+\-]+@[a-z0-9\-]+(\.[a-z0-9\-]+)*\.[a-z]{2,}",
    }
    found = []
    for name, body in members(data):
        text = name + "\n" + body.decode("utf-8", errors="replace")
        if name.endswith(".whl"):
            text = name
        found += [f"{name}: {label}" for label, pattern in patterns.items()
                  if re.search(pattern, text, re.IGNORECASE)]
    return found


def main() -> int:
    ref = sys.argv[1] if len(sys.argv) > 1 else "HEAD"
    commit = git("rev-parse", "--verify", f"{ref}^{{commit}}").decode().strip()
    pyproject = git("show", f"{commit}:pyproject.toml").decode("utf-8")
    project = tomllib.loads(pyproject)["project"]
    version = project["version"]
    check_locked(project, *(git("show", f"{commit}:packaging/windows/{name}").decode("ascii")
                            for name in ("requirements.txt", "requirements-gpu.txt")))
    # A failed build must not leave an older package that looks like this one.
    for stale in (*DIST.glob("tandem-*-windows.zip"), *DIST.glob("package.json")):
        stale.unlink()
    with tempfile.TemporaryDirectory() as tmp:
        wheel = build_wheel(Path(tmp), commit)
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.write(wheel, wheel.name)
            for name in SHIPPED:
                text = git("show", f"{commit}:packaging/windows/{name}").decode("ascii")
                text = text.replace("\r\n", "\n").replace("{VERSION}", version)
                archive.writestr(name, text.replace("\n", "\r\n").encode("ascii"))
            archive.writestr("README.md", git("show", f"{commit}:README.md"))
            archive.writestr("LICENSE.txt", git("show", f"{commit}:LICENSE"))
    data = buffer.getvalue()

    if problems := scan(data):
        print("Not written. These must not be published:", *problems, sep="\n  ")
        return 1

    DIST.mkdir(exist_ok=True)
    target = DIST / f"tandem-{version}-windows.zip"
    target.write_bytes(data)
    digest = hashlib.sha256(data).hexdigest()
    info = {"name": "tandem", "version": version, "file": target.name,
            "size_bytes": len(data), "sha256": digest, "commit": commit}
    (DIST / "package.json").write_text(json.dumps(info, indent=2) + "\n", "utf-8")
    print("Contents:", *(name for name, _ in members(data)), sep="\n  ")
    print(f"\n{target.name}\nsize: {len(data)} bytes ({len(data) / 1024:.0f} KB)\nsha256: {digest}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
