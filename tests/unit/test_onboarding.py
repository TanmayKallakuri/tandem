"""First-run setup logic: no window, no microphone, no account, no real settings folder."""

from __future__ import annotations

import json
import subprocess
import tomllib
from types import SimpleNamespace
from typing import Any

import anthropic
import httpx2
import pytest

from tandem import onboarding as ob
from tandem.config import ConfigError, config_dir, load

from .marks import windows_only, with_claude_code


@pytest.fixture(autouse=True)
def appdata(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path))
    return tmp_path


# ------------------------------------------------------------------ done or not


def test_setup_is_done_once_marked():
    assert not ob.is_done()
    ob.mark_done()
    assert ob.is_done()
    assert json.loads((config_dir() / ob.MARKER).read_text())["version"] == 1


def test_an_unwritable_folder_does_not_stop_anyone(appdata):
    config_dir().parent.mkdir(parents=True, exist_ok=True)
    config_dir().write_text("a file where the folder should be")
    ob.mark_done()
    assert not ob.is_done()


# ------------------------------------------------------------------ the plan


def _cli(out: str | Exception, seen: list[Any] | None = None):
    def run(argv, **kw):
        if seen is not None:
            seen.append((argv, kw))
        if isinstance(out, Exception):
            raise out
        return SimpleNamespace(stdout=out, returncode=0)
    return run


@pytest.fixture
def claude(monkeypatch):
    monkeypatch.setattr(ob, "find_claude", lambda: r"C:\sdk dir\claude.exe")
    monkeypatch.setattr(ob, "_on_path", lambda: None)


@pytest.mark.parametrize(("answer", "state", "plan"), [
    ({"loggedIn": True, "authMethod": "claude.ai", "subscriptionType": "max"},
     ob.PlanState.READY, "Max"),
    ({"loggedIn": True, "authMethod": "claude.ai"}, ob.PlanState.READY, ""),
    ({"loggedIn": True, "authMethod": "api_key"}, ob.PlanState.OTHER, ""),
    ({"loggedIn": False, "authMethod": "none"}, ob.PlanState.SIGNED_OUT, ""),
    ({"loggedIn": "yes"}, ob.PlanState.SIGNED_OUT, ""),
])
@with_claude_code
def test_plan_status_reads_the_answer(claude, answer, state, plan):
    got = ob.plan_status(_cli(json.dumps(answer)))
    assert (got.state, got.plan) == (state, plan)
    assert got.usable == (state in (ob.PlanState.READY, ob.PlanState.OTHER))


@pytest.mark.parametrize("out", ["", "not json", "[]", OSError("denied"),
                                 subprocess.TimeoutExpired("claude", 20)])
@with_claude_code
def test_plan_status_never_raises(claude, out):
    assert ob.plan_status(_cli(out)).state is ob.PlanState.UNKNOWN


@with_claude_code
def test_plan_status_asks_about_the_person_not_the_environment(claude, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "y")
    seen: list[Any] = []
    ob.plan_status(_cli("{}", seen))
    argv, kw = seen[0]
    assert argv[1:] == ["auth", "status", "--json"]
    assert "ANTHROPIC_API_KEY" not in kw["env"] and "ANTHROPIC_AUTH_TOKEN" not in kw["env"]


@with_claude_code
def test_plan_status_keeps_account_details_out_of_the_log(claude, caplog):
    answer = {"loggedIn": True, "authMethod": "claude.ai", "email": "someone@example.com",
              "orgName": "Example Org"}
    with caplog.at_level("DEBUG"):
        got = ob.plan_status(_cli(json.dumps(answer)))
        ob.plan_status(_cli("someone@example.com is not json"))
    assert "example" not in caplog.text.lower() and "example" not in repr(got).lower()


@with_claude_code
def test_no_claude_code_at_all(monkeypatch):
    monkeypatch.setattr(ob, "find_claude", lambda: None)
    assert ob.plan_status(_cli("{}")).state is ob.PlanState.MISSING


@windows_only
def test_login_command_names_the_copy_that_will_be_used(monkeypatch):
    monkeypatch.setattr(ob, "_on_path", lambda: None)
    assert ob.login_command(r"C:\sdk dir\claude.exe") == r'& "C:\sdk dir\claude.exe" auth login'
    monkeypatch.setattr(ob, "_on_path", lambda: r"C:\bin\claude.exe")
    assert ob.login_command(r"C:\sdk dir\claude.exe") == "claude auth login"


