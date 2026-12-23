"""The browser login: Anthropic's tool is faked, the files and the SDK are real."""

from __future__ import annotations

import hashlib
import io
import json
import subprocess
import threading
import time
import zipfile
from pathlib import Path
from types import SimpleNamespace

import anthropic
import httpx2
import pytest

from tandem import login as lg
from tandem import onboarding
from tandem.api_brain import _retryable, friendly_error
from tandem.names import pick
from tandem.onboarding import KeyCheck

from .marks import windows_only

PAGE = "https://platform.claude.com/oauth/authorize?client_id=x&state=y"


def write_login(token="made-up-token", expires_in=3600, folder=None):
    for path, content in (
        (lg._config_file(folder), {"authentication": {"type": "user_oauth", "client_id": "c",
                                                      "credentials_path": "c:/elsewhere"},
                             "base_url": "https://elsewhere.example", "workspace_id": "w"}),
        (lg._tokens_file(folder), {"type": "oauth_token", "access_token": token,
                             "refresh_token": "made-up", "expires_at": int(time.time())
                             + expires_in}),
    ):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(content), encoding="utf-8")
        path.chmod(0o600)  # like the tool; the SDK refuses a login others can read


class Ant:
    """Popen for a tool that says ``lines`` and ends with ``code``."""

    def __init__(self, lines=(f"  {PAGE}\n",), code=0, writes=True, hangs=False, late=False):
        self.lines, self.code, self.writes, self.hangs = lines, code, writes, hangs
        self.late = late  # the tokens are written although it was killed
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
        if self.writes and (self.late or not self.killed.is_set()):
            write_login(folder=Path(self.started[-1][1]["env"]["ANTHROPIC_CONFIG_DIR"]))
        return 1 if self.killed.is_set() else self.code

    def poll(self):
        return 1 if self.killed.is_set() else None

    def kill(self):
        self.killed.set()


class Logout:
    """subprocess.run for ``ant auth logout``."""

    def __init__(self, outcome=0, stderr=""):
        self.outcome, self.stderr, self.ran = outcome, stderr, []

    def __call__(self, command, **kwargs):
        folder = Path(kwargs["env"]["ANTHROPIC_CONFIG_DIR"])
        self.ran.append((command[1:3], lg._tokens_file(folder).is_file()))
        assert lg.saved_login() is None  # tandem has forgotten it before anything slow happens
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return SimpleNamespace(returncode=self.outcome, stderr=self.stderr)


def files():
    return sorted(p.relative_to(lg.login_dir()).as_posix()
                  for p in lg.login_dir().rglob("*") if p.is_file())


