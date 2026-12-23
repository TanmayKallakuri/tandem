"""The setup window with everything it asks of the PC faked: no account, key store or mic."""

from __future__ import annotations

import asyncio
import os
import threading
from concurrent.futures import Future
from dataclasses import replace
from types import SimpleNamespace

import numpy as np
import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")

from PySide6.QtCore import QEvent, Qt
from PySide6.QtGui import QKeyEvent
from PySide6.QtWidgets import QApplication

from tandem.config import Config
from tandem.login import LoginResult, LogoutResult
from tandem.names import pick
from tandem.onboarding import Hearing, KeyCheck, Mic, PlanState, PlanStatus
from tandem.ui import setup_window as sw
from tandem.ui.setup_window import APPROVALS, CLAUDE, DONE, TRY, VOICE, WELCOME
from tandem.voice.meter import LevelMeter, loudness

READY = PlanStatus(PlanState.READY, "Max")
SIGNED_OUT = PlanStatus(PlanState.SIGNED_OUT, login_command="claude auth login")
KEY = "sk-ant-made-up"


@pytest.fixture(scope="module")
def qapp():
    yield QApplication.instance() or QApplication([])


def settled(value):
    f: Future = Future()
    f.set_result(value)
    return f


class Meter:
    def __init__(self, pc):
        self.pc = pc

    def open(self, name):
        self.pc.opened.append(name)
        return settled(self.pc.mic_opens)

    def close(self):
        self.pc.opened.append(None)
        return settled(None)

    def run(self, fn):
        return settled(fn())

    def shutdown(self):
        self.pc.opened.append("shutdown")

    def take(self):
        return self.pc.level


class BrowserLogin:
    """A login that ends when the test says how."""

    def __init__(self, pc):
        self.pc, self.page, self.ended = pc, "", threading.Event()

    def run(self):
        self.page = "https://platform.claude.com/oauth/authorize?x=1"
        self.ended.wait(10)
        self.pc.logged_in = self.pc.logged_in or self.pc.login_ends is LoginResult.OK
        return self.pc.login_ends

    def cancel(self):
        too_late = self.pc.logged_in
        if not too_late:
            self.pc.login_ends = LoginResult.CANCELLED
        self.ended.set()
        return too_late


class PC:
    """What the window can find out and change."""

    hotkey_label = "Ctrl+Alt+Space"

    def __init__(self, *, plan=READY, stored=False, check=KeyCheck.OK, stores=True, apply="",
                 finishes=True, env=False, logged_in=False, login_ends=LoginResult.OK,
                 login_works=KeyCheck.OK, logs_out=LogoutResult.DONE):
        self.env = env
        self.logged_in, self.login_ends = logged_in, login_ends
        self.login_works, self.logs_out = login_works, logs_out
        self.logins, self.may_log_out = [], threading.Event()
        self.may_log_out.set()
        self.plan, self.stored, self.check = plan, stored, check
        self.stores, self.apply, self.finishes = stores, apply, finishes
        self.saved_keys, self.applied, self.ran, self.opened = [], [], [], []
        self.done = 0
        self.mics = [Mic("Windows default (Array)", ""), Mic("Headset", "Headset")]
        self.mic_opens, self.level = True, 0.0
        self.installed, self.at_login, self.windows_agrees = True, False, True

    async def apply_setup(self, changes):
        self.applied.append(changes)
        if isinstance(self.apply, Exception):
            raise self.apply
        return self.apply

    async def run_setup_task(self, task):
        self.ran.append((task, self.window.isHidden()))
        if isinstance(self.finishes, Exception):
            raise self.finishes
        return self.finishes

    async def check_key(self, key):
        if isinstance(self.check, Exception):
            raise self.check
        return self.check

    def store_key(self, key):
        self.saved_keys.append(key)
        return self.stores

    def login(self):
        self.logins.append(BrowserLogin(self))
        return self.logins[-1]

    async def check_login(self):
        return self.login_works

    def log_out(self):
        self.logged_in = self.logged_in and self.logs_out is LogoutResult.STILL_THERE
        self.may_log_out.wait(10)
        return self.logs_out

    def mark_done(self):
        self.done += 1

    def start_at_login(self, on):
        if self.windows_agrees:
            self.at_login = on
        return self.windows_agrees

    async def open(self, page=WELCOME, saved=None):
        self.window = w = sw.SetupWindow(self, saved or Config(), sw.SetupServices(
            plan=lambda: self.plan, check_key=self.check_key, key_stored=lambda: self.stored,
            env_key=lambda: self.env, store_key=self.store_key, mics=lambda: self.mics,
            logged_in=lambda: self.logged_in, login=self.login,
            check_login=self.check_login, log_out=self.log_out,
            hearing=lambda: Hearing.CPU,
            model_ready=lambda _h: False, mark_done=self.mark_done, meter=lambda: Meter(self),
            can_start_at_login=lambda: self.installed, starts_at_login=lambda: self.at_login,
            start_at_login=self.start_at_login))
        await w._look_around()
        await idle(w)
        w._show_page(page)
        await idle(w)
        return w


