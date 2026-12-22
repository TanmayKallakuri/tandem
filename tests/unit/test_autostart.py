"""Starting tandem at login: the entry under the person's own Run key. Uses a scratch key."""

import contextlib
import winreg

import pytest

from tandem import __main__ as main_mod
from tandem import app as app_mod
from tandem.win import autostart

TOP = r"Software\tandem-tests"


@pytest.fixture
def pc(tmp_path, monkeypatch):
    home = tmp_path / "tandem app"
    (home / "runtime").mkdir(parents=True)
    for name in ("tandem.exe", "files.txt", "runtime/pythonw.exe"):
        (home / name).write_bytes(b"x")
    monkeypatch.setattr(autostart.sys, "executable", str(home / "runtime" / "pythonw.exe"))
    monkeypatch.setattr(autostart, "RUN", TOP + r"\Run")
    monkeypatch.setattr(autostart, "SWITCHED", TOP + r"\Approved")
    yield home
    for key in (r"\Run", r"\Approved", ""):
        with contextlib.suppress(FileNotFoundError):
            winreg.DeleteKey(winreg.HKEY_CURRENT_USER, TOP + key)


def switch(first_byte):
    """What Task Manager writes."""
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, autostart.SWITCHED) as k:
        winreg.SetValueEx(k, autostart.NAME, 0, winreg.REG_BINARY,
                          bytes([first_byte]) + bytes(11))


def test_on_and_off(pc):
    assert autostart.available() and not autostart.enabled()
    assert autostart.set_enabled(False)  # nothing there: fine
    assert autostart.set_enabled(True) and autostart.enabled()
    assert autostart._read(autostart.RUN) == f'"{pc / "tandem.exe"}" --at-login'
    assert autostart.set_enabled(False) and not autostart.enabled()
    assert autostart._read(autostart.RUN) is None


def test_task_manager_can_switch_it_off_and_tandem_on_again(pc):
    assert autostart.set_enabled(True)
    switch(3)
    assert not autostart.enabled()
    switch(2)
    assert autostart.enabled()
    switch(3)
    assert autostart.set_enabled(True) and autostart.enabled()


@pytest.mark.parametrize("missing", ["tandem.exe", "files.txt"])
def test_only_the_installed_app_can(pc, missing):
    (pc / missing).unlink()
    assert not autostart.available() and not autostart.set_enabled(True)
    assert not autostart.enabled()


def test_windows_can_refuse(pc, monkeypatch):
    def refuse(*_):
        raise PermissionError

    monkeypatch.setattr(autostart.winreg, "CreateKey", refuse)
    assert not autostart.set_enabled(True)


@pytest.mark.parametrize(("argv", "greet"), [([], True), (["--at-login"], False)])
def test_no_greeting_at_login(argv, greet, monkeypatch):
    seen = {}
    monkeypatch.setattr(app_mod, "run_app", lambda cfg, **kw: seen.update(kw) or 0)
    monkeypatch.setattr(main_mod, "_install_crash_reporting", lambda logdir: None)
    assert main_mod.main(argv) == 0
    assert seen == {"setup": False, "greet": greet}
