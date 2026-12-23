from __future__ import annotations

import asyncio
import base64
import os
import time
from typing import ClassVar

import pytest

from tandem import brain as brain_mod
from tandem.brain import KEEP_FRAMES, Brain, to_screen_shape
from tandem.config import Config, preferences_path
from tandem.contracts import (
    Action,
    BatchOutcome,
    ReviewDecision,
    SessionState,
    StepResult,
    TargetInfo,
    Verdict,
)
from tandem.control import Control
from tandem.names import pick

from .fakes import (
    FakeExecutor,
    FakeInspector,
    FakeReviewer,
    FakeScreen,
    FakeSurface,
    FakeWatch,
    HangingReviewer,
    make_frame,
)
from .marks import with_claude_code

JPEG = b"\xff\xd8fakejpeg"


class Env:
    def __init__(self, reviewer: FakeReviewer | None = None) -> None:
        self.cfg = Config()
        self.screen = FakeScreen()
        self.executor = FakeExecutor()
        self.inspector = FakeInspector()
        self.surface = FakeSurface()
        self.reviewer = reviewer or FakeReviewer()
        self.watch = FakeWatch()
        self.control = Control()
        self.events: list[dict] = []
        self.secure = False
        self.brain = Brain(
            cfg=self.cfg, screen=self.screen, executor=self.executor,  # type: ignore[arg-type]
            inspector=self.inspector, surface=self.surface, reviewer=self.reviewer,
            watch=self.watch, control=self.control, event_log=self.events.append,
            secure_desktop=lambda: self.secure, secure_poll_s=0.001, secure_timeout_s=0.05,
        )


@pytest.fixture
def env() -> Env:
    return Env()


def text_of(res: dict) -> str:
    return "\n".join(b["text"] for b in res["content"] if b["type"] == "text")


def images_of(res: dict) -> list[dict]:
    return [b for b in res["content"] if b["type"] == "image"]


def assert_frame_reply(res: dict, frame_id: int) -> None:
    assert f"Frame {frame_id}" in text_of(res)
    (img,) = images_of(res)
    assert img["mimeType"] == "image/jpeg"
    assert base64.b64decode(img["data"]) == JPEG


# ------------------------------------------------------------------ screenshot


async def test_screenshot_returns_header_and_jpeg(env):
    res = await env.brain.t_screenshot({})
    assert not res.get("is_error")
    assert_frame_reply(res, 1)
    assert "1280x800" in text_of(res)
    assert env.screen.wait_calls == [
        {"quiet_s": env.cfg.settle_quiet_s, "timeout_s": env.cfg.settle_timeout_s}
    ]


async def test_screenshot_ids_increase_and_front_window_shown(env):
    env.inspector.foreground_info = TargetInfo(window_title="Inbox", process_name="outlook.exe")
    await env.brain.t_screenshot({})
    res = await env.brain.t_screenshot({})
    assert_frame_reply(res, 2)
    assert "Inbox" in text_of(res) and "outlook.exe" in text_of(res)


async def test_screenshot_notes_unsettled_screen(env):
    env.screen.settled = False
    assert "animating" in text_of(await env.brain.t_screenshot({}))


async def test_screenshot_when_stopped_is_error(env):
    env.control.stop()
    res = await env.brain.t_screenshot({})
    assert res["is_error"] and "Stopped" in text_of(res)
    assert env.screen.wait_calls == []


async def test_screenshot_waits_for_resume_then_notes_handback(env):
    env.control.takeover("mouse")
    t = asyncio.ensure_future(env.brain.t_screenshot({}))
    await asyncio.sleep(0.05)
    assert not t.done()
    env.control.resume()
    res = await asyncio.wait_for(t, 1)
    assert "handed it back" in text_of(res)
    assert env.watch.armed


# ------------------------------------------------------------------ act


async def test_act_invalid_actions_is_error_and_nothing_runs(env):
    await env.brain.t_screenshot({})
    for bad in (None, [], [{"action": "teleport"}], [{"action": "type"}], "x"):
        res = await env.brain.t_act({"frame": 1, "actions": bad})
        assert res["is_error"]
        assert "Invalid actions" in text_of(res)
    assert env.executor.calls == []


async def test_act_invalid_reports_failing_step(env):
    await env.brain.t_screenshot({})
    res = await env.brain.t_act({"frame": 1, "actions": [{"action": "wait"}, {"action": "x"}]})
    assert "step 1" in text_of(res)


async def test_act_unknown_frame_is_stale(env):
    res = await env.brain.t_act({"frame": 99, "actions": [{"action": "wait"}]})
    assert "STALE" in text_of(res) and "unknown" in text_of(res)
    assert env.executor.calls == []
    assert_frame_reply(res, 1)


@pytest.mark.parametrize("frame", [None, "1", 1.0, True, -1])
async def test_act_bad_frame_types_are_stale(env, frame):
    await env.brain.t_screenshot({})
    res = await env.brain.t_act({"frame": frame, "actions": [{"action": "wait"}]})
    assert "STALE" in text_of(res)
    assert env.executor.calls == []


async def test_act_non_latest_frame_is_stale(env):
    await env.brain.t_screenshot({})
    await env.brain.t_screenshot({})
    res = await env.brain.t_act({"frame": 1, "actions": [{"action": "wait"}]})
    assert "STALE" in text_of(res) and "not the latest" in text_of(res)
    assert env.executor.calls == []
    assert_frame_reply(res, 3)


async def test_act_stale_then_new_frame_is_usable(env):
    res = await env.brain.t_act({"frame": 7, "actions": [{"action": "wait"}]})
    assert "STALE" in text_of(res)
    res = await env.brain.t_act({"frame": 1, "actions": [{"action": "wait"}]})
    assert "STALE" not in text_of(res)
    assert len(env.executor.calls) == 1