async def idle(w):
    while w._tasks:
        await asyncio.gather(*w._tasks)
        await asyncio.sleep(0)  # finished ones are only taken off the list after this


CLI = replace(Config(), backend="cli")  # somebody who chose their own Claude Code


def shown(widget):
    return widget.isVisibleTo(widget.window())


@pytest.fixture(autouse=True)
def no_wait(monkeypatch, qapp):
    monkeypatch.setattr(sw, "LOOK_AT_IT_S", 0)


# ------------------------------------------------------------------ Claude


@pytest.mark.parametrize("backend", ["auto", "api"])
async def test_a_plan_is_never_offered(backend):
    """Apps made for others may not run on people's plans, so only settings can choose one."""
    w = await PC().open(CLAUDE, replace(Config(), backend=backend))
    assert not any(shown(x) for x in (w.use_plan, w.sign_in))
    assert shown(w.use_login) and shown(w.use_key) and shown(w.about_paying) and w._plan is None
    w.use_key.setChecked(True)
    assert shown(w.key) and shown(w.get_key) and not w.next.isEnabled()
    w.key.setText(KEY)
    w.save_key()
    await idle(w)
    assert w.next.isEnabled() and shown(w.replace_key) and not shown(w.get_key)


async def test_a_signed_in_plan_is_ready_to_go():
    w = await PC().open(CLAUDE, CLI)
    assert w.use_plan.isChecked() and w.next.isEnabled()
    assert "Max plan" in w.use_plan._body and not shown(w.sign_in) and not shown(w.key_box)


@pytest.mark.parametrize(("saved", "stored", "plan"), [
    ("auto", True, False), ("auto", False, False), ("cli", True, True), ("api", False, False),
])
async def test_it_opens_on_what_tandem_uses_now(saved, stored, plan):
    w = await PC(stored=stored).open(CLAUDE, replace(Config(), backend=saved))
    assert w.use_plan.isChecked() is plan


async def test_signed_out_shows_the_command_and_notices_the_sign_in():
    pc = PC(plan=SIGNED_OUT)
    w = await pc.open(CLAUDE, CLI)
    assert shown(w.command) and w.command.text() == "claude auth login"
    assert not w.next.isEnabled() and not shown(w.get_claude)
    pc.plan = READY
    w.check_again.click()
    await idle(w)
    assert w.next.isEnabled() and not shown(w.sign_in)


async def test_without_claude_code_it_offers_to_get_it():
    w = await PC(plan=PlanStatus(PlanState.MISSING)).open(CLAUDE, CLI)
    assert shown(w.get_claude) and not shown(w.command) and not w.next.isEnabled()


async def test_no_answer_about_the_plan_is_not_a_dead_end():
    w = await PC(plan=PlanStatus(PlanState.UNKNOWN)).open(CLAUDE, CLI)
    assert w.next.isEnabled() and shown(w.check_again)


@pytest.mark.parametrize(("backend", "stored", "logged_in", "login"), [
    ("auto", False, False, True), ("auto", True, False, False), ("auto", True, True, True),
    ("api", True, True, False),
])
async def test_the_browser_login_comes_first_unless_a_key_is_in_use(backend, stored, logged_in,
                                                                    login):
    w = await PC(stored=stored, logged_in=logged_in).open(
        CLAUDE, replace(Config(), backend=backend))
    assert w.use_login.isChecked() is login and w.use_key.isChecked() is not login
    assert w.next.isEnabled() is (stored or logged_in)


