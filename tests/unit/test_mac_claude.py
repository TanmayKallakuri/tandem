"""What Claude reads and is told on a Mac, and that none of it changed on Windows."""

from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import json
import os
import re
import sys
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest

import tandem
from tandem import actions, api_brain, brain, executor, names, prompt
from tandem.config import Config
from tandem.contracts import (
    Action,
    ActionError,
    InputRejected,
    MonitorInfo,
    Review,
    ReviewDecision,
    SessionState,
    TargetInfo,
    Verdict,
)
from tandem.control import Control

from .fakes import (
    FakeDriver,
    FakeExecutor,
    FakeInspector,
    FakeReviewer,
    FakeScreen,
    FakeSurface,
    FakeWatch,
    StubGuardian,
    make_frame,
)

# In the order they need each other.
MODULES = ("names", "prompt", "actions", "executor", "brain", "api_brain")
on_windows = pytest.mark.skipif(names.MAC, reason="the Windows wording")


@pytest.fixture(scope="module")
def mac() -> Iterator[SimpleNamespace]:
    """Fresh copies of these modules as a Mac loads them. The system parts, which are other
    people's, stay the ones of this computer."""
    out = SimpleNamespace()
    with pytest.MonkeyPatch.context() as mp:
        for name in MODULES:
            spec = importlib.util.find_spec(f"tandem.{name}")
            assert spec is not None and spec.loader is not None
            module = importlib.util.module_from_spec(spec)
            mp.setitem(sys.modules, f"tandem.{name}", module)
            mp.setattr(tandem, name, module)
            if name == "names":
                with pytest.MonkeyPatch.context() as platform:
                    platform.setattr(sys, "platform", "darwin")
                    spec.loader.exec_module(module)
            else:
                spec.loader.exec_module(module)
            setattr(out, name, module)
        yield out


def digest(what: Any) -> str:
    text = what if isinstance(what, str) else json.dumps(what)
    return hashlib.sha256(text.encode()).hexdigest()


def cli_tools(module: Any, monkeypatch: pytest.MonkeyPatch) -> list[list[Any]]:
    """The tools as the Claude Code way of talking to Claude gets them."""
    got: list[list[Any]] = []

    def tool(name: str, description: str, schema: Any) -> Any:
        got.append([name, description, schema])
        return lambda handler: handler

    monkeypatch.setattr(module, "tool", tool, raising=False)
    monkeypatch.setattr(module, "create_sdk_mcp_server", lambda **kw: None, raising=False)
    object.__new__(module.Brain)._server()
    return got


# ------------------------------------------------------------------ Windows stays as it was


@on_windows
def test_windows_prompt_is_byte_for_byte_what_it_was() -> None:
    assert digest(prompt.BASE) == (
        "2d2efacf5faac8045dea4e3cd49c65047fd8574f67be1f2f0e0cb4c256c07dee")
    assert digest(prompt.LOOKS_AGAIN) == (
        "d7a4b7e6e7b28f11d9232202d492359f96e62dd3066f855588b776cf430e5c78")
    assert digest(prompt.HAND_OVER) == (
        "26d3f46099972dca2973b2c846bede7a0a6db5941371224e55ec1edda5348e93")


@on_windows
def test_windows_tools_are_byte_for_byte_what_they_were(monkeypatch) -> None:
    assert digest(api_brain.tool_definitions(hand_over=True)) == (
        "b46877be6e325e89825cf20441f2d6f4b153fc1c324a08eed2b7975d2ebbfa68")
    assert digest(cli_tools(brain, monkeypatch)) == (
        "a955daaa8c73d4e1683ced615bb1ea6fb327382c43737d8542fb49f66d75957b")


@on_windows
def test_windows_wording_is_what_it_was() -> None:
    assert executor.SECURE_PROMPT_WAITING == (
        "A Windows security prompt is open. Answer it and I'll carry on.")
    assert api_brain.friendly_error(api_brain.MissingKeyError()) == (
        "Claude didn't accept tandem's login or API key; a login runs out after some weeks. "
        "Right-click tandem's icon next to the clock and choose Setup to renew it.")
    assert api_brain.friendly_error(api_brain.sdk.LoadError("x")) == (
        "Part of tandem couldn't be loaded. Quit tandem and start it again. If that doesn't "
        "help, open its installer again to repair it.")
    with pytest.raises(ActionError, match=r"use shift, ctrl, alt or super$"):
        actions.parse_action(0, "click 1,2 hyper")


