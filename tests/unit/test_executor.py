from __future__ import annotations

import asyncio
import threading
import time

import pytest

from tandem import executor as executor_mod
from tandem.config import GuardianConfig
from tandem.contracts import (
    Action,
    InputRejected,
    MonitorInfo,
    Review,
    ReviewDecision,
    SessionState,
    TargetInfo,
    Verdict,
)
from tandem.control import Control
from tandem.executor import FENCE_SLACK_S, Executor, ExecutorSettings
from tandem.guardian import Guardian

from .fakes import (
    FakeDriver,
    FakeInspector,
    FakeReviewer,
    FakeSurface,
    FakeWatch,
    HangingReviewer,
    StubGuardian,
    make_frame,
)
from .marks import windows_only

ALLOW = Review(Verdict.ALLOW)


class Rig:
    def __init__(self, *reviews: Review, real_guardian: bool = False) -> None:
        self.driver = FakeDriver()
        self.inspector = FakeInspector()
        self.guardian = (Guardian(GuardianConfig(), own_pid=4242) if real_guardian
                         else StubGuardian(*reviews))
        self.reviewer = FakeReviewer()
        self.surface = FakeSurface()
        self.watch = FakeWatch()
        self.reviewer.watch = self.watch
        self.control = Control()
        self.settings = ExecutorSettings(move_s=0)
        self.secure = False
        self.ex = Executor(
            driver=self.driver, inspector=self.inspector, guardian=self.guardian,
            reviewer=self.reviewer, surface=self.surface, watch=self.watch,
            control=self.control, settings=self.settings,
            secure_desktop=lambda: self.secure, secure_poll_s=0.001, secure_timeout_s=0.05,
        )

    async def run(self, steps, frame=None, **kw):
        return await self.ex.run(frame or make_frame(), steps, **kw)


def A(name: str, **kw) -> Action:
    return Action(name, **kw)  # type: ignore[arg-type]


def click(p=(640, 400), name="left_click", **kw) -> Action:
    return A(name, coordinate=p, **kw)


@pytest.fixture
def rig() -> Rig:
    return Rig()


# ------------------------------------------------------------------ fence / halt


async def test_stale_when_physical_input_after_capture(rig):
    f = make_frame(captured_at=100.0)
    rig.watch.last_physical_input = 100.0 + FENCE_SLACK_S + 0.5
    out = await rig.run([click()], f)
    assert out.status == "stale"
    assert rig.driver.calls == []
    assert out.steps == []


async def test_not_stale_within_slack(rig):
    f = make_frame(captured_at=100.0)
    rig.watch.last_physical_input = 100.0 + FENCE_SLACK_S - 0.01
    assert (await rig.run([click()], f)).status == "completed"


async def test_not_stale_when_input_before_capture(rig):
    f = make_frame(captured_at=100.0)
    rig.watch.last_physical_input = 50.0
    assert (await rig.run([click()], f)).status == "completed"


async def test_stale_when_foreground_window_changed(rig):
    rig.inspector.hwnd = 222
    out = await rig.run([click()], fg_hwnd_at_frame=111)
    assert out.status == "stale"
    assert "window" in out.message
    assert rig.driver.calls == []


async def test_same_foreground_window_ok(rig):
    rig.inspector.hwnd = 111
    assert (await rig.run([click()], fg_hwnd_at_frame=111)).status == "completed"


@pytest.mark.parametrize("fg_at_frame", [None, 0])
async def test_no_hwnd_recorded_skips_window_fence(rig, fg_at_frame):
    rig.inspector.hwnd = 999
    assert (await rig.run([click()], fg_hwnd_at_frame=fg_at_frame)).status == "completed"


async def test_unknown_current_foreground_does_not_fence(rig):
    rig.inspector.hwnd = 0  # lookup failed
    assert (await rig.run([click()], fg_hwnd_at_frame=111)).status == "completed"


async def test_halt_already_set_is_interrupted(rig):
    rig.control.takeover("mouse")
    out = await rig.run([click()])
    assert out.status == "interrupted"
    assert rig.driver.calls == []


async def test_stopped_before_run_is_interrupted(rig):
    rig.control.stop()
    out = await rig.run([click()])
    assert out.status == "interrupted"
    assert rig.driver.calls == []


# ------------------------------------------------------------------ happy path


async def test_completed_batch_in_order_with_mapping(rig):
    steps = [click((640, 400)), A("type", text="hi"), A("key", text="Return")]
    out = await rig.run(steps)
    assert out.status == "completed"
    assert [r.index for r in out.steps] == [0, 1, 2]
    assert all(r.ok for r in out.steps)
    assert rig.driver.names() == ["click", "type_text", "key"]
    assert rig.driver.calls[0][1] == ((1280, 800),)


async def test_mapping_uses_monitor_offset_and_scale():
    mon = MonitorInfo(index=2, left=-1920, top=100, width=1920, height=1080, is_primary=False)
    f = make_frame(monitor=mon, width=960, height=540)
    r = Rig()
    await r.run([click((0, 0)), click((959, 539))], f)
    pts = [c[1][0] for c in r.driver.calls]
    assert pts == [f.to_screen((0, 0)), f.to_screen((959, 539))]
    assert pts[0][0] < 0  # negative-left monitor
    assert pts[0][1] in (100, 101) and pts[1][0] < 0 and pts[1][1] > 1100


@pytest.mark.parametrize(
    ("name", "button", "count"),
    [
        ("left_click", "left", 1), ("right_click", "right", 1), ("middle_click", "middle", 1),
        ("double_click", "left", 2), ("triple_click", "left", 3),
    ],
)
async def test_click_family_driver_args(rig, name, button, count):
    await rig.run([click(name=name, text="ctrl+shift")])
    assert rig.driver.calls == [
        ("click", ((1280, 800),), {"button": button, "count": count, "modifiers": "ctrl+shift"})
    ]


async def test_click_without_modifiers_passes_none(rig):
    await rig.run([click()])
    assert rig.driver.calls[0][2]["modifiers"] is None


async def test_click_without_coordinate_clicks_in_place(rig):
    out = await rig.run([A("left_click")])
    assert out.status == "completed"
    assert rig.driver.calls == [
        ("click", (None,), {"button": "left", "count": 1, "modifiers": None})
    ]


async def test_scroll_args(rig):
    await rig.run([A("scroll", coordinate=(640, 400), scroll_direction="down",
                     scroll_amount=7, text="ctrl")])
    assert rig.driver.calls == [
        ("scroll", ((1280, 800),), {"direction": "down", "amount": 7, "modifiers": "ctrl"})
    ]


