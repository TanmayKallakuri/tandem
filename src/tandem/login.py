"""Logging in to Claude in the browser, so that nobody has to copy an API key.

Anthropic's own command-line tool, ``ant``, does the logging in: it names a page on
platform.claude.com, waits for the browser to come back and writes the tokens to a file.
tandem only starts it, opens that page and hands the file to the Anthropic SDK, which renews
the token by itself. No password or code ever passes through tandem.

The account is a Claude Console account, which pays for what it uses. It is not a Claude
plan: Anthropic doesn't let apps made for others offer that login.

The login has a folder of its own. In ant's usual folder, Claude Code and everything else
that uses the SDK would find it too and could start billing that account.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import logging
import os
import platform
import re
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any

from .config import data_dir
from .names import MAC, pick

log = logging.getLogger(__name__)

ANT_VERSION = "2.23.0"
ANT_URL = ("https://github.com/anthropics/anthropic-cli/releases/download/"
           f"v{ANT_VERSION}/ant_{ANT_VERSION}_windows_amd64.zip")
ANT_ZIP_SHA256 = "f7939f540bcba336a404c1655629ace58bc4e4ac555174d5bbc7435ff815f014"
ANT_EXE_SHA256 = "bc8f6ce96d9bdd42f41c743d38b564bb20c772a73dc473e0f84649855317105f"
MAX_DOWNLOAD = 40_000_000
_EXE = pick(".exe", "")
# The same release for a Mac, by the processor tandem runs on. The hashes of the zips are
# those in the release's ant_<version>_checksums.txt.
if MAC:
    _arch, ANT_ZIP_SHA256, ANT_EXE_SHA256 = {
        "arm64": ("arm64",
                  "fe9359bdb60c0e3c5cfa8c26dc868be9e1e5aca08b2c89dd3f0e0374239563e3",
                  "dbd38c1b3025f526faad9dc7f93f70453ecc1813175ffb7488a215a762c1699c"),
        "x86_64": ("amd64",
                   "bdb2a8a8f0645a7de080f7f9b57779052a94b6cab2d19b20127969f8aead756e",
                   "52b29f26ad91f1d613213c8740e8ecb9cbbdacba45a81ec33e35d9f093de69b6"),
    }[platform.machine()]
    ANT_URL = ANT_URL.replace("windows_amd64", f"macos_{_arch}")

PROFILE = "tandem"
API_URL = "https://api.anthropic.com"
LOGIN_PAGE = "https://platform.claude.com/oauth/"  # the only page tandem opens for this
WAIT_MINUTES = 5
LOGOUT_TIMEOUT_S = 20.0
MOVE_TRIES = 20
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


# ============================================================================ the stored login


def login_dir() -> Path:
    return data_dir() / "login"


def _config_file(folder: Path | None = None) -> Path:
    return (folder or login_dir()) / "configs" / f"{PROFILE}.json"


def _tokens_file(folder: Path | None = None) -> Path:
    return (folder or login_dir()) / "credentials" / f"{PROFILE}.json"


@dataclass(frozen=True)
class Login:
    """The login on this PC. Two are equal if nobody logged in again in between."""

    stamp: int

    def client_options(self) -> dict[str, Any]:
        """What the Anthropic client needs to use it. Raises CredentialsError."""
        try:
            config = json.loads(_config_file().read_text(encoding="utf-8"))
            config["authentication"] = {**config["authentication"],
                                        "credentials_path": str(_tokens_file())}
            config.pop("base_url", None)
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            import anthropic  # see sdk.py

            raise anthropic.CredentialsError(
                f"tandem's login can't be read ({type(exc).__name__})") from None
        # Spelled out, or ANTHROPIC_BASE_URL would decide who gets the token.
        return {"config": config, "base_url": API_URL}


def _private(path: Path, mode: int = 0o700) -> None:
    """On a Mac, for this user only. Windows' own rules for the user's folder do that."""
    if MAC:
        path.chmod(mode)


def saved_login() -> Login | None:
    try:
        return Login(_config_file().stat().st_mtime_ns) if _tokens_file().is_file() else None
    except OSError:
        return None


# ============================================================================ Anthropic's tool


def _sha256(path: Path) -> str:
    try:
        with path.open("rb") as fh:
            return hashlib.file_digest(fh, "sha256").hexdigest()
    except OSError:
        return ""


def find_ant() -> Path | None:
    """The copy the installer brought, or the one tandem downloaded. Checked every time: it
    lies where any program of this user could have replaced it."""
    installed = Path(sys.executable).parent.parent / "tools" / "ant.exe"
    downloaded = data_dir() / "tools" / f"ant-{ANT_VERSION}{_EXE}"
    for exe in (installed, downloaded):
        if _sha256(exe) == ANT_EXE_SHA256:
            return exe
    return None


def _trust() -> ssl.SSLContext | None:
    """A packaged Python on a Mac finds no certificates of its own, so ask macOS, which also
    knows those a company or a virus scanner added."""
    if not MAC:
        return None
    import truststore  # comes with the Anthropic SDK

    return truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)


def _fetch(url: str) -> bytes:
    with urllib.request.urlopen(url, timeout=30, context=_trust()) as response:
        data: bytes = response.read(MAX_DOWNLOAD + 1)
    return data


def get_ant(fetch: Callable[[str], bytes] = _fetch) -> Path:
    """``find_ant``, or download it. Raises OSError, or ValueError if it isn't the file we
    know."""
    if (found := find_ant()) is not None:
        return found
    archive = fetch(ANT_URL)
    if hashlib.sha256(archive).hexdigest() != ANT_ZIP_SHA256:
        raise ValueError("the downloaded login tool isn't the expected file")
    with zipfile.ZipFile(io.BytesIO(archive)) as packed:
        program = packed.read(f"ant{_EXE}")
    if hashlib.sha256(program).hexdigest() != ANT_EXE_SHA256:
        raise ValueError("the unpacked login tool isn't the expected file")
    target = data_dir() / "tools" / f"ant-{ANT_VERSION}{_EXE}"
    target.parent.mkdir(parents=True, exist_ok=True)
    _private(target.parent)
    fd, tmp = tempfile.mkstemp(dir=target.parent, prefix="ant-", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(program)
        _private(Path(tmp))  # and runnable
        os.replace(tmp, target)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    return target


def _ant_env(folder: Path) -> dict[str, str]:
    """No ANTHROPIC_* variable of theirs may choose another page, account or folder."""
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("ANTHROPIC_")}
    env["ANTHROPIC_CONFIG_DIR"] = str(folder)
    return env


# The tool never works in the login's own folder but in one beside the files, so that a login
# is there all at once or not at all, and is gone the moment somebody logs out.


def _side_folder(prefix: str) -> Path:
    login_dir().mkdir(parents=True, exist_ok=True)
    _private(login_dir())  # everything of the login is below it
    return Path(tempfile.mkdtemp(dir=login_dir(), prefix=prefix))


def _move(source: Path, target: Path) -> None:
    """Raises OSError if something keeps the file open for longer than a moment."""
    target.parent.mkdir(parents=True, exist_ok=True)
    for _ in range(MOVE_TRIES - 1):
        try:
            os.replace(source, target)
            return
        except FileNotFoundError:
            raise
        except OSError:
            time.sleep(0.05)
    os.replace(source, target)


def _keep(folder: Path) -> None:
    """Make the login in ``folder`` tandem's own. Raises OSError, or ValueError, KeyError or
    TypeError if it isn't one."""
    config = json.loads(_config_file(folder).read_text(encoding="utf-8"))
    config["authentication"].pop("credentials_path", None)  # it would name the side folder
    config.pop("base_url", None)
    _config_file(folder).write_text(json.dumps(config), encoding="utf-8")
    _move(_tokens_file(folder), _tokens_file())
    _move(_config_file(folder), _config_file())
    _private(_tokens_file(), 0o600)


