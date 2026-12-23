"""First-run setup without the window: what this PC already has, and saving the answers.

The window (``ui/setup_window.py``) only draws and asks. Everything it learns or writes
comes through here, so it can be tested without a screen, a microphone or an account.

People log in to their Claude Console account in the browser (``tandem.login``) or paste an
API key. Only somebody who wrote ``backend = "cli"`` in their settings also sees their own
Claude Code sign-in here, and tandem only ever asks the CLI whether there is one.
"""

from __future__ import annotations

import contextlib
import importlib.util
import json
import logging
import os
import re
import shlex
import subprocess
import tempfile
import tomllib
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any

from . import sdk
from .config import ConfigError, config_dir, from_dict
from .login import saved_login
from .names import MAC, pick

log = logging.getLogger(__name__)

MARKER = "setup.json"
MARKER_VERSION = 1
AUTH_TIMEOUT_S = 20.0
KEY_PREFIX = "sk-ant-"
# These would answer for the environment instead of for the person's own sign-in; Brain
# blanks them for the same reason.
_NOT_THE_PLAN = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")
CLAUDE_EXE = pick("claude.exe", "claude")
# Where the Agent SDK looks when Claude Code isn't on PATH. On a Mac that is common: an app
# opened from the Finder doesn't get the terminal's PATH.
_INSTALLED = pick((".local/bin",), (".npm-global/bin", "/usr/local/bin", ".local/bin",
                                    "node_modules/.bin", ".yarn/bin", ".claude/local"))


# ============================================================================ done or not


def is_done() -> bool:
    return (config_dir() / MARKER).exists()


def mark_done() -> None:
    path = config_dir() / MARKER
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"version": MARKER_VERSION}) + "\n", encoding="utf-8")
    except OSError:  # not worth stopping anyone over: setup just shows again next time
        log.warning("could not record that setup is done", exc_info=True)


# ============================================================================ the plan


class PlanState(Enum):
    READY = "ready"  # signed in with a Claude plan
    OTHER = "other"  # Claude Code is signed in, but with something that isn't a plan
    SIGNED_OUT = "signed_out"
    MISSING = "missing"  # no Claude Code on this PC
    NO_SDK = "no_sdk"  # tandem was installed without what it takes to run Claude Code
    UNKNOWN = "unknown"  # it didn't answer


@dataclass(frozen=True)
class PlanStatus:
    state: PlanState
    plan: str = ""  # "Max", "Pro", ...; "" when not reported
    login_command: str = ""  # what to type to sign in, ready to paste into a terminal

    @property
    def usable(self) -> bool:
        return self.state in (PlanState.READY, PlanState.OTHER)


def _on_path() -> str | None:
    """Claude Code from an absolute PATH entry (never from the current folder)."""
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        exe = Path(entry) / CLAUDE_EXE
        if Path(entry).is_absolute() and os.path.isfile(exe) and os.access(exe, os.X_OK):
            return str(exe)
    return None


def find_claude() -> str | None:
    """The Claude Code tandem will run: the one inside the Agent SDK, then PATH, then where
    installers put it. Same order as the SDK, so we ask the one that gets used."""
    spec = importlib.util.find_spec("claude_agent_sdk")
    if spec is not None and spec.origin:
        bundled = Path(spec.origin).parent / "_bundled" / CLAUDE_EXE
        if bundled.is_file():
            return str(bundled)
    found = _on_path()
    if found:
        return found
    places = (Path.home() / folder / CLAUDE_EXE for folder in _INSTALLED)
    return next((str(exe) for exe in places if exe.is_file()), None)


def login_command(exe: str) -> str:
    """For the person's own terminal. The bundled copy isn't on PATH, so spell it out."""
    if _on_path():
        return "claude auth login"
    return pick(f'& "{exe}" auth login', f"{shlex.quote(exe)} auth login")