async def test_scroll_without_coordinate(rig):
    await rig.run([A("scroll", scroll_direction="up", scroll_amount=3)])
    assert rig.driver.calls[0][1] == (None,)


async def test_key_repeat_and_type(rig):
    await rig.run([A("key", text="Tab", repeat=4), A("type", text="héllo")])
    assert rig.driver.calls == [
        ("key", ("Tab",), {"repeat": 4}),
        ("type_text", ("héllo",), {}),
    ]


async def test_drag_args(rig):
    f = make_frame()
    await rig.run([A("left_click_drag", start_coordinate=(100, 100), coordinate=(640, 400),
                     text="shift")], f)
    name, args, kw = rig.driver.calls[0]
    assert name == "drag"
    assert args == (f.to_screen((100, 100)), (1280, 800))
    assert kw["modifiers"] == "shift"
    assert kw["duration_s"] >= 0.25


async def test_mouse_move_and_buttons(rig):
    await rig.run([A("mouse_move", coordinate=(640, 400)), A("left_mouse_down"),
                   A("left_mouse_up")])
    assert rig.driver.calls == [
        ("move", ((1280, 800),), {"duration_s": 0}),
        ("button", (), {"down": True}),
        ("button", (), {"down": False}),
    ]


async def test_hold_key_gets_halt_event(rig):
    await rig.run([A("hold_key", text="shift", duration=2.0)])
    name, args, kw = rig.driver.calls[0]
    assert (name, args) == ("hold_key", ("shift",))
    assert kw["duration_s"] == 2.0
    assert kw["cancel"] is rig.control.halt


async def test_wait_sleeps_and_does_not_touch_driver(rig):
    t0 = time.monotonic()
    out = await rig.run([A("wait", duration=0.15)])
    assert out.status == "completed"
    assert time.monotonic() - t0 >= 0.1
    assert rig.driver.calls == []


async def test_wait_returns_early_when_halt_set_during_wait(rig):
    async def poke():
        await asyncio.sleep(0.1)
        rig.control.takeover("mouse")

    t0 = time.monotonic()
    poker = asyncio.ensure_future(poke())
    out = await rig.run([A("wait", duration=10.0), click()])
    await poker
    assert time.monotonic() - t0 < 3
    assert out.status == "interrupted"
    assert rig.driver.names() == []  # second step never ran


async def test_results_have_details(rig):
    out = await rig.run([click(), A("type", text="abc")])
    assert out.steps[1].detail == "typed 3 characters"
    assert out.steps[0].action.name == "left_click"


async def test_click_detail_names_target(rig):
    rig.inspector.default_target = TargetInfo(name="OK", control_type="ButtonControl")
    out = await rig.run([click()])
    assert "OK" in out.steps[0].detail


async def test_show_step_and_acting_state(rig):
    await rig.run([click()])
    assert rig.surface.of("show_step") == ["left_click at (640, 400)"]
    assert SessionState.ACTING in rig.surface.states()


async def test_pulse_at_screen_point(rig):
    await rig.run([click()])
    assert rig.surface.of("pulse") == [((1280, 800), "click")]


# ------------------------------------------------------------------ failures


async def test_coordinate_outside_frame_fails_without_performing(rig):
    out = await rig.run([click((1280, 10))])
    assert out.status == "failed"
    assert rig.driver.calls == []
    assert out.steps[-1].ok is False and out.steps[-1].index == 0


@pytest.mark.parametrize("pt", [(-1, 0), (0, -1), (1280, 0), (0, 800), (5000, 5000)])
async def test_coordinate_bounds(rig, pt):
    assert (await rig.run([click(pt)])).status == "failed"


async def test_drag_start_outside_frame_fails(rig):
    out = await rig.run([A("left_click_drag", start_coordinate=(-5, 5), coordinate=(5, 5))])
    assert out.status == "failed" and rig.driver.calls == []


async def test_failure_midway_keeps_earlier_steps_and_skips_rest(rig):
    out = await rig.run([click(), click((2000, 2000)), A("type", text="x")])
    assert out.status == "failed"
    assert [r.ok for r in out.steps] == [True, False]
    assert rig.driver.names() == ["click"]


async def test_driver_exception_fails_and_releases(rig):
    rig.driver.raise_on["type_text"] = RuntimeError("boom")
    out = await rig.run([click(), A("type", text="x"), click()])
    assert out.status == "failed"
    assert [r.ok for r in out.steps] == [True, False]
    assert out.steps[1].index == 1
    assert "boom" in out.steps[1].detail
    assert rig.driver.release_calls >= 1
    assert rig.driver.names() == ["click"]


async def test_driver_exception_without_message_still_has_detail(rig):
    rig.driver.raise_on["click"] = KeyError()
    out = await rig.run([click()])
    assert out.status == "failed" and out.steps[0].detail


async def test_release_failure_does_not_mask_outcome(rig):
    rig.driver.raise_on["click"] = RuntimeError("boom")

    def bad_release():
        raise OSError("nope")

    rig.driver.release_all = bad_release  # type: ignore[method-assign]
    assert (await rig.run([click()])).status == "failed"


async def test_halt_set_by_driver_mid_batch_interrupts(rig):
    rig.driver.on_call = lambda name: rig.control.takeover("mouse") if name == "click" else None
    out = await rig.run([click(), A("type", text="x")])
    assert out.status == "interrupted"
    assert [r.index for r in out.steps] == [0]
    assert rig.driver.names() == ["click"]  # hook runs before record, but click was recorded
    assert rig.driver.release_calls >= 1


async def test_stop_mid_batch_says_stop(rig):
    rig.driver.on_call = lambda name: rig.control.stop()
    out = await rig.run([click(), click()])
    assert out.status == "interrupted"
    assert "Stop" in out.message
    assert len(rig.driver.calls) == 1
    assert rig.driver.release_calls >= 1


async def test_takeover_message_mentions_how(rig):
    rig.driver.on_call = lambda name: rig.control.takeover("mouse")
    out = await rig.run([click(), click()])
    assert "mouse" in out.message


async def test_cancellation_releases_input(rig):
    rig.reviewer = HangingReviewer()
    rig.ex.reviewer = rig.reviewer
    rig.ex.guardian = StubGuardian(Review(Verdict.REVIEW, "r"))
    task = asyncio.ensure_future(rig.run([click()]))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert rig.driver.release_calls >= 1


# ------------------------------------------------------------------ guardian gate


async def test_block_not_performed():
    r = Rig(Review(Verdict.BLOCK, "nope"))
    out = await r.run([click()])
    assert out.status == "blocked"
    assert "nope" in out.message
    assert r.driver.calls == []
    assert r.reviewer.calls == []