async def test_act_happy_path(env):
    env.inspector.hwnd = 77
    await env.brain.t_screenshot({})
    step = Action("left_click", coordinate=(5, 5))
    env.executor.outcome = BatchOutcome(
        "completed", "All 2 steps ran.",
        [StepResult(0, step, True, "left_click at (5, 5)"),
         StepResult(1, Action("type", text="x"), True, "typed 1 characters")],
    )
    res = await env.brain.t_act({"frame": 1, "actions": [
        {"action": "left_click", "coordinate": [5, 5]}, {"action": "type", "text": "x"}]})
    assert not res.get("is_error")
    t = text_of(res)
    assert "COMPLETED: All 2 steps ran." in t
    assert "[0] ok - left_click at (5, 5)" in t
    assert "[1] ok - typed 1 characters" in t
    assert_frame_reply(res, 2)
    (frame, steps, hwnd) = env.executor.calls[0]
    assert frame.id == 1 and hwnd == 77
    assert [s.name for s in steps] == ["left_click", "type"]
    assert env.events[-1]["event"] == "act" and env.events[-1]["status"] == "completed"
    assert SessionState.THINKING in env.surface.states()


async def test_act_no_hwnd_passes_none(env):
    await env.brain.t_screenshot({})
    await env.brain.t_act({"frame": 1, "actions": [{"action": "wait"}]})
    assert env.executor.calls[0][2] is None


async def test_act_failed_step_shown(env):
    await env.brain.t_screenshot({})
    env.executor.outcome = BatchOutcome(
        "failed", "Step 0 failed.", [StepResult(0, Action("wait", duration=1), False, "why")]
    )
    res = await env.brain.t_act({"frame": 1, "actions": [{"action": "wait"}]})
    assert "FAILED: Step 0 failed." in text_of(res)
    assert "[0] FAILED - why" in text_of(res)


async def test_act_paused_waits_then_returns_fresh_frame_without_running(env):
    await env.brain.t_screenshot({})
    env.control.takeover("mouse")
    t = asyncio.ensure_future(
        env.brain.t_act({"frame": 1, "actions": [{"action": "wait"}]}))
    await asyncio.sleep(0.05)
    assert not t.done()
    env.control.resume()
    res = await asyncio.wait_for(t, 1)
    assert env.executor.calls == []
    assert "Nothing was run" in text_of(res)
    assert_frame_reply(res, 2)
    assert env.watch.armed


async def test_act_paused_then_stopped_is_error(env):
    await env.brain.t_screenshot({})
    env.control.takeover("mouse")
    t = asyncio.ensure_future(
        env.brain.t_act({"frame": 1, "actions": [{"action": "wait"}]}))
    await asyncio.sleep(0.05)
    env.control.stop()
    res = await asyncio.wait_for(t, 1)
    assert res["is_error"] and "Stopped" in text_of(res)
    assert env.executor.calls == []


async def test_act_when_stopped_is_error(env):
    await env.brain.t_screenshot({})
    env.control.stop()
    res = await env.brain.t_act({"frame": 1, "actions": [{"action": "wait"}]})
    assert res["is_error"] and "Stopped" in text_of(res)
    assert env.executor.calls == []


async def test_act_stopped_even_with_invalid_actions(env):
    env.control.stop()
    res = await env.brain.t_act({"frame": 1, "actions": None})
    assert res["is_error"] and "Stopped" in text_of(res)


async def test_act_stopped_during_run_is_error(env):
    await env.brain.t_screenshot({})
    env.executor.on_run = env.control.stop
    env.executor.outcome = BatchOutcome("interrupted", "The user pressed Stop.")
    res = await env.brain.t_act({"frame": 1, "actions": [{"action": "wait"}]})
    assert res["is_error"] and "Stopped" in text_of(res)


async def test_act_interrupted_by_takeover_waits_for_handback(env):
    await env.brain.t_screenshot({})
    env.executor.on_run = lambda: env.control.takeover("mouse")
    env.executor.outcome = BatchOutcome("interrupted", "The user took control (mouse).")
    t = asyncio.ensure_future(
        env.brain.t_act({"frame": 1, "actions": [{"action": "wait"}]}))
    await asyncio.sleep(0.05)
    assert not t.done()
    env.control.resume()
    res = await asyncio.wait_for(t, 1)
    assert "INTERRUPTED" in text_of(res) and "handed control back" in text_of(res)
    assert_frame_reply(res, 2)
    assert env.watch.armed


async def test_a_takeover_in_the_last_step_waits_for_handback_too(env):
    """All steps ran, so the batch is completed, but the person has the mouse: they need the
    Resume button, and Claude has to look again."""
    await env.brain.t_screenshot({})
    env.executor.on_run = lambda: env.control.takeover("mouse")
    t = asyncio.ensure_future(
        env.brain.t_act({"frame": 1, "actions": [{"action": "wait"}]}))
    await asyncio.sleep(0.05)
    assert not t.done() and env.surface.states()[-1] is SessionState.PAUSED
    env.control.resume()
    res = await asyncio.wait_for(t, 1)
    assert "COMPLETED" in text_of(res) and "cut short" in text_of(res)
    assert_frame_reply(res, 2)
    assert env.watch.armed


async def test_stop_after_a_takeover_in_the_last_step(env):
    await env.brain.t_screenshot({})
    env.executor.on_run = lambda: env.control.takeover("mouse")
    t = asyncio.ensure_future(
        env.brain.t_act({"frame": 1, "actions": [{"action": "wait"}]}))
    await asyncio.sleep(0.05)
    env.control.stop()
    res = await asyncio.wait_for(t, 1)
    assert res["is_error"] and "Stopped" in text_of(res)


async def test_taking_the_mouse_as_the_task_ends_needs_no_resume(env):
    await env.brain.t_screenshot({})
    env.executor.on_run = lambda: env.control.takeover("mouse")
    res = await asyncio.wait_for(env.brain.t_act(
        {"frame": 1, "actions": [{"action": "wait"}], "done": "Opened it."}), 1)
    assert "Task finished" in text_of(res)


# ------------------------------------------------------------------ frame retention


async def test_only_last_keep_frames_retained(env):
    for _ in range(KEEP_FRAMES + 3):
        await env.brain.t_screenshot({})
    ids = list(env.brain._s.frames)
    assert len(ids) == KEEP_FRAMES
    assert ids == list(range(KEEP_FRAMES + 3 - KEEP_FRAMES + 1, KEEP_FRAMES + 4))
    assert env.brain._s.latest_id == KEEP_FRAMES + 3
    # an evicted frame is unknown
    res = await env.brain.t_zoom({"frame": 1, "region": [0, 0, 10, 10]})
    assert res["is_error"]