@windows_only
def test_path_lookup_ignores_relative_entries(tmp_path, monkeypatch):
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "claude.exe").write_bytes(b"")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PATH", "bin")
    assert ob._on_path() is None
    monkeypatch.setenv("PATH", str(tmp_path / "bin"))
    assert ob._on_path() == str(tmp_path / "bin" / "claude.exe")


# ------------------------------------------------------------------ an API key

FAKE_KEY = "sk-ant-made-up-for-this-test"


def _client(error: Exception | None, made: list[Any]):
    class Client:
        def __init__(self, **kw):
            self.kw, self.closed = kw, False
            self.models = SimpleNamespace(list=self._list)
            made.append(self)

        async def _list(self, **kw):
            if error:
                raise error

        async def close(self):
            self.closed = True
    return Client


def _status(cls, code):
    req = httpx2.Request("GET", "https://example.invalid/v1/models")
    return cls("no", response=httpx2.Response(code, request=req), body=None)


@pytest.mark.parametrize(("error", "result"), [
    (None, ob.KeyCheck.OK),
    (_status(anthropic.AuthenticationError, 401), ob.KeyCheck.REJECTED),
    (_status(anthropic.PermissionDeniedError, 403), ob.KeyCheck.REJECTED),
    (_status(anthropic.InternalServerError, 500), ob.KeyCheck.FAILED),
    (anthropic.APIConnectionError(request=httpx2.Request("GET", "https://example.invalid")),
     ob.KeyCheck.OFFLINE),
])
async def test_check_key(error, result, caplog):
    made: list[Any] = []
    with caplog.at_level("DEBUG"):
        assert await ob.check_key(f"  {FAKE_KEY}\n", _client(error, made)) is result
    assert made[0].kw["api_key"] == FAKE_KEY and made[0].closed
    assert FAKE_KEY not in caplog.text


@pytest.mark.parametrize("key", ["", "hello", "sk-other-123", "sk-ant-with\nbreak", "sk-ant-é"])
async def test_a_malformed_key_is_never_sent(key):
    made: list[Any] = []
    assert await ob.check_key(key, _client(None, made)) is ob.KeyCheck.MALFORMED
    assert made == []


# ------------------------------------------------------------------ microphones


def _dev(name, api, inputs=1):
    return {"name": name, "hostapi": api, "max_input_channels": inputs}


APIS = [{"name": "MME", "default_input_device": 1},
        {"name": "Windows DirectSound", "default_input_device": 3},
        {"name": "Windows WASAPI", "default_input_device": 6}]
DEVICES = [_dev("Microsoft Sound Mapper - Input", 0), _dev("Microphone (2- Desk Webcam Prem", 0),
           _dev("Speakers", 0, 0),
           _dev("Primary Sound Capture Driver", 1),
           _dev("Microphone (2- Desk Webcam Premium)", 1), _dev("Microphone Array (Laptop)", 1),
           _dev("Microphone (2- Desk Webcam Premium)", 2)]


@windows_only
def test_each_microphone_is_listed_once_by_its_full_name():
    mics = ob.list_mics(DEVICES, APIS)
    assert mics == [
        ob.Mic("Windows default (Microphone (2- Desk Webcam Premium))", ""),
        ob.Mic("Microphone (2- Desk Webcam Premium)", "Microphone (2- Desk Webcam Premium)"),
        ob.Mic("Microphone Array (Laptop)", "Microphone Array (Laptop)")]


def test_every_listed_name_is_one_the_app_can_find(monkeypatch):
    import sys

    monkeypatch.setitem(sys.modules, "sounddevice",
                        SimpleNamespace(query_devices=lambda: DEVICES))
    from tandem.voice.session import find_input_device

    for mic in ob.list_mics(DEVICES, APIS)[1:]:
        i = find_input_device(mic.name)
        assert i is not None and DEVICES[i]["name"] == mic.name


@windows_only
def test_microphones_without_directsound_or_at_all():
    assert [m.name for m in ob.list_mics(DEVICES[:3], APIS[:1])] == [
        "", "Microphone (2- Desk Webcam Prem"]
    assert ob.list_mics([], APIS[:1]) == []
    assert ob.list_mics([], []) == []


