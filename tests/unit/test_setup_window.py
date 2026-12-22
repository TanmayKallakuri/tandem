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


class PC:
    """What the window can find out and change."""

    hotkey_label = "Ctrl+Alt+Space"

    def __init__(self, *, plan=READY, stored=False, check=KeyCheck.OK, stores=True, apply="",
                 finishes=True, env=False):
        self.env = env
        self.plan, self.stored, self.check = plan, stored, check
        self.stores, self.apply, self.finishes = stores, apply, finishes
        self.saved_keys, self.applied, self.ran, self.opened = [], [], [], []
        self.done = 0
        self.mics = [Mic("Windows default (Array)", ""), Mic("Headset", "Headset")]
        self.mic_opens, self.level = True, 0.0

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

    def mark_done(self):
        self.done += 1

    async def open(self, page=WELCOME, saved=None):
        self.window = w = sw.SetupWindow(self, saved or Config(), sw.SetupServices(
            plan=lambda: self.plan, check_key=self.check_key, key_stored=lambda: self.stored,
            env_key=lambda: self.env, store_key=self.store_key, mics=lambda: self.mics,
            hearing=lambda: Hearing.CPU,
            model_ready=lambda _h: False, mark_done=self.mark_done, meter=lambda: Meter(self)))
        await w._look_around()
        await idle(w)
        w._show_page(page)
        await idle(w)
        return w


async def idle(w):
    while w._tasks:
        await asyncio.gather(*w._tasks)


CLI = replace(Config(), backend="cli")  # somebody who chose their own Claude Code


def shown(widget):
    return widget.isVisibleTo(widget.window())


@pytest.fixture(autouse=True)
def no_wait(monkeypatch, qapp):
    monkeypatch.setattr(sw, "LOOK_AT_IT_S", 0)


# ------------------------------------------------------------------ Claude


@pytest.mark.parametrize("backend", ["auto", "api"])
async def test_a_plan_is_never_offered(backend):
    """Apps made for others are asked to use API keys, so only settings can choose a plan."""
    w = await PC().open(CLAUDE, replace(Config(), backend=backend))
    assert not any(shown(x) for x in (w.use_plan, w.use_key, w.sign_in))
    assert shown(w.key) and shown(w.about_key) and shown(w.get_key) and w._plan is None
    assert not w.next.isEnabled()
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
    (KeyCheck.OK, False, "Credential Manager didn't accept"),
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