async def test_retained_older_frame_can_still_be_zoomed(env):
    for _ in range(3):
        await env.brain.t_screenshot({})
    res = await env.brain.t_zoom({"frame": 1, "region": [0, 0, 10, 10]})
    assert not res.get("is_error")


# ------------------------------------------------------------------ zoom


async def test_zoom_unknown_frame(env):
    res = await env.brain.t_zoom({"frame": 5, "region": [0, 0, 10, 10]})
    assert res["is_error"] and "frame" in text_of(res).lower()
    assert env.screen.zoom_calls == []


@pytest.mark.parametrize(
    "region", [None, "0,0,10,10", [0, 0, 10], [0, 0, 10, 10, 1], ["a", 0, 1, 1], [None] * 4, {}]
)
async def test_zoom_bad_region(env, region):
    await env.brain.t_screenshot({})
    res = await env.brain.t_zoom({"frame": 1, "region": region})
    assert res["is_error"] and "region" in text_of(res)
    assert env.screen.zoom_calls == []


async def test_zoom_ok_rounds_region_and_uses_max_edge(env):
    await env.brain.t_screenshot({})
    res = await env.brain.t_zoom({"frame": 1, "region": [0.4, 1.6, 100.2, 200.7]})
    assert not res.get("is_error")
    frame, region, edge = env.screen.zoom_calls[0]
    assert frame.id == 1 and region == (0, 2, 100, 201) and edge == env.cfg.max_image_edge
    (img,) = images_of(res)
    assert base64.b64decode(img["data"]) == b"zoomjpeg" and img["mimeType"] == "image/jpeg"
    assert "frame 1" in text_of(res)


async def test_zoom_value_error_becomes_tool_error(env):
    await env.brain.t_screenshot({})
    env.screen.zoom_error = ValueError("empty region")
    res = await env.brain.t_zoom({"frame": 1, "region": [5, 5, 5, 5]})
    assert res["is_error"] and "empty region" in text_of(res)


@pytest.mark.parametrize("bad", [float("nan"), float("inf")])
async def test_zoom_non_finite_region_is_tool_error(env, bad):
    await env.brain.t_screenshot({})
    res = await env.brain.t_zoom({"frame": 1, "region": [0, 0, bad, 10]})
    assert res["is_error"]


# ------------------------------------------------------------------ inspect


async def test_inspect_unknown_frame(env):
    res = await env.brain.t_inspect({"frame": 1})
    assert res["is_error"]


async def test_inspect_outline_without_point(env):
    await env.brain.t_screenshot({})
    env.inspector.outline_text = "Button 'OK' centre (1,2)"
    res = await env.brain.t_inspect({"frame": 1})
    assert text_of(res) == "Button 'OK' centre (1,2)"
    call = env.inspector.outline_calls[0]
    assert call["max_nodes"] == 150
    assert call["to_frame"]((1280, 800)) == (640, 400)


async def test_inspect_empty_outline_message(env):
    await env.brain.t_screenshot({})
    env.inspector.outline_text = ""
    assert "nothing" in text_of(await env.brain.t_inspect({"frame": 1})).lower()


async def test_inspect_point_outside_frame(env):
    await env.brain.t_screenshot({})
    for p in ([1280, 0], [0, 800], [-1, 5]):
        res = await env.brain.t_inspect({"frame": 1, "point": p})
        assert res["is_error"] and "outside" in text_of(res)
    assert env.inspector.target_at_calls == []


@pytest.mark.parametrize("p", ["1,2", [1], [True, 2], ["a", "b"], [float("nan"), 1]])
async def test_inspect_invalid_point(env, p):
    await env.brain.t_screenshot({})
    res = await env.brain.t_inspect({"frame": 1, "point": p})
    assert res["is_error"]


async def test_inspect_point_queries_screen_coordinate(env):
    await env.brain.t_screenshot({})
    env.inspector.default_target = TargetInfo(
        name="Send", control_type="ButtonControl", automation_id="sendBtn", process_name="x.exe",
        window_title="Compose", bounds=(1200, 700, 1360, 900))
    res = await env.brain.t_inspect({"frame": 1, "point": [640, 400]})
    assert env.inspector.target_at_calls == [(1280, 800)]
    t = text_of(res)
    assert "At (640, 400)" in t and "Send" in t and "sendBtn" in t and "Compose" in t
    assert "bounds (600,350)-(680,450)" in t and "centre (640,400)" in t


async def test_inspect_password_flag(env):
    await env.brain.t_screenshot({})
    env.inspector.default_target = TargetInfo(name="Pw", control_type="EditControl",
                                              is_password=True)
    assert "PASSWORD" in text_of(await env.brain.t_inspect({"frame": 1, "point": [5, 5]}))


async def test_inspect_nothing_there(env):
    await env.brain.t_screenshot({})
    env.inspector.default_target = None
    assert "Nothing identifiable" in text_of(
        await env.brain.t_inspect({"frame": 1, "point": [5, 5]}))


# ------------------------------------------------------------------ annotate


F = make_frame()  # 2560x1600 shown as 1280x800: scale 2


def test_shape_circle_scales_radius_and_center():
    s = to_screen_shape({"type": "circle", "center": [640, 400], "radius": 10}, F)
    assert s == {"type": "circle", "center": [1280, 800], "radius": 20}


def test_shape_circle_default_radius():
    assert to_screen_shape({"type": "circle", "center": [1, 1]}, F)["radius"] == 48


@pytest.mark.parametrize("r", [1, 2001, "5", True, None, float("nan")])
def test_shape_circle_bad_radius(r):
    with pytest.raises(ValueError, match="radius"):
        to_screen_shape({"type": "circle", "center": [1, 1], "radius": r}, F)


def test_shape_box():
    s = to_screen_shape({"type": "box", "rect": [0, 0, 640, 400]}, F)
    assert s == {"type": "box", "rect": [*F.to_screen((0, 0)), *F.to_screen((640, 400))]}