def plan_status(run: Callable[..., Any] = subprocess.run) -> PlanStatus:
    """Ask Claude Code whether someone is signed in. Blocking (under a second); never raises.

    The answer also holds the account's email and organisation: neither is read or logged."""
    if importlib.util.find_spec("claude_agent_sdk") is None:
        return PlanStatus(PlanState.NO_SDK)
    exe = find_claude()
    if exe is None:
        return PlanStatus(PlanState.MISSING)
    command = login_command(exe)
    env = {k: v for k, v in os.environ.items() if k not in _NOT_THE_PLAN}
    try:
        done = run([exe, "auth", "status", "--json"], capture_output=True, text=True,
                   encoding="utf-8", errors="replace", timeout=AUTH_TIMEOUT_S, env=env,
                   stdin=subprocess.DEVNULL, cwd=tempfile.gettempdir(),
                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        answer = json.loads(done.stdout)
        if not isinstance(answer, dict):
            raise ValueError("not an object")
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        log.warning("claude auth status gave no answer: %s", type(exc).__name__)
        return PlanStatus(PlanState.UNKNOWN, login_command=command)
    if answer.get("loggedIn") is not True:
        return PlanStatus(PlanState.SIGNED_OUT, login_command=command)
    if answer.get("authMethod") != "claude.ai":
        return PlanStatus(PlanState.OTHER, login_command=command)
    kind = answer.get("subscriptionType")
    plan = kind.capitalize() if isinstance(kind, str) and kind.isalpha() else ""
    return PlanStatus(PlanState.READY, plan, command)


# ============================================================================ an API key


class KeyCheck(Enum):
    OK = "ok"
    MALFORMED = "malformed"
    REJECTED = "rejected"
    OFFLINE = "offline"
    FAILED = "failed"


async def check_key(key: str, client_factory: Callable[..., Any] | None = None) -> KeyCheck:
    """Try the key with a free request (listing models). The key is never logged."""
    key = key.strip()
    if not key.startswith(KEY_PREFIX) or not key.isascii() or not key.isprintable():
        return KeyCheck.MALFORMED
    return await _try_client({"api_key": key}, client_factory)


async def check_login(client_factory: Callable[..., Any] | None = None) -> KeyCheck:
    """The same free request with the browser login on this PC."""
    login = saved_login()
    if login is None:
        return KeyCheck.REJECTED
    if not await _loaded():
        return KeyCheck.FAILED
    import anthropic

    try:
        options = login.client_options()
    except anthropic.CredentialsError as exc:
        log.warning("%s", exc)
        return KeyCheck.REJECTED
    return await _try_client(options, client_factory)


async def _loaded() -> bool:
    try:
        await sdk.load()
    except sdk.LoadError as exc:
        log.error("Anthropic's library couldn't be loaded: %s", exc)
        return False
    return True


async def _try_client(options: dict[str, Any],
                      client_factory: Callable[..., Any] | None) -> KeyCheck:
    if not await _loaded():
        return KeyCheck.FAILED
    import anthropic

    client = (client_factory or anthropic.AsyncAnthropic)(
        **options, max_retries=0, timeout=15.0)
    try:
        await client.models.list(limit=1)
        return KeyCheck.OK
    except (anthropic.AuthenticationError, anthropic.PermissionDeniedError):
        return KeyCheck.REJECTED
    except anthropic.APIConnectionError:  # before the next line: renewing a login raises both
        return KeyCheck.OFFLINE
    except anthropic.WorkloadIdentityError as exc:  # the login couldn't be renewed
        status = exc.status_code or 0
        log.warning("renewing the login failed (%s)", status)
        return KeyCheck.FAILED if status == 429 or status >= 500 else KeyCheck.REJECTED
    except anthropic.CredentialsError:
        return KeyCheck.REJECTED
    except Exception as exc:
        log.warning("checking the way to Claude failed: %s", type(exc).__name__)
        return KeyCheck.FAILED
    finally:
        with contextlib.suppress(Exception):
            await client.close()


def env_key() -> bool:
    """Whether there is a key in ANTHROPIC_API_KEY. Only ``backend = "api"`` ever uses it."""
    return bool(os.environ.get("ANTHROPIC_API_KEY", "").strip())


# ============================================================================ voice


@dataclass(frozen=True)
class Mic:
    label: str
    name: str  # what goes in ``mic_name``; "" follows the system's default


# Aliases for "whatever Windows uses", listed as if they were devices.
_ALIASES = ("Primary Sound", "Microsoft Sound Mapper")
_AUDIO_APIS = pick(("DirectSound", "MME"), ("Core Audio",))  # the first that has any


def list_mics(devices: Sequence[Any], apis: Sequence[Any]) -> list[Mic]:
    """The microphones to choose from, default first.

    Windows lists each one several times, once per audio API. DirectSound has their full
    names and accepts the app's sample rate; MME, the fallback, cuts names at 31 characters.
    """
    def named(api_word: str) -> tuple[list[str], str]:
        for n, api in enumerate(apis):
            if api_word.lower() in str(api["name"]).lower():
                mine = [str(d["name"]).strip() for d in devices
                        if d["hostapi"] == n and d["max_input_channels"] > 0]
                names = list(dict.fromkeys(m for m in mine if m and not m.startswith(_ALIASES)))
                return names, _default_name(n)
        return [], ""

    def _default_name(api: int) -> str:
        """The current default. DirectSound only reports its alias, so ask MME, whose
        (shortened) name still identifies it."""
        for a in (api, *range(len(apis))):
            i = apis[a]["default_input_device"]
            if isinstance(i, int) and 0 <= i < len(devices):
                name = str(devices[i]["name"]).strip()
                if name and not name.startswith(_ALIASES):
                    return name
        return ""

    names, default = next((found for api in _AUDIO_APIS if (found := named(api))[0]), ([], ""))
    full = next((n for n in names if default and n.startswith(default)), default)
    whose = pick("Windows default", "Mac's default")
    first = Mic(f"{whose} ({full})" if full else whose, "")
    return [first, *(Mic(n, n) for n in names)] if names else []


def current_mics() -> list[Mic]:
    """list_mics() for this PC, or [] if audio can't be read. Blocking."""
    try:
        import sounddevice as sd

        return list_mics(list(sd.query_devices()), list(sd.query_hostapis()))
    except Exception:
        log.warning("could not list microphones", exc_info=True)
        return []


class Hearing(Enum):
    GPU = "gpu"
    GPU_NEEDS_LIBRARIES = "gpu_needs_libraries"  # there is one, but [gpu] isn't installed
    CPU = "cpu"


def hearing() -> Hearing:
    """What speech recognition will run on. Blocking: loads the speech runtime."""
    if MAC:
        return Hearing.CPU
    from .voice.stt import has_cuda_libraries, has_nvidia_gpu

    if not has_nvidia_gpu():
        return Hearing.CPU
    return Hearing.GPU if has_cuda_libraries() else Hearing.GPU_NEEDS_LIBRARIES


def speech_model_ready(kind: Hearing) -> bool:
    """Whether the speech model is already on this PC (the first start downloads it)."""
    from .voice.stt import CPU_FALLBACK_MODEL, GPU_MODEL

    try:
        from faster_whisper.utils import download_model

        download_model(GPU_MODEL if kind is Hearing.GPU else CPU_FALLBACK_MODEL,
                       local_files_only=True)
        return True
    except Exception:
        return False


# ============================================================================ saving


Changes = dict[tuple[str, str], Any]  # (table or "", key) -> value

_TABLE = re.compile(r"^\s*\[\s*([^\[\]]+?)\s*\]\s*(?:#.*)?$")
_ANY_TABLE = re.compile(r"^\s*\[")


def _toml(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    return json.dumps(str(value), ensure_ascii=False)  # a JSON string is a TOML string


def edit_toml(text: str, changes: Changes) -> str:
    """Set single values in a config file, leaving every other line as it was.

    Raises ConfigError, having changed nothing, if the result isn't exactly the old settings
    plus ``changes`` (an unusual file we would otherwise damage)."""
    try:
        expected = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"config.toml has a mistake in it: {exc}") from None
    newline = "\r\n" if "\r\n" in text else "\n"
    lines = text.replace("\r\n", "\n").split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    for (table, key), value in changes.items():
        (expected.setdefault(table, {}) if table else expected)[key] = value
        _set_line(lines, table, key, _toml(value))
    out = newline.join(lines) + newline
    try:
        same = tomllib.loads(out) == expected
    except tomllib.TOMLDecodeError:
        same = False
    if not same:
        raise ConfigError("config.toml is laid out in a way setup can't edit safely")
    return out


def _set_line(lines: list[str], table: str, key: str, value: str) -> None:
    start = 0
    if table:
        start = next((i + 1 for i, line in enumerate(lines)
                      if (m := _TABLE.match(line)) and m.group(1) == table), -1)
        if start < 0:
            if lines and lines[-1].strip():
                lines.append("")
            lines += [f"[{table}]", f"{key} = {value}"]
            return
    end = next((i for i in range(start, len(lines)) if _ANY_TABLE.match(lines[i])), len(lines))
    pattern = re.compile(rf"^(\s*{re.escape(key)}\s*=\s*)(\"(?:[^\"\\]|\\.)*\"|'[^']*'|[^#]*?)"
                         r"(\s*(?:#.*)?)$")
    for i in range(start, end):
        m = pattern.match(lines[i])
        if m:
            lines[i] = f"{m.group(1)}{value}{m.group(3)}"
            return
    at = end
    while at > start and not lines[at - 1].strip():
        at -= 1  # before the blank lines that separate this part from the next table
    lines.insert(at, f"{key} = {value}")
    if not table and at == end and end < len(lines) - 1:
        lines.insert(at + 1, "")


def save_settings(changes: Changes) -> None:
    """Write ``changes`` into the person's config.toml, skipping what already holds (so the
    defaults are never spelled out). Raises ConfigError or OSError."""
    path = config_dir() / "config.toml"
    try:
        old = path.read_bytes().decode("utf-8") if path.exists() else ""
        now = from_dict(tomllib.loads(old))
    except ValueError as exc:  # not UTF-8, not TOML, or a setting tandem doesn't know
        raise ConfigError(f"config.toml has a mistake in it: {exc}") from None
    changes = {(table, key): value for (table, key), value in changes.items()
               if getattr(getattr(now, table) if table else now, key) != value}
    new = edit_toml(old, changes) if changes else old
    from_dict(tomllib.loads(new))  # never leave a file behind that tandem won't start with
    if new == old:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix="config-", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(new.encode("utf-8"))
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def brain_setting(choice: str, *, now: str) -> str:
    """The ``backend`` value for a choice of "plan", "login" or "key", given the one there is.

    "api" stays if the person wrote it themselves: it means their key too."""
    if choice == "login":
        return "auto"
    if choice == "key":
        return now if now == "api" else "auto"
    return "cli"