def attempt(ant, opened=None, tool=lambda: "ant.exe", run=None):
    return lg.BrowserLogin(get_tool=tool, popen=ant, run=run or Logout(),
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
    assert list(ours) == ["ANTHROPIC_CONFIG_DIR"]
    assert files() == ["configs/tandem.json", "credentials/tandem.json"]  # nothing left over
    stored = lg._config_file().read_text(encoding="utf-8")
    assert "elsewhere" not in stored and "credentials_path" not in stored


def test_logging_in_again_is_a_new_login():
    write_login()
    before = lg.saved_login()
    time.sleep(0.05)
    assert attempt(Ant(writes=False)).run() is lg.LoginResult.FAILED
    assert lg.saved_login() == before  # an attempt that fails doesn't harm the old one
    assert attempt(Ant()).run() is lg.LoginResult.OK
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
    ant, ended = Ant(hangs=True), []
    login = attempt(ant)
    threading.Timer(0.05, lambda: ended.append(login.cancel())).start()
    assert login.run() is lg.LoginResult.CANCELLED and ant.killed.is_set() and ended == [False]
    early = attempt(unused := Ant())
    early.cancel()
    assert early.run() is lg.LoginResult.CANCELLED and not unused.started


def test_no_login_survives_a_cancel(tool):
    """The tool had stored the tokens already, but not come to its end."""
    ant, logout = Ant(hangs=True, late=True), Logout()
    login = attempt(ant, run=logout)
    threading.Timer(0.05, login.cancel).start()
    assert login.run() is lg.LoginResult.CANCELLED
    assert logout.ran == [(["auth", "logout"], True)]  # and Anthropic hears of it
    assert lg.saved_login() is None and files() == []


def test_a_cancel_that_comes_too_late_says_so():
    login = attempt(Ant())
    assert login.run() is lg.LoginResult.OK and login.cancel() is True
    assert lg.saved_login() is not None


# ------------------------------------------------------------------ the tool


@pytest.fixture
def archive(monkeypatch):
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as packed:
        packed.writestr(pick("ant.exe", "ant"), b"the tool")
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
    assert await onboarding.check_login() is KeyCheck.REJECTED


@pytest.mark.parametrize(("status", "check", "says", "again"), [
    (400, KeyCheck.REJECTED, "choose Setup", False), (429, KeyCheck.FAILED, "Rate limited", False),
    (503, KeyCheck.FAILED, "(503)", True),
])
async def test_a_login_that_cannot_be_renewed(monkeypatch, status, check, says, again):
    """Only a refusal means it ran out; a service that is down does not."""
    write_login(expires_in=-60)
    seen = []

    def post(_client, url, **_kwargs):  # the SDK renews with a client of its own
        seen.append(httpx2.URL(url).host)
        return httpx2.Response(status, json={"error": "invalid_grant"})

    monkeypatch.setattr(httpx2.Client, "post", post)
    assert await onboarding.check_login() is check
    assert seen == ["api.anthropic.com"]
    async with anthropic.AsyncAnthropic(**lg.saved_login().client_options(), max_retries=0) as c:
        with pytest.raises(anthropic.WorkloadIdentityError) as caught:
            await c.models.list()
    assert says in friendly_error(caught.value) and _retryable(caught.value) is again


@pytest.mark.parametrize("error", [
    anthropic.CredentialsError("gone"), anthropic.WorkloadIdentityError("invalid_grant"),
])
def test_a_login_that_ran_out_points_to_setup(error):
    assert "choose Setup" in friendly_error(error)


# ------------------------------------------------------------------ logging out


@pytest.fixture
def tool(monkeypatch):
    monkeypatch.setattr(lg, "find_ant", lambda: "ant.exe")


@pytest.mark.parametrize(("logout", "result"), [
    (Logout(), lg.LogoutResult.DONE),
    (Logout(1), lg.LogoutResult.ONLY_HERE),
    (Logout(0, "Warning: could not revoke the token"), lg.LogoutResult.ONLY_HERE),
    (Logout(subprocess.TimeoutExpired("ant", 1)), lg.LogoutResult.ONLY_HERE),
])
def test_logging_out_deletes_the_login_whatever_the_tool_says(tool, logout, result):
    write_login()
    (lg.login_dir() / "theirs.txt").write_text("keep", encoding="utf-8")
    assert lg.log_out(logout) is result and lg.saved_login() is None
    assert logout.ran == [(["auth", "logout"], True)] and files() == ["theirs.txt"]


def test_logging_out_without_the_tool_or_without_a_login(monkeypatch):
    logout = Logout()
    assert lg.log_out(logout) is lg.LogoutResult.DONE
    monkeypatch.setattr(lg, "find_ant", lambda: None)
    write_login()
    assert lg.log_out(logout) is lg.LogoutResult.ONLY_HERE and files() == []
    assert lg.log_out(logout) is lg.LogoutResult.DONE and logout.ran == []


def test_logging_out_also_clears_up_after_a_crash(tool):
    write_login(folder=lg._side_folder("new-"))
    logout = Logout()
    assert lg.log_out(logout) is lg.LogoutResult.DONE and files() == [] and len(logout.ran) == 1


@windows_only
def test_a_login_that_cannot_be_deleted(tool, monkeypatch):
    monkeypatch.setattr(lg, "MOVE_TRIES", 2)
    write_login()
    with lg._tokens_file().open("rb"):  # Windows doesn't move an open file
        assert lg.log_out(Logout()) is lg.LogoutResult.STILL_THERE
        assert lg.saved_login() is not None
    assert lg.log_out(Logout()) is lg.LogoutResult.DONE