async def test_block_keeps_earlier_step_results():
    r = Rig(ALLOW, Review(Verdict.BLOCK, "nope"))
    out = await r.run([click(), click()])
    assert out.status == "blocked"
    assert len(out.steps) == 1 and out.steps[0].ok
    assert r.driver.names() == ["click"]


async def test_review_asks_with_countdown_and_proceeds():
    r = Rig(Review(Verdict.REVIEW, "sends mail"))
    r.settings = ExecutorSettings(move_s=0, review_countdown_s=7.5)
    r.ex.settings = r.settings
    r.reviewer.decision = ReviewDecision.PROCEED
    out = await r.run([click()])
    assert out.status == "completed"
    assert len(r.reviewer.calls) == 1
    review, step, countdown = r.reviewer.calls[0]
    assert review.verdict is Verdict.REVIEW
    assert countdown == 7.5 == r.settings.review_countdown_s
    assert "left_click" in step
    assert r.driver.names() == ["click"]


async def test_review_disarms_watch_during_and_rearms_after():
    r = Rig(Review(Verdict.REVIEW, "x"))
    await r.run([click()])
    assert r.reviewer.watch_armed_during == [False]
    assert r.watch.events[0] == "disarm" and r.watch.events[-1] == "arm"
    assert r.watch.armed


async def test_review_sets_reviewing_state():
    r = Rig(Review(Verdict.REVIEW, "x"))
    await r.run([click()])
    assert SessionState.REVIEWING in r.surface.states()


async def test_review_cancel_not_performed():
    r = Rig(Review(Verdict.REVIEW, "x"))
    r.reviewer.decision = ReviewDecision.CANCEL
    out = await r.run([click()])
    assert out.status == "cancelled"
    assert r.driver.calls == []
    assert r.watch.armed


async def test_approve_countdown_zero():
    r = Rig(Review(Verdict.APPROVE, "pay"))
    out = await r.run([click()])
    assert out.status == "completed"
    assert r.reviewer.calls[0][2] == 0
    assert r.driver.names() == ["click"]


async def test_approve_cancel():
    r = Rig(Review(Verdict.APPROVE, "pay"))
    r.reviewer.decision = ReviewDecision.CANCEL
    assert (await r.run([click()])).status == "cancelled"


@pytest.mark.parametrize("decision", [ReviewDecision.PROCEED, ReviewDecision.CANCEL])
async def test_handoff_never_performed(decision):
    r = Rig(Review(Verdict.HANDOFF, "password"))
    r.reviewer.decision = decision
    out = await r.run([A("type", text="secret")])
    assert out.status == ("handoff" if decision is ReviewDecision.PROCEED else "cancelled")
    assert r.driver.calls == []
    assert r.reviewer.calls[0][2] == 0
    assert SessionState.WAITING in r.surface.states()


async def test_handoff_proceed_stops_the_batch():
    r = Rig(Review(Verdict.HANDOFF, "pw"), ALLOW)
    out = await r.run([A("type", text="a"), click()])
    assert out.status == "handoff"
    assert r.driver.calls == []


async def test_stop_during_review_is_interrupted():
    r = Rig(Review(Verdict.REVIEW, "x"))
    r.reviewer = HangingReviewer()
    r.ex.reviewer = r.reviewer
    task = asyncio.ensure_future(r.run([click()]))
    await asyncio.sleep(0.05)
    r.control.stop()
    r.reviewer.release(ReviewDecision.PROCEED)
    out = await asyncio.wait_for(task, 2)
    assert out.status == "interrupted"
    assert r.driver.calls == []
    assert r.watch.events == ["disarm"]  # not re-armed after a stop


async def test_takeover_during_review_does_not_run_the_step():
    # The user grabbing the wheel while a review is open must not end with Claude acting.
    r = Rig(Review(Verdict.REVIEW, "x"))
    r.reviewer.on_ask = lambda: r.control.takeover("mouse")
    r.reviewer.decision = ReviewDecision.PROCEED
    out = await r.run([click()])
    assert r.driver.calls == []
    assert out.status == "interrupted"


async def test_review_requested_by_claude_goes_through_real_guardian():
    r = Rig(real_guardian=True)
    r.reviewer.decision = ReviewDecision.CANCEL
    out = await r.run([click(review="Sends the email")])
    assert out.status == "cancelled"
    assert r.driver.calls == []


@windows_only
async def test_real_guardian_blocks_password_manager():
    r = Rig(real_guardian=True)
    r.inspector.foreground_info = TargetInfo(process_name="1password.exe")
    out = await r.run([click()])
    assert out.status == "blocked" and r.driver.calls == []


async def test_real_guardian_hands_off_password_field():
    r = Rig(real_guardian=True)
    r.inspector.focused_info = TargetInfo(control_type="EditControl", is_password=True)
    r.reviewer.decision = ReviewDecision.PROCEED
    out = await r.run([A("type", text="hunter2")])
    assert out.status == "handoff"
    assert r.driver.calls == []


# ------------------------------------------------------------------ protected rects / queries


async def test_step_aside_before_perform_when_target_in_protected_rect(rig):
    rig.surface.rects = [(1200, 700, 1400, 900)]
    seen_before: list[bool] = []
    rig.driver.on_call = lambda name: seen_before.append(bool(rig.surface.of("step_aside")))
    await rig.run([click((640, 400))])
    assert rig.surface.of("step_aside") == [(1280, 800)]
    assert seen_before == [True]


async def test_no_step_aside_when_outside_rects(rig):
    rig.surface.rects = [(0, 0, 50, 50)]
    await rig.run([click((640, 400))])
    assert rig.surface.of("step_aside") == []


async def test_protected_rect_upper_bound_exclusive(rig):
    rig.surface.rects = [(1000, 700, 1280, 800)]  # x1/y1 exclusive; target is exactly (1280, 800)
    await rig.run([click((640, 400))])
    assert rig.surface.of("step_aside") == []


async def test_drag_start_in_protected_rect_steps_aside(rig):
    f = make_frame()
    start_screen = f.to_screen((100, 100))
    rig.surface.rects = [(start_screen[0] - 5, start_screen[1] - 5,
                          start_screen[0] + 5, start_screen[1] + 5)]
    await rig.run([A("left_click_drag", start_coordinate=(100, 100), coordinate=(640, 400))], f)
    assert rig.surface.of("step_aside") == [start_screen]


async def test_text_producing_steps_query_focused_shortcuts_do_not(rig):
    rig.inspector.focused_info = TargetInfo(name="Body", control_type="EditControl")
    await rig.run([A("type", text="a"), A("key", text="Return"),
                   A("hold_key", text="a", duration=0.01), A("key", text="ctrl+s")])
    # type, Return (it presses whatever has focus) and the held character; not ctrl+s
    assert rig.inspector.focused_calls == 3
    assert rig.inspector.target_at_calls == []
    info = rig.inspector.focused_info
    assert [t for _, t, _ in rig.guardian.asked] == [info, info, info, None]


