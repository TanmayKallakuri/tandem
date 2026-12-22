"""The browser login: Anthropic's tool is faked, the files and the SDK are real."""

from __future__ import annotations

import hashlib
import io
import json
import subprocess
import threading
import time
import zipfile
from types import SimpleNamespace

import anthropic
import httpx2
import pytest

from tandem import login as lg
from tandem import onboarding
from tandem.api_brain import friendly_error
from tandem.onboarding import KeyCheck

PAGE = "https://platform.claude.com/oauth/authorize?client_id=x&state=y"


def write_login(token="made-up-token", expires_in=3600):
    for path, content in (
        (lg._config_file(), {"authentication": {"type": "user_oauth", "client_id": "c"},
                             "base_url": "https://elsewhere.example", "workspace_id": "w"}),
        (lg._tokens_file(), {"type": "oauth_token", "access_token": token,
                             "refresh_token": "made-up", "expires_at": int(time.time())
                             + expires_in}),
    ):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(content), encoding="utf-8")


class Ant:
    """Popen for a tool that says ``lines`` and ends with ``code``."""

    def __init__(self, lines=(f"  {PAGE}\n",), code=0, writes=True, hangs=False):
        self.lines, self.code, self.writes, self.hangs = lines, code, writes, hangs
        self.killed = threading.Event()
        self.started = []

    def __call__(self, command, **kwargs):
        self.started.append((command, kwargs))
        return self

    @property
    def stderr(self):
        yield from self.lines
        if self.hangs:
            self.killed.wait(10)

    def wait(self):
        if self.writes and not self.killed.is_set():
            write_login()
        return 1 if self.killed.is_set() else self.code

    def poll(self):
        return 1 if self.killed.is_set() else None

    def kill(self):
        self.killed.set()


def attempt(ant, opened=None, tool=lambda: "ant.exe"):
    return lg.BrowserLogin(get_tool=tool, popen=ant,
                           open_page=(opened if opened is not None else []).append)


# ------------------------------------------------------------------ logging in


def test_it_opens_the_page_and_finds_the_login(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "somebody's")
    monkeypatch.setenv("ANTHROPIC_CONSOLE_URL", "https://elsewhere.example")
    ant, opened = Ant(), []
    login = attempt(ant, opened)
    assert lg.saved_login() is None
    assert login.run() is lg.LoginResult.OK
    assert opened == [PAGE] and login.page == PAGE and lg.saved_login() is not None
    command, kwargs = ant.started[0]
    assert command[1:5] == ["auth", "login", "--profile", "tandem"]
    ours = {k: v for k, v in kwargs["env"].items() if k.upper().startswith("ANTHROPIC_")}
    assert ours == {"ANTHROPIC_CONFIG_DIR": str(lg.login_dir())}


def test_logging_in_again_is_a_new_login():
    write_login()
    before = lg.saved_login()
    time.sleep(0.05)
    assert attempt(Ant(writes=False)).run() is lg.LoginResult.OK
    assert lg.saved_login() != before


@pytest.mark.parametrize("line", [
    "see https://elsewhere.example/oauth/authorize", "https://platform.claude.com.evil.example/",
    "http://platform.claude.com/oauth/authorize", "file:///c:/windows/notepad.exe",
])
def test_no_other_page_is_ever_opened(line):
    opened = []
    attempt(Ant(lines=(line,)), opened).run()
    assert opened == []


@pytest.mark.parametrize(("ant", "result"), [
    (Ant(lines=("timed out waiting for authorization\n",), code=1, writes=False),
     lg.LoginResult.TIMED_OUT),
    (Ant(code=1, writes=False), lg.LoginResult.FAILED),
    (Ant(writes=False), lg.LoginResult.FAILED),  # says it worked, but there is nothing
])
def test_a_login_that_does_not_work(ant, result):
    assert attempt(ant).run() is result and lg.saved_login() is None


@pytest.mark.parametrize(("error", "result"), [
    (TimeoutError(), lg.LoginResult.OFFLINE), (ValueError("another file"), lg.LoginResult.FAILED),
    (zipfile.BadZipFile(), lg.LoginResult.FAILED),
])
def test_without_the_tool(error, result):
    def tool():
        raise error
    ant = Ant()
    assert attempt(ant, tool=tool).run() is result and not ant.started


