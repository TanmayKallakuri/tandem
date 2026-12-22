"""Try the installer in awkward situations, with a tiny stand-in for the app.

    py -3.13 check_installer.py

Everything happens in a throw-away folder, with a Start menu, settings folder and saved key of its
own. check_package.ps1 is the one that tests the real package. Takes about a minute.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
POWERSHELL = r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"
KEY = f"tandem-check/{os.getpid()}"


def fake_wheel(folder: Path, version: str) -> None:
    for old in folder.glob("tandem-*.whl"):
        old.unlink()
    info = f"tandem-{version}.dist-info"
    with zipfile.ZipFile(folder / f"tandem-{version}-py3-none-any.whl", "w") as z:
        z.writestr("tandem/__init__.py", "")
        z.writestr("tandem/app.py", "")
        z.writestr(f"{info}/METADATA", f"Metadata-Version: 2.1\nName: tandem\nVersion: {version}\n")
        z.writestr(
            f"{info}/WHEEL", "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n"
        )
        z.writestr(f"{info}/RECORD", "")


def powershell(code: str) -> str:
    return subprocess.run(
        [POWERSHELL, "-NoProfile", "-Command", code], capture_output=True, text=True
    ).stdout.strip()


def shortcut(path: Path, target: str = "", arguments: str = "") -> str:
    """The arguments of a shortcut, after making it if ``target`` is given."""
    name = str(path).replace("'", "''")
    made = f"$s.TargetPath = '{target}'; $s.Arguments = '{arguments}'; $s.Save();" if target else ""
    return powershell(
        f"$s = (New-Object -ComObject WScript.Shell).CreateShortcut('{name}'); {made} "
        "$s.Arguments + '|' + $s.WorkingDirectory"
    )


class Locked:
    """Open a file the way a running program does: others may read it (or not even that)."""

    def __init__(self, path: Path, share_read: bool = False) -> None:
        import ctypes

        self._k32 = ctypes.WinDLL("kernel32")
        self._k32.CreateFileW.restype = ctypes.c_void_p
        self._k32.CloseHandle.argtypes = [ctypes.c_void_p]
        self._handle = self._k32.CreateFileW(
            str(path), 0x80000000, 1 if share_read else 0, None, 3, 0, None
        )
        assert self._handle != ctypes.c_void_p(-1).value, path

    def __enter__(self) -> None: ...

    def __exit__(self, *_: object) -> None:
        self._k32.CloseHandle(self._handle)


def main() -> None:
    tmp = tempfile.TemporaryDirectory(prefix="tandem check [1] & b's ")
    with tmp as name:
        base = Path(name)
        zipped, menu = base / "Downloads", base / "menu"
        env = {
            **os.environ,
            "APPDATA": str(base / "roaming"),
            "LOCALAPPDATA": str(base / "local"),
            "TANDEM_SETUP_NOPAUSE": "1",
            "PIP_NO_INDEX": "1",
        }
        for folder in (
            zipped,
            menu,
            Path(env["APPDATA"]) / "tandem",
            Path(env["LOCALAPPDATA"]) / "tandem",
        ):
            folder.mkdir(parents=True)
        for script in (
            "install.ps1",
            "uninstall.ps1",
            "Install tandem.cmd",
            "Uninstall tandem.cmd",
        ):
            (zipped / script).write_bytes((HERE / script).read_bytes())
        for listed in ("requirements.txt", "requirements-gpu.txt"):
            (zipped / listed).write_text("")  # the stand-in needs nothing
        programs = Path(env["LOCALAPPDATA"]) / "Programs/tandem"

        def run(script: str, answers: str, *extra: str) -> tuple[int, str]:
            line = subprocess.list2cmdline(
                [str(zipped / script), "-StartMenuDir", str(menu), *extra]
            )
            done = subprocess.run(
                f'cmd.exe /d /s /c "{line}"',
                cwd=zipped,
                env=env,
                input=answers,
                capture_output=True,
                text=True,
                errors="replace",
                timeout=120,
            )
            return done.returncode, done.stdout + done.stderr

        def check(ok: object, what: str, out: str = "") -> None:
            print("ok:" if ok else "FAILED:", what, flush=True)
            if not ok:
                print(out)
                sys.exit(1)

        def installed() -> list[str]:
            return sorted(p.name for p in programs.iterdir()) if programs.exists() else []

        # Python files next to the download, and somebody else's shortcut with our name.
        ran = base / "ran.txt"
        for module in ("platform", "venv", "pip", "tandem", "sysconfig", "site"):
            (zipped / f"{module}.py").write_text(f"open({str(ran)!r}, 'a').write('{module} ')\n")
        shortcut(menu / "tandem.lnk", r"C:\Windows\notepad.exe", "theirs")
        fake_wheel(zipped, "1.0")
        mine = env.get("PROCESSOR_ARCHITECTURE", "AMD64")
        env["PROCESSOR_ARCHITECTURE"] = "ARM64"
        code, out = run("Install tandem.cmd", "n\n", "-HasNvidia", "no")
        check(code != 0 and "ARM processor" in out and not programs.exists(), "ARM is refused", out)
        env["PROCESSOR_ARCHITECTURE"] = mine
        code, out = run("Install tandem.cmd", "n\n", "-HasNvidia", "no")
        check(code == 0 and "tandem 1.0 is installed" in out, "it installs", out)
        check(not ran.exists(), "files next to the download are not run")
        check(
            shortcut(menu / "tandem.lnk").startswith("theirs"), "another tandem.lnk is left alone"
        )
        link = menu / "tandem for Claude.lnk"
        check("app-1" in shortcut(link), "tandem gets a shortcut of its own")

        fake_wheel(zipped, "2.0")
        with Locked(programs / "installed.json", share_read=True):
            code, out = run("Install tandem.cmd", "n\n", "-HasNvidia", "no")
        check(
            code == 1 and "app-1" in shortcut(link) and installed() == ["app-1", "installed.json"],
            "after an update that failed, the old version still starts",
            out,
        )
        with Locked(programs / "app-1/pyvenv.cfg"):
            code, out = run("Install tandem.cmd", "n\n", "-HasNvidia", "no")
        check(
            code == 0 and "2.0 is installed" in out and "app-2" in shortcut(link),
            "an old file that is still open doesn't spoil an update",
            out,
        )
        code, out = run("Install tandem.cmd", "n\n", "-HasNvidia", "no")
        check(code == 0 and len(installed()) == 2, "the next update clears up what was left", out)
        (menu / "tandem.lnk").unlink()
        code, out = run("Install tandem.cmd", "n\n", "-HasNvidia", "no")
        check(
            code == 0 and "app-" in shortcut(menu / "tandem.lnk") and not link.exists(),
            "tandem takes its own name back once it is free, and leaves no dead shortcut",
            out,
        )
        shortcut(link, r"C:\Windows\notepad.exe", "theirs")

        log = Path(env["LOCALAPPDATA"]) / "tandem/logs/tandem.log"
        log.parent.mkdir()
        log.write_text("x")
        tokens = Path(env["LOCALAPPDATA"]) / "tandem/login/credentials/tandem.json"
        tokens.parent.mkdir(parents=True)
        tokens.write_text("x")
        others = Path(env["APPDATA"]) / "tandem/another program.db"
        for file in (others, *map(others.with_name, ("config.toml", "config-x1.tmp"))):
            file.write_text("x")
        subprocess.run(
            ["cmdkey", f"/generic:{KEY}", "/user:x", "/pass:not-a-real-key"],
            check=True,
            capture_output=True,
        )
        try:
            with Locked(log):
                code, out = run("Uninstall tandem.cmd", "y\ny\n", "-CredentialTarget", KEY)
            stored = (
                KEY in subprocess.run(["cmdkey", "/list"], capture_output=True, text=True).stdout
            )
        finally:
            subprocess.run(["cmdkey", f"/delete:{KEY}"], capture_output=True)
        check(
            not stored and "API key was deleted" in out,
            "the key is deleted even if a log is still open",
            out,
        )
        check(
            code == 1 and "could not be deleted" in out and log.exists(),
            "and it says which files are left",
            out,
        )
        check(not tokens.exists(), "the browser login is deleted", out)
        check(
            not installed() and not (menu / "tandem.lnk").exists(),
            "the program and its shortcut are gone",
            out,
        )
        check(shortcut(link).startswith("theirs"), "the other shortcut is still there")
        check([p.name for p in others.parent.iterdir()] == [others.name],
              "only tandem's own settings are deleted", out)
        code, out = run("Uninstall tandem.cmd", "y\ny\n", "-CredentialTarget", KEY)
        check(
            code == 0 and "not installed here" in out and not log.exists(),
            "a second time only finds the log",
            out,
        )
    print("ALL CHECKS PASSED")


if __name__ == "__main__":
    main()
