"""What macOS allows, with made-up frameworks."""

from __future__ import annotations

import subprocess
from types import SimpleNamespace

import pytest

from tests.unit import mac_fakes
from tests.unit.test_mac_setup import AUTHORIZED, DENIED, RESTRICTED, UNDECIDED, MacOS


@pytest.fixture
def macos():
    return MacOS()


@pytest.fixture
def pm(monkeypatch, macos):
    pm = mac_fakes.load(monkeypatch, "permissions", **macos.frameworks())
    monkeypatch.setattr(pm.subprocess, "run", lambda *a, **kw: pytest.fail("ran a program"))
    return pm


def test_looking_never_asks(pm, macos):
    assert not any(pm.granted(p) for p in pm.Permission) and not pm.all_needed_granted()
    assert not any(pm.needs_restart(p) or pm.asked(p) for p in pm.Permission)
    macos.control, macos.screen, macos.mic = True, True, AUTHORIZED
    assert all(pm.granted(p) for p in pm.Permission)
    assert macos.asked == macos.opened == []


def test_the_microphone_is_not_needed(pm, macos):
    macos.control = True
    assert not pm.all_needed_granted()
    macos.screen = True
    assert pm.all_needed_granted()


@pytest.mark.parametrize(("p", "what"), [
    ("accessibility", "control"), ("screen", "screen"), ("microphone", "mic")])
def test_each_is_asked_for_in_its_own_way(pm, macos, p, what):
    pm.ask(pm.Permission(p))
    assert macos.asked == [what] and pm.asked(pm.Permission(p))


def test_what_is_allowed_is_not_asked_for(pm, macos):
    macos.control, macos.screen, macos.mic = True, True, AUTHORIZED
    for p in pm.Permission:
        pm.ask(p)
    assert macos.asked == []


@pytest.mark.parametrize(("p", "anchor"), [
    ("accessibility", "Privacy_Accessibility"), ("screen", "Privacy_ScreenCapture"),
    ("microphone", "Privacy_Microphone")])
def test_each_has_its_page_in_system_settings(pm, macos, p, anchor):
    pm.open_settings(pm.Permission(p))
    assert macos.opened == [
        f"x-apple.systempreferences:com.apple.settings.PrivacySecurity.extension?{anchor}"]


def test_only_what_counts_later_wants_a_restart(pm, macos):
    macos.mic = DENIED
    for p in pm.Permission:
        pm.ask(p)
    P = pm.Permission
    assert [p for p in P if pm.needs_restart(p)] == [P.SCREEN, P.MICROPHONE]
    macos.screen, macos.mic = True, AUTHORIZED  # it counted at once after all
    assert not any(pm.needs_restart(p) for p in P)


@pytest.mark.parametrize(("status", "refused"), [
    (UNDECIDED, False), (AUTHORIZED, False), (DENIED, True), (RESTRICTED, True)])
def test_only_the_microphone_says_that_it_was_refused(pm, macos, status, refused):
    macos.mic = status
    assert [p for p in pm.Permission if pm.refused(p)] == [pm.Permission.MICROPHONE] * refused


@pytest.mark.parametrize(("version", "name"), [
    ("14.8.1", "Screen Recording"), ("15.0", "Screen & System Audio Recording"),
    ("26.7.3", "Screen & System Audio Recording"), ("", "Screen Recording")])
def test_the_name_of_the_page_follows_the_version(pm, monkeypatch, version, name):
    monkeypatch.setattr(pm.platform, "mac_ver", lambda: (version, ("", "", ""), "arm64"))
    assert pm.pane_name(pm.Permission.SCREEN) == name
    assert pm.pane_name(pm.Permission.ACCESSIBILITY) == "Accessibility"


@pytest.fixture
def installed(pm, monkeypatch):
    """As tandem.app; returns what was run."""
    ran: list[list[str]] = []
    monkeypatch.setattr(pm, "NSBundle", SimpleNamespace(
        mainBundle=lambda: SimpleNamespace(bundleIdentifier=lambda: "app.tandem.desktop")))
    monkeypatch.setattr(pm.subprocess, "run",
                        lambda argv, **kw: ran.append(argv) or SimpleNamespace(returncode=0))
    return ran


def test_an_older_versions_answer_is_cleared_once_before_asking(pm, macos, installed):
    pm.ask(pm.Permission.SCREEN)
    assert installed == [["/usr/bin/tccutil", "reset", "ScreenCapture", "app.tandem.desktop"]]
    pm.ask(pm.Permission.SCREEN)  # by now they may have switched it on
    pm.ask(pm.Permission.MICROPHONE)
    assert len(installed) == 1


@pytest.mark.parametrize("error", [OSError("no"), subprocess.TimeoutExpired("tccutil", 5)])
def test_asking_goes_on_if_that_fails(pm, macos, installed, monkeypatch, error):
    def fail(*_a, **_kw):
        raise error

    monkeypatch.setattr(pm.subprocess, "run", fail)
    pm.ask(pm.Permission.ACCESSIBILITY)
    assert macos.asked == ["control"]