async def begin_login(w):
    w.log_in.click()
    while not w.copy_link.isEnabled():
        await asyncio.sleep(0.01)


async def test_logging_in_with_the_browser():
    pc = PC()
    w = await pc.open(CLAUDE)
    assert shown(w.log_in) and not shown(w.log_out) and w.unsaved() == {}
    await begin_login(w)
    w.start_login()  # a second click starts nothing
    assert len(pc.logins) == 1 and shown(w.cancel_login) and not shown(w.log_in)
    assert not w.next.isEnabled()
    w.copy_link.click()
    assert QApplication.clipboard().text() == pc.logins[0].page
    pc.logins[0].ended.set()
    await idle(w)
    assert w.next.isEnabled() and shown(w.log_out) and shown(w.add_credit)
    assert w.unsaved() == {("", "backend"): "auto"}  # the app learns of it even without "Save"


@pytest.mark.parametrize(("ends", "works", "says"), [
    *[(k, KeyCheck.OK, v) for k, v in sw.LOGIN_PROBLEMS.items()],
    (LoginResult.OK, KeyCheck.REJECTED, "refused"),
])
async def test_a_login_that_fails_says_why_and_can_be_repeated(ends, works, says):
    pc = PC(login_ends=ends, login_works=works)
    w = await pc.open(CLAUDE)
    await begin_login(w)
    pc.logins[0].ended.set()
    await idle(w)
    assert says in w.login_note.text() and shown(w.log_in) and not w.next.isEnabled()
    assert not pc.logged_in


async def test_a_login_counts_even_if_claude_cannot_be_reached_right_after():
    pc = PC(login_works=KeyCheck.OFFLINE)
    w = await pc.open(CLAUDE)
    await begin_login(w)
    pc.logins[0].ended.set()
    await idle(w)
    assert pc.logged_in and w.next.isEnabled()


@pytest.mark.parametrize("how", ["button", "window"])
async def test_a_login_can_be_cancelled(how):
    pc = PC()
    w = await pc.open(CLAUDE)
    await begin_login(w)
    if how == "button":
        w.cancel_login.click()
        await idle(w)
        assert shown(w.log_in) and w.login_note._role != "danger"
    else:
        w.close()
    assert pc.logins[0].ended.is_set() and not pc.logged_in


async def test_every_login_result_has_words():
    assert set(sw.LOGIN_PROBLEMS) == set(LoginResult) - {LoginResult.OK}


@pytest.mark.parametrize(("how", "says"), [
    (LogoutResult.DONE, "never sees"), (LogoutResult.ONLY_HERE, "couldn't be told"),
    (LogoutResult.STILL_THERE, "couldn't be deleted"),
])
async def test_logging_out(how, says):
    pc = PC(logged_in=True, logs_out=how)
    w = await pc.open(CLAUDE)
    w.log_out.click()
    await idle(w)
    out = how is not LogoutResult.STILL_THERE
    assert shown(w.log_in) is out and w.next.isEnabled() is not out
    assert says in w.login_note.text() and w.unsaved() == {("", "backend"): "auto"}


async def test_closing_while_logging_out_still_tells_the_app():
    pc = PC(logged_in=True)
    pc.may_log_out.clear()  # Anthropic takes its time
    w = await pc.open(CLAUDE)
    w.log_out.click()
    await asyncio.sleep(0.05)
    told = []
    w.closed.connect(lambda: told.append(w.unsaved()))
    w.close()
    assert told == [{("", "backend"): "auto"}] and not pc.logged_in
    pc.may_log_out.set()


async def test_logging_out_does_not_take_the_owner_off_their_plan():
    w = await PC(logged_in=True).open(CLAUDE, CLI)
    w.use_login.setChecked(True)
    w.log_out.click()
    await idle(w)
    assert w.unsaved() == {("", "backend"): "cli"}