def test_no_browser_is_not_the_end():
    def no_browser(_url):
        raise OSError("nothing opens links here")
    login = lg.BrowserLogin(get_tool=lambda: "ant.exe", popen=Ant(), open_page=no_browser)
    assert login.run() is lg.LoginResult.OK and login.page == PAGE


def test_cancelling():
    ant = Ant(hangs=True)
    login = attempt(ant)
    threading.Timer(0.05, login.cancel).start()
    assert login.run() is lg.LoginResult.CANCELLED and ant.killed.is_set()
    early = attempt(unused := Ant())
    early.cancel()
    assert early.run() is lg.LoginResult.CANCELLED and not unused.started


# ------------------------------------------------------------------ the tool


@pytest.fixture
def archive(monkeypatch):
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as packed:
        packed.writestr("ant.exe", b"the tool")
    monkeypatch.setattr(lg, "ANT_ZIP_SHA256", hashlib.sha256(data.getvalue()).hexdigest())
    monkeypatch.setattr(lg, "ANT_EXE_SHA256", hashlib.sha256(b"the tool").hexdigest())
    return data.getvalue()


def test_the_tool_is_downloaded_once_and_checked_every_time(archive):
    fetched = []

    def fetch(url):
        fetched.append(url)
        return archive

    exe = lg.get_ant(fetch)
    assert exe.read_bytes() == b"the tool" and fetched == [lg.ANT_URL]
    assert lg.get_ant(fetch) == exe and len(fetched) == 1
    exe.write_bytes(b"something else")
    assert lg.find_ant() is None
    assert lg.get_ant(fetch).read_bytes() == b"the tool" and len(fetched) == 2


def test_another_file_is_refused(archive):
    with pytest.raises(ValueError):
        lg.get_ant(lambda _url: archive + b"x")
    assert lg.find_ant() is None and not list((lg.data_dir()).glob("tools/*"))


# ------------------------------------------------------------------ using it


async def test_the_sdk_sends_the_login_and_nothing_of_the_environment(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "somebody's")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://elsewhere.example")
    write_login()
    seen = []

    def answer(request):
        seen.append(request)
        return httpx2.Response(200, json={"data": [], "has_more": False})

    def client(**options):
        return anthropic.AsyncAnthropic(
            **options, http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(answer)))

    assert await onboarding.check_login(client) is KeyCheck.OK
    assert seen[0].url.host == "api.anthropic.com" and "x-api-key" not in seen[0].headers
    assert seen[0].headers["authorization"] == "Bearer made-up-token"


async def test_a_login_that_cannot_be_used():
    assert await onboarding.check_login() is KeyCheck.REJECTED  # there is none
    write_login()
    lg._config_file().write_text("{}", encoding="utf-8")
    assert await onboarding.check_login() is KeyCheck.FAILED


@pytest.mark.parametrize("error", [
    anthropic.CredentialsError("gone"), anthropic.WorkloadIdentityError("invalid_grant"),
])
def test_a_login_that_ran_out_points_to_setup(error):
    assert "choose Setup" in friendly_error(error)


# ------------------------------------------------------------------ logging out


@pytest.mark.parametrize("outcome", [0, 1, subprocess.TimeoutExpired("ant", 1), None])
def test_logging_out_deletes_our_files_whatever_the_tool_says(monkeypatch, outcome):
    write_login()
    (lg.login_dir() / "theirs.txt").write_text("keep", encoding="utf-8")
    monkeypatch.setattr(lg, "find_ant", lambda: None if outcome is None else "ant.exe")
    ran = []

    def run(command, **_kwargs):
        ran.append(command)
        if isinstance(outcome, Exception):
            raise outcome
        return SimpleNamespace(returncode=outcome)

    assert lg.log_out(run) and lg.saved_login() is None
    assert [c[1:3] for c in ran] == ([] if outcome is None else [["auth", "logout"]])
    left = [p.name for p in lg.login_dir().rglob("*") if p.is_file()]
    assert left == ["theirs.txt"]