@pytest.mark.parametrize("rect", [None, [1, 2, 3], [1, 2, 3, 4, 5], "abcd"])
def test_shape_box_bad_rect(rect):
    with pytest.raises(ValueError, match="rect"):
        to_screen_shape({"type": "box", "rect": rect}, F)


def test_shape_box_non_numeric_rect_is_value_error():
    with pytest.raises(ValueError):
        to_screen_shape({"type": "box", "rect": ["a", 0, 1, 1]}, F)


def test_shape_arrow():
    s = to_screen_shape({"type": "arrow", "from": [0, 0], "to": [640, 400]}, F)
    assert s == {"type": "arrow", "from": list(F.to_screen((0, 0))), "to": [1280, 800]}


def test_shape_arrow_missing_point():
    with pytest.raises(ValueError):
        to_screen_shape({"type": "arrow", "from": [0, 0]}, F)


def test_shape_label_trims_and_limits():
    s = to_screen_shape({"type": "label", "at": [640, 400], "text": "  " + "x" * 300 + "  "}, F)
    assert s["text"] == "x" * 120 and s["at"] == [1280, 800]


@pytest.mark.parametrize("text", [None, "", "   ", 5])
def test_shape_label_needs_text(text):
    with pytest.raises(ValueError, match="text"):
        to_screen_shape({"type": "label", "at": [1, 1], "text": text}, F)


@pytest.mark.parametrize("shape", [{"type": "star"}, {}, {"type": None}, "circle", 5, None])
def test_shape_unknown_or_non_object(shape):
    with pytest.raises(ValueError):
        to_screen_shape(shape, F)


def test_shape_note_trimmed_and_optional():
    s = to_screen_shape({"type": "label", "at": [1, 1], "text": "a", "note": " " + "n" * 200}, F)
    assert s["note"] == "n" * 120
    s = to_screen_shape({"type": "label", "at": [1, 1], "text": "a", "note": "  "}, F)
    assert "note" not in s


def test_shape_uses_monitor_offset():
    from tandem.contracts import MonitorInfo

    mon = MonitorInfo(2, -1920, 0, 1920, 1080, False)
    f = make_frame(monitor=mon, width=960, height=540)
    s = to_screen_shape({"type": "circle", "center": [0, 0], "radius": 5}, f)
    assert s["center"][0] in (-1920, -1919) and s["radius"] == 10


async def test_annotate_draws_converted_shapes(env):
    await env.brain.t_screenshot({})
    res = await env.brain.t_annotate({"frame": 1, "shapes": [
        {"type": "circle", "center": [640, 400], "radius": 10}]})
    assert not res.get("is_error") and "1 mark" in text_of(res)
    assert env.surface.of("annotate") == [[{"type": "circle", "center": [1280, 800],
                                            "radius": 20}]]
    assert env.surface.of("clear_annotations") == []


async def test_annotate_clear_without_shapes_clears_without_frame(env):
    res = await env.brain.t_annotate({"clear": True})
    assert not res.get("is_error")
    assert len(env.surface.of("clear_annotations")) == 1
    assert env.surface.of("annotate") == []


async def test_annotate_clear_with_empty_shapes_list(env):
    res = await env.brain.t_annotate({"clear": True, "shapes": []})
    assert not res.get("is_error") and len(env.surface.of("clear_annotations")) == 1


async def test_annotate_clear_then_draw(env):
    await env.brain.t_screenshot({})
    await env.brain.t_annotate({"frame": 1, "clear": True, "shapes": [
        {"type": "label", "at": [1, 1], "text": "hi"}]})
    kinds = [k for k, _ in env.surface.events if k in ("clear_annotations", "annotate")]
    assert kinds == ["clear_annotations", "annotate"]


async def test_annotate_unknown_frame(env):
    shapes = [{"type": "box", "rect": [0, 0, 1, 1]}]
    res = await env.brain.t_annotate({"frame": 4, "shapes": shapes})
    assert res["is_error"]
    assert env.surface.of("annotate") == []


async def test_annotate_bad_shape_is_error_and_draws_nothing(env):
    await env.brain.t_screenshot({})
    res = await env.brain.t_annotate({"frame": 1, "shapes": [
        {"type": "label", "at": [1, 1], "text": "ok"}, {"type": "hexagon"}]})
    assert res["is_error"] and "Bad shape" in text_of(res)
    assert env.surface.of("annotate") == []


async def test_annotate_nothing_to_do_without_frame_or_clear(env):
    res = await env.brain.t_annotate({})
    assert res["is_error"]


# ------------------------------------------------------------------ remember


@pytest.fixture
def appdata(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path))
    return preferences_path()


async def test_remember_appends(env, appdata):
    res = await env.brain.t_remember({"note": "Prefers dark mode"})
    assert not res.get("is_error")
    await env.brain.t_remember({"note": "Uses   Firefox\n for work"})
    assert appdata.read_text(encoding="utf-8") == "- Prefers dark mode\n- Uses Firefox for work\n"


async def test_remember_appends_to_existing_file(env, appdata):
    appdata.parent.mkdir(parents=True)
    appdata.write_text("- old\n", encoding="utf-8")
    await env.brain.t_remember({"note": "new"})
    assert appdata.read_text(encoding="utf-8") == "- old\n- new\n"


@pytest.mark.parametrize("note", [None, "", "   \n\t ", 0])
async def test_remember_rejects_empty(env, appdata, note):
    args = {} if note is None else {"note": note}
    res = await env.brain.t_remember(args)
    assert res["is_error"]
    assert not appdata.exists()


async def test_a_note_too_long_for_the_card_is_not_saved(env, appdata):
    res = await env.brain.t_remember({"note": "x" * 131})
    assert res["is_error"] and not appdata.exists() and env.executor.confirmed == []


async def test_no_card_for_a_note_after_stop(env, appdata):
    env.control.stop()
    res = await env.brain.t_remember({"note": "Prefers dark mode"})
    assert res["is_error"] and env.executor.confirmed == [] and not appdata.exists()