async def test_the_check_of_an_old_login_says_nothing_about_a_new_one():
    pc = PC(logged_in=True)
    w = await pc.open(CLAUDE)

    async def slow_check():
        await w._log_out()  # meanwhile they log out, and in again
        w._logged_in = True
        return KeyCheck.REJECTED

    w._do = replace(w._do, check_login=slow_check)
    await w._try_saved_login()
    assert w._logged_in and "ran out" not in w.login_note.text()


async def test_a_login_that_ran_out_can_be_renewed_here():
    pc = PC(logged_in=True, login_works=KeyCheck.REJECTED)
    w = await pc.open(CLAUDE)
    assert "ran out" in w.login_note.text() and shown(w.log_in) and not w.next.isEnabled()
    pc.login_ends = LoginResult.TIMED_OUT  # the old one is still stored, but doesn't count
    await begin_login(w)
    pc.logins[0].ended.set()
    await idle(w)
    assert shown(w.log_in) and not w.next.isEnabled()


@pytest.mark.parametrize("too_late", [False, True])
async def test_choosing_a_key_stops_a_login_that_is_going_on(too_late):
    pc = PC(stored=True)
    w = await pc.open(CLAUDE)
    w.use_login.setChecked(True)
    await begin_login(w)
    pc.logged_in = too_late  # it had just been stored
    w.use_key.setChecked(True)
    assert pc.logins[0].ended.is_set()
    w._show_page(VOICE)
    w.go_next()
    await idle(w)
    assert w.page == TRY and not pc.logged_in and len(pc.applied) == 1


async def test_a_login_that_ends_as_the_window_closes_reaches_the_app():
    pc = PC()
    w = await pc.open(CLAUDE)
    await begin_login(w)
    pc.logged_in = True
    w.close()
    assert w.unsaved() == {("", "backend"): "auto"} and pc.done == 1


@pytest.mark.parametrize("told", [True, False])
async def test_a_key_saved_later_replaces_the_login(told):
    pc = PC(logged_in=True, logs_out=LogoutResult.DONE if told else LogoutResult.ONLY_HERE)
    w = await pc.open(CLAUDE)
    w.use_key.setChecked(True)
    w.key.setText(KEY)
    w.save_key()
    await idle(w)
    assert shown(w.problem) is not told  # the login's own note is hidden behind the key
    assert pc.saved_keys == [KEY] and not pc.logged_in and w.unsaved() == {("", "backend"): "auto"}


@pytest.mark.parametrize("works", [True, False])
async def test_choosing_a_key_ends_the_login_so_only_one_account_pays(works):
    pc = PC(stored=True, logged_in=True,
            logs_out=LogoutResult.DONE if works else LogoutResult.STILL_THERE)
    w = await pc.open(CLAUDE)
    w.use_key.setChecked(True)
    assert "logs out" in w.key_note.text()
    w._show_page(VOICE)
    w.go_next()
    await idle(w)
    assert pc.logged_in is not works and len(pc.applied) == works
    assert w.page == (TRY if works else VOICE) and shown(w.problem) is not works


async def test_a_key_is_checked_stored_and_forgotten():
    pc = PC()
    w = await pc.open(CLAUDE)
    w.use_key.setChecked(True)
    assert not w.next.isEnabled() and w.key.echoMode() is w.key.EchoMode.Password
    w.key.setText(f"  {KEY}\n")
    w.save_key_button.click()
    await idle(w)
    assert pc.saved_keys == [KEY] and w.next.isEnabled()
    assert w.key.text() == "" and not shown(w.key)  # the window doesn't keep it


@pytest.mark.parametrize(("check", "stores", "says"), [
    *[(k, True, v) for k, v in sw.KEY_PROBLEMS.items()],
    (ValueError("a proxy setting"), True, "Something went wrong"),
    (KeyCheck.OK, False, pick("Credential Manager didn't accept", "Keychain didn't accept")),
])
async def test_a_key_that_cannot_be_used_says_why(check, stores, says):
    pc = PC(check=check, stores=stores)
    w = await pc.open(CLAUDE)
    w.use_key.setChecked(True)
    w.key.setText(KEY)
    w.save_key()
    await idle(w)
    assert says in w.key_note.text() and w.key.text() == ""
    assert not w.next.isEnabled() and shown(w.key)
    assert pc.saved_keys == ([] if stores else [KEY])


