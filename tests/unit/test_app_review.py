"""App behaviour around review fixes, without Qt widgets: the fast lane during a running
task, request serialisation, spoken approvals, the listening fade and the voice prompt."""

from __future__ import annotations

import asyncio
import time
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

pytest.importorskip("PySide6")

from tandem import app as app_mod
from tandem import fastlane
from tandem.app import App
from tandem.config import Config
from tandem.contracts import SessionState, Verdict
from tandem.control import Control
from tandem.takeover import WatchLogic
from tandem.tips import SpeedTip
from tandem.voice.intents import IntentKind, classify

from .marks import windows_only


class Surface:
    def __init__(self):
        self.states, self.notes = [], []
        self._state = SessionState.IDLE

    def set_state(self, state, text=""):
        self._state = state
        self.states.append(state)

    def narrate(self, text):
        self.notes.append(text)

    def set_monitor(self, m):
        pass


def make_app(*, running=False) -> App:
    app = App.__new__(App)
    app.cfg = Config()
    app.control = Control()
    app.surface = app.qt_surface = Surface()
    app.watchdog = SimpleNamespace(set_session_active=lambda on: None, arm=lambda: None,
                                   disarm=lambda: None)
    app.screen = SimpleNamespace(select_monitor=lambda m: None)
    app.event_log = lambda e: None
    app.voice = None
    app.fast_lane = None
    app.task = SimpleNamespace(done=lambda: False) if running else None
    app._awake_until = 0.0
    app._listening_token = 0
    app._submit_lock = asyncio.Lock()
    app._local_running = False
    app._interrupts = 0
    app._requesting = False
    app._request_asked = 0
    app._stopped_at = 0.0
    app._closing = False
    app.setup, app._retired, app._live = None, set(), True
    app._applying = app._settling = app.tray_server = None
    app._key_due = False
    app.speed_tip, app.speed_card = SpeedTip(), None
    app.on_task_done = None
    app.hooks_ok = True
    return app


class Lane:
    def __init__(self):
        self.calls = []

    async def try_handle(self, text, *, mid_task=False, aborted=None):
        self.calls.append((text, mid_task))
        await asyncio.sleep(0.01)
        return None

    async def open_then(self, text, *, aborted=None):
        return None


@pytest.mark.parametrize("how", ["pause", "stop"])
async def test_fast_lane_skipped_when_user_has_the_controls(how):
    app = make_app(running=True)
    app.fast_lane = Lane()
    app.control.takeover("esc") if how == "pause" else app.control.stop()
    assert await app._try_fast("switch to outlook", mid_task=True) is False
    assert app.fast_lane.calls == []


async def test_local_actions_refused_while_a_task_runs():
    app = make_app(running=True)
    app.control.takeover("esc")
    with pytest.raises(RuntimeError):
        await app._run_local_actions([{"action": "key", "text": "ctrl+c"}])
    assert app.control.paused and app.surface.states == []


async def test_second_request_waits_and_becomes_a_steer():
    app = make_app()
    app.fast_lane = Lane()
    started, steered = [], []
    begun = [False]

    async def steer(text):
        if not begun[0]:  # the brain has not taken its lock yet
            begun[0] = True
            return False
        steered.append(text)
        return True

    def start_task(text, speed=None):
        started.append(text)
        app.task = SimpleNamespace(done=lambda: False)

    app.brain = SimpleNamespace(steer=steer)
    app.start_task = start_task
    await asyncio.gather(app._submit("first one"), app._submit("second one"))
    assert started == ["first one"] and steered == ["second one"]


def voice_app(*, asked_ago: float | None, awake: bool = False, verdict=Verdict.REVIEW):
    app = make_app()
    pressed = []
    app.qt_reviewer = SimpleNamespace(pending=True, press=pressed.append)
    app.reviewer = SimpleNamespace(
        review_started_at=None if asked_ago is None else time.monotonic() - asked_ago,
        review_verdict=verdict)
    if awake:
        app._awake_until = time.monotonic() + 60
    return app, pressed