def _discard(folder: Path, run: Callable[..., Any]) -> bool:
    """Cancel the login in ``folder``, if there is one, at Anthropic, and delete it here. False
    if Anthropic wasn't told."""
    cancelled = True
    if _tokens_file(folder).exists():
        cancelled = False
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            if (ant := find_ant()) is not None:
                done = run([str(ant), "auth", "logout", "--profile", PROFILE],
                           stdin=subprocess.DEVNULL, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=LOGOUT_TIMEOUT_S,
                           env=_ant_env(folder), cwd=tempfile.gettempdir(),
                           creationflags=_NO_WINDOW)
                # Offline it still ends with 0 and only says so.
                cancelled = done.returncode == 0 and "could not revoke" not in done.stderr
        if not cancelled:
            log.warning("a login was only deleted here, not cancelled at Anthropic")
    shutil.rmtree(folder, ignore_errors=True)
    return cancelled


# ============================================================================ logging in and out


class LoginResult(Enum):
    OK = "ok"
    CANCELLED = "cancelled"
    TIMED_OUT = "timed_out"
    OFFLINE = "offline"  # the login tool couldn't be downloaded
    FAILED = "failed"


class LogoutResult(Enum):
    DONE = "done"
    ONLY_HERE = "only_here"  # deleted on this PC, but Anthropic couldn't be told
    STILL_THERE = "still_there"  # the file couldn't be deleted


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port: int = s.getsockname()[1]
        return port


