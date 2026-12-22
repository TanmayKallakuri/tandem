"""Read-only checks against the live desktop. Opt in with TANDEM_DESKTOP=1."""

from __future__ import annotations

import os

import pytest

from tandem.win import integrity

pytestmark = [
    pytest.mark.desktop,
    pytest.mark.skipif(os.environ.get("TANDEM_DESKTOP") != "1", reason="set TANDEM_DESKTOP=1"),
]


def test_own_integrity_is_medium_or_high() -> None:
    assert integrity.own_integrity() in (integrity.RID_MEDIUM, integrity.RID_HIGH)


def test_process_integrity_of_self_matches_own() -> None:
    assert integrity.process_integrity(os.getpid()) == integrity.own_integrity()


def test_not_above_ourselves() -> None:
    assert not integrity.is_above_us(os.getpid())


def test_unreadable_pid_is_unknown() -> None:
    assert integrity.process_integrity(0) is None


def test_secure_desktop_not_active_while_tests_run() -> None:
    assert integrity.secure_desktop_active() is False