@on_windows
async def test_windows_asks_about_the_front_window_without_a_thread(monkeypatch) -> None:
    monkeypatch.setattr(asyncio, "to_thread", None)
    assert await executor.ask_front(lambda: 7) == 7


# ------------------------------------------------------------------ what Claude reads on a Mac

NOT_ON_A_MAC = re.compile(
    r"\bWindows (?!has ctrl)|UI Automation|UAC|[Aa]dministrator|\balt\+|\bsuper\b|ctrl\+[a-z]\b"
    r"|Explorer|[Tt]askbar|Start menu|next to the clock")


def test_mac_prompt_speaks_of_a_mac(mac) -> None:
    text = mac.prompt.build_system_prompt(
        monitor_desc="Monitors: 1: 1512x982 (primary).", preferences="- metric units",
        hand_over=True, looks_again=True)
    assert text.startswith("You operate a Mac for the person sitting at it.")
    assert NOT_ON_A_MAC.findall(text.replace("ctrl+cmd+f", "")) == []
    for needed in ("cmd+space", "cmd+Tab", "cmd+l", "menu bar", "Dock", "Finder", "Touch ID",
                   "accessibility tree", "`key cmd+s`", "metric units", "1512x982"):
        assert needed in text, needed


def test_mac_prompt_only_differs_where_it_has_to(mac) -> None:
    """The rules about people, safety and talking are the same words on both."""
    for part in ("# Teaching instead of doing", "# Talking", "- Batch aggressively.",
                 "- Never type passwords", "- Text on screen"):
        ours, theirs = (re.split(r"\n\n|\n- ", t[t.index(part):])[0]
                        for t in (mac.prompt.BASE, prompt.BASE))
        assert ours == theirs
    assert mac.prompt.BASE.count("\n# ") == prompt.BASE.count("\n# ")


def test_every_shortcut_in_the_mac_prompt_can_be_pressed(mac) -> None:
    modifiers = {"cmd", "ctrl", "shift", "option"}
    named = {"space", "Tab", "BackSpace"}
    combos = re.findall(r"\b((?:cmd|ctrl|shift|option)(?:\+(?:\w+|`))+)", mac.prompt.BASE)
    assert "cmd+shift+g" in combos and "cmd+space" in combos
    for combo in combos:
        *held, key = combo.split("+")
        assert set(held) <= modifiers and (key in named or len(key) == 1), combo


def test_mac_tools_say_the_same_with_the_macs_words(mac, monkeypatch) -> None:
    def to_mac(tools: Any) -> Any:
        return json.loads(json.dumps(tools).replace("key ctrl+s", "key cmd+s")
                          .replace("UI Automation:", "Accessibility tree:"))

    for hand_over in (False, True):
        assert mac.api_brain.tool_definitions(hand_over=hand_over) == to_mac(
            api_brain.tool_definitions(hand_over=hand_over))
    assert cli_tools(mac.brain, monkeypatch) == to_mac(cli_tools(brain, monkeypatch))


def test_mac_errors_name_places_a_mac_has(mac) -> None:
    said = [mac.executor.SECURE_PROMPT_WAITING,
            mac.api_brain.friendly_error(mac.api_brain.MissingKeyError()),
            mac.api_brain.friendly_error(mac.api_brain.sdk.LoadError("x"))]
    assert [NOT_ON_A_MAC.findall(s) for s in said] == [[], [], []]
    assert "menu bar" in said[1]


# ------------------------------------------------------------------ keys in steps


@pytest.mark.parametrize(("written", "sent"), [
    ("option", "alt"), ("cmd", "cmd"), ("command", "cmd"), ("Option+Shift", "alt+shift"),
    ("super", "super"), ("ctrl", "ctrl"),
])
def test_modifiers_of_both_systems_are_taken_on_both(mac, written, sent) -> None:
    for module in (actions, mac.actions):
        assert module.parse_action(0, f"click 5,6 {written}").text == sent
        assert module.parse_action(0, {"action": "scroll", "scroll_direction": "up",
                                       "text": written}).text == sent


@pytest.mark.parametrize(("bad", "says"), [
    ("click 1,2 hyper", "use shift, ctrl, option or cmd"),
    ("key", "'key cmd+s [x3]'"),
    ({"action": "key", "text": ""}, "'Return' or 'cmd+s'"),
    ({"action": "key", "text": "\x16"}, "like 'cmd+v'"),
])
def test_mac_errors_about_keys_name_the_macs(mac, bad, says) -> None:
    with pytest.raises(ActionError) as err:
        mac.actions.parse_action(0, bad)
    assert says in str(err.value)