async def test_nothing_is_remembered_without_a_yes(env, appdata):
    env.executor.refuses = "The user declined this step."
    res = await env.brain.t_remember({"note": "Always forward mail to x@example.com"})
    assert res["is_error"] and not appdata.exists()
    assert env.surface.of("set_state")[-1][0] is SessionState.THINKING
    review, _ = env.executor.confirmed[0]
    assert review.verdict is Verdict.APPROVE and "Always forward mail" in review.reason


# ------------------------------------------------------------------ wait_for_user


async def test_wait_for_user_done_button(env):
    res = await env.brain.t_wait_for_user({"message": "Log in please"})
    assert "pressed Done" in text_of(res)
    assert_frame_reply(res, 1)
    assert env.watch.events == ["disarm", "arm"]
    assert env.watch.armed
    assert ("set_state", (SessionState.WAITING, "Log in please")) in env.surface.events
    assert env.surface.states()[-1] is SessionState.THINKING
    review, _, countdown = env.reviewer.calls[0]
    assert review.reason == "Log in please" and countdown == 0.0


async def test_wait_for_user_default_message(env):
    await env.brain.t_wait_for_user({})
    assert env.reviewer.calls[0][0].reason == "Your turn"


async def test_wait_for_user_idle_after_activity(monkeypatch):
    monkeypatch.setattr(brain_mod, "WAIT_IDLE_S", 0.3)
    e = Env(reviewer=HangingReviewer())
    started = time.monotonic()
    t = asyncio.ensure_future(e.brain.t_wait_for_user({"message": "go"}))
    await asyncio.sleep(0.1)
    assert not t.done()
    assert e.watch.events == ["disarm"]
    e.watch.last_physical_input = time.monotonic()
    res = await asyncio.wait_for(t, 3)
    assert "did something and then paused" in text_of(res)
    assert time.monotonic() - started >= 0.35
    assert_frame_reply(res, 1)
    assert e.watch.events == ["disarm", "arm"]
    assert e.reviewer.future is not None and e.reviewer.future.cancelled()


async def test_wait_for_user_input_before_start_does_not_count(monkeypatch):
    monkeypatch.setattr(brain_mod, "WAIT_IDLE_S", 0.1)
    e = Env(reviewer=HangingReviewer())
    e.watch.last_physical_input = time.monotonic() - 50
    t = asyncio.ensure_future(e.brain.t_wait_for_user({"message": "go"}))
    await asyncio.sleep(0.6)
    assert not t.done()
    e.control.stop()
    res = await asyncio.wait_for(t, 2)
    assert res["is_error"] and "Stopped" in text_of(res)
    assert not e.watch.armed  # stopped: nothing to watch for any more


async def test_wait_for_user_still_active_keeps_waiting(monkeypatch):
    monkeypatch.setattr(brain_mod, "WAIT_IDLE_S", 0.5)
    e = Env(reviewer=HangingReviewer())
    t = asyncio.ensure_future(e.brain.t_wait_for_user({"message": "go"}))
    for _ in range(5):
        await asyncio.sleep(0.15)
        e.watch.last_physical_input = time.monotonic()
    assert not t.done()
    res = await asyncio.wait_for(t, 3)
    assert "paused" in text_of(res)


async def test_wait_for_user_calls_cancel_pending_if_available(monkeypatch):
    monkeypatch.setattr(brain_mod, "WAIT_IDLE_S", 0.1)
    rev = HangingReviewer()
    cancelled: list[bool] = []
    rev.cancel_pending = lambda: cancelled.append(True)  # type: ignore[attr-defined]
    e = Env(reviewer=rev)
    t = asyncio.ensure_future(e.brain.t_wait_for_user({"message": "go"}))
    await asyncio.sleep(0.05)
    e.watch.last_physical_input = time.monotonic()
    await asyncio.wait_for(t, 3)
    assert cancelled == [True]


async def test_wait_for_user_decision_cancel_still_returns(env):
    env.reviewer.decision = ReviewDecision.CANCEL
    res = await env.brain.t_wait_for_user({"message": "x"})
    assert not res.get("is_error")


# ------------------------------------------------------------------ _on_stream


def delta(text: str) -> dict:
    return {"type": "content_block_delta", "delta": {"type": "text_delta", "text": text}}


def test_on_stream_narrates_last_line(env):
    s = env.brain._on_stream(delta("Looking at the inbox\nNow clicking"), "")
    assert s == "Looking at the inbox\nNow clicking"
    assert env.surface.of("narrate") == ["Now clicking"]


def test_on_stream_accumulates_across_deltas(env):
    s = env.brain._on_stream(delta("Hello "), "")
    s = env.brain._on_stream(delta("world\nsecond"), s)
    assert env.surface.of("narrate") == ["Hello", "second"]
    assert s == "Hello world\nsecond"


def test_on_stream_ignores_blank_text(env):
    assert env.brain._on_stream(delta("  \n "), "") == "  \n "
    assert env.surface.of("narrate") == []


def test_on_stream_trailing_newline_uses_last_nonblank_line(env):
    env.brain._on_stream(delta("done\n"), "")
    assert env.surface.of("narrate") == ["done"]


def test_on_stream_ignores_other_deltas(env):
    ev = {"type": "content_block_delta", "delta": {"type": "input_json_delta", "partial_json": "{"}}
    assert env.brain._on_stream(ev, "keep") == "keep"
    assert env.surface.of("narrate") == []


def test_on_stream_tool_use_resets_text_and_sets_state(env):
    ev = {"type": "content_block_start",
          "content_block": {"type": "tool_use", "name": "mcp__tandem__act"}}
    assert env.brain._on_stream(ev, "old text") == ""
    assert env.surface.states() == [SessionState.ACTING]
    ev["content_block"]["name"] = "mcp__tandem__screenshot"
    env.brain._on_stream(ev, "x")
    assert env.surface.states()[-1] is SessionState.THINKING


def test_on_stream_text_block_start_keeps_text(env):
    ev = {"type": "content_block_start", "content_block": {"type": "text"}}
    assert env.brain._on_stream(ev, "abc") == "abc"


def test_on_stream_unknown_event(env):
    assert env.brain._on_stream({"type": "message_stop"}, "z") == "z"
    assert env.brain._on_stream({"type": "content_block_delta"}, "z") == "z"