def test_every_key_problem_has_words():
    assert set(sw.KEY_PROBLEMS) == set(KeyCheck) - {KeyCheck.OK}


# ------------------------------------------------------------------ voice


async def test_the_microphone_stays_closed_until_they_choose_to_talk():
    pc = PC()
    w = await pc.open(VOICE)
    assert w.type_only.isChecked() and not shown(w.mic_box)
    assert set(pc.opened) <= {None}
    w.talk.setChecked(True)
    await idle(w)
    assert pc.opened[-1] == "" and shown(w.mic_box)
    w.type_only.setChecked(True)
    assert pc.opened[-1] is None


async def test_hearing_someone_is_said():
    pc = PC()
    w = await pc.open(VOICE)
    w.talk.setChecked(True)
    await idle(w)
    assert "Say something" in w.mic_note.text()
    pc.level = 0.9
    for _ in range(w.line.HEARD_FOR):
        w.line.tick()
    assert "This microphone works" in w.mic_note.text()


@pytest.mark.parametrize(("mics", "opens", "says"), [
    ([], True, "doesn't list any"), (None, False, "couldn't be opened"),
])
async def test_a_microphone_problem_is_said(mics, opens, says):
    pc = PC()
    pc.mic_opens = opens
    pc.mics = pc.mics if mics is None else mics
    w = await pc.open(VOICE)
    w.talk.setChecked(True)
    await idle(w)
    assert says in w.mic_note.text()


@pytest.mark.parametrize(("saved", "index", "label"), [
    ("head", 1, "Headset"), ("Yeti", 2, "Yeti (not connected)"), ("", 0, "Windows default"),
])
async def test_the_saved_microphone_is_the_one_shown(saved, index, label):
    cfg = Config()
    cfg = replace(cfg, voice=replace(cfg.voice, enabled=True, mic_name=saved))
    pc = PC()
    w = await pc.open(VOICE, cfg)
    assert w.mic.currentIndex() == index and w.mic.currentText().startswith(label)
    assert ("voice", "mic_name") not in w.changes()  # looked at, not changed


async def test_a_picked_microphone_is_opened_and_saved():
    pc = PC()
    w = await pc.open(VOICE)
    w.talk.setChecked(True)
    await idle(w)
    w.mic.setCurrentIndex(1)
    w.mic.activated.emit(1)
    await idle(w)
    assert pc.opened[-1] == "Headset"
    assert w.changes()["voice", "mic_name"] == "Headset"


# ------------------------------------------------------------------ saving


@pytest.mark.parametrize(("now", "stored", "key", "talk", "backend"), [
    ("auto", True, True, True, "auto"), ("auto", True, True, False, "auto"),
    ("cli", True, False, False, "cli"), ("cli", False, False, False, "cli"),
    ("api", True, True, False, "api"), ("cli", True, True, False, "auto"),
])
async def test_what_is_saved(now, stored, key, talk, backend):
    pc = PC(stored=stored)
    w = await pc.open(CLAUDE, replace(Config(), backend=now))
    (w.use_key if key else w.use_plan).setChecked(True)
    w.go_next()
    assert w.page == APPROVALS
    w.go_next()
    (w.talk if talk else w.type_only).setChecked(True)
    await idle(w)
    w.go_next()
    await idle(w)
    assert pc.applied == [{("", "backend"): backend, ("voice", "enabled"): talk,
                           ("", "approvals"): "ask"}]
    assert pc.done == 1 and w.page == TRY
    assert pc.opened[-1] is None  # voice mode gets the microphone


@pytest.mark.parametrize("apply", ["config.toml is broken", RuntimeError("boom")])
async def test_a_failed_save_stays_here_and_says_so(apply):
    pc = PC(apply=apply)
    w = await pc.open(VOICE)
    w.talk.setChecked(True)
    await idle(w)
    w.go_next()
    await idle(w)
    assert w.page == VOICE and shown(w.problem) and pc.done == 0
    assert w.next.isEnabled() and pc.opened[-1] == ""  # listening again


