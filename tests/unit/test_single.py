"""Only one tandem in the tray. Uses real Windows events under a made-up name."""

from __future__ import annotations

import ctypes
import os
import queue
import subprocess
import sys
import uuid
from ctypes import wintypes

import pytest

from tandem.win.single import HELLO, SETUP, TrayServer, ask_running, say_ready


@pytest.fixture
def name():
    return f"tandem-test-{uuid.uuid4().hex}"


def test_the_first_start_finds_nobody(name):
    assert ask_running(HELLO, name) is False


@pytest.mark.parametrize("request_", [SETUP, HELLO])
def test_a_second_start_hands_over_its_request(name, request_):
    heard: queue.Queue[str] = queue.Queue()
    server = TrayServer(name)
    assert server.claim()
    server.serve(heard.put)
    code = ("import sys; from tandem.win.single import ask_running;"
            "sys.exit(0 if ask_running(sys.argv[1], sys.argv[2]) else 3)")
    try:
        for _ in range(2):
            other = subprocess.run([sys.executable, "-c", code, request_, name], timeout=30)
            assert other.returncode == 0 and heard.get(timeout=5) == request_
    finally:
        server.close()
    assert heard.empty()


def test_one_that_runs_as_administrator_is_there_but_cannot_be_asked(name, monkeypatch):
    from tandem.win import single

    monkeypatch.setattr(single._k32, "OpenEventW", lambda *a: 0)
    monkeypatch.setattr(single.ctypes, "get_last_error", lambda: 5)
    assert ask_running(SETUP, name) is None


def test_closing_lets_a_new_one_start_and_reopening_does_not(name):
    """Restart as administrator, and that prompt being declined."""
    heard: queue.Queue[str] = queue.Queue()
    server = TrayServer(name)
    assert server.claim()
    server.serve(heard.put)
    server.close()
    server.close()
    assert ask_running(HELLO, name) is False
    assert server.claim()
    server.serve(heard.put)
    assert ask_running(HELLO, name) is True and heard.get(timeout=5) == HELLO
    server.close()


def test_a_failing_request_does_not_end_it(name):
    heard: queue.Queue[str] = queue.Queue()

    def answer(request):
        heard.put(request)
        raise RuntimeError("boom")

    server = TrayServer(name)
    assert server.claim()
    server.serve(answer)
    for _ in range(2):
        assert ask_running(SETUP, name) and heard.get(timeout=5) == SETUP
    server.close()


def test_of_two_that_start_together_only_one_stays(name):
    first, second = TrayServer(name), TrayServer(name)
    assert first.claim() and not second.claim()
    assert ask_running(SETUP, name)  # the first is still starting up: it is kept for later
    heard: queue.Queue[str] = queue.Queue()
    first.serve(heard.put)
    assert heard.get(timeout=5) == SETUP
    first.close()
    assert second.claim()  # and the loser held on to nothing
    second.close()
    assert ask_running(SETUP, name) is False


def test_tandem_says_once_that_it_is_on_screen(name, monkeypatch):
    k32 = ctypes.WinDLL("kernel32")
    k32.CreateEventW.restype = wintypes.HANDLE
    k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    event = k32.CreateEventW(None, True, False, f"Local\\{name}")
    monkeypatch.setenv("TANDEM_READY", f"Local\\{name}")
    try:
        say_ready()
        assert k32.WaitForSingleObject(event, 0) == 0  # signalled
        assert "TANDEM_READY" not in os.environ
        say_ready()  # nobody waits any more
    finally:
        k32.CloseHandle(event)


def test_saying_so_to_nobody_does_nothing(name, monkeypatch):
    monkeypatch.setenv("TANDEM_READY", f"Local\\{name}")
    say_ready()
    monkeypatch.delenv("TANDEM_READY", raising=False)
    say_ready()