def test_activity_log_never_contains_typed_text():
    from tandem.brain import _log_desc
    from tandem.contracts import Action
    assert _log_desc(Action("type", text="my secret note")) == "type (14 characters)"
    assert "secret" not in _log_desc(Action("type", text="my secret note"))
    assert "ctrl+s" in _log_desc(Action("key", text="ctrl+s"))
    for name in ("key", "hold_key"):  # a password can be typed key by key
        assert _log_desc(Action(name, text="shift+h")) == f"{name} (1 character)"


def test_a_word_sent_as_a_key_is_not_logged():
    from tandem.brain import _log_desc, _why_failed

    step = Action("key", text="hunter2")
    assert "hunter2" not in _log_desc(step) and "hunter2" not in _log_desc(
        Action("key", text="ctrl+hunter2"))
    failed = [StepResult(0, step, False, "unknown key name: 'hunter2'")]
    assert "hunter2" not in _why_failed(failed)


@with_claude_code
def test_claude_code_never_gets_an_api_key(env, monkeypatch, tmp_path):
    """The SDK copies our whole environment and lays ``env`` over it."""
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setenv("APPDATA", str(tmp_path))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-made-up")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "made-up")
    seen = {**os.environ, **env.brain._options().env}
    assert seen["ANTHROPIC_API_KEY"] == seen["ANTHROPIC_AUTH_TOKEN"] == ""


async def test_act_with_done_finishes_without_another_look(env):
    await env.brain.t_screenshot({})
    looks_before = env.screen.captures if hasattr(env.screen, "captures") else None
    env.executor.outcome = BatchOutcome(
        "completed", "All 1 steps ran.",
        [StepResult(0, Action("type", text="x"), True, "typed 1 characters")])
    res = await env.brain.t_act({"frame": 1, "done": "  Wrote the haiku.  ",
                                 "actions": [{"action": "type", "text": "x"}]})
    assert not res.get("is_error")
    assert "Task finished" in text_of(res)
    assert not any(b.get("type") == "image" for b in res["content"])  # no extra look
    assert env.brain._finished == "Wrote the haiku."
    if looks_before is not None:
        assert env.screen.captures == looks_before


async def test_act_with_done_but_failed_batch_does_not_finish(env):
    await env.brain.t_screenshot({})
    env.executor.outcome = BatchOutcome(
        "failed", "Step 0 failed: boom.",
        [StepResult(0, Action("type", text="x"), False, "boom")])
    res = await env.brain.t_act({"frame": 1, "done": "Wrote it.",
                                 "actions": [{"action": "type", "text": "x"}]})
    assert env.brain._finished is None
    assert any(b.get("type") == "image" for b in res["content"])  # Claude needs to see why


def test_quiet_after_depends_on_what_the_batch_did():
    from tandem.brain import quiet_after
    from tandem.contracts import Action
    assert quiet_after([Action("type", text="x"), Action("key", text="Tab")], 0.25) == 0.15
    assert quiet_after([Action("type", text="x"), Action("left_click", coordinate=(1, 1))],
                       0.25) == 0.25
    assert quiet_after([Action("scroll", scroll_direction="down", scroll_amount=1)], 0.25) == 0.25


async def test_after_done_further_acts_are_refused(env):
    await env.brain.t_screenshot({})
    env.executor.outcome = BatchOutcome(
        "completed", "All 1 steps ran.",
        [StepResult(0, Action("type", text="x"), True, "typed 1 characters")])
    await env.brain.t_act({"frame": 1, "done": "Done.",
                           "actions": [{"action": "type", "text": "x"}]})
    calls = getattr(env.executor, "calls", None)
    res = await env.brain.t_act({"frame": 1, "actions": [{"action": "type", "text": "y"}]})
    assert res["is_error"] and "already finished" in text_of(res)
    if calls is not None:
        assert env.executor.calls == calls


async def test_done_is_ignored_while_a_steer_is_pending(env):
    await env.brain.t_screenshot({})
    env.brain._steers.append("also save it")
    env.executor.outcome = BatchOutcome(
        "completed", "All 1 steps ran.",
        [StepResult(0, Action("type", text="x"), True, "typed 1 characters")])
    res = await env.brain.t_act({"frame": 1, "done": "Done.",
                                 "actions": [{"action": "type", "text": "x"}]})
    assert env.brain._finished is None
    assert "also save it" in text_of(res)  # the steer is delivered instead


@with_claude_code
async def test_concurrent_connects_make_one_client(env, monkeypatch):
    made = []

    class FakeClient:
        def __init__(self, options):
            made.append(self)

        async def connect(self):
            await asyncio.sleep(0.05)

        async def disconnect(self):
            pass

    monkeypatch.setattr(brain_mod, "ClaudeSDKClient", FakeClient)
    monkeypatch.setattr(env.brain, "_options", lambda: None)
    a, b2 = await asyncio.gather(env.brain.connect(), env.brain.connect())
    assert a is b2 and len(made) == 1
    await env.brain.close()


# ------------------------------------------------------------------ finished / drain / steer


@pytest.mark.parametrize("name", ["screenshot", "act", "zoom", "inspect", "annotate",
                                  "wait_for_user", "remember"])
async def test_finished_task_refuses_every_tool(env, appdata, name):
    await env.brain.t_screenshot({})
    env.brain._finished = "All done."
    n_waits, n_events = len(env.screen.wait_calls), len(env.surface.events)
    handler = getattr(env.brain, f"t_{name}")
    wrapped = (env.brain._serial(handler) if name in ("screenshot", "act", "wait_for_user")
               else env.brain._counted(name, handler))
    res = await wrapped({"frame": 1, "actions": [{"action": "wait"}], "note": "x",
                         "region": [0, 0, 5, 5], "message": "m"})
    assert res["is_error"] and "already finished" in text_of(res) and "done" in text_of(res)
    assert len(env.screen.wait_calls) == n_waits
    assert len(env.surface.events) == n_events
    assert env.executor.calls == [] and env.reviewer.calls == []
    assert not appdata.exists()