@pytest.mark.parametrize(("text", "asked_ago", "spoke_ago", "awake", "want"), [
    ("yes", 5.0, 1.0, False, ["primary"]),
    ("no", 5.0, 1.0, False, ["secondary"]),
    ("yes", 1.0, 3.0, True, []),          # said before the card went up
    ("yes", 40.0, 1.0, False, []),        # old card, not addressed
    ("yes", 40.0, 1.0, True, ["primary"]),
    ("Hey Claude, yes", 40.0, 1.0, False, ["primary"]),
])
def test_spoken_approvals(text, asked_ago, spoke_ago, awake, want):
    app, pressed = voice_app(asked_ago=asked_ago, awake=awake)
    app.on_utterance(text, time.monotonic() - spoke_ago)
    assert pressed == want


def test_the_app_knows_when_someone_is_talking():
    app = make_app()
    app.tray = None
    for state, talking in (("hearing", True), ("transcribing", True), ("listening", False),
                           ("speaking", False), ("off", False)):
        app.on_voice_state(state)
        assert app.hearing_words() is talking


@pytest.mark.parametrize(("text", "awake", "want"), [
    ("yes", False, []), ("yes", True, []), ("go ahead", True, []),
    ("Hey Claude, yes", False, ["primary"]), ("no", False, ["secondary"]),
])
def test_only_a_yes_meant_for_claude_approves_a_payment(text, awake, want):
    """A video or a phone call in the room says "yes" too."""
    app, pressed = voice_app(asked_ago=5.0, awake=awake, verdict=Verdict.APPROVE)
    app.on_utterance(text, time.monotonic() - 1.0)
    assert pressed == want


@pytest.mark.parametrize("verdict", [Verdict.REVIEW, Verdict.APPROVE])
@pytest.mark.parametrize("text", ["no no no", "wait wait", "Wait, wait!", "stop don't",
                                  "don't buy it", "Don\u2019t send that", "please not that one",
                                  "hang on a minute", "hey that is wrong",
                                  "that isn't right"])
def test_anything_that_sounds_like_a_no_stops_the_step(text, verdict):
    app, pressed = voice_app(asked_ago=5.0, verdict=verdict)
    app.on_utterance(text, time.monotonic() - 1.0)
    assert pressed == ["secondary"]


@pytest.mark.parametrize(("text", "asked_ago", "verdict"), [
    ("open my notes", 5.0, Verdict.REVIEW),  # no "no" in it
    ("don't buy it", 0.5, Verdict.REVIEW),  # said before the card went up
    ("don't buy it", 40.0, Verdict.REVIEW),  # an old card, and not said to Claude
    ("I'm not done yet", 5.0, Verdict.HANDOFF),  # their own turn: nothing to refuse
])
def test_other_talk_does_not_answer_the_card(text, asked_ago, verdict):
    app, pressed = voice_app(asked_ago=asked_ago, verdict=verdict)
    app.on_utterance(text, time.monotonic() - 1.0)
    assert pressed == []


@pytest.mark.parametrize(("spoke_ago", "verdict", "approvals", "want"), [
    (3.0, Verdict.REVIEW, "watch", ["secondary"]),  # they saw it coming
    (3.0, Verdict.REVIEW, "ask", []),  # there, moving to the card holds it
    (3.0, Verdict.HANDOFF, "watch", []),
    (30.0, Verdict.REVIEW, "watch", []),  # about something else by now
])
def test_a_no_that_began_just_before_the_card(spoke_ago, verdict, approvals, want):
    app, pressed = voice_app(asked_ago=1.0, verdict=verdict)
    app.cfg = replace(app.cfg, approvals=approvals)
    app.on_utterance("no no no", time.monotonic() - spoke_ago)
    assert pressed == want