async def test_pointer_steps_query_target_at_screen_point(rig):
    await rig.run([click((640, 400)), A("mouse_move", coordinate=(0, 0)),
                   A("scroll", coordinate=(100, 100), scroll_direction="up", scroll_amount=1)])
    f = make_frame()
    # every pointer step learns what it lands on (blocked apps, tandem's own UI)
    assert rig.inspector.target_at_calls == [(1280, 800), f.to_screen((0, 0)),
                                             f.to_screen((100, 100))]
    assert rig.inspector.focused_calls == 0


async def test_click_without_coordinate_queries_cursor_position(rig):
    rig.driver.cursor = (33, 44)
    await rig.run([A("left_click"), A("scroll", scroll_direction="up", scroll_amount=1)])
    assert rig.inspector.target_at_calls == [(33, 44), (33, 44)]


async def test_wait_queries_nothing(rig):
    await rig.run([A("wait", duration=0.01)])
    assert rig.inspector.target_at_calls == [] and rig.inspector.focused_calls == 0


async def test_guardian_receives_foreground_and_target(rig):
    tgt = TargetInfo(name="Save", control_type="ButtonControl")
    rig.inspector.targets[(1280, 800)] = tgt
    await rig.run([click((640, 400))])
    action, target, fg = rig.guardian.asked[0]
    assert target is tgt and fg is rig.inspector.foreground_info
    assert action.name == "left_click"


async def test_guardian_asked_once_per_step_before_performing():
    r = Rig()
    order: list[str] = []
    orig = r.guardian.review_step

    def spy(*a):
        order.append("review")
        return orig(*a)

    r.guardian.review_step = spy  # type: ignore[method-assign]
    r.driver.on_call = lambda name: order.append("perform")
    await r.run([click(), click()])
    assert order == ["review", "perform", "review", "perform"]


async def test_point_still_covered_after_step_aside_fails_without_clicking(rig):
    rig.surface.rects = [(1000, 700, 1400, 900)]  # covers screen (1280, 800) = frame (640, 400)
    rig.surface.stuck = True
    out = await rig.run([click()])
    assert out.status == "failed"
    assert "tandem" in out.message
    assert not any("click" in str(c) for c in rig.driver.calls)


async def test_reviewed_enter_looks_up_the_focused_control(rig):
    rig.inspector.focused_info = TargetInfo(name="Delete account", control_type="ButtonControl")
    await rig.run([A("key", text="Return", review="Deletes the account")])
    assert rig.inspector.focused_calls == 1
    assert rig.guardian.asked[0][1] == rig.inspector.focused_info


async def test_shortcut_while_tandem_has_focus_looks_up_focused(rig, monkeypatch):
    import os
    rig.inspector.foreground_info = TargetInfo(process_id=os.getpid(), window_title="tandem")
    await rig.run([A("key", text="ctrl+a")])
    assert rig.inspector.focused_calls == 1


async def test_type_detail_uses_driver_description(rig):
    rig.driver.type_result = "pasted 5 characters"
    out = await rig.run([A("type", text="hello")])
    assert out.steps[0].detail == "pasted 5 characters"


async def test_type_detail_falls_back_when_driver_returns_nothing(rig):
    for empty in (None, ""):
        rig.driver.type_result = empty
        out = await rig.run([A("type", text="hello")])
        assert out.steps[0].detail == "typed 5 characters"


# ------------------------------------------------------------------ secure desktop / UIPI


async def test_secure_desktop_waits_then_hands_off_without_acting(rig):
    rig.secure = True
    polls = {"n": 0}

    def secure() -> bool:
        polls["n"] += 1
        return polls["n"] < 4

    rig.ex.secure_desktop = secure
    out = await rig.run([click()])
    assert out.status == "handoff"
    assert "security prompt" in out.message and "closed" in out.message
    assert rig.driver.calls == []
    assert SessionState.WAITING in rig.surface.states()
    assert "security prompt" in rig.surface.of("set_state")[0][1]


async def test_secure_desktop_never_closing_is_blocked(rig):
    rig.secure = True
    out = await rig.run([A("type", text="x")])
    assert out.status == "blocked"
    assert "2 minutes" in out.message
    assert rig.driver.calls == []


async def test_secure_desktop_wait_honours_halt(rig):
    rig.secure = True
    rig.ex.secure_timeout_s = 5.0

    def on_poll() -> bool:
        rig.control.stop()
        return True

    rig.ex.secure_desktop = on_poll
    out = await rig.run([click()])
    assert out.status == "interrupted"
    assert "Stop" in out.message


async def test_wait_step_ignores_secure_desktop(rig):
    rig.secure = True
    out = await rig.run([A("wait", duration=0.01)])
    assert out.status == "completed"


async def test_input_rejected_on_secure_desktop_waits_then_hands_off(rig):
    rig.driver.raise_on["click"] = InputRejected("uipi")
    polls = {"n": 0}

    def secure() -> bool:
        polls["n"] += 1
        return polls["n"] >= 2 and polls["n"] < 5  # clear before the step, open after it fails

    rig.ex.secure_desktop = secure
    out = await rig.run([click()])
    assert out.status == "handoff"
    assert "security prompt" in out.message
    assert [r.ok for r in out.steps] == [False]


@windows_only
async def test_input_rejected_pointer_on_elevated_target_shows_handoff_card(rig):
    rig.driver.raise_on["click"] = InputRejected("uipi")
    rig.inspector.default_target = TargetInfo(name="Ok", process_name="regedit.exe", elevated=True)
    out = await rig.run([click()])
    assert out.status == "handoff"
    assert "administrator" in out.message
    (review, _, _), = rig.reviewer.calls
    assert review.verdict is Verdict.HANDOFF and "regedit" in review.reason.lower()
    assert [r.ok for r in out.steps] == [False]


@windows_only
async def test_input_rejected_keyboard_uses_foreground_elevation(rig):
    rig.driver.raise_on["type_text"] = InputRejected("uipi")
    rig.inspector.foreground_info = TargetInfo(process_name="taskmgr.exe", elevated=True)
    out = await rig.run([A("type", text="x")])
    assert out.status == "handoff" and "administrator" in out.message


async def test_input_rejected_elevated_card_declined_is_cancelled(rig):
    rig.driver.raise_on["click"] = InputRejected("uipi")
    rig.inspector.default_target = TargetInfo(process_name="regedit.exe", elevated=True)
    rig.reviewer.decision = ReviewDecision.CANCEL
    assert (await rig.run([click()])).status == "cancelled"


