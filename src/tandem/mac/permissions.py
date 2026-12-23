"""What macOS has to allow before tandem can work: controlling the Mac, seeing the screen and,
for voice, the microphone. Each is a switch in System Settings > Privacy & Security.

Asking and changing are up to the person; `granted` never makes macOS ask anything.
"""

from __future__ import annotations

import logging
import platform
import subprocess
from enum import StrEnum

from AppKit import NSWorkspace
from ApplicationServices import (
    AXIsProcessTrusted,
    AXIsProcessTrustedWithOptions,
    kAXTrustedCheckOptionPrompt,
)
from Foundation import NSURL, NSBundle
from Quartz import CGPreflightScreenCaptureAccess, CGRequestScreenCaptureAccess

from . import avf

log = logging.getLogger(__name__)

BUNDLE_ID = "app.tandem.desktop"
PANE = "x-apple.systempreferences:com.apple.settings.PrivacySecurity.extension?"
TCCUTIL = "/usr/bin/tccutil"
RESET_TIMEOUT_S = 5.0


class Permission(StrEnum):
    ACCESSIBILITY = "accessibility"
    SCREEN = "screen"
    MICROPHONE = "microphone"


NEEDED = (Permission.SCREEN, Permission.ACCESSIBILITY)
_ANCHORS = {Permission.ACCESSIBILITY: "Privacy_Accessibility",
            Permission.SCREEN: "Privacy_ScreenCapture",
            Permission.MICROPHONE: "Privacy_Microphone"}
_SERVICES = {Permission.ACCESSIBILITY: "Accessibility", Permission.SCREEN: "ScreenCapture"}

_asked: set[Permission] = set()  # since tandem started


def granted(p: Permission) -> bool:
    """Whether tandem may do it, as far as this process has been told."""
    if p is Permission.ACCESSIBILITY:
        return bool(AXIsProcessTrusted())
    if p is Permission.SCREEN:
        return bool(CGPreflightScreenCaptureAccess())
    return avf.microphone() == avf.ALLOWED


def all_needed_granted() -> bool:
    return all(granted(p) for p in NEEDED)


def asked(p: Permission) -> bool:
    """Whether they were asked, or sent to System Settings for it, since tandem started."""
    return p in _asked


def refused(p: Permission) -> bool:
    """The microphone only: they said no, or somebody manages this Mac. macOS doesn't ask a
    second time. For the other two it doesn't tell a no from not having been asked."""
    return p is Permission.MICROPHONE and avf.microphone() in (avf.DENIED, avf.RESTRICTED)


def needs_restart(p: Permission) -> bool:
    """Whether it may already be switched on, but only counts once tandem is opened again.
    Accessibility counts at once. macOS doesn't say so of the other two, so this is true from
    when they were asked until it is there."""
    waiting = p is Permission.SCREEN or refused(p)
    return waiting and asked(p) and not granted(p)


def ask(p: Permission) -> None:
    """Let macOS ask, which also puts tandem on the list in System Settings. Can take a
    moment, but doesn't wait for the answer."""
    if granted(p):
        return
    if p in _SERVICES and p not in _asked:
        _forget_answer(p)
    _asked.add(p)
    if p is Permission.ACCESSIBILITY:
        AXIsProcessTrustedWithOptions({kAXTrustedCheckOptionPrompt: True})
    elif p is Permission.SCREEN:
        CGRequestScreenCaptureAccess()
    else:
        avf.ask_microphone(_answered)


def open_settings(p: Permission) -> None:
    """The page of System Settings with its switch."""
    _asked.add(p)
    if not NSWorkspace.sharedWorkspace().openURL_(NSURL.URLWithString_(PANE + _ANCHORS[p])):
        log.warning("System Settings didn't open for %s", p)


def pane_name(p: Permission) -> str:
    """What System Settings calls it (in English)."""
    if p is Permission.SCREEN:
        major = int(platform.mac_ver()[0].partition(".")[0] or 0)
        return "Screen Recording" if major < 15 else "Screen & System Audio Recording"
    return p.value.capitalize()


def _answered(allowed: bool) -> None:
    log.info("microphone: %s", "allowed" if allowed else "refused")


def _forget_answer(p: Permission) -> None:
    """Without a developer's signature macOS takes every new version for another app: the old
    one's switch stays on and does nothing, and macOS doesn't ask again. So take tandem off
    that list first. Only as tandem.app: otherwise it would be about the terminal."""
    if NSBundle.mainBundle().bundleIdentifier() != BUNDLE_ID:
        return
    try:
        done = subprocess.run([TCCUTIL, "reset", _SERVICES[p], BUNDLE_ID], capture_output=True,
                              stdin=subprocess.DEVNULL, timeout=RESET_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError) as exc:
        log.warning("couldn't clear the old answer for %s: %s", p, type(exc).__name__)
    else:
        if done.returncode:
            log.info("no old answer cleared for %s (%d)", p, done.returncode)