@pytest.mark.parametrize("ends", ["nothing", "task"])
async def test_esc_works_while_a_request_is_still_being_prepared(ends):
    app = talking_app(running=False)
    active = []
    app.watchdog = SimpleNamespace(set_session_active=active.append)

    async def prepare(text, speed, asked):
        assert active == [True]
        app.on_esc_once()
        assert "Esc again" in app.surface.notes[-1]
        app.on_stop()
        assert app._interrupts == asked + 1
        if ends == "task":
            app.task = SimpleNamespace(done=lambda: False)

    app._submit_idle = prepare
    await app._submit("open Spotify and play something")
    assert active == [True, ends == "task"]


async def test_esc_works_for_a_request_that_waited_for_the_old_task_to_end():
    app = talking_app(running=False)
    logic = WatchLogic(40, 3.0)
    app.watchdog.set_session_active = logic.set_session_active
    unwinding, seen = asyncio.Event(), []

    async def run_task(text):
        await unwinding.wait()

    async def prepare(text, speed, asked):
        seen.append(logic.on_key_down(0x1B, False, 1.5))
        seen.append(logic.on_key_down(0x1B, False, 2.0))

    app.brain = SimpleNamespace(set_speed=AsyncMock(), run_task=run_task, cfg=app.cfg,
                                steer=AsyncMock(return_value=False))
    app.fast_lane = None
    app.voice, app.on_task_done, app._submit_idle = None, None, prepare
    logic.set_session_active(True)
    app.task = asyncio.create_task(app._run("the old task", "default"))
    new = asyncio.create_task(app._submit("the new one"))
    await asyncio.sleep(0.02)
    assert logic.on_key_down(0x1B, False, 1.0) == ["esc_once"]  # still meant for the old task
    unwinding.set()
    await new
    assert seen == [["esc_once"], ["stop"]]
    assert not logic.session_active


@pytest.mark.parametrize("quick", [True, False])  # a shortcut without Claude, or a real task
@pytest.mark.parametrize("counting", [True, False])
def test_the_first_esc_already_stops_a_step_from_going_ahead(counting, quick):
    app, _ = voice_app(asked_ago=1.0)
    app.task = None if quick else SimpleNamespace(done=lambda: False)
    app._local_running = quick
    app.qt_reviewer.drop_countdown = lambda: counting
    app.on_esc_once()
    assert app.surface.notes[-1].startswith("Skipped") is counting
    assert "Esc again" in app.surface.notes[-1]


async def test_a_no_with_a_correction_does_both():
    app, pressed = voice_app(asked_ago=5.0, awake=True)
    app.loop, app.task = asyncio.get_running_loop(), SimpleNamespace(done=lambda: False)
    steered = []

    async def steer(text, *_):
        steered.append(text)

    app._steer_or_start = steer
    app.on_utterance("don't send it, change the date first", time.monotonic() - 1.0)
    await asyncio.sleep(0)
    assert pressed == ["secondary"] and steered == ["don't send it, change the date first"]


@pytest.mark.parametrize("how", ["mouse", "voice"])
def test_taking_over_takes_away_a_card_that_would_go_ahead(how):
    app, _ = voice_app(asked_ago=5.0, awake=True)
    app.task, dropped = SimpleNamespace(done=lambda: False), []
    app.qt_reviewer.drop_countdown = lambda: dropped.append(1)
    app.on_takeover("mouse") if how == "mouse" else app.on_utterance("pause", time.monotonic())
    assert app.control.paused and dropped == [1]


def test_wake_acknowledgement_is_not_a_control_word():
    app = make_app()
    said = []
    app._show_listening = lambda text="": None
    app._say = lambda text, essential=False: said.append(text)
    app.qt_reviewer = SimpleNamespace(pending=False)
    app.on_utterance("Hey Claude")
    assert said == ["Listening."]
    assert classify(said[0]).kind is IntentKind.TASK