async def test_input_rejected_otherwise_is_a_plain_failure(rig):
    rig.driver.raise_on["click"] = InputRejected("uipi")
    out = await rig.run([click()])
    assert out.status == "failed"
    assert rig.reviewer.calls == []


# ------------------------------------------------------------------ Claude's pointer


def _glide(rig: Rig, move_s: float, *, instant: bool = True) -> None:
    rig.ex.settings = ExecutorSettings(move_s=move_s, instant_real_cursor=instant)
    rig.driver_times: list[float] = []  # type: ignore[attr-defined]
    rig.driver.on_call = lambda name: rig.driver_times.append(time.monotonic())  # type: ignore[attr-defined]


async def test_pointer_arrives_before_the_click_lands(rig):
    _glide(rig, 0.06)
    out = await rig.run([click((640, 400))])
    assert out.status == "completed"
    assert rig.surface.of("cursor_to") == [((1280, 800), 0.06)]
    assert rig.driver.names() == ["click"]
    assert rig.driver_times[0] - rig.surface.cursor_times[0] >= 0.05


async def test_pointer_glide_then_press_then_input(rig):
    _glide(rig, 0.01)
    await rig.run([click((640, 400))])
    kinds = [k for k, _ in rig.surface.events if k in ("cursor_to", "pulse")]
    assert kinds == ["cursor_to", "pulse"]  # the rings land where the pointer arrived


async def test_pointer_glide_overlaps_the_target_lookup(rig):
    """The wait is what is left of the glide, not the glide on top of the lookup."""
    _glide(rig, 0.15)
    slow = rig.inspector.target_at

    def lookup(p):  # type: ignore[no-untyped-def]
        time.sleep(0.15)
        return slow(p)

    rig.inspector.target_at = lookup  # type: ignore[method-assign]
    await rig.run([click()])
    assert rig.driver_times[0] - rig.surface.cursor_times[0] < 0.27


async def test_pointer_goes_to_the_drag_start_then_rides_the_drag(rig):
    _glide(rig, 0.02)
    rig.driver.cursor = (1000, 1000)  # far from the drag start: the full glide
    await rig.run([A("left_click_drag", start_coordinate=(10, 20), coordinate=(300, 400))])
    assert rig.surface.of("cursor_to") == [((20, 40), 0.02), ((600, 800), 0.25)]
    assert rig.driver.calls[0][2]["duration_s"] == 0.25  # same pace as the pointer
    assert rig.driver_times[0] - rig.surface.cursor_times[0] >= 0.015


async def test_drag_keeps_a_registering_duration_at_any_speed(rig):
    _glide(rig, 0.4)
    await rig.run([A("left_click_drag", start_coordinate=(10, 20), coordinate=(300, 400))])
    assert rig.surface.of("cursor_to")[-1] == ((600, 800), 0.8)
    assert rig.driver.calls[0][2]["duration_s"] == 0.8


async def test_mouse_move_jumps_the_real_pointer_when_instant(rig):
    _glide(rig, 0.03)
    rig.driver.cursor = (2000, 1500)
    await rig.run([A("mouse_move", coordinate=(100, 100))])
    assert rig.surface.of("cursor_to") == [((200, 200), 0.03)]
    assert rig.driver.calls == [("move", ((200, 200),), {"duration_s": 0.0})]


@pytest.mark.parametrize(("start", "expected"), [
    ((1280 - 1800, 800), 0.3),  # across the screen: the full glide
    ((1280 - 450, 800), 0.15),  # half the reference distance: half the time
    ((1280 - 30, 800), 0.017),  # a nudge: never under ~2 frames
    ((1280 - 2, 800), 0.0),  # already there: no glide, no wait
])
async def test_short_hops_glide_proportionally_faster(rig, start, expected):
    _glide(rig, 0.3)
    rig.driver.cursor = start
    await rig.run([click((640, 400))])
    ((_, glide),) = rig.surface.of("cursor_to")
    assert glide == pytest.approx(expected)
    assert rig.driver_times[0] - rig.surface.cursor_times[0] >= expected - 0.01


async def test_pointer_takes_the_full_glide_when_the_position_is_unknown(rig):
    _glide(rig, 0.05)

    def broken() -> tuple[int, int]:
        raise OSError("GetCursorPos failed")

    rig.driver.cursor_position = broken  # type: ignore[method-assign]
    await rig.run([click((640, 400))])
    assert rig.surface.of("cursor_to") == [((1280, 800), 0.05)]


async def test_animated_real_pointer_moves_with_the_drawn_one(rig):
    _glide(rig, 0.3, instant=False)
    rig.driver.cursor = (2000, 1500)
    await rig.run([A("mouse_move", coordinate=(100, 100))])
    assert rig.driver.calls == [("move", ((200, 200),), {"duration_s": 0.3})]
    assert rig.driver_times[0] - rig.surface.cursor_times[0] < 0.2  # no wait on top


async def test_scroll_glides_only_with_a_coordinate(rig):
    _glide(rig, 0.0)
    await rig.run([A("scroll", coordinate=(50, 60), scroll_direction="down", scroll_amount=2),
                   A("scroll", scroll_direction="up", scroll_amount=1)])
    assert rig.surface.of("cursor_to") == [((100, 120), 0.0)]


async def test_keyboard_wait_and_bare_buttons_leave_the_pointer_alone(rig):
    _glide(rig, 0.0)
    await rig.run([A("type", text="hi"), A("key", text="ctrl+s"), A("wait", duration=0.0),
                   A("left_mouse_down"), A("left_mouse_up"), click(None)])
    assert rig.surface.of("cursor_to") == []


async def test_takeover_during_the_glide_skips_the_step(rig):
    _glide(rig, 0.2)
    asyncio.get_running_loop().call_later(0.05, rig.control.takeover, "mouse")
    out = await rig.run([click(), click((10, 10))])
    assert out.status == "interrupted"
    assert rig.driver.calls == []
    assert [(r.index, r.ok) for r in out.steps] == [(0, False)]
    assert "took control" in out.steps[0].detail
    assert rig.driver.release_calls >= 1


async def test_pointer_rests_on_the_step_while_it_waits_for_review():
    r = Rig(Review(Verdict.APPROVE, "pays money"))
    _glide(r, 0.0)
    await r.run([click((640, 400))])
    names = [k for k, _ in r.surface.events]
    assert names.index("cursor_to") < names.index("set_state")
    assert r.surface.states()[0] is SessionState.REVIEWING


