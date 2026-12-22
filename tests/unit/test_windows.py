"""Minimize, maximize and activate against a scripted user32: no real window is touched."""

from __future__ import annotations

import pytest

from tandem.win import windows


class FakeUser32:
    def __init__(self) -> None:
        self.hung: set[int] = set()
        self.iconic: set[int] = set()
        self.zoomed: set[int] = set()
        self.front = 1
        self.asked: list[tuple[int, int]] = []
        self.attached: list[int] = []

    def IsWindow(self, h):
        return True

    def IsHungAppWindow(self, h):
        return h in self.hung

    def IsIconic(self, h):
        return h in self.iconic

    def IsZoomed(self, h):
        return h in self.zoomed

    def ShowWindowAsync(self, h, command):
        self.asked.append((h, command))
        self.iconic.discard(h)
        if command == windows.SW_MINIMIZE:
            self.iconic.add(h)
        elif command == windows.SW_MAXIMIZE:
            self.zoomed.add(h)
        return True

    def GetForegroundWindow(self):
        return self.front

    def GetWindowThreadProcessId(self, h, _pid):
        return 100 + h

    def AttachThreadInput(self, me, other, on):
        if on:
            self.attached.append(other)
        return True

    def BringWindowToTop(self, h):
        return True

    def SetForegroundWindow(self, h):
        self.front = h
        return True


@pytest.fixture
def u(monkeypatch):
    fake = FakeUser32()
    monkeypatch.setattr(windows, "_user32", fake)
    monkeypatch.setattr(windows, "_pid_of", lambda h: 4242)
    monkeypatch.setattr(windows, "_elevated", lambda pid: False)
    monkeypatch.setattr(windows, "_SHOW_WAIT_S", 0.05)
    return fake


def test_minimize_and_maximize_ask_without_waiting_on_the_window(u):
    assert windows.minimize(7) and windows.maximize(8)
    assert u.asked == [(7, windows.SW_MINIMIZE), (8, windows.SW_MAXIMIZE)]


@pytest.mark.parametrize("fn", [windows.minimize, windows.maximize, windows.activate])
def test_a_hung_window_is_refused_not_waited_for(u, fn):
    u.hung.add(7)
    assert fn(7) is False
    assert u.asked == [] and u.front == 1


def test_a_hung_minimized_window_is_refused(u):
    u.hung.add(7)
    u.iconic.add(7)
    assert windows.activate(7) is False and u.asked == []


def test_activate_restores_a_minimized_window_first(u):
    u.iconic.add(7)
    assert windows.activate(7)
    assert u.asked == [(7, windows.SW_RESTORE)] and u.front == 7


def test_activate_never_shares_input_with_a_hung_foreground_app(u):
    u.hung.add(1)
    assert windows.activate(7) and u.front == 7
    assert u.attached == []
    u.hung.clear()
    u.front = 1
    assert windows.activate(7)
    assert u.attached == [101]