@pytest.mark.parametrize(("then", "fades"), [
    (None, True), (SessionState.DONE, False), (SessionState.ERROR, False),
])
async def test_listening_fade_only_clears_a_listening_pill(then, fades):
    app = make_app()
    later = []
    app.loop = SimpleNamespace(call_later=lambda _t, fn: later.append(fn))
    app._show_listening()
    if then is not None:
        app.surface.set_state(then)
    later[0]()
    assert (app.surface._state is SessionState.IDLE) is fades


def test_voice_vocabulary_is_capped_and_ends_with_the_lead(monkeypatch):
    monkeypatch.setattr(fastlane, "scan_start_menu",
                        lambda: [f"Application number {i:03}" for i in range(200)])
    prompt = make_app()._voice_vocabulary()
    assert len(prompt) <= app_mod.VOCAB_MAX_CHARS
    assert prompt.endswith(app_mod.VOCAB_LEAD)
    assert prompt.count("Application") <= app_mod.VOCAB_MAX_NAMES
    assert "open Notepad" not in prompt


def local_app(*, on_run):
    """An idle app whose fast lane drives the real _run_local_actions."""
    app = make_app()
    app.real_driver = SimpleNamespace(release_all=lambda: None)
    app.qt_reviewer = SimpleNamespace(pending=False, cancel_pending=lambda: None,
                                      drop_countdown=lambda: None)
    app.screen = SimpleNamespace(select_monitor=lambda m: None,
                                 wait_settled=lambda **kw: (None, None))
    app.inspector = SimpleNamespace(foreground_hwnd=lambda: 1)
    app.watchdog = SimpleNamespace(set_session_active=lambda on: None, arm=lambda: None,
                                   disarm=lambda: None)

    async def run(frame, steps, **kw):
        on_run(app)
        return SimpleNamespace(halted=app.control.halt.is_set())

    app.executor = SimpleNamespace(run=run)
    return app


@pytest.mark.parametrize("how", ["stop", "takeover"])
async def test_stop_and_takeover_halt_local_actions(how):
    def interrupt(app):
        app.on_stop() if how == "stop" else app.on_takeover("mouse")

    app = local_app(on_run=interrupt)
    out = await app._run_local_actions([{"action": "key", "text": "ctrl+c"}])
    assert out.halted and not app._local_running
    assert app._interrupts == 1 and not app.control.paused


@pytest.mark.parametrize("how", ["stop", "takeover"])
async def test_interrupt_while_the_app_opens_abandons_the_request(how):
    app = local_app(on_run=lambda a: a.on_stop() if how == "stop" else a.on_takeover("esc"))
    started = []

    class Opens(Lane):
        async def open_then(self, text, *, aborted=None):
            await app._run_local_actions([{"action": "key", "text": "super"}])
            return SimpleNamespace(ok=True, summary="Opened", elapsed_ms=1), "do things"

    app.fast_lane = Opens()
    app.start_task = lambda *a: started.append(a)
    await app._submit("open spotify and do things")
    assert started == []


@pytest.mark.parametrize(("text", "woke"), [("also attach it", False),
                                             ("Hey Claude, also attach it", True)])
def test_awake_uses_capture_time_and_only_addressed_speech_rearms(text, woke):
    app = make_app(running=True)
    app.qt_reviewer = SimpleNamespace(pending=False)
    created = []
    app._steer_or_start = lambda t, s, a: created.append(t)
    app.loop = SimpleNamespace(create_task=lambda c: None)
    window_end = time.monotonic() - 1.0  # closed while Whisper was still working
    app._awake_until = window_end
    app.on_utterance(text, window_end - 2.0)
    assert created == ["also attach it"]
    assert (app._awake_until > window_end) is woke


async def test_shutdown_waits_for_the_task_before_closing_the_brain():
    app = make_app()
    order = []
    finish = asyncio.Event()

    async def task():
        await finish.wait()
        order.append("task done")

    async def stop():
        finish.set()

    async def close():
        order.append("brain closed")

    app.task = asyncio.ensure_future(task())
    app.brain = SimpleNamespace(stop=stop, close=close)
    app.watchdog = SimpleNamespace(stop=lambda: None)
    app.inspector = SimpleNamespace(close=lambda: None)
    app.real_driver = SimpleNamespace(release_all=lambda: None)
    app.surface.close = lambda: None
    await app.shutdown()
    assert order == ["task done", "brain closed"]