async def test_blocked_step_never_waits_for_the_glide():
    r = Rig(Review(Verdict.BLOCK, "password manager"))
    _glide(r, 0.5)
    started = time.monotonic()
    out = await r.run([click()])
    assert out.status == "blocked"
    assert time.monotonic() - started < 0.3
    assert r.driver.calls == []


# ------------------------------------------------------------------ event-driven wait


def _probe_rig(rig, seq, **settings):
    """Give the rig's executor a probe that replays ``seq`` (last value repeats)."""
    it = iter(seq)
    last = [seq[0]]

    def probe() -> bytes:
        last[0] = next(it, last[0])
        return last[0]

    rig.settings = ExecutorSettings(move_s=0, **settings)
    rig.ex.settings = rig.settings
    rig.ex.probe = probe
    rig.ex.wait_poll_s = 0.01


A0, B0 = bytes(100), bytes([255]) * 100


async def test_wait_ends_early_when_screen_changes_then_settles(rig):
    _probe_rig(rig, [A0, A0, B0, B0], max_wait_s=5.0, wait_quiet_s=0.05)
    t0 = time.monotonic()
    out = await rig.run([A("wait", duration=5.0)])
    assert out.status == "completed"
    assert time.monotonic() - t0 < 2
    detail = out.steps[0].detail
    assert detail.startswith("waited ") and detail.endswith("s (screen settled)")


async def test_wait_runs_full_capped_duration_when_nothing_changes(rig):
    _probe_rig(rig, [A0], max_wait_s=0.2, wait_quiet_s=0.05)
    t0 = time.monotonic()
    out = await rig.run([A("wait", duration=5.0)])
    took = time.monotonic() - t0
    assert 0.15 <= took < 2
    assert "settled" not in out.steps[0].detail


async def test_wait_is_capped_without_a_probe(rig):
    rig.settings = ExecutorSettings(move_s=0, max_wait_s=0.1)
    rig.ex.settings = rig.settings
    t0 = time.monotonic()
    out = await rig.run([A("wait", duration=30.0)])
    assert time.monotonic() - t0 < 2
    assert out.steps[0].detail == "waited 0.1s"


async def test_wait_with_probe_halts_immediately(rig):
    _probe_rig(rig, [A0], max_wait_s=10.0)

    async def poke():
        await asyncio.sleep(0.1)
        rig.control.takeover("mouse")

    t0 = time.monotonic()
    poker = asyncio.ensure_future(poke())
    out = await rig.run([A("wait", duration=10.0), click()])
    await poker
    assert time.monotonic() - t0 < 2
    assert out.status == "interrupted"
    assert rig.driver.names() == []


async def test_wait_survives_a_failing_probe(rig):
    def boom() -> bytes:
        raise RuntimeError("grab failed")

    rig.settings = ExecutorSettings(move_s=0, max_wait_s=0.1)
    rig.ex.settings = rig.settings
    rig.ex.probe = boom
    out = await rig.run([A("wait", duration=1.0)])
    assert out.status == "completed"


async def test_trailing_waits_are_skipped(rig):
    out = await rig.run([A("key", text="ctrl+l"), A("wait", duration=2.0),
                         A("key", text="Return"), A("wait", duration=2.0),
                         A("wait", duration=1.0)])
    assert out.status == "completed"
    assert [r.detail.startswith("skipped") for r in out.steps] == [False, False, False,
                                                                   True, True]
    assert "skipped" in out.message


async def test_takeover_during_lookup_skips_the_step_without_drawn_cursor(rig):
    import dataclasses
    rig.ex.settings = dataclasses.replace(rig.settings, instant_real_cursor=False)
    original = rig.ex._context

    async def lookup_then_takeover(step, pt):  # type: ignore[no-untyped-def]
        out = await original(step, pt)
        rig.control.halt.set()  # the user grabbed the mouse meanwhile
        return out

    rig.ex._context = lookup_then_takeover
    out = await rig.run([A("left_click", coordinate=(10, 10))])
    assert out.steps[0].ok is False
    assert "took control" in out.steps[0].detail
    assert rig.driver.calls == []


@pytest.mark.parametrize("verdict", [Verdict.REVIEW, Verdict.APPROVE])
async def test_another_window_in_front_after_a_review_stops_the_step(verdict):
    """Nothing watches for a takeover while a card is up, so check where the input would go."""
    rig = Rig(Review(verdict, "sends it"))
    rig.inspector.hwnd = 111
    rig.reviewer.on_ask = lambda: setattr(rig.inspector, "hwnd", 222)
    out = await rig.run([A("key", text="Return"), A("key", text="Tab")])
    assert out.status == "stale" and "window" in out.message
    assert rig.driver.calls == []
    assert [s.ok for s in out.steps] == [False]


async def test_no_card_after_a_stop_during_the_lookup():
    rig = Rig(Review(Verdict.APPROVE, "pays"))
    original = rig.ex._context

    async def lookup_then_stop(step, pt):  # type: ignore[no-untyped-def]
        out = await original(step, pt)
        rig.control.stop()
        return out

    rig.ex._context = lookup_then_stop
    out = await rig.run([click()])
    assert out.status == "interrupted" and rig.reviewer.calls == [] and rig.driver.calls == []


async def test_a_stop_can_never_slip_in_between_the_last_check_and_the_card():
    """While the window in front is being read, too."""
    rig = Rig(Review(Verdict.APPROVE, "pays"))
    loop = asyncio.get_running_loop()
    main = threading.get_ident()

    def hwnd():
        if threading.get_ident() != main:  # the event loop is free: a Stop gets in
            loop.call_soon_threadsafe(rig.control.stop)
            time.sleep(0.05)
        return 1

    rig.inspector.foreground_hwnd = hwnd
    out = await rig.run([click()])
    assert not (rig.control.stopped and rig.reviewer.calls), out


@pytest.mark.parametrize("changes", [1, 5])
async def test_a_window_that_appears_during_the_lookup_is_what_gets_judged(changes):
    rig = Rig(Review(Verdict.APPROVE, "pays"))
    original = rig.ex._context
    looked = []

    async def lookup_while_windows_change(step, pt):  # type: ignore[no-untyped-def]
        out = await original(step, pt)
        looked.append(rig.inspector.hwnd)
        if len(looked) <= changes:
            rig.inspector.hwnd += 1
        return out

    rig.ex._context = lookup_while_windows_change
    out = await rig.run([click()])
    if changes == 1:
        assert looked[:2] == [0, 1] and out.status == "completed"
    else:  # it never settles: don't click into whatever comes up next
        assert out.status == "stale" and rig.driver.calls == []