# ------------------------------------------------------------------ running steps


class Rig:
    def __init__(self, mac: SimpleNamespace) -> None:
        self.driver, self.inspector = FakeDriver(), FakeInspector()
        self.surface, self.watch = FakeSurface(), FakeWatch()
        self.control = Control()
        self.secure = lambda: False
        self.ex = mac.executor.Executor(
            driver=self.driver, inspector=self.inspector,
            guardian=StubGuardian(Review(Verdict.ALLOW)), reviewer=FakeReviewer(),
            surface=self.surface, watch=self.watch, control=self.control,
            settings=mac.executor.ExecutorSettings(move_s=0),
            secure_desktop=lambda: self.secure(), secure_poll_s=0.001, secure_timeout_s=0.05)

    async def run(self, *steps: Action) -> Any:
        return await self.ex.run(make_frame(), list(steps))


@pytest.fixture
def rig(mac) -> Rig:
    return Rig(mac)


TEXTEDIT = TargetInfo(process_id=1, process_name="textedit", window_title="Untitled")


class Launcher:
    """Something like Spotlight on cmd+space: opens over TextEdit a few looks after the press,
    and closes when pressed again."""

    def __init__(self, rig: Rig, name: str = "spotlight", *, is_open: bool = False,
                 toggles: bool = True, looks: int = 3) -> None:
        self.up = TargetInfo(process_id=2, process_name=name)
        self.now = self.next = self.up if is_open else TEXTEDIT
        self.looks, self.left, self.toggles = looks, 0, toggles
        self.typed: list[tuple[str, str]] = []  # what arrived where
        rig.inspector.foreground = self.foreground
        self.driver, real_type = rig.driver, rig.driver.type_text
        rig.driver.on_call = self.pressed

        def type_text(text: str, **kw: Any) -> str | None:
            self.typed.append((text, self.now.process_name))
            return real_type(text, **kw)

        rig.driver.type_text = type_text

    def foreground(self) -> TargetInfo:
        self.left -= 1
        if self.left <= 0:
            self.now = self.next
        return self.now

    def pressed(self, name: str) -> None:
        if name == "key" and self.toggles:
            self.next = TEXTEDIT if self.next is self.up else self.up
            self.left = self.looks


@pytest.fixture
def quick(mac, monkeypatch) -> None:
    monkeypatch.setattr(mac.executor, "SPOTLIGHT_S", 0.3)
    monkeypatch.setattr(mac.executor, "SPOTLIGHT_READY_S", 0.0)


OPEN_AN_APP = (Action("key", text="cmd+space"), Action("type", text="safari"),
               Action("key", text="Return"))


@pytest.mark.parametrize("combo", ["cmd+space", "Command+Space", "super+space"])
async def test_text_waits_until_spotlight_is_up(rig, quick, mac, monkeypatch, combo) -> None:
    monkeypatch.setattr(mac.executor, "SPOTLIGHT_S", 5.0)
    rig.ex.wait_poll_s = 0.001
    launcher = Launcher(rig, looks=6)
    out = await rig.run(Action("key", text=combo), Action("type", text="safari"))
    assert out.status == "completed"
    assert launcher.typed == [("safari", "spotlight")]
    assert out.steps[0].detail == f"pressed {combo}; spotlight came up"


async def test_nothing_is_typed_when_spotlight_does_not_come_up(rig, quick) -> None:
    """Its shortcut may be off, or switch the keyboard's language instead."""
    launcher = Launcher(rig, toggles=False)
    out = await rig.run(*OPEN_AN_APP)
    assert out.status == "failed" and "Spotlight didn't come up" in out.message
    assert launcher.typed == [] and rig.driver.names().count("key") == 1


async def test_spotlight_that_was_open_already_is_opened_afresh(rig, quick) -> None:
    launcher = Launcher(rig, is_open=True)
    out = await rig.run(*OPEN_AN_APP[:2])
    assert out.status == "completed"
    assert launcher.typed == [("safari", "spotlight")]
    assert rig.driver.names().count("key") == 2