@pytest.mark.parametrize(("card", "libraries", "want", "device"), [
    (False, True, ob.Hearing.CPU, "cpu"),
    (True, True, ob.Hearing.GPU, "cuda"),
    (True, False, ob.Hearing.GPU_NEEDS_LIBRARIES, "cpu"),
])
@windows_only
def test_hearing_says_what_speech_recognition_then_uses(monkeypatch, card, libraries, want,
                                                        device):
    from tandem.voice import stt

    monkeypatch.setattr(stt, "has_nvidia_gpu", lambda: card)
    monkeypatch.setattr(stt, "has_cuda_libraries", lambda: libraries)
    assert ob.hearing() is want
    assert stt.resolve_device("auto") == device


# ------------------------------------------------------------------ saving


FILE = '''# my settings
speed = "careful"   # I like it slow
hotkey = "ctrl+alt+j"

[voice]
enabled = false  # not yet
# mic_name = "old"

[guardian]
block_processes = [
  "bank.exe",
]
'''


def test_edit_changes_only_what_was_asked():
    out = ob.edit_toml(FILE, {("", "backend"): "cli", ("voice", "enabled"): True,
                              ("voice", "mic_name"): "Mic \"A\" (Realtek(R))"})
    kept = [line for line in FILE.splitlines() if "enabled" not in line]
    assert [line for line in out.splitlines() if line in kept] == kept
    assert "enabled = true  # not yet" in out
    data = tomllib.loads(out)
    assert data["backend"] == "cli" and data["speed"] == "careful"
    assert data["voice"] == {"enabled": True, "mic_name": 'Mic "A" (Realtek(R))'}
    assert data["guardian"] == {"block_processes": ["bank.exe"]}
    # and again: values are replaced, not repeated
    again = ob.edit_toml(out, {("", "backend"): "auto", ("voice", "mic_name"): ""})
    assert again.count("backend") == 1 and tomllib.loads(again)["voice"]["mic_name"] == ""


@pytest.mark.parametrize("text", ["", "[voice]\n", "[voice]\nrate = 2\n\n\n[guardian]\n",
                                  'speed = "fastest"', "[ voice ] # talk\nenabled=false\n"])
def test_edit_handles_every_starting_point(text):
    out = ob.edit_toml(text, {("", "backend"): "auto", ("voice", "enabled"): True})
    data = tomllib.loads(out)
    assert data["backend"] == "auto" and data["voice"]["enabled"] is True


def test_edit_keeps_windows_line_endings():
    out = ob.edit_toml(FILE.replace("\n", "\r\n"), {("voice", "enabled"): True})
    assert out.count("\n") == out.count("\r\n") > 5


@pytest.mark.parametrize("text", [
    "speed = \n",  # broken already
    'voice = { enabled = false }\n',  # an inline table: a [voice] header would clash
    'note = """\nbackend = "x"\n"""\n',  # looks like a setting, is text
])
def test_edit_refuses_what_it_cannot_do_safely(text):
    with pytest.raises(ConfigError):
        ob.edit_toml(text, {("", "backend"): "auto", ("voice", "enabled"): True})


def test_save_writes_a_file_tandem_loads(appdata):
    ob.save_settings({("", "backend"): "cli", ("voice", "enabled"): True,
                      ("", "approvals"): "watch"})
    assert load().approvals == "watch"
    cfg = load()
    assert cfg.backend == "cli" and cfg.voice.enabled
    assert [p.name for p in config_dir().iterdir()] == ["config.toml"]  # no temp file left


def test_save_never_leaves_a_file_tandem_would_refuse(appdata):
    ob.save_settings({("voice", "enabled"): True})
    before = (config_dir() / "config.toml").read_bytes()
    with pytest.raises(ConfigError):
        ob.save_settings({("", "backend"): "something else"})
    assert (config_dir() / "config.toml").read_bytes() == before


@pytest.mark.parametrize("raw", [
    'backend = "auto"  # f\u00fcr mich\n'.encode("cp1252"),  # saved by an old editor
    'backend = "auto"\n'.encode("utf-16"),
    b"backend = \n",
])
def test_a_settings_file_that_cannot_be_read_is_left_alone(appdata, raw):
    config_dir().mkdir(parents=True, exist_ok=True)
    (config_dir() / "config.toml").write_bytes(raw)
    with pytest.raises(ConfigError, match="mistake"):
        ob.save_settings({("voice", "enabled"): True})
    assert (config_dir() / "config.toml").read_bytes() == raw


def test_brain_setting():
    assert ob.brain_setting("plan", now="cli") == "cli"
    assert ob.brain_setting("key", now="cli") == "auto"
    assert ob.brain_setting("key", now="auto") == "auto"
    assert ob.brain_setting("key", now="api") == "api"  # they wrote it themselves