@pytest.mark.parametrize("change", ["name", "gone", "stricter"])
async def test_what_changed_under_the_card_is_not_clicked(change):
    """They said yes to one button; the page put another in its place."""
    rig = Rig(Review(Verdict.REVIEW, "sends it"))
    send = TargetInfo(name="Send", control_type="ButtonControl", process_name="chrome.exe")
    rig.inspector.default_target = send

    def swap():
        if change == "stricter":
            rig.guardian.reviews = [Review(Verdict.APPROVE, "pays")]
        else:
            rig.inspector.default_target = (
                None if change == "gone" else TargetInfo(name="Pay", process_name="chrome.exe"))

    rig.reviewer.on_ask = swap
    out = await rig.run([click(), click()])
    assert out.status == "stale" and "changed" in out.message and rig.driver.calls == []


async def test_the_card_itself_is_moved_off_the_target():
    rig = Rig(Review(Verdict.APPROVE, "pays"))
    rig.reviewer.on_ask = lambda: rig.surface.rects.append((0, 0, 5000, 5000))
    out = await rig.run([click()])
    assert out.status == "completed" and rig.surface.of("step_aside")


async def test_confirm_does_not_ask_while_the_user_has_control():
    rig = Rig()
    rig.control.takeover("mouse")
    assert "control" in (await rig.ex.confirm(Review(Verdict.APPROVE, "Remember it"), "Save"))
    assert rig.reviewer.calls == []


async def test_confirm_says_what_to_tell_claude():
    rig = Rig()
    assert await rig.ex.confirm(Review(Verdict.APPROVE, "Remember it"), "Save") is None
    rig.reviewer.decision = ReviewDecision.CANCEL
    assert "declined" in (await rig.ex.confirm(Review(Verdict.APPROVE, "Remember it"), "Save"))


@windows_only
async def test_pasting_into_an_editors_terminal_is_judged_by_the_focused_box():
    rig = Rig(real_guardian=True)
    rig.inspector.foreground_info = TargetInfo(name="x", process_name="code.exe", process_id=7)
    rig.inspector.focused_info = TargetInfo(name="Terminal 1, pwsh", control_type="EditControl",
                                            process_name="code.exe", process_id=7)
    rig.reviewer.decision = ReviewDecision.CANCEL
    out = await rig.run([Action("key", text="ctrl+v")])
    assert out.status == "cancelled" and rig.driver.calls == []
    assert rig.reviewer.calls[0][0].verdict is Verdict.APPROVE  # not just "can't tell"


@pytest.mark.parametrize("step", [
    Action("left_click", coordinate=(100, 100)), Action("left_click"),
])
async def test_the_pointer_goes_back_before_an_approved_click(step):
    """The button only shows while the pointer is on its row, and the user's hand took the
    pointer to the card."""
    rig = Rig(Review(Verdict.REVIEW, "deletes it"))
    delete = TargetInfo(name="Delete", control_type="ButtonControl", process_name="slack.exe")
    row = rig.driver.cursor
    rig.inspector.target_at = lambda p: delete if rig.driver.cursor == row else None

    def move(p, *, duration_s):
        rig.driver.calls.append(("move", (p,), {}))
        rig.driver.cursor = p

    rig.driver.move = move
    rig.reviewer.on_ask = lambda: setattr(rig.driver, "cursor", (1200, 1500))
    out = await rig.run([step])
    assert out.status == "completed" and rig.driver.names() == ["move", "click"]


async def test_leaving_the_card_is_not_a_takeover():
    rig = Rig(Review(Verdict.REVIEW, "sends it"))
    seen = []
    look = rig.inspector.target_at

    def target_at(p):
        seen.append((rig.watch.armed, rig.watch.moves))
        return look(p)

    rig.inspector.target_at = target_at
    out = await rig.run([click()])
    assert out.status == "completed" and rig.watch.armed and rig.watch.moves
    assert seen[-1] == (True, False)  # a click or a key still is one


async def test_a_takeover_during_the_second_look_is_obeyed():
    """They let the countdown run out, then grabbed the mouse and clicked."""
    rig = Rig(Review(Verdict.REVIEW, "sends it"))
    looks = []

    def target_at(p):
        looks.append(p)
        if len(looks) == 2:
            rig.control.takeover("click")
            return TargetInfo(name="Something else", control_type="ButtonControl")
        return TargetInfo(name="Send", control_type="ButtonControl")

    rig.inspector.target_at = target_at
    out = await rig.run([click()])
    assert out.status == "interrupted" and rig.driver.calls == []


async def test_a_stop_just_before_the_pointer_goes_back():
    rig = Rig(Review(Verdict.REVIEW, "sends it"))
    rig.reviewer.on_ask = lambda: setattr(rig.driver, "cursor", (1200, 1500))
    asked = []

    def cursor_position():
        asked.append(1)
        if len(asked) > 1:
            rig.control.stop()
        return rig.driver.cursor

    rig.driver.cursor_position = cursor_position
    out = await rig.run([click()])
    assert out.status == "interrupted" and rig.driver.calls == []


async def test_a_stop_during_the_second_look_is_obeyed():
    rig = Rig(Review(Verdict.REVIEW, "sends it"))
    looks = []
    look = rig.inspector.target_at

    def target_at(p):
        looks.append(p)
        if len(looks) == 2:
            rig.control.stop()
        return look(p)

    rig.inspector.target_at = target_at
    out = await rig.run([click()])
    assert out.status == "interrupted" and rig.driver.calls == []
    assert not rig.watch.armed


# ------------------------------------------------------------------ "go ahead, I'm watching"


def watching(*reviews, **settings):
    rig = Rig(*reviews)
    rig.ex.settings = rig.settings = ExecutorSettings(move_s=0, approvals="watch", **settings)
    return rig


async def test_watching_ordinary_steps_run_without_a_card():
    rig = watching(Review(Verdict.REVIEW, "sends it"))
    out = await rig.run([click()])
    assert out.status == "completed" and rig.reviewer.calls == []
    assert rig.driver.names() == ["click"] and SessionState.REVIEWING not in rig.surface.states()


async def test_watching_an_email_is_sent_without_a_card():
    rig = watching(Review(Verdict.APPROVE, "sends it", mail=True))
    out = await rig.run([click()])
    assert out.status == "completed" and rig.reviewer.calls == []
    assert rig.driver.names() == ["click"]


async def test_asking_an_email_waits_without_a_countdown():
    rig = Rig(Review(Verdict.APPROVE, "sends it", mail=True))
    await rig.run([click()])
    [(review, _step, countdown)] = rig.reviewer.calls
    assert review.verdict is Verdict.APPROVE and countdown == 0