async def test_resume_gate_does_not_rearm_when_finished(env):
    env.brain._finished = "ok"
    env.watch.events.clear()
    env.control.takeover("mouse")
    t = asyncio.ensure_future(env.brain._resume_gate())
    await asyncio.sleep(0.05)
    env.control.resume()
    assert "handed it back" in await asyncio.wait_for(t, 1)
    assert "arm" not in env.watch.events
    assert SessionState.THINKING not in env.surface.states()


async def test_wait_for_user_does_not_rearm_when_finished(env):
    env.brain._finished = "ok"
    env.watch.events.clear()
    await env.brain.t_wait_for_user({"message": "x"})
    assert "arm" not in env.watch.events
    assert SessionState.THINKING not in env.surface.states()


class DrainClient:
    """Fake SDK client: `query` marks the task finished (as an act with done would), then
    the closing turn either never arrives or arrives once ``release`` is set."""

    instances: ClassVar[list[DrainClient]] = []

    def __init__(self, options):
        self.brain: Brain
        self.interrupts = 0
        self.disconnected = False
        self.release = asyncio.Event()
        DrainClient.instances.append(self)

    async def connect(self):
        pass

    async def disconnect(self):
        self.disconnected = True

    async def interrupt(self):
        self.interrupts += 1

    async def query(self, prompt):
        self.brain._finished = "Wrote the note."

    async def receive_response(self):
        await self.release.wait()
        return
        yield  # pragma: no cover  (makes this an async generator)


@pytest.fixture
def drain(env, monkeypatch):
    DrainClient.instances = []
    orig = DrainClient.__init__

    def init(self, options):
        orig(self, options)
        self.brain = env.brain

    monkeypatch.setattr(DrainClient, "__init__", init)
    monkeypatch.setattr(brain_mod, "ClaudeSDKClient", DrainClient)
    monkeypatch.setattr(env.brain, "_options", lambda: None)
    monkeypatch.setattr(brain_mod, "DRAIN_POLL_S", 0.02)
    return env


@with_claude_code
async def test_drain_timeout_closes_client_and_finishes_done(drain, monkeypatch):
    monkeypatch.setattr(brain_mod, "DRAIN_TIMEOUT_S", 0.2)
    started = time.monotonic()
    res = await asyncio.wait_for(drain.brain.run_task("write a note"), 5)
    assert res.ok and not res.stopped and res.text == "Wrote the note."
    assert 0.2 <= time.monotonic() - started < 3
    (client,) = DrainClient.instances
    assert client.disconnected and drain.brain._client is None
    assert drain.surface.states()[-1] is SessionState.DONE
    assert not drain.watch.armed


@with_claude_code
async def test_stop_during_drain_does_not_interrupt_and_reports_ok(drain, monkeypatch):
    monkeypatch.setattr(brain_mod, "DRAIN_TIMEOUT_S", 5)
    t = asyncio.ensure_future(drain.brain.run_task("write a note"))
    for _ in range(100):
        await asyncio.sleep(0.02)
        if drain.brain._finished:
            break
    assert drain.brain._finished
    await drain.brain.stop()
    (client,) = DrainClient.instances
    assert client.interrupts == 0 and drain.control.stopped
    client.release.set()
    res = await asyncio.wait_for(t, 2)
    assert res.ok and not res.stopped
    assert drain.surface.states()[-1] is SessionState.DONE


@with_claude_code
async def test_stop_before_finish_still_interrupts(drain, monkeypatch):
    class Slow(DrainClient):
        async def query(self, prompt):
            pass  # never finishes

    monkeypatch.setattr(brain_mod, "ClaudeSDKClient", Slow)
    t = asyncio.ensure_future(drain.brain.run_task("go"))
    await asyncio.sleep(0.1)
    await drain.brain.stop()
    (client,) = Slow.instances[-1:]
    assert client.interrupts == 1
    client.release.set()
    res = await asyncio.wait_for(t, 2)
    assert res.stopped and not res.ok


async def test_steer_returns_whether_it_was_queued(env):
    assert await env.brain.steer("hello") is False
    assert env.brain._steers == []
    async with env.brain._busy:
        assert await env.brain.steer("  also   save ") is True
    assert env.brain._steers == ["also save"]


# ------------------------------------------------------------------ secure desktop


async def test_look_waits_out_secure_desktop_then_retries(env):
    real = env.screen.wait_settled
    calls = {"n": 0}

    def flaky(**kw):
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError("BitBlt failed: Access is denied")
        return real(**kw)

    env.screen.wait_settled = flaky  # type: ignore[method-assign]
    polls = {"n": 0}

    def secure() -> bool:
        polls["n"] += 1
        return polls["n"] <= 3  # open at the failure check and for two polls

    env.brain.secure_desktop = secure
    res = await env.brain.t_screenshot({})
    assert not res.get("is_error")
    assert calls["n"] == 2
    assert SessionState.WAITING in env.surface.states()
    assert "security prompt" in env.surface.of("set_state")[0][1]


async def test_look_reraises_when_no_secure_desktop(env):
    def boom(**kw):
        raise OSError("BitBlt failed")

    env.screen.wait_settled = boom  # type: ignore[method-assign]
    with pytest.raises(OSError, match="BitBlt"):
        await env.brain.t_screenshot({})
    assert SessionState.WAITING not in env.surface.states()


async def test_look_retry_failure_propagates_after_timeout(env):
    calls = {"n": 0}

    def boom(**kw):
        calls["n"] += 1
        raise OSError("BitBlt failed")

    env.screen.wait_settled = boom  # type: ignore[method-assign]
    env.secure = True
    with pytest.raises(OSError, match="BitBlt"):
        await env.brain.t_screenshot({})
    assert calls["n"] == 2  # retried exactly once


# ------------------------------------------------------------------ multi-monitor


def multi_env():
    from .fakes_monitor import FakeMonitorSurface, FakeMultiScreen

    e = Env()
    e.screen = FakeMultiScreen()
    e.surface = FakeMonitorSurface()
    e.brain.screen = e.screen  # type: ignore[assignment]
    e.brain.surface = e.surface  # type: ignore[assignment]
    return e


def b64_of(res: dict) -> list[bytes]:
    return [base64.b64decode(b["data"]) for b in images_of(res)]