@pytest.mark.parametrize("now", ["ask", "watch"])
async def test_approvals_open_on_what_is_set_and_save_what_is_picked(now):
    w = await PC().open(APPROVALS, replace(Config(), approvals=now))
    assert w.go_ahead.isChecked() is (now == "watch") and w.changes()["", "approvals"] == now
    w.go_ahead.click()
    assert w.changes()["", "approvals"] == "watch" and not w.ask_first.isChecked()


async def test_saving_does_not_undo_what_was_picked_in_the_tray_meanwhile():
    w = await PC().open(APPROVALS, replace(Config(), approvals="watch"))
    w.show_approvals("ask")
    assert w.ask_first.isChecked() and w.changes()["", "approvals"] == "ask"


def test_going_ahead_says_how_long_a_big_step_is_shown():
    assert "for 4 seconds" in sw.watch_line(4.0) and "seconds" not in sw.watch_line(0)


# ------------------------------------------------------------------ the first task


@pytest.mark.parametrize(("finishes", "title"), [
    (True, "You're set."), (False, "didn't finish"), (RuntimeError("boom"), "didn't finish"),
])
async def test_the_first_task_runs_with_the_window_out_of_the_way(finishes, title):
    pc = PC(finishes=finishes)
    w = await pc.open(TRY)
    w.show()
    w.rows[1].click()
    w.rows[0].click()  # a second click doesn't queue another
    await idle(w)
    assert pc.ran == [(sw.TASKS[1], True)]
    assert w.page == DONE and title in w.done_title.text() and not w.isHidden()
    w.close()


async def test_skipping_and_going_back():
    w = await PC().open(TRY)
    w.go_next()
    assert w.page == DONE and not shown(w.back)
    w._show_page(VOICE)
    w.go_back()
    assert w.page == APPROVALS


# ------------------------------------------------------------------ closing


@pytest.mark.parametrize(("plan", "done"), [(READY, 1), (SIGNED_OUT, 0)])
async def test_closing_early_asks_again_only_if_tandem_cannot_work(plan, done):
    pc = PC(plan=plan)
    w = await pc.open(CLAUDE, CLI)
    closed = []
    w.closed.connect(lambda: closed.append(1))
    w.key.setText(KEY)
    w.close()
    w.close()
    assert closed == [1] and pc.done == done
    assert pc.opened[-1] == "shutdown" and w.key.text() == ""


# ------------------------------------------------------------------ the level meter


@pytest.mark.parametrize(("frame", "low", "high"), [
    (np.zeros(480, np.int16), 0.0, 0.0), (np.zeros(0, np.int16), 0.0, 0.0),
    (np.full(480, 10, np.int16), 0.0, 0.0), (np.full(480, 1000, np.int16), 0.5, 0.7),
    (np.full(480, -32768, np.int16), 1.0, 1.0),
])
def test_loudness(frame, low, high):
    assert low <= loudness(frame) <= high


class Streams:
    def __init__(self, fail_start=()):
        self.open, self.most, self.threads, self.fail = set(), 0, set(), fail_start
        self.on_frame = None

    def __call__(self, device, on_frame):
        self.on_frame = on_frame

        def start():
            self.threads.add(threading.current_thread().name)
            if device in self.fail:
                raise OSError("no")
            self.open.add(device)
            self.most = max(self.most, len(self.open))

        return SimpleNamespace(start=start, stop=lambda: None,
                               close=lambda: self.open.discard(device))


def test_the_meter_has_one_microphone_open_at_a_time():
    streams = Streams(fail_start={3})
    meter = LevelMeter(stream_factory=streams, device_resolver=len)
    results = [meter.open(name) for name in ("a", "bb", "ccc", "dddd")]
    assert [r.result(5) for r in results] == [True, True, False, True]
    assert streams.open == {4} and streams.most == 1 and len(streams.threads) == 1
    streams.on_frame(np.full(480, 8000, np.int16))
    streams.on_frame(np.zeros(480, np.int16))
    assert meter.take() > 0.5 and meter.take() == 0.0  # the loudest since last time
    last = meter.close()
    meter.shutdown()
    last.result(5)
    assert streams.open == set()


