"""Where everyone starts (Auto), and telling them once how it picks and what else there is."""

import asyncio
import json
import os
from dataclasses import replace
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QEvent, Qt
from PySide6.QtGui import QKeyEvent
from PySide6.QtWidgets import QApplication

from tandem import app as app_mod
from tandem.brain import TaskResult
from tandem.config import SPEED_NAMES, Config, ConfigError, config_dir, from_dict
from tandem.tips import FILE, TELL_AFTER, SpeedTip
from tandem.ui.composer import SPEEDS, Composer
from tandem.ui.speed_card import SpeedCard

from .marks import windows_only
from .test_app_review import make_app


@pytest.fixture(scope="module", autouse=True)
def qt():
    return QApplication.instance() or QApplication([])


def test_everyone_starts_on_auto_which_starts_with_haiku():
    assert Config().speed == Composer().speed == "auto"
    assert Config().model == "claude-haiku-5-5"


def test_a_chosen_speed_stays_and_has_two_names():
    assert from_dict({"speed": "careful"}).speed == "careful"
    assert from_dict({"speed": "default"}).speed == "default"
    assert from_dict({"speed": "balanced"}).speed == "default"
    with pytest.raises(ConfigError):
        from_dict({"speed": "warp"})
    assert dict(SPEEDS) == SPEED_NAMES and SPEED_NAMES["default"] == "Balanced"


def test_the_keys_in_the_task_box():
    box = Composer()
    for key, speed in ((Qt.Key.Key_3, "careful"), (Qt.Key.Key_1, "fastest"),
                       (Qt.Key.Key_2, "default"), (Qt.Key.Key_0, "auto")):
        box.handle_key(QKeyEvent(QEvent.Type.KeyPress, key, Qt.KeyboardModifier.ControlModifier))
        assert box.speed == speed


# ============================================================================ the counter


def test_the_counter_survives_a_restart_and_keeps_only_a_number():
    for _ in range(TELL_AFTER):
        tip = SpeedTip()
        assert not tip.due
        tip.count()
    assert SpeedTip().due
    assert json.loads((config_dir() / FILE).read_text()) == {
        "commands": TELL_AFTER, "auto_told": False}
    SpeedTip().done()
    tip = SpeedTip()
    tip.count()
    assert not tip.due and tip.commands == TELL_AFTER


def test_someone_from_an_earlier_version_hears_of_auto_once():
    config_dir().mkdir(parents=True)
    (config_dir() / FILE).write_text('{"commands": 5, "speeds_told": true}')
    assert SpeedTip().due
    SpeedTip().done()
    assert not SpeedTip().due


@pytest.mark.parametrize("text", ["", "[]", '{"commands": null, "speeds_told": 0}', "\x00"])
def test_a_damaged_counter_starts_over(text):
    config_dir().mkdir(parents=True)
    (config_dir() / FILE).write_text(text)
    assert SpeedTip().commands == 0


def test_a_counter_that_cannot_be_saved_still_counts(monkeypatch):
    config_dir().parent.mkdir(parents=True)
    config_dir().write_text("a file where the folder should be")
    tip = SpeedTip()
    for _ in range(TELL_AFTER):
        tip.count()
    assert tip.due


# ============================================================================ the app


@pytest.fixture
def rig(monkeypatch):
    app = make_app()
    app.cfg, app.tray, app._steering, app._key, app.hooks_ok = Config(), None, False, "k", True
    app.composer = SimpleNamespace(isVisible=lambda: False, set_speed=lambda s: None)
    app.surface.clear_annotations = lambda: None
    rig = SimpleNamespace(app=app, saved=[], result=TaskResult(True, "Done"))

    async def set_speed(speed):
        app.brain.cfg = replace(app.brain.cfg, speed=speed)

    async def run_task(text):
        if isinstance(rig.result, Exception):
            raise rig.result
        return rig.result

    app.brain = SimpleNamespace(cfg=app.cfg, set_speed=set_speed, run_task=run_task)
    monkeypatch.setattr(app_mod, "save_settings", rig.saved.append)
    monkeypatch.setattr(app_mod, "SPEEDS_AFTER_S", 0.0)
    yield rig
    if app.speed_card is not None:
        app.speed_card.hide()


async def ask(rig, times=1):
    rig.app.loop = asyncio.get_running_loop()
    for _ in range(times):
        await rig.app._submit("do something")
        await rig.app.task
        await asyncio.sleep(0.02)


async def test_after_a_few_commands_the_speeds_are_shown_once(rig):
    await ask(rig, TELL_AFTER - 1)
    assert rig.app.speed_card is None
    await ask(rig)
    card = rig.app.speed_card
    assert card.isVisible() and card.choices["auto"].isChecked()
    card.choices["default"].click()
    assert rig.app.cfg.speed == "default" and rig.saved == [{("", "speed"): "default"}]
    assert card.isVisible()  # until they are done with it
    card.done.click()
    assert rig.app.speed_card is None
    await ask(rig, 2)
    assert rig.app.speed_card is None and SpeedTip().told


async def test_the_card_makes_way_for_the_next_command_and_comes_back_if_unseen(rig):
    await ask(rig, TELL_AFTER)
    first = rig.app.speed_card
    await ask(rig)
    assert not first.isVisible() and rig.app.speed_card not in (None, first)
    assert not rig.app.speed_tip.told