async def test_watching_big_steps_show_a_countdown_instead_of_waiting():
    rig = watching(Review(Verdict.APPROVE, "pays"), review_countdown_s=7.5)
    out = await rig.run([click()])
    review, _, countdown = rig.reviewer.calls[0]
    assert (review.verdict, review.reason, countdown) == (Verdict.REVIEW, "pays", 7.5)
    assert out.status == "completed" and rig.driver.names() == ["click"]


async def test_watching_a_stopped_countdown_stops_the_step():
    rig = watching(Review(Verdict.APPROVE, "pays"))
    rig.reviewer.decision = ReviewDecision.CANCEL
    assert (await rig.run([click()])).status == "cancelled" and rig.driver.calls == []


@pytest.mark.parametrize(("verdict", "status"), [
    (Verdict.HANDOFF, "handoff"), (Verdict.BLOCK, "blocked"),
])
async def test_watching_changes_nothing_about_passwords_and_blocked_apps(verdict, status):
    rig = watching(Review(verdict, "yours"))
    assert (await rig.run([click()])).status == status and rig.driver.calls == []


async def test_watching_what_changed_under_the_countdown_is_still_not_clicked():
    rig = watching(Review(Verdict.APPROVE, "pays"))
    rig.inspector.default_target = TargetInfo(name="Pay", process_name="chrome.exe")
    rig.reviewer.on_ask = lambda: setattr(
        rig.inspector, "default_target", TargetInfo(name="Pay 900", process_name="chrome.exe"))
    assert (await rig.run([click()])).status == "stale" and rig.driver.calls == []


@pytest.mark.parametrize(("countdown", "shown"), [(0.0, 4.0), (6.0, 6.0)])
async def test_watching_a_note_to_remember_is_always_shown_before_it_is_saved(countdown, shown):
    rig = watching(review_countdown_s=countdown)
    assert await rig.ex.confirm(Review(Verdict.APPROVE, "Remember it"), "Save") is None
    review, _, countdown_s = rig.reviewer.calls[0]
    assert review.verdict is Verdict.REVIEW and countdown_s == shown


async def test_watching_the_mouse_and_keys_still_stop_claude_while_a_step_is_shown():
    rig = watching(Review(Verdict.APPROVE, "pays"))
    out = await rig.run([click()])
    assert out.status == "completed" and rig.reviewer.watch_armed_during == [True]
    assert rig.watch.events == []  # never off, and moves count all the time
    rig = watching(Review(Verdict.APPROVE, "pays"))
    rig.reviewer.on_ask = lambda: rig.control.takeover("mouse")
    out = await rig.run([click()])
    assert out.status == "interrupted" and rig.driver.calls == []
    assert "don't try it again unless" in out.message  # reaching for the mouse was the no


async def test_watching_a_password_still_leaves_them_the_mouse():
    rig = watching(Review(Verdict.HANDOFF, "a password"))
    await rig.run([click()])
    assert rig.reviewer.watch_armed_during == [False]


@pytest.mark.parametrize(("before", "after"), [("ask", "watch"), ("watch", "ask")])
async def test_changing_the_setting_while_a_card_is_up_does_not_spoil_the_step(before, after):
    rig = Rig(Review(Verdict.APPROVE, "pays"))
    rig.ex.settings = ExecutorSettings(move_s=0, approvals=before)
    rig.reviewer.on_ask = lambda: setattr(
        rig.ex, "settings", ExecutorSettings(move_s=0, approvals=after))
    assert (await rig.run([click()])).status == "completed"


# ------------------------------------------------------------------ a tab in typed text


async def test_each_part_around_a_tab_is_judged_where_it_lands(rig):
    judged = []
    look = rig.guardian.review_step
    rig.guardian.review_step = lambda step, *at: judged.append((step.name, step.text)) or look(
        step, *at)
    out = await rig.run([A("type", text="hi\t\tyou\n"), A("key", text="F5")])
    assert out.status == "completed" and [s.index for s in out.steps] == [0, 1]
    assert out.steps[0].detail.startswith("typed 6 characters")
    assert judged == [("type", "hi"), ("key", "Tab"), ("type", "you\n"), ("key", "F5")]
    assert [(name, args[0]) for name, args, _ in rig.driver.calls] == [
        ("type_text", "hi"), ("key", "Tab"), ("type_text", "you\n"), ("key", "F5")]


async def test_a_part_that_is_declined_ends_the_batch_there():
    ok = Review(Verdict.ALLOW)
    rig = Rig(ok, ok, Review(Verdict.BLOCK, "no"))
    out = await rig.run([A("type", text="hi\t\n"), A("key", text="F5")])
    assert out.status == "blocked" and [args[0] for _, args, _ in rig.driver.calls] == ["hi", "Tab"]


async def test_nothing_more_is_typed_after_a_takeover_between_the_parts(rig):
    press = rig.driver.key

    def key(combo, **kw):
        press(combo, **kw)
        rig.control.takeover("mouse")

    rig.driver.key = key
    out = await rig.run([A("type", text="hi\tyou")])
    assert out.status == "interrupted"
    assert not [c for c in rig.driver.calls if c[0] == "type_text" and c[1] == ("you",)]


@pytest.mark.parametrize("text", ["hi\t", "\t", "a\n", "name\tstreet\tcity"])  # the last: pasted
async def test_other_text_stays_one_step(rig, text):
    await rig.run([A("type", text=text)])
    assert [(name, args) for name, args, _ in rig.driver.calls] == [("type_text", (text,))]


async def test_long_text_that_cannot_be_pasted_is_taken_apart_too(rig):
    rig.driver.paste_ok = False
    await rig.run([A("type", text="a long name\tand a street")])
    assert [args[0] for _, args, _ in rig.driver.calls] == ["a long name", "Tab", "and a street"]


async def test_what_follows_a_tab_is_judged_once_the_focus_has_moved(rig, monkeypatch):
    monkeypatch.setattr(executor_mod, "FOCUS_S", 0.08)
    pressed, judged = [], []
    press, look = rig.driver.key, rig.guardian.review_step
    rig.driver.key = lambda *a, **kw: (press(*a, **kw), pressed.append(time.monotonic()))[0]
    rig.guardian.review_step = lambda step, *at: judged.append(time.monotonic()) or look(step, *at)
    await rig.run([A("key", text="shift+Tab"), A("key", text="Return")])
    assert judged[1] - pressed[0] >= 0.07
    typed_at = time.monotonic()
    await rig.run([A("type", text="hi\t"), A("key", text="Return")])
    assert judged[3] - typed_at >= 0.07


async def test_the_card_shows_all_of_the_text():
    rig = Rig(Review(Verdict.REVIEW, "look"))
    await rig.run([A("type", text="hi\tyou")])
    assert "you" in rig.reviewer.calls[0][1]