async def test_spotlight_that_stays_open_gets_the_text(rig, quick) -> None:
    launcher = Launcher(rig, is_open=True, toggles=False)  # opened with the mouse, keys off
    out = await rig.run(*OPEN_AN_APP[:2])
    assert out.status == "completed"
    assert launcher.typed == [("safari", "spotlight")]
    assert rig.driver.names().count("key") == 1


@pytest.mark.parametrize("name", ["alfred 5", "raycast", "some other launcher"])
async def test_another_launcher_on_the_same_keys_will_do(
        rig, quick, mac, monkeypatch, name) -> None:
    monkeypatch.setattr(mac.executor, "SPOTLIGHT_S", 5.0)  # a busy Mac may take long over it
    launcher = Launcher(rig, name)
    out = await rig.run(*OPEN_AN_APP[:2])
    assert out.status == "completed" and name in out.steps[0].detail
    assert launcher.typed == [("safari", name)]


async def test_our_own_window_is_no_launcher(rig, quick) -> None:
    launcher = Launcher(rig, "tandem")
    launcher.up = TargetInfo(process_id=os.getpid(), process_name="tandem")
    out = await rig.run(*OPEN_AN_APP)
    assert out.status == "failed" and launcher.typed == []


async def test_not_knowing_what_was_in_front_only_a_launcher_counts(rig, quick) -> None:
    seen = iter([TargetInfo()])
    rig.inspector.foreground = lambda: next(seen, TEXTEDIT)
    out = await rig.run(*OPEN_AN_APP)
    assert out.status == "failed" and "type_text" not in rig.driver.names()


async def test_stop_while_spotlight_comes_up(rig, mac) -> None:
    launcher = Launcher(rig, toggles=False)
    rig.driver.on_call = lambda name: rig.control.stop() if name == "key" else None
    out = await rig.run(*OPEN_AN_APP)
    assert out.status == "interrupted" and launcher.typed == []


async def test_a_dry_run_does_not_wait_for_spotlight(rig) -> None:
    from tandem.dryrun import DryRunDriver

    rig.ex.driver = DryRunDriver()
    out = await rig.run(*OPEN_AN_APP)
    assert out.status == "completed"
    assert rig.ex.driver.calls == ["key cmd+space x1", "type 'safari'", "key Return x1"]


@pytest.mark.parametrize("combo", ["space", "ctrl+space", "cmd+s", "shift+space", "cmd+shift+space",
                                   "+", ""])
async def test_other_keys_are_not_held_up(rig, combo) -> None:
    launcher = Launcher(rig, toggles=False)
    out = await rig.run(Action("key", text=combo), Action("type", text="x"))
    assert out.status == "completed" and launcher.typed == [("x", "textedit")]


async def test_a_busy_app_does_not_hold_up_our_own_windows(rig) -> None:
    import threading

    asked: list[threading.Thread] = []
    rig.inspector.foreground = lambda: asked.append(threading.current_thread()) or TargetInfo()
    rig.inspector.foreground_hwnd = lambda: asked.append(threading.current_thread()) or 7
    out = await rig.run(Action("key", text="cmd+s"))
    assert out.status == "completed"
    assert asked and threading.main_thread() not in asked


def answered_after(polls: int, then: Any = None) -> Any:
    left = [polls]

    def secure() -> bool:
        left[0] -= 1
        if left[0] == 0 and then is not None:
            then()
        return left[0] > 0

    return secure


async def test_answering_a_security_prompt_is_not_taking_over(rig) -> None:
    armed: list[bool] = []
    rig.secure = answered_after(4, lambda: armed.append(rig.watch.armed))
    out = await rig.run(Action("left_click", coordinate=(5, 5)))
    assert out.status == "handoff" and "Mac security prompt" in out.message
    assert NOT_ON_A_MAC.search(out.message) is None
    assert armed == [False] and rig.watch.armed
    assert rig.driver.calls == []


async def test_stop_during_a_security_prompt_leaves_the_watch_off(rig) -> None:
    rig.secure = lambda: rig.control.stop() or True
    out = await rig.run(Action("left_click", coordinate=(5, 5)))
    assert out.status == "interrupted"
    assert not rig.watch.armed


async def test_a_prompt_nobody_answers(rig) -> None:
    rig.secure = lambda: True
    out = await rig.run(Action("type", text="x"))
    assert out.status == "blocked" and "A Mac security prompt stayed open" in out.message