async def test_a_card_that_was_up_for_a_while_counts_as_seen(rig, monkeypatch):
    monkeypatch.setattr(app_mod, "SPEEDS_SEEN_S", 0.0)
    await ask(rig, TELL_AFTER)
    await asyncio.sleep(0.02)
    assert rig.app.speed_card.isVisible() and SpeedTip().told  # saved while it is still up
    await ask(rig)
    assert rig.app.speed_card is None


async def test_quitting_is_not_an_answer(rig):
    await ask(rig, TELL_AFTER)
    rig.app._closing = True
    rig.app.speed_card.close()  # what Qt does when tandem quits
    assert not rig.app.speed_tip.told


@pytest.mark.parametrize("what", ["on_hotkey", "open_setup"])
async def test_the_card_makes_way_for_other_windows(rig, what, monkeypatch):
    await ask(rig, TELL_AFTER)
    card, seen = rig.app.speed_card, []
    rig.app.composer.open = lambda: seen.append(card.isVisible())
    monkeypatch.setattr(app_mod, "SetupWindow", lambda *_: SimpleNamespace(
        closed=SimpleNamespace(connect=lambda slot: None),
        begin=lambda: seen.append(card.isVisible()), isVisible=lambda: True,
        winId=lambda: 0))
    getattr(rig.app, what)()
    assert seen == [False] and rig.app.speed_card is None


@pytest.mark.parametrize("busy", ["running", "setup", "composer", "closing"])
async def test_the_card_waits_for_a_quiet_moment(rig, busy):
    rig.app.loop = asyncio.get_running_loop()
    rig.app.speed_tip.commands = TELL_AFTER
    if busy == "running":
        rig.app.task = SimpleNamespace(done=lambda: False)
    elif busy == "setup":
        rig.app.setup = object()
    elif busy == "composer":
        rig.app.composer.isVisible = lambda: True
    else:
        rig.app._closing = True
    rig.app._show_speeds()
    assert rig.app.speed_card is None and rig.app.speed_tip.due


async def test_whoever_picks_another_speed_in_the_composer_is_not_told(rig):
    rig.app.loop = asyncio.get_running_loop()
    rig.app.on_submit("do something", "careful")
    assert rig.app.speed_tip.told and rig.app.cfg.speed == "careful"
    assert rig.saved == []  # only until tandem quits


async def test_whoever_set_another_speed_in_the_settings_is_not_told(rig):
    rig.app.cfg = replace(rig.app.cfg, speed="careful")
    await ask(rig, TELL_AFTER)
    assert rig.app.speed_card is None and rig.app.speed_tip.told


async def test_a_speed_picked_while_a_task_starts_is_kept(rig):
    async def slow(speed):
        rig.app.set_speed("careful")

    rig.app.brain.set_speed = slow
    await ask(rig)
    assert rig.app.cfg.speed == "careful"


async def test_a_speed_picked_for_an_instant_command_holds(rig):
    async def handle(text, **_):
        return SimpleNamespace(handled=True, ok=True, summary="Opened", elapsed_ms=1.0)

    rig.app.loop = asyncio.get_running_loop()
    rig.app.fast_lane = SimpleNamespace(try_handle=handle)
    rig.app.on_submit("open Spotify", "default")
    await asyncio.sleep(0.02)
    assert rig.app.cfg.speed == "default"


@pytest.mark.parametrize("result", [TaskResult(False, "Stopped", stopped=True), None,
                                    RuntimeError("no network")])
async def test_only_finished_commands_count(rig, result):
    rig.app.surface.set_state = lambda *a: None
    rig.result = result
    await ask(rig)
    assert rig.app.speed_tip.commands == 0


async def test_a_single_task_from_the_command_line_does_not_count(rig):
    rig.app.on_task_done = lambda result: None
    rig.app.cfg = replace(rig.app.cfg, speed="careful")  # --speed careful
    await ask(rig)
    assert rig.app.speed_tip.commands == 0 and not rig.app.speed_tip.told


@pytest.mark.parametrize(("ok", "mid_task", "counts"), [
    (True, False, 1), (False, False, 0), (True, True, 0)])
async def test_instant_commands_count_too(rig, ok, mid_task, counts):
    async def handle(text, **_):
        return SimpleNamespace(handled=True, ok=ok, summary="Opened", elapsed_ms=1.0)

    rig.app.fast_lane = SimpleNamespace(try_handle=handle)
    assert await rig.app._try_fast("open Spotify", mid_task=mid_task)
    assert rig.app.speed_tip.commands == counts


@windows_only
async def test_a_speed_that_cannot_be_saved_still_holds(rig, monkeypatch):
    def fail(changes):
        raise PermissionError

    said = []
    monkeypatch.setattr(app_mod, "save_settings", fail)
    rig.app.tray = SimpleNamespace(showMessage=lambda title, text: said.append(text))
    rig.app.set_speed("careful")
    assert rig.app.cfg.speed == "careful" and "until you quit" in said[0]


def test_the_card_follows_the_tray():
    card = SpeedCard("fastest")
    card.show_speed("careful")
    assert [k for k, c in card.choices.items() if c.isChecked()] == ["careful"]


async def test_with_claude_code_there_is_no_card(rig):
    """There nobody takes over, so it would promise something that doesn't happen."""
    rig.app.cfg = rig.app.brain.cfg = replace(Config(), backend="cli")
    await ask(rig, TELL_AFTER + 1)
    assert rig.app.speed_card is None
