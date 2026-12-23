"""The apps on this Mac, under every name people have for them, and opening one.

Blocking: call from a worker thread.
"""

from __future__ import annotations

import logging
import os
import plistlib
import subprocess
import time
import unicodedata
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from typing import Any
from xml.parsers.expat import ExpatError

import objc
from AppKit import NSApplicationActivationPolicyRegular, NSWorkspace
from Foundation import NSBundle, NSDictionary, NSFileManager, NSLocale

log = logging.getLogger(__name__)

# The first of two apps with the same file name wins. Safari really lives in the third.
_FOLDERS = ("/Applications", "/System/Applications",
            "/System/Cryptexes/App/System/Applications", "~/Applications")
_FINDER = "/System/Library/CoreServices/Finder.app"
_DEPTH = 2  # "/Applications/Adobe Photoshop 2026/Adobe Photoshop 2026.app" and one below
_OWN = "tandem"
_DISPLAYED, _SHORT = "CFBundleDisplayName", "CFBundleName"
_OPEN_S = 15.0  # `open` itself: longer means macOS is asking the user something
_FRONT_S = 15.0  # a big app may take this long to show itself
# An opened app inherits the environment, and ours may hold an API key.
_ENVIRONMENT = ("HOME", "USER", "LOGNAME", "SHELL", "TMPDIR", "LANG", "LC_ALL", "LC_CTYPE",
                "SSH_AUTH_SOCK", "__CF_USER_TEXT_ENCODING")


@dataclass(frozen=True)
class App:
    path: str
    process: str  # as in WindowInfo.process
    names: tuple[str, ...]  # the one people see first

    @property
    def name(self) -> str:
        return self.names[0]


def visible(text: str) -> str:
    """Without invisible characters: WhatsApp's name begins with a left-to-right mark."""
    return "".join(c for c in text if unicodedata.category(c) != "Cf").strip()


def _without_app(name: str) -> str:
    """macOS' password windows belong to "SecurityAgent.bundle" and "coreautha.bundle"."""
    stem, dot, kind = name.rpartition(".")
    return stem if dot and kind.lower() in ("app", "bundle") else name


def process_of(path: str) -> str:
    """"/Applications/Google Chrome.app" is "google chrome", in every language."""
    return _without_app(visible(os.path.basename(path.rstrip("/")))).lower()


# ---------------------------------------------------------------------------- finding them


def _bundles(folder: str, depth: int = _DEPTH) -> Iterator[str]:
    try:
        entries = sorted(os.scandir(folder), key=lambda e: e.name.lower())
    except OSError:
        return
    for entry in entries:
        if entry.name.startswith("."):
            continue
        if entry.name.lower().endswith(".app"):
            yield entry.path
        elif depth and _is_folder(entry):
            yield from _bundles(entry.path, depth - 1)


def _is_folder(entry: os.DirEntry[str]) -> bool:
    try:
        return entry.is_dir()
    except OSError:
        return False


def _plist(path: str) -> dict[str, Any]:
    try:
        with open(path, "rb") as fh:
            found = plistlib.load(fh)
    except (OSError, ValueError, ExpatError, plistlib.InvalidFileException):
        return {}
    return found if isinstance(found, dict) else {}


def _best_language(available: Iterable[str]) -> str:
    chosen = NSBundle.preferredLocalizationsFromArray_forPreferences_(
        list(available), NSLocale.preferredLanguages())
    return str(chosen[0]) if chosen else ""


def _translated(contents: str) -> dict[str, str]:
    """The names in the user's language. Apple's own apps keep all languages in one file."""
    resources = os.path.join(contents, "Resources")
    table: Any = _plist(os.path.join(resources, "InfoPlist.loctable"))
    if table:
        table = table.get(_best_language(k for k in table if k != "LocProvenance"))
    else:
        try:
            languages = [n[:-6] for n in os.listdir(resources) if n.endswith(".lproj")]
        except OSError:
            return {}
        if not languages:
            return {}
        table = NSDictionary.dictionaryWithContentsOfFile_(os.path.join(
            resources, f"{_best_language(languages)}.lproj", "InfoPlist.strings"))
    return {key: str(table[key]) for key in (_DISPLAYED, _SHORT) if table and table.get(key)}


def _names(path: str) -> tuple[str, ...]:
    contents = os.path.join(path, "Contents")
    info, local = _plist(os.path.join(contents, "Info.plist")), _translated(contents)
    shown = str(NSFileManager.defaultManager().displayNameAtPath_(path) or "")
    found = (local.get(_DISPLAYED), shown, os.path.basename(path), local.get(_SHORT),
             info.get(_DISPLAYED), info.get(_SHORT))
    clean = (_without_app(visible(str(n or ""))) for n in found)
    return tuple(dict.fromkeys(n for n in clean if n))


def _paths() -> Iterator[str]:
    yield _FINDER
    for folder in _FOLDERS:
        yield from _bundles(os.path.expanduser(folder))


def file_names() -> list[str]:
    """What the apps are called on the disk. Reads no app, so it is quick."""
    return [_without_app(visible(os.path.basename(p))) for p in _paths()
            if process_of(p) != _OWN]


def scan() -> list[App]:
    """Every app in the usual folders, tandem aside."""
    found: dict[str, App] = {}
    for path in _paths():
        process = process_of(path)
        if process and process != _OWN and process not in found:
            with objc.autorelease_pool():
                names = _names(path)
            found[process] = App(path, process, names or (process,))
    return list(found.values())


# ----------------------------------------------------------------------------- opening one


def process_of_running(app: Any) -> str:
    """The same for an NSRunningApplication; one without a bundle has its program's name."""
    url = app.bundleURL() or app.executableURL()
    return process_of(str(url.path() or "")) if url is not None else ""


def _running(process: str) -> Any | None:
    return next((a for a in NSWorkspace.sharedWorkspace().runningApplications()
                 if process_of_running(a) == process), None)


def running(app: App) -> bool:
    with objc.autorelease_pool():
        return _running(app.process) is not None


def _arrived(process: str) -> bool:
    """In front, or, for one that lives in the menu bar and never is, started."""
    with objc.autorelease_pool():
        front = NSWorkspace.sharedWorkspace().frontmostApplication()
        if front is not None and process_of_running(front) == process:
            return True
        app = _running(process)
        return (app is not None and bool(app.isFinishedLaunching())
                and app.activationPolicy() != NSApplicationActivationPolicyRegular)


def open_bundle(path: str) -> bool:
    """What a click in the Dock does: start it, or bring it forward with a window."""
    env = {k: v for k, v in os.environ.items() if k in _ENVIRONMENT}
    try:
        done = subprocess.run(["/usr/bin/open", "-a", path], env=env, timeout=_OPEN_S,
                              stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return done.returncode == 0


def launch(app: App, stopped: Callable[[], bool] = lambda: False) -> bool:
    """Open ``app`` and wait until it is in front, or ``stopped``. False if macOS didn't."""
    if not open_bundle(app.path):
        log.debug("macOS didn't open %s", app.process)
        return False
    deadline = time.monotonic() + _FRONT_S
    while not _arrived(app.process):
        if stopped() or time.monotonic() >= deadline:
            return running(app)
        time.sleep(0.05)
    return True