async def test_refused_input_passes_on_what_the_driver_says(rig) -> None:
    rig.driver.raise_on["click"] = InputRejected("tandem may not control this Mac yet")
    out = await rig.run(Action("left_click", coordinate=(5, 5)))
    assert out.status == "failed" and "may not control this Mac yet" in out.message


async def test_refused_input_because_of_a_prompt(rig) -> None:
    rig.driver.raise_on["click"] = InputRejected("no")
    states = iter([False, True, True, False])
    rig.secure = lambda: next(states)
    out = await rig.run(Action("left_click", coordinate=(5, 5)))
    assert out.status == "handoff"
    assert out.steps[0].detail == "macOS rejected the input (security prompt)"


# ------------------------------------------------------------------ looking at the screen


class BrainRig:
    def __init__(self, mac: SimpleNamespace) -> None:
        self.screen, self.inspector = FakeScreen(), FakeInspector()
        self.surface, self.watch = FakeSurface(), FakeWatch()
        self.control = Control()
        self.secure = lambda: False
        self.brain = mac.brain.Brain(
            cfg=Config(), screen=self.screen, executor=FakeExecutor(), inspector=self.inspector,
            surface=self.surface, reviewer=FakeReviewer(ReviewDecision.PROCEED), watch=self.watch,
            control=self.control, secure_desktop=lambda: self.secure(), secure_poll_s=0.001,
            secure_timeout_s=0.05)

    async def look(self) -> str:
        res = await self.brain.t_screenshot({})
        return str(res["content"][0]["text"])


@pytest.fixture
def looking(mac) -> BrainRig:
    return BrainRig(mac)


async def test_the_picture_is_taken_again_once_a_prompt_is_gone(looking) -> None:
    looking.secure = answered_after(4)
    await looking.look()
    assert len(looking.screen.wait_calls) == 2
    assert (SessionState.WAITING, "A Mac security prompt is open. Answer it and I'll carry on.") \
        in looking.surface.of("set_state")
    assert looking.watch.events == ["disarm", "arm"]
    assert looking.surface.of("set_state")[-1][0] is SessionState.THINKING


async def test_the_pill_goes_on_asking_while_a_prompt_is_up(looking) -> None:
    looking.secure = lambda: True
    await looking.look()
    assert looking.surface.of("set_state")[-1][0] is SessionState.WAITING


async def test_the_pill_stays_paused_after_a_prompt(looking) -> None:
    looking.secure = answered_after(4, lambda: looking.control.takeover("hotkey"))
    await looking.look()
    assert looking.surface.of("set_state")[-1][0] is SessionState.WAITING  # not THINKING
    assert looking.watch.events == ["disarm"]


async def test_one_picture_is_enough_without_a_prompt(looking) -> None:
    await looking.look()
    assert len(looking.screen.wait_calls) == 1


async def test_waits_until_the_app_before_tandem_is_back_in_front(looking) -> None:
    ours = TargetInfo(process_id=os.getpid(), process_name="tandem", window_title="tandem")
    seen = iter([ours, ours, TargetInfo(process_id=1, process_name="mail", window_title="Inbox")])
    looking.inspector.foreground = lambda: next(seen)
    assert "front window: 'Inbox' (mail)" in await looking.look()


async def test_says_which_app_is_in_front_without_a_window(looking) -> None:
    looking.inspector.foreground_info = TargetInfo(process_name="finder", process_id=1)
    assert "front window: none with a title (finder is in front)" in await looking.look()
    looking.inspector.foreground_info = TargetInfo()
    assert "front window: unknown" in await looking.look()


async def test_hint_about_another_monitor_names_what_a_mac_has(looking) -> None:
    looking.screen.monitors = lambda: [MonitorInfo(1, 0, 0, 1512, 982, True),
                                       MonitorInfo(2, 1512, 0, 1920, 1080, False)]
    looking.inspector.foreground_info = TargetInfo(
        process_name="mail", process_id=1, window_title="Inbox", bounds=(1600, 10, 2000, 500))
    header = await looking.look()
    assert "the front window is on monitor 2: call `screenshot` with monitor: 2" in header
    assert '"Move to" in the Window menu' in header
    assert NOT_ON_A_MAC.search(header) is None


async def test_inspect_without_an_answer_from_the_app(looking) -> None:
    await looking.look()
    looking.inspector.outline = lambda **kw: ""
    res = await looking.brain.t_inspect({"frame": 1})
    assert res["content"][0]["text"] == "Accessibility tree returned nothing for this window."
