"""``tandem login`` and ``tandem set-api-key``: which account pays afterwards is said out loud."""

from __future__ import annotations

import getpass
import time
from types import SimpleNamespace

import anthropic
import pytest

from tandem import __main__ as cli
from tandem import login as lg
from tandem import onboarding
from tandem.config import Config
from tandem.host import credentials
from tandem.onboarding import KeyCheck

KEY = "sk-ant-made-up"


class Attempt:
    """A BrowserLogin that ends as ``result``, or waits to be cancelled."""

    page = "https://platform.claude.com/oauth/authorize?x=1"
    result: lg.LoginResult | None = lg.LoginResult.OK
    late = False

    def __init__(self):
        self.over = False

    def run(self):
        time.sleep(0.3)  # long enough for the link to be shown
        while self.result is None and not self.over:
            time.sleep(0.01)
        return self.result or (lg.LoginResult.OK if self.late else lg.LoginResult.CANCELLED)

    def cancel(self):
        self.over = True
        return self.late


@pytest.fixture
def pc(monkeypatch):
    state = SimpleNamespace(login=None, out=lg.LogoutResult.DONE, stored=[], backend="auto",
                            check=KeyCheck.OK, attempt=type("A", (Attempt,), {}))

    def log_out():
        if state.out is not lg.LogoutResult.STILL_THERE:
            state.login = None
        return state.out

    async def check():
        return state.check

    models = SimpleNamespace(models=SimpleNamespace(list=lambda **_k: None))
    monkeypatch.setattr(anthropic, "Anthropic", lambda **_k: models)
    monkeypatch.setattr(getpass, "getpass", lambda _prompt: KEY)
    monkeypatch.setattr(credentials, "store_key", lambda key: state.stored.append(key) or True)
    monkeypatch.setattr(lg, "saved_login", lambda: state.login)
    monkeypatch.setattr(lg, "log_out", log_out)
    monkeypatch.setattr(lg, "BrowserLogin", lambda: state.attempt())
    monkeypatch.setattr(onboarding, "check_login", check)
    monkeypatch.setattr(cli, "load", lambda: Config(backend=state.backend))
    return state


def test_a_new_key_ends_the_login(pc, capsys):
    pc.login = lg.Login(1)
    assert cli._set_api_key(remove=False) == 0 and pc.stored == [KEY] and pc.login is None
    said = capsys.readouterr().out
    assert "Logged out" in said and "will use it" in said and KEY not in said


def test_a_new_key_that_cannot_end_the_login_says_who_pays(pc, capsys):
    pc.login, pc.out = lg.Login(1), lg.LogoutResult.STILL_THERE
    assert cli._set_api_key(remove=False) == 1
    said = capsys.readouterr().out
    assert "still pays" in said and "will use it" not in said


def test_a_new_key_leaves_the_owner_on_their_plan(pc, capsys):
    pc.login, pc.backend = lg.Login(1), "cli"
    assert cli._set_api_key(remove=False) == 0 and pc.login is not None
    assert "keeps using your Claude plan" in capsys.readouterr().out


@pytest.mark.parametrize(("backend", "says"), [
    ("auto", "will use it from its next start"), ("api", "keeps using only an API key"),
    ("cli", "keeps using your Claude plan"),
])
def test_logging_in_says_whether_it_will_be_used(pc, capsys, backend, says):
    pc.backend = backend
    assert cli._login(remove=False) == 0
    said = capsys.readouterr().out
    assert says in said and Attempt.page in said  # the link, in case no browser came up


@pytest.mark.parametrize("late", [False, True])
def test_ctrl_c_cancels(pc, monkeypatch, capsys, late):
    pc.attempt.result, pc.attempt.late = None, late
    pc.attempt.page = property(lambda self: "" if self.over else interrupt())

    def interrupt():
        raise KeyboardInterrupt

    assert cli._login(remove=False) == (0 if late else 1)
    assert ("Logged in" if late else "Cancelled") in capsys.readouterr().out


@pytest.mark.parametrize(("out", "code", "says"), [
    (lg.LogoutResult.DONE, 0, "Logged out"), (lg.LogoutResult.ONLY_HERE, 0, "couldn't be told"),
    (lg.LogoutResult.STILL_THERE, 1, "couldn't be deleted"),
])
def test_logging_out(pc, capsys, out, code, says):
    pc.out = out
    assert cli._login(remove=True) == code and says in capsys.readouterr().out
