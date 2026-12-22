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
import re
import socket
import subprocess
import sys
import tempfile
import threading
import urllib.request
import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any

import anthropic

from .config import data_dir

log = logging.getLogger(__name__)

ANT_VERSION = "2.23.0"
ANT_URL = ("https://github.com/anthropics/anthropic-cli/releases/download/"
           f"v{ANT_VERSION}/ant_{ANT_VERSION}_windows_amd64.zip")
ANT_ZIP_SHA256 = "f7939f540bcba336a404c1655629ace58bc4e4ac555174d5bbc7435ff815f014"
ANT_EXE_SHA256 = "bc8f6ce96d9bdd42f41c743d38b564bb20c772a73dc473e0f84649855317105f"
MAX_DOWNLOAD = 40_000_000

PROFILE = "tandem"
API_URL = "https://api.anthropic.com"
LOGIN_PAGE = "https://platform.claude.com/oauth/"  # the only page tandem opens for this
WAIT_MINUTES = 5
LOGOUT_TIMEOUT_S = 20.0
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


# ============================================================================ the stored login


def login_dir() -> Path:
    return data_dir() / "login"


def _config_file() -> Path:
    return login_dir() / "configs" / f"{PROFILE}.json"


def _tokens_file() -> Path:
    return login_dir() / "credentials" / f"{PROFILE}.json"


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
            raise anthropic.CredentialsError(
                f"tandem's login can't be read ({type(exc).__name__})") from None
        # Spelled out, or ANTHROPIC_BASE_URL would decide who gets the token.
        return {"config": config, "base_url": API_URL}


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
    downloaded = data_dir() / "tools" / f"ant-{ANT_VERSION}.exe"
    for exe in (installed, downloaded):
        if _sha256(exe) == ANT_EXE_SHA256:
            return exe
    return None


def _fetch(url: str) -> bytes:
    with urllib.request.urlopen(url, timeout=30) as response:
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
        program = packed.read("ant.exe")
    if hashlib.sha256(program).hexdigest() != ANT_EXE_SHA256:
        raise ValueError("the unpacked login tool isn't the expected file")
    target = data_dir() / "tools" / f"ant-{ANT_VERSION}.exe"
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=target.parent, prefix="ant-", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(program)
        os.replace(tmp, target)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    return target


def _ant_env() -> dict[str, str]:
    """No ANTHROPIC_* variable of theirs may choose another page, account or folder."""
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("ANTHROPIC_")}
    env["ANTHROPIC_CONFIG_DIR"] = str(login_dir())
    return env


# ============================================================================ logging in and out


class LoginResult(Enum):
    OK = "ok"
    CANCELLED = "cancelled"
    TIMED_OUT = "timed_out"
    OFFLINE = "offline"  # the login tool couldn't be downloaded
    FAILED = "failed"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port: int = s.getsockname()[1]
        return port


def _open_page(url: str) -> None:
    os.startfile(url)


class BrowserLogin:
    """One attempt. ``run`` blocks until it is over; ``cancel`` ends it from any thread."""

    def __init__(self, *, get_tool: Callable[[], Path] = get_ant,
                 open_page: Callable[[str], None] = _open_page,
                 popen: Callable[..., Any] = subprocess.Popen) -> None:
        self._get_tool = get_tool
        self._open_page = open_page
        self._popen = popen
        self._lock = threading.Lock()
        self._process: Any = None
        self._cancelled = False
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
                    env=_ant_env(), cwd=tempfile.gettempdir(), creationflags=_NO_WINDOW)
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
        if self._cancelled:
            return LoginResult.CANCELLED
        if code == 0 and saved_login() is not None:
            with contextlib.suppress(OSError):
                os.utime(_config_file())  # a new Login, also when the account is the same
            return LoginResult.OK
        log.warning("logging in ended with code %s", code)
        return LoginResult.TIMED_OUT if timed_out else LoginResult.FAILED

    def cancel(self) -> None:
        with self._lock:
            self._cancelled = True
            if self._process is not None and self._process.poll() is None:
                self._process.kill()


def log_out(run: Callable[..., Any] = subprocess.run) -> bool:
    """Cancel the login at Anthropic if that works, and delete it here in any case. False if
    it couldn't be deleted."""
    if saved_login() is not None:
        try:
            ant = find_ant()
            done = ant is not None and run(
                [str(ant), "auth", "logout", "--profile", PROFILE], stdin=subprocess.DEVNULL,
                capture_output=True, timeout=LOGOUT_TIMEOUT_S, env=_ant_env(),
                cwd=tempfile.gettempdir(), creationflags=_NO_WINDOW).returncode == 0
        except (OSError, subprocess.SubprocessError):
            done = False
        if not done:
            log.warning("the login was only deleted here, not cancelled at Anthropic")
    # Tokens first: they are what matters if something is in the way.
    for path in (_tokens_file(), _config_file(), login_dir() / "active_config"):
        with contextlib.suppress(OSError):
            path.unlink(missing_ok=True)
    return not _tokens_file().exists()
