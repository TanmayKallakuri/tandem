"""The settings as a Mac has them. `as_on_a_mac` also serves test_mac_guardian.py."""

from __future__ import annotations

import importlib.util
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

import tandem
from tandem import config as here
from tandem.names import MAC

on_windows = pytest.mark.skipif(MAC, reason="what Windows keeps")


@contextmanager
def as_on_a_mac(*modules: str) -> Iterator[SimpleNamespace]:
    """Fresh copies of these modules, in the order they need each other, as a Mac loads them."""
    out = SimpleNamespace()
    with pytest.MonkeyPatch.context() as mp:
        for name in ("names", *modules):
            spec = importlib.util.find_spec(f"tandem.{name}")
            assert spec is not None and spec.loader is not None
            module: ModuleType = importlib.util.module_from_spec(spec)
            mp.setitem(sys.modules, f"tandem.{name}", module)
            mp.setattr(tandem, name, module, raising=False)
            with pytest.MonkeyPatch.context() as platform:
                if name == "names":
                    platform.setattr(sys, "platform", "darwin")
                spec.loader.exec_module(module)
            setattr(out, name, module)
        yield out


@pytest.fixture(scope="module")
def mac() -> Iterator[ModuleType]:
    with as_on_a_mac("config") as loaded:
        yield loaded.config


def test_everything_is_in_application_support(mac, monkeypatch, tmp_path):
    monkeypatch.setenv("APPDATA", str(tmp_path / "elsewhere"))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    folder = tmp_path / "Library" / "Application Support" / "tandem"
    assert mac.config_dir() == mac.data_dir() == folder
    assert mac.preferences_path() == folder / "preferences.md"
    assert mac.load() == mac.Config()  # no file yet


def test_the_hotkeys_leave_the_input_source_ones_alone(mac):
    assert mac.Config().hotkey == mac.DEFAULT_HOTKEY == "ctrl+shift+space"
    assert mac.HOTKEY_FALLBACKS == ("cmd+shift+space", "ctrl+alt+j", "ctrl+alt+k")


def test_programs_in_the_file_may_be_named_like_their_app(mac, tmp_path):
    file = tmp_path / "config.toml"
    file.write_text('[guardian]\nblock_processes = ["Slack.app", " Mail ", "zoom.us", '
                    '"SecurityAgent.bundle"]\n'
                    'review_words = ["Open.app"]\n', "utf-8")
    guardian = mac.load(file).guardian
    assert guardian.block_processes == ("slack", "mail", "zoom.us", "securityagent")
    assert guardian.review_words == ("open.app",)  # not a program


def test_the_lists_are_written_the_way_a_mac_names_programs(mac):
    cfg = mac.GuardianConfig()
    for names in (cfg.block_processes, cfg.messaging_processes, cfg.mail_processes):
        assert names and len(names) == len(set(names))
        assert all(n == n.lower().strip() and not n.endswith((".exe", ".app")) for n in names)


def test_a_mac_asks_about_everything_windows_asks_about(mac):
    cfg = mac.GuardianConfig()
    assert {"send", "delete", "move to trash", "install", "don t save"} <= set(cfg.review_words)
    assert {"pay now", "empty trash", "erase", "open anyway"} <= set(cfg.approve_words)


@on_windows
def test_windows_keeps_its_own(monkeypatch, tmp_path):
    monkeypatch.setenv("APPDATA", str(tmp_path / "r"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "l"))
    assert here.config_dir() == tmp_path / "r" / "tandem"
    assert here.data_dir() == tmp_path / "l" / "tandem"
    assert here.DEFAULT_HOTKEY == "ctrl+alt+space"
    assert here.HOTKEY_FALLBACKS == ("ctrl+shift+space", "ctrl+alt+j", "ctrl+alt+k")
    cfg = here.GuardianConfig()
    for names in (cfg.block_processes, cfg.messaging_processes, cfg.mail_processes):
        assert all(n.endswith(".exe") for n in names)
    assert not {"erase", "open anyway"} & set(cfg.approve_words)
    assert "don t save" not in cfg.review_words
    named = here.from_dict({"guardian": {"block_processes": ["Foo.app", "Calc.EXE"]}})
    assert named.guardian.block_processes == ("foo.app", "calc.exe")