def _open_page(url: str) -> None:
    """Raises OSError if nothing opens it."""
    if not MAC:
        os.startfile(url)  # type: ignore[attr-defined,unused-ignore]
        return
    try:
        subprocess.run(["/usr/bin/open", url], check=True, capture_output=True, timeout=20)
    except subprocess.SubprocessError as exc:
        raise OSError("the page didn't open") from exc


class BrowserLogin:
    """One attempt. ``run`` blocks until it is over; ``cancel`` ends it from any thread."""

    def __init__(self, *, get_tool: Callable[[], Path] = get_ant,
                 open_page: Callable[[str], None] = _open_page,
                 popen: Callable[..., Any] = subprocess.Popen,
                 run: Callable[..., Any] = subprocess.run) -> None:
        self._get_tool = get_tool
        self._open_page = open_page
        self._popen = popen
        self._run_tool = run
        self._lock = threading.Lock()
        self._process: Any = None
        self._cancelled = False
        self._kept = False
        self.page = ""  # the login page's address, as soon as it is known

    def run(self) -> LoginResult:
        try:
            ant = self._get_tool()
        except OSError as exc:
            log.warning("couldn't download the login tool: %s", type(exc).__name__)
            return LoginResult.CANCELLED if self._cancelled else LoginResult.OFFLINE
        except Exception as exc:
            log.warning("the login tool can't be used: %s", exc)
            return LoginResult.FAILED
        try:
            folder = _side_folder("new-")
        except OSError as exc:
            log.warning("no place for the login: %s", type(exc).__name__)
            return LoginResult.FAILED
        try:
            return self._attempt(ant, folder)
        finally:
            _discard(folder, self._run_tool)

    def _attempt(self, ant: Path, folder: Path) -> LoginResult:
        # --no-browser: tandem opens the page, so it can show the link if no browser comes up.
        command = [str(ant), "auth", "login", "--profile", PROFILE, "--no-browser",
                   "--callback-port", str(_free_port()), "--timeout", f"{WAIT_MINUTES}m"]
        with self._lock:
            if self._cancelled:
                return LoginResult.CANCELLED
            try:
                self._process = self._popen(
                    command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
                    env=_ant_env(folder), cwd=tempfile.gettempdir(), creationflags=_NO_WINDOW)
            except OSError as exc:
                log.warning("the login tool didn't start: %s", type(exc).__name__)
                return LoginResult.FAILED
        timed_out = False
        for line in self._process.stderr:  # never logged: it names the person's account
            timed_out = timed_out or "timed out" in line
            found = re.search(r"https://\S+", line)
            if found and not self.page and found[0].startswith(LOGIN_PAGE):
                self.page = found[0]
                try:
                    self._open_page(self.page)
                except OSError:
                    log.warning("no browser opened for the login page")
        code = self._process.wait()
        with self._lock:
            if self._cancelled:
                return LoginResult.CANCELLED
            if code == 0:
                try:
                    _keep(folder)
                    self._kept = True
                    return LoginResult.OK
                except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
                    log.warning("the login couldn't be stored: %s", type(exc).__name__)
        log.warning("logging in ended with code %s", code)
        return LoginResult.TIMED_OUT if timed_out else LoginResult.FAILED

    def cancel(self) -> bool:
        """True: too late, tandem is logged in. Otherwise this attempt never will be."""
        with self._lock:
            self._cancelled = True
            if self._process is not None and self._process.poll() is None:
                self._process.kill()
            return self._kept


def log_out(run: Callable[..., Any] = subprocess.run) -> LogoutResult:
    """Forget the login at once, then cancel it at Anthropic if that works."""
    if not login_dir().is_dir():
        return LogoutResult.DONE
    try:
        old = _side_folder("old-")
        for path, target in ((_tokens_file(), _tokens_file(old)),
                             (_config_file(), _config_file(old))):
            with contextlib.suppress(FileNotFoundError):
                _move(path, target)
    except OSError as exc:
        log.warning("the login can't be deleted: %s", type(exc).__name__)
    # Also what an earlier attempt left behind if tandem was stopped in the middle of it.
    told = [_discard(folder, run) for folder in (*login_dir().glob("old-*"),
                                                 *login_dir().glob("new-*"))]
    if _tokens_file().exists():
        return LogoutResult.STILL_THERE
    return LogoutResult.DONE if all(told) else LogoutResult.ONLY_HERE