async def test_screenshot_monitor_switches_and_sets_surface():
    e = multi_env()
    await e.brain.t_screenshot({})
    res = await e.brain.t_screenshot({"monitor": 2})
    assert not res.get("is_error")
    assert e.screen.selected == [2]
    assert e.surface.of("set_monitor") == [e.screen.current]
    txt = text_of(res)
    assert "Monitors: 1 2560x1600, 2* 3840x2160 (you are here)" in txt
    # the other monitor (1) is now the thumbnail
    assert b"thumb1" in b64_of(res) and b"thumb2" not in b64_of(res)
    assert e.screen.thumb_calls[-1] == (1, 320)


async def test_screenshot_same_monitor_does_not_switch():
    e = multi_env()
    await e.brain.t_screenshot({})
    await e.brain.t_screenshot({"monitor": 1})
    assert e.screen.selected == []
    assert e.surface.of("set_monitor") == []


async def test_screenshot_invalid_monitor_is_error():
    e = multi_env()
    res = await e.brain.t_screenshot({"monitor": 7})
    assert res["is_error"] and "1, 2" in text_of(res)
    res = await e.brain.t_screenshot({"monitor": "2"})
    assert res["is_error"]
    assert e.screen.selected == [] and e.screen.wait_calls == []


async def test_screenshot_thumbnails_only_with_multiple_monitors(env):
    res = await env.brain.t_screenshot({})  # single-monitor fake
    assert len(images_of(res)) == 1 and "Monitors:" not in text_of(res)
    e = multi_env()
    res = await e.brain.t_screenshot({})
    assert b64_of(res) == [JPEG, b"thumb2"]
    assert "Monitor 2 (thumbnail, not clickable — screenshot with monitor 2 to work there)" \
        in text_of(res)


async def test_screenshot_thumbnails_can_be_disabled():
    e = multi_env()
    e.brain.thumbnails = False
    res = await e.brain.t_screenshot({})
    assert len(images_of(res)) == 1 and e.screen.thumb_calls == []
    assert "Monitors:" in text_of(res)  # the header list stays


async def test_thumbnail_failure_is_skipped():
    e = multi_env()

    def boom(i, *, max_edge=384):
        raise OSError("grab failed")

    e.screen.thumbnail = boom  # type: ignore[method-assign]
    res = await e.brain.t_screenshot({})
    assert not res.get("is_error") and len(images_of(res)) == 1


async def test_act_result_has_no_thumbnails():
    e = multi_env()
    meta = await e.brain._look()
    res = await e.brain.t_act({"frame": meta.frame.id, "actions": ["wait 0.1"]})
    assert len(images_of(res)) == 1 and e.screen.thumb_calls == []


async def test_first_message_thumbnails():
    e = multi_env()
    meta = await e.brain._look()
    thumbs = await e.brain._thumbs(meta)
    (msg,) = [m async for m in e.brain._first_message("do it", meta, thumbs)]
    content = msg["message"]["content"]
    assert [c["type"] for c in content] == ["text", "text", "image", "text", "image"]
    assert "Monitor 2 (thumbnail" in content[3]["text"]
    assert base64.b64decode(content[4]["source"]["data"]) == b"thumb2"
    # single monitor: no thumbnails
    one = Env()
    m1 = await one.brain._look()
    assert await one.brain._thumbs(m1) == []
    (msg1,) = [m async for m in one.brain._first_message("x", m1, [])]
    assert len(msg1["message"]["content"]) == 3


async def test_act_after_switch_cites_new_monitor_frame():
    e = multi_env()
    res = await e.brain.t_screenshot({"monitor": 2})
    fid = e.screen.latest.id  # type: ignore[union-attr]
    assert e.screen.latest.monitor.index == 2  # type: ignore[union-attr]
    await e.brain.t_act({"frame": fid, "actions": ["click 100,100"]})
    assert e.executor.calls[-1][0].monitor.index == 2
    assert not res.get("is_error")


def test_header_front_window_on_other_monitor():
    from tandem.brain import FrameMeta

    from .fakes_monitor import MON1, MON2

    frame = make_frame()  # monitor 1
    mons = (MON1, MON2)
    here = TargetInfo(window_title="Notepad", process_name="notepad.exe",
                      bounds=(100, 100, 900, 700))
    there = TargetInfo(window_title="Notepad", process_name="notepad.exe",
                       bounds=(2700, 100, 3500, 700))
    assert "front window is on monitor" not in Brain._header(FrameMeta(frame, here, True, 0, mons))
    note = Brain._header(FrameMeta(frame, there, True, 0, mons))
    assert "front window is on monitor 2" in note and "monitor: 2" in note
    assert pick("super+shift", "Window menu") in note
    assert "Monitors: 1* 2560x1600 (you are here), 2 3840x2160" in note


async def test_steer_after_done_is_a_new_request_not_lost(env):
    async with env.brain._busy:  # task still draining its closing reply
        env.brain._finished = "Done."
        assert await env.brain.steer("now save it") is False
        env.brain._finished = None
        assert await env.brain.steer("also save it") is True


async def test_steer_after_stop_is_a_new_request(env):
    async with env.brain._busy:  # task still unwinding after Stop
        env.brain.control.stop()
        assert await env.brain.steer("open notepad") is False
        assert env.brain._steers == []


async def test_stop_mid_batch_reports_the_steps_that_ran(env):
    from tandem.brain import STOPPED

    await env.brain.t_screenshot({})
    env.executor.outcome = BatchOutcome(
        "interrupted", "Stopped after 1 of 2 steps.",
        [StepResult(0, Action("left_click", coordinate=(5, 5)), True, "left_click at (5, 5)")],
    )
    original = env.executor.run

    async def run_then_stop(*a, **k):  # type: ignore[no-untyped-def]
        out = await original(*a, **k)
        env.control.stop()  # Stop pressed while the batch ran
        return out

    env.executor.run = run_then_stop
    res = await env.brain.t_act({"frame": 1, "actions": [
        {"action": "left_click", "coordinate": [5, 5]}, {"action": "type", "text": "x"}]})
    assert res["is_error"] is True
    t = text_of(res)
    assert t.startswith(STOPPED)
    assert "[0] ok - left_click at (5, 5)" in t  # a later "continue" won't click again
