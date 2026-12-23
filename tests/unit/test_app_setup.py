"""The app side of the setup window: switching brain and voice without a restart."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from types import SimpleNamespace

import pytest

from tandem import app as app_mod
from tandem.brain import TaskResult
from tandem.config import Config, ConfigError
from tandem.executor import ExecutorSettings
from tandem.voice.config import VoiceConfig

from .marks import windows_only
from .test_app_review import make_app

KEY = "sk-ant-made-up"
TALK, BACKEND = ("voice", "enabled"), ("", "backend")


class FakeBrain:
    def __init__(self, cfg, key):
        self.cfg, self.key = cfg, key
        self.warmed = self.closed = 0

    async def warm(self):
        self.warmed += 1

    async def close(self):
        self.closed += 1


class FakeVoice:
    def __init__(self, cfg):
        self.cfg, self.running = cfg, True

    def stop(self, wait=True):
        self.running = False


@pytest.fixture
def rig(monkeypatch):
    app = make_app()
    app.cfg = Config()
    app.tray, app._live = None, False
    rig = SimpleNamespace(app=app, saved=Config(), key=None, changes=[], fails=None, voices=[])

    def save(changes):
        if rig.fails:
            raise rig.fails
        rig.changes.append(changes)

    def start_voice():
        app.voice = FakeVoice(app.cfg.voice)
        rig.voices.append(app.voice)

    monkeypatch.setattr(app_mod, "save_settings", save)
    monkeypatch.setattr(app_mod, "load", lambda: rig.saved)
    monkeypatch.setattr(app_mod, "load_api_key", lambda *, allow_env=False: rig.key)
    app._make_brain = FakeBrain
    app.start_voice = start_voice
    app._key = None
    app.brain = FakeBrain(app.cfg, None)
    return rig


async def apply(rig, changes=None):
    rig.app.loop = asyncio.get_running_loop()
    out = await rig.app.apply_setup({TALK: True} if changes is None else changes)
    await asyncio.sleep(0.01)  # warm-up and closing the old brain are tasks of their own
    return out


def window(gone=None, unsaved=None):
    return SimpleNamespace(deleteLater=lambda: gone is not None and gone.append(1),
                           unsaved=lambda: unsaved or {})


class Tray:
    def __init__(self):
        self.said = []

    def showMessage(self, title, text):
        self.said.append(f"{title}: {text}")


async def test_the_first_save_connects_and_starts_listening(rig):
    rig.app._key = rig.key = KEY
    rig.saved = Config(voice=VoiceConfig(enabled=True, mic_name="USB"))
    first = rig.app.brain
    assert await apply(rig, {("voice", "enabled"): True}) == ""
    assert rig.changes == [{("voice", "enabled"): True}]
    assert rig.app.brain is first and first.warmed == 1 and first.closed == 0
    assert [v.cfg.mic_name for v in rig.voices] == ["USB"]


async def test_a_new_key_swaps_the_brain_and_closes_the_old_one(rig):
    rig.app._live = True
    old, rig.key = rig.app.brain, KEY
    assert await apply(rig) == ""
    assert rig.app.brain is not old and rig.app.brain.key == KEY
    assert old.closed == 1 and rig.app.brain.warmed == 1
    assert await apply(rig) == "" and rig.app.brain.warmed == 1  # nothing changed: left alone


@pytest.mark.parametrize(("backend", "uses_login"), [("auto", True), ("api", False)])
async def test_a_browser_login_comes_before_a_stored_key(rig, monkeypatch, backend, uses_login):
    login = app_mod.Login(1)
    monkeypatch.setattr(app_mod, "saved_login", lambda: login)
    rig.key, rig.saved = KEY, Config(backend=backend)
    assert await apply(rig) == ""
    assert rig.app.brain.key == (login if uses_login else KEY)


async def test_logging_in_again_or_out_swaps_the_brain(rig, monkeypatch):
    seen = []
    for login in (app_mod.Login(1), app_mod.Login(1), app_mod.Login(2), None):
        monkeypatch.setattr(app_mod, "saved_login", lambda login=login: login)
        assert await apply(rig) == ""
        seen.append(rig.app.brain)
    assert seen[0] is seen[1] and seen[1] is not seen[2]
    assert seen[3].key is None and not rig.app.has_claude and seen[2].closed == 1


async def test_choosing_the_plan_ignores_the_stored_key(rig):
    rig.app._key = rig.key = KEY
    rig.saved = Config(backend="cli")
    await apply(rig)
    assert rig.app.brain.key is None and rig.app.cfg.backend == "cli"


async def test_the_answer_about_approvals_holds_from_the_next_step_on(rig):
    rig.app.executor = SimpleNamespace(settings=ExecutorSettings(move_s=0.3))
    rig.saved = Config(approvals="watch")
    await apply(rig, {("", "approvals"): "watch"})
    assert rig.app.cfg.approvals == "watch"
    assert rig.app.executor.settings == ExecutorSettings(move_s=0.3, approvals="watch")


@pytest.mark.parametrize("fails", [None, ConfigError("broken"), PermissionError()])
@windows_only
def test_approvals_from_the_tray_hold_even_if_they_cannot_be_saved(rig, fails):
    rig.app.executor, rig.app.tray = SimpleNamespace(settings=ExecutorSettings()), Tray()
    rig.fails = fails
    rig.app.set_approvals("watch")
    assert rig.app.cfg.approvals == rig.app.executor.settings.approvals == "watch"
    assert rig.changes == ([] if fails else [{("", "approvals"): "watch"}])
    assert len(rig.app.tray.said) == (1 if fails else 0)


async def test_a_task_does_not_undo_a_change_of_approvals(rig):
    rig.app.executor = SimpleNamespace(settings=ExecutorSettings())
    rig.app.set_approvals("watch")
    brain = rig.app.brain

    async def set_speed(speed):
        brain.cfg = replace(brain.cfg, speed=speed)

    async def run_task(text):
        return None

    brain.set_speed, brain.run_task = set_speed, run_task
    rig.app.watchdog = SimpleNamespace(set_session_active=lambda on: None, disarm=lambda: None)
    rig.app.loop, rig.app.on_task_done = asyncio.get_running_loop(), None
    await rig.app._run("hello", "careful")
    assert rig.app.cfg.approvals == rig.app.brain.cfg.approvals == "watch"
    assert rig.app.brain.cfg.speed == "careful"


def test_an_open_setup_window_follows_the_tray(rig):
    seen = []
    rig.app.executor = SimpleNamespace(settings=ExecutorSettings())
    rig.app.setup = SimpleNamespace(show_approvals=seen.append)
    rig.app.set_approvals("watch")
    assert seen == ["watch"]


async def test_the_real_app_is_wired_for_approvals(monkeypatch):
    qt = pytest.importorskip("PySide6.QtWidgets")
    qt.QApplication.instance() or qt.QApplication([])
    monkeypatch.setattr(app_mod, "choose_hotkey", lambda wanted: wanted)
    monkeypatch.setattr(app_mod, "save_settings", lambda changes: None)
    monkeypatch.setattr(app_mod, "load_api_key", lambda *, allow_env=False: None)
    app = app_mod.App(replace(Config(), approvals="watch", drawn_cursor=False),
                      loop=asyncio.get_running_loop())
    assert app.executor.settings.approvals == "watch"
    assert app.qt_reviewer.hearing == app.hearing_words
    app.build_tray(qt.QApplication.instance())
    ways = next(a.menu() for a in app.tray.contextMenu().actions() if a.text() == "Approvals")
    ask, watch = ways.actions()
    app.tray.contextMenu().aboutToShow.emit()
    assert watch.isChecked() and not ask.isChecked()
    ask.trigger()
    assert app.executor.settings.approvals == app.cfg.approvals == "ask"
    app.tray.contextMenu().aboutToShow.emit()
    assert ask.isChecked()


async def test_what_is_only_for_this_run_is_kept(rig):
    rig.app.cfg = rig.app.brain.cfg = replace(Config(), hotkey="ctrl+alt+j", dry_run=True)
    rig.app.cfg = replace(rig.app.cfg, speed="careful")  # picked, not yet used by the brain
    await apply(rig)
    cfg = rig.app.cfg
    assert (cfg.speed, cfg.hotkey, cfg.dry_run) == ("careful", "ctrl+alt+j", True)
    assert rig.app.brain.cfg.speed == "auto"  # or set_speed() would think it was done


async def test_the_brain_learns_the_new_voice_settings_too(rig):
    """After a task the app takes its settings back from the brain."""
    rig.saved = Config(voice=VoiceConfig(enabled=True, mic_name="USB"))
    await apply(rig)
    assert rig.app.brain.cfg.voice == rig.app.cfg.voice


async def test_turning_voice_off_and_changing_the_microphone(rig):
    rig.saved = Config(voice=VoiceConfig(enabled=True, mic_name="A"))
    await apply(rig)
    await apply(rig)
    assert len(rig.voices) == 1  # already listening to the right one
    rig.saved = Config(voice=VoiceConfig(enabled=True, mic_name="B"))
    await apply(rig)
    assert [v.running for v in rig.voices] == [False, True]
    rig.saved = Config(voice=VoiceConfig(enabled=False, mic_name="B"))
    await apply(rig)
    assert rig.app.voice is None and not rig.voices[-1].running


async def test_nothing_is_switched_while_a_task_runs(rig):
    rig.app.task = SimpleNamespace(done=lambda: False)
    rig.key, old = KEY, rig.app.brain
    assert "Finish or stop it" in await apply(rig)
    assert rig.changes == [] and rig.app.brain is old


@pytest.mark.parametrize(("error", "says"), [
    (ConfigError("config.toml has a mistake in it: line 3"), "line 3"),
    (PermissionError(13, "Permission denied"), "Permission denied"),
])
async def test_a_failed_save_is_reported_and_changes_nothing(rig, error, says):
    rig.fails, rig.key, old = error, KEY, rig.app.brain
    assert says in await apply(rig)
    assert rig.app.brain is old and not rig.app._live


async def test_closing_setup_without_saving_starts_with_the_old_settings(rig):
    app = rig.app
    app._key = KEY
    app.loop = asyncio.get_running_loop()
    gone = []
    app.setup = window(gone)
    app._setup_closed()
    await asyncio.sleep(0.01)
    assert gone and app.setup is None and app._live and app.brain.warmed == 1
    assert rig.changes == []
    app._go_live()
    await asyncio.sleep(0)
    assert app.brain.warmed == 1  # once


@pytest.mark.parametrize(("result", "ok"), [
    (TaskResult("done", True), True), (TaskResult("", False), False),
    (TaskResult("", True, stopped=True), False), (None, False),
])
async def test_the_first_task_reports_how_it_went(rig, result, ok):
    app = rig.app

    async def work():
        return result

    async def submit(text):
        app.task = asyncio.ensure_future(work())

    app._submit = submit
    assert await app.run_setup_task("open Notepad and write a haiku") is ok


async def test_closing_setup_does_not_cancel_the_task(rig):
    app, finish = rig.app, asyncio.Event()

    async def work():
        await finish.wait()
        return TaskResult("done", True)

    async def submit(text):
        app.task = asyncio.ensure_future(work())

    app._submit = submit
    waiting = asyncio.ensure_future(app.run_setup_task("x"))
    await asyncio.sleep(0.01)
    waiting.cancel()
    await asyncio.sleep(0.01)
    finish.set()
    assert (await app.task).ok


async def test_a_task_that_never_started_did_not_finish(rig):
    async def submit(text):
        pass

    rig.app._submit = submit
    assert await rig.app.run_setup_task("x") is False


def test_setup_stays_shut_while_claude_works(rig, monkeypatch):
    opened = []
    monkeypatch.setattr(app_mod, "SetupWindow", lambda *a: opened.append(a))
    rig.app.task = SimpleNamespace(done=lambda: False)
    rig.app.open_setup()
    assert opened == [] and rig.app.surface.notes
    rig.app.task, rig.app._closing = None, True
    rig.app.open_setup()
    assert opened == []


@windows_only
def test_hotkey_label(rig):
    assert rig.app.hotkey_label == "Ctrl+Alt+Space"


@pytest.mark.parametrize(("backend", "stored", "want"), [
    ("cli", KEY, None), ("auto", KEY, KEY), ("auto", None, None), ("api", KEY, KEY),
])
def test_which_claude_is_used(rig, backend, stored, want):
    rig.key = stored
    assert app_mod._key_for(Config(backend=backend)) == want


@pytest.mark.parametrize(("backend", "stored", "warmed"), [
    ("auto", None, 0), ("api", None, 0), ("auto", KEY, 1), ("cli", None, 1), ("cli", KEY, 1),
])
async def test_claude_code_is_only_used_by_someone_who_chose_it(rig, backend, stored, warmed):
    """Without a key, tandem must not quietly run on whatever Claude Code is signed in to."""
    rig.app.loop = asyncio.get_running_loop()
    rig.key = stored
    rig.app.cfg = Config(backend=backend)
    rig.app._key = app_mod._key_for(rig.app.cfg)
    rig.app._go_live()
    await asyncio.sleep(0.01)
    assert rig.app.brain.warmed == warmed and rig.app.has_claude is bool(warmed)


@pytest.mark.parametrize("command", [False, True])
async def test_a_task_without_a_key_opens_setup_instead(rig, monkeypatch, command):
    app, opened, ended, said = rig.app, [], [], []
    app.loop = asyncio.get_running_loop()
    monkeypatch.setattr(app, "open_setup", lambda: opened.append(1))
    monkeypatch.setattr(app.surface, "set_state", lambda state, text="": said.append(text))
    app.on_task_done = ended.append if command else None
    app.start_task("rename my photos")
    assert app.task is None and said == [app_mod.NO_KEY]
    assert (opened, ended) == (([], [None]) if command else ([1], []))


async def test_leaving_claude_code_for_a_key_closes_it(rig):
    rig.app.cfg, old = Config(backend="cli"), rig.app.brain
    await apply(rig, {BACKEND: "auto"})
    assert old.closed == 1 and rig.app.brain is not old and rig.app.brain.warmed == 0


async def close_setup(rig, **kw):
    rig.app.loop = asyncio.get_running_loop()
    rig.app.setup = window(**kw)
    rig.app._setup_closed()


async def test_a_key_saved_before_closing_is_used_at_once(rig):
    """Not from the next start on, unannounced, while the tray still says there is none."""
    rig.key, old = KEY, rig.app.brain
    await close_setup(rig, unsaved={BACKEND: "auto"})
    await rig.app._settling
    await asyncio.sleep(0.01)
    assert rig.app.brain.key == KEY and rig.app.brain.warmed == 1
    assert old.warmed == 0 and old.closed == 1 and rig.app._live


async def test_closing_with_the_plan_chosen_keeps_the_new_key_out_of_use(rig):
    rig.key, rig.saved = KEY, Config(backend="cli")
    await close_setup(rig, unsaved={BACKEND: "cli"})
    await rig.app._settling
    assert rig.changes == [{BACKEND: "cli"}] and rig.app.brain.key is None


async def test_a_new_key_waits_for_the_running_task(rig):
    finish = asyncio.Event()
    rig.key, old = KEY, rig.app.brain
    rig.app.task = asyncio.ensure_future(finish.wait())
    await close_setup(rig, unsaved={BACKEND: "auto"})
    await asyncio.sleep(0.02)
    assert rig.app.brain is old
    finish.set()
    await asyncio.wait_for(rig.app._settling, 5)
    assert rig.app.brain.key == KEY


async def test_closing_while_it_saves_does_not_leave_it_half_done(rig):
    rig.app.loop = asyncio.get_running_loop()
    rig.key, rig.saved = KEY, Config(voice=VoiceConfig(enabled=True, mic_name="USB"))
    async with rig.app._submit_lock:  # an app is being launched
        saving = asyncio.ensure_future(rig.app.apply_setup({TALK: True}))
        await asyncio.sleep(0.01)
        saving.cancel()  # what closing the window does
        await close_setup(rig)
        await asyncio.sleep(0.01)
        assert not rig.app._live  # the old settings aren't started in the meantime
    await rig.app._settling
    assert rig.app.brain.key == KEY and [v.cfg.mic_name for v in rig.voices] == ["USB"]


@windows_only
async def test_a_problem_after_closing_is_still_told(rig):
    rig.app.tray, rig.fails = Tray(), PermissionError(13, "Permission denied")
    await close_setup(rig, unsaved={BACKEND: "cli"})
    await rig.app._settling
    said = rig.app.tray.said[0]
    assert "Permission denied" in said and "key you saved is still stored" in said
    assert rig.app._live


async def test_a_new_key_does_not_unmute_voice(rig):
    rig.app.cfg = Config(voice=VoiceConfig(enabled=True))
    rig.app._live, rig.key = True, KEY  # listening is on in the settings, but they muted it
    await close_setup(rig, unsaved={BACKEND: "auto"})
    await rig.app._settling
    assert rig.app.brain.key == KEY and rig.voices == []


async def test_a_save_that_came_too_late_is_tried_again(rig):
    """They clicked Save and closed the window, but a task got in first."""
    rig.app.loop = asyncio.get_running_loop()
    finish = asyncio.Event()
    rig.key, rig.saved = KEY, Config(backend="cli")
    async with rig.app._submit_lock:
        saving = asyncio.ensure_future(rig.app.apply_setup({TALK: False, BACKEND: "cli"}))
        await asyncio.sleep(0.01)
        saving.cancel()
        await close_setup(rig, unsaved={BACKEND: "cli"})
        rig.app.task = asyncio.ensure_future(finish.wait())
    await asyncio.sleep(0.02)
    assert rig.changes == []
    finish.set()
    await asyncio.wait_for(rig.app._settling, 5)
    assert rig.changes == [{BACKEND: "cli"}] and rig.app.brain.key is None


async def test_a_save_that_went_through_is_not_repeated(rig):
    rig.app.loop = asyncio.get_running_loop()
    async with rig.app._submit_lock:
        saving = asyncio.ensure_future(rig.app.apply_setup({TALK: False}))
        await asyncio.sleep(0.01)
        saving.cancel()
        await close_setup(rig, unsaved={BACKEND: "cli"})
        await asyncio.sleep(0.01)
    await rig.app._settling
    assert rig.changes == [{TALK: False}]


async def test_changing_only_claude_leaves_voice_mode_alone(rig):
    """`tandem --voice`: on for this run, off in the file."""
    rig.app.cfg = Config(voice=VoiceConfig(enabled=True))
    rig.app.start_voice()
    rig.key = KEY
    await apply(rig, {BACKEND: "auto"})
    assert rig.app.voice.running and rig.app.cfg.voice.enabled


async def test_quitting_during_a_save_starts_nothing(rig, monkeypatch):
    old = rig.app.brain

    def key(*, allow_env=False):
        rig.app._closing = True
        return KEY

    monkeypatch.setattr(app_mod, "load_api_key", key)
    rig.saved = Config(voice=VoiceConfig(enabled=True))
    assert await apply(rig) == "" and rig.changes
    assert rig.app.brain is old and rig.voices == [] and not rig.app.cfg.voice.enabled


def test_what_a_second_start_prints():
    say = app_mod.already_running
    assert "opens now" in say(setup=True, asked=True)
    assert "opens now" not in say(setup=True, asked=False) + say(setup=False, asked=True)


@windows_only
def test_a_second_start_opens_setup_or_says_hello(rig, monkeypatch):
    opened = []
    rig.app.tray = Tray()
    monkeypatch.setattr(rig.app, "open_setup", lambda: opened.append(1))
    rig.app.on_second_start("setup")
    assert opened == [1] and rig.app.tray.said == []
    rig.app.on_second_start("hello")
    assert opened == [1] and "Ctrl+Alt+Space" in rig.app.tray.said[0]


async def test_the_installer_can_ask_tandem_to_quit(rig, monkeypatch):
    left = []

    async def leave(app):
        left.append(app)

    qt = app_mod.QApplication.instance() or app_mod.QApplication([])
    rig.app.loop = asyncio.get_running_loop()
    monkeypatch.setattr(rig.app, "_quit", leave)
    rig.app.on_second_start("quit")
    await asyncio.sleep(0)
    assert left == [qt]


@pytest.mark.parametrize("accepted", [True, False])
async def test_restarting_as_administrator_lets_the_new_one_in(rig, monkeypatch, accepted):
    did = []
    rig.app.loop, rig.app.tray = asyncio.get_running_loop(), Tray()
    rig.app.tray_server = SimpleNamespace(close=lambda: did.append("close"),
                                          claim=lambda: True,
                                          serve=lambda _answer: did.append("listen"))

    async def leave(app):
        did.append("quit")

    monkeypatch.setattr(rig.app, "_quit", leave)
    monkeypatch.setattr(app_mod.integrity, "relaunch_as_admin",
                        lambda argv: did.append("start") or accepted)
    rig.app._restart_as_admin(None)
    await asyncio.sleep(0)
    assert did == ["close", "start", "quit" if accepted else "listen"]