@windows_only
def test_prompt_echo_keeps_real_requests_against_the_real_prompt(monkeypatch):
    from tandem.voice.tts import is_prompt_echo

    monkeypatch.setattr(fastlane, "scan_start_menu", lambda: list(fastlane.BUILTIN_APPS))
    prompt = make_app()._voice_vocabulary()
    for said in ("Claude, open File Explorer.", "close File Explorer",
                 "maximize File Explorer", "Claude, open Task Manager",
                 "Claude, open Windows Terminal", "Claude, open Snipping Tool",
                 "Okay Claude, open File Explorer", "Hi Claude open Task Manager",
                 "Claude open Snipping Tool"):
        assert not is_prompt_echo(said, prompt), said
    assert is_prompt_echo(app_mod.VOCAB_LEAD, prompt)
    assert is_prompt_echo("Calculator, Settings, Notepad, Paint", prompt)


@pytest.mark.parametrize("stop_first", [True, False])
async def test_request_around_a_stop(stop_first):
    """After a Stop, a new request waits for the dead task; one said before it is dropped."""
    app = make_app(running=True)
    app.real_driver = SimpleNamespace(release_all=lambda: None)
    started, steered = [], []
    done = [False]
    app.task = SimpleNamespace(done=lambda: done[0])

    async def steer(text):
        steered.append(text)
        return True

    async def brain_stop():
        pass

    class SlowLane(Lane):
        async def try_handle(self, text, *, mid_task=False, aborted=None):
            if not stop_first:
                app.on_stop()  # Stop lands while the lane is looking at windows
            return None

    app.brain = SimpleNamespace(steer=steer, stop=brain_stop)
    app.loop = SimpleNamespace(create_task=asyncio.ensure_future)
    app.fast_lane = SlowLane()
    app.start_task = lambda text, speed=None: started.append(text)
    if stop_first:
        app.control.stop()
    request = asyncio.ensure_future(app._steer_or_start("new thing", None, app._interrupts))
    await asyncio.sleep(0.02)
    done[0] = True
    await request
    assert steered == []
    assert started == (["new thing"] if stop_first else [])


@pytest.mark.parametrize("how", ["button", "voice"])
async def test_stop_before_the_launch_sends_no_input(how):
    app = local_app(on_run=lambda a: pytest.fail("input was sent"))
    said, outcomes = [], []
    app._say = lambda text, essential=False: said.append(text)

    class ScanningLane(Lane):
        async def try_handle(self, text, *, mid_task=False, aborted=None):
            if how == "button":
                app.on_stop()
            else:
                app.on_utterance("stop")
            out = await app._run_local_actions([{"action": "key", "text": "super"}])
            outcomes.append(out.status)
            return SimpleNamespace(handled=True, ok=False, summary="Stopped", elapsed_ms=1)

    app.fast_lane = ScanningLane()
    app.start_task = lambda *a: pytest.fail("started")
    await app._submit("open spotify")
    assert outcomes == ["cancelled"] and said == [] and not app._requesting
    assert app.surface._state is SessionState.STOPPED


async def test_stop_during_a_local_action_is_not_an_error():
    app = local_app(on_run=lambda a: a.on_stop())
    said = []
    app._say = lambda text, essential=False: said.append(text)

    class Keys(Lane):
        async def try_handle(self, text, *, mid_task=False, aborted=None):
            await app._run_local_actions([{"action": "key", "text": "ctrl+c"}])
            return SimpleNamespace(handled=True, ok=False, summary="The user pressed Stop.",
                                   elapsed_ms=1)

    app.fast_lane = Keys()
    app.start_task = lambda *a: pytest.fail("started")
    await app._submit("copy")
    assert app.surface._state is SessionState.STOPPED
    assert SessionState.ERROR not in app.surface.states
    assert said == [] and app._awake_until == 0.0