# ------------------------------------------------------------------ keys that are already there


async def through(w):
    """From the Claude page: Next twice, then Save and continue."""
    w.go_next()
    w.go_next()
    await idle(w)
    w.go_next()
    await idle(w)


@pytest.mark.parametrize("check", [KeyCheck.REJECTED, None])
async def test_choosing_the_plan_never_bills_the_key_they_were_replacing(check):
    pc = PC(stored=True, check=check)
    w = await pc.open(CLAUDE, CLI)
    w.use_key.setChecked(True)
    w.replace_key.click()
    if check is not None:
        w.key.setText(KEY)
        w.save_key()
        await idle(w)
    w.use_plan.setChecked(True)
    await through(w)
    assert pc.applied[0]["", "backend"] == "cli"


async def test_the_old_key_stays_good_until_another_is_typed():
    w = await PC(stored=True).open(CLAUDE)
    w.replace_key.click()
    assert shown(w.key) and w.next.isEnabled()
    w.key.setText(KEY)
    assert not w.next.isEnabled()  # it hasn't been checked


async def test_a_key_from_the_environment_stays_in_use():
    pc = PC(env=True)
    w = await pc.open(CLAUDE, replace(Config(), backend="api"))
    assert w.use_key.isChecked() and "ANTHROPIC_API_KEY" in w.key_note.text()
    await through(w)
    assert pc.applied[0]["", "backend"] == "api"
    assert not (await PC(env=True).open(CLAUDE)).next.isEnabled()  # only with backend = "api"


async def test_enter_in_the_key_field_checks_it_and_stays_here(qapp):
    pc = PC()
    w = await pc.open(CLAUDE)
    w.use_key.setChecked(True)
    w.show()
    w.key.setFocus()
    w.key.setText(KEY)
    enter = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Return, Qt.KeyboardModifier.NoModifier)
    qapp.notify(w.key, enter)
    assert w.page == CLAUDE and w._checking_key
    again = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Return, Qt.KeyboardModifier.NoModifier)
    qapp.notify(w.focusWidget() or w, again)  # impatient
    assert w.page == CLAUDE
    await idle(w)
    assert w.page == CLAUDE and pc.saved_keys == [KEY] and w.next.isEnabled()
    w.close()


@pytest.mark.parametrize(("plan", "says"), [(False, "auto"), (True, "cli")])
async def test_closing_after_saving_a_key_says_what_to_do_with_it(plan, says):
    w = await PC().open(CLAUDE, CLI)
    assert w.unsaved() == {}
    w.use_key.setChecked(True)
    w.key.setText(KEY)
    w.save_key()
    await idle(w)
    if plan:
        w.use_plan.setChecked(True)
    left = []
    w.closed.connect(lambda: left.append(w.unsaved()))
    w.close()
    assert left == [{("", "backend"): says}]


async def test_nothing_is_left_over_once_it_was_saved():
    w = await PC().open(CLAUDE)
    w.use_key.setChecked(True)
    w.key.setText(KEY)
    w.save_key()
    await idle(w)
    await through(w)
    assert w.page == TRY and w.unsaved() == {}


async def test_two_quick_clicks_save_once():
    pc = PC()
    w = await pc.open(VOICE)
    w.go_next()
    w.go_next()
    await idle(w)
    assert len(pc.applied) == 1 and w.page == TRY


# ============================================================================ at login


async def test_the_last_page_offers_to_start_at_login():
    pc = PC()
    w = await pc.open(DONE)
    assert shown(w.at_login) and not w.at_login.isChecked()  # only if they say so
    w.at_login.click()
    assert pc.at_login and w.at_login.isChecked()
    w.at_login.click()
    assert not pc.at_login and not w.at_login.isChecked()


async def test_windows_can_refuse_to_start_tandem_at_login():
    pc = PC()
    pc.windows_agrees = False
    w = await pc.open(DONE)
    w.at_login.click()
    assert not w.at_login.isChecked() and "didn't let" in w.problem.text()


async def test_only_the_installed_app_can_start_at_login():
    pc = PC()
    pc.installed = False
    assert not shown((await pc.open(DONE)).at_login)