def test_freeze_watch_ignores_suspend_and_uac_and_reports_once():
    secure = [False]
    w = app_mod._FreezeWatch(5.0, 1.0, lambda: secure[0])
    assert w.check(10.0, 1.0, 9.5) is None
    assert w.check(100.0, 88.0, 9.5) is None  # the laptop slept
    assert w.check(103.0, 1.0, 9.5) is None  # fresh allowance after resume
    assert w.check(106.0, 1.0, 9.5) == 6.0  # still silent: a real freeze
    assert w.check(120.0, 1.0, 9.5) is None  # same episode
    assert w.check(121.0, 90.0, 9.5) is None
    assert w.check(140.0, 1.0, 9.5) is None  # still the same episode after a suspend
    secure[0] = True
    assert w.check(200.0, 1.0, 150.0) is None  # UAC prompt
    secure[0] = False
    assert w.check(203.0, 1.0, 150.0) is None
    assert w.check(206.0, 1.0, 150.0) == 6.0  # a new episode


def talking_app(*, running):
    """An app that can be spoken to, whose requests end in ``started``."""
    app = make_app(running=running)
    app.real_driver = SimpleNamespace(release_all=lambda: None)
    app.qt_reviewer = SimpleNamespace(pending=False, drop_countdown=lambda: None)
    app.loop = SimpleNamespace(create_task=asyncio.ensure_future)
    app.started = []
    app.start_task = lambda text, speed=None: app.started.append(text)

    async def steer(text):
        return False

    async def stop():
        app.control.stop()

    app.brain = SimpleNamespace(steer=steer, stop=stop)
    return app


@pytest.mark.parametrize("unwinding", [True, False])
async def test_words_spoken_before_a_stop_do_not_start_anything_after_it(unwinding):
    app = talking_app(running=True)
    done = [False]
    app.task = SimpleNamespace(done=lambda: done[0])
    spoken = time.monotonic()
    await asyncio.sleep(0.02)
    app.on_stop()  # while the words were still being turned into text
    done[0] = not unwinding
    app.on_utterance("Hey Claude, also send it to Bob", spoken)
    done[0] = True
    await asyncio.sleep(0.1)
    assert app.started == []
    app.on_utterance("Hey Claude, open the report", time.monotonic())
    await asyncio.sleep(0.1)
    assert app.started == ["open the report"]


async def test_words_spoken_right_after_a_spoken_stop_count():
    app = talking_app(running=True)
    said_stop = time.monotonic()
    await asyncio.sleep(0.02)
    said_next = time.monotonic()
    await asyncio.sleep(0.02)
    app.on_utterance("stop", said_stop)  # both sentences come out of Whisper late
    app.task = None
    app.on_utterance("Hey Claude, open the report", said_next)
    await asyncio.sleep(0.05)
    assert app.started == ["open the report"]


@pytest.mark.parametrize("ask", ["voice", "typed", "queued"])
async def test_quitting_takes_no_new_requests(ask):
    app = talking_app(running=True)
    finish, order = asyncio.Event(), []

    async def task():
        await finish.wait()

    async def stop():
        app.control.stop()

    async def close():
        await asyncio.sleep(0.05)
        order.append("brain closed")

    app.task = asyncio.ensure_future(task())
    app.brain.stop, app.brain.close = stop, close
    app.start_task = lambda text, speed=None: app.started.append(text)
    app.stop_voice = lambda: order.append("voice off")
    app.watchdog = SimpleNamespace(stop=lambda: None)
    app.inspector = SimpleNamespace(close=lambda: None)
    app.surface.close = lambda: None
    quitting = asyncio.ensure_future(app.shutdown())
    await asyncio.sleep(0.02)
    assert order == ["voice off"]
    if ask == "voice":
        app.on_utterance("Hey Claude, open Spotify", time.monotonic())
    elif ask == "typed":
        app.on_submit("open Spotify", "default")
    else:
        asyncio.ensure_future(app._submit("open Spotify"))  # noqa: RUF006
    finish.set()
    await quitting
    await asyncio.sleep(0.05)
    assert app.started == [] and order == ["voice off", "brain closed"]


async def test_the_lane_is_told_when_a_stop_or_takeover_lands():
    app = make_app(running=True)
    asked = {}

    class Watching(Lane):
        async def try_handle(self, text, *, mid_task=False, aborted=None):
            asked["before"] = aborted()
            app.control.takeover("mouse")
            asked["paused"] = aborted()
            app.control.resume()
            app._interrupts += 1
            asked["stopped"] = aborted()

    app.fast_lane = Watching()
    assert not await app._try_fast("close chrome", mid_task=True)
    assert asked == {"before": False, "paused": True, "stopped": True}


async def test_hold_on_counts_even_when_an_earlier_stop_is_still_showing():
    app = local_app(on_run=lambda a: pytest.fail("the actions ran anyway"))
    app.control.stop()  # left over from an earlier Stop
    loop = asyncio.get_running_loop()

    def settle(**kw):
        loop.call_soon_threadsafe(app.on_utterance, "hold on")
        time.sleep(0.05)
        return None, None

    app.screen.wait_settled = settle
    out = await app._run_local_actions([{"action": "key", "text": "ctrl+v"}])
    assert out.status == "cancelled"


@pytest.mark.parametrize("state", ["requesting", "acting"])
async def test_words_said_right_after_hold_on_count(state):
    app = talking_app(running=False)
    setattr(app, "_requesting" if state == "requesting" else "_local_running", True)
    said_hold_on = time.monotonic()
    await asyncio.sleep(0.02)
    said_next = time.monotonic()
    await asyncio.sleep(0.02)
    app.on_utterance("hold on", said_hold_on)
    app._requesting = app._local_running = False
    app.control.begin_task()
    app.on_utterance("Hey Claude, open Notepad instead", said_next)
    await asyncio.sleep(0.05)
    assert app.started == ["open Notepad instead"]


def test_no_task_starts_once_quitting():
    app = make_app()
    app._closing = True
    app.start_task("open Spotify")  # would fail on this bare app if it got any further
    assert app.task is None


def test_voice_notices_do_not_keep_popping_up(monkeypatch):
    app = make_app()
    app._notice_shown = {}
    app.qt_reviewer = SimpleNamespace(pending=False)
    shown, now = [], [1000.0]
    app._show_listening = lambda text="": shown.append(text)
    monkeypatch.setattr(app_mod.time, "monotonic", lambda: now[0])

    def notice(kind, after=0.0):
        now[0] += after
        before = len(shown)
        app.on_voice_notice(kind)
        return len(shown) > before

    assert notice("loading") and not notice("loading", 3)  # start, then the same one dropped
    assert not notice("loading", 50) and notice("loading", 10)
    assert notice("behind") and not notice("behind", 200) and notice("behind", 101)
    assert notice("behind_wake", 1) and notice("wake") and notice("wake")
    app._awake_until = now[0] + 30
    assert notice("behind", 1)
    app.qt_reviewer.pending = True  # a card is up: leave it alone
    assert not notice("wake") and not notice("behind", 1)
    app.qt_reviewer.pending = False
    assert notice("wake")
    app.control.begin_task()
    app.control.takeover("esc")
    assert app.control.paused and notice("wake")  # the task is over: nothing to protect
    app.task = SimpleNamespace(done=lambda: False)
    assert not notice("wake")


async def test_listening_does_not_end_a_local_action():
    app = make_app()
    app.loop, app._local_running = asyncio.get_running_loop(), True
    app._show_listening("Listening…")  # its fade would decline a card that is up
    assert app.surface.states == [] and app.surface.notes == ["Listening…"]
