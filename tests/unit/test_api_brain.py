"""ApiBrain with a fake streaming client: no network, no API key, no desktop."""

from __future__ import annotations

import asyncio
import copy
import dataclasses
import json
import threading
import time
from collections.abc import Callable
from typing import Any

import anthropic
import httpx2
import pytest

from tandem import actions as act
from tandem import api_brain as ab
from tandem.api_brain import ApiBrain, scan_act_input, to_tool_result
from tandem.brain import TOOL_NAMES, Brain
from tandem.config import MODELS, TIERS, Config, GuardianConfig
from tandem.contracts import Review, ReviewDecision, SessionState, Verdict
from tandem.control import Control
from tandem.executor import Executor, ExecutorSettings
from tandem.guardian import Guardian

from .fakes import (
    FakeDriver,
    FakeExecutor,
    FakeInspector,
    FakeReviewer,
    FakeScreen,
    FakeSurface,
    FakeWatch,
    HangingReviewer,
    StubGuardian,
)

# ------------------------------------------------------------------ fake streaming client


def e_start(**usage: int) -> dict[str, Any]:
    return {"type": "message_start", "message": {"usage": {"input_tokens": 10, **usage}}}


def e_text(i: int, text: str) -> list[Any]:
    out: list[Any] = [{"type": "content_block_start", "index": i,
                       "content_block": {"type": "text", "text": ""}}]
    for part in (text[: len(text) // 2], text[len(text) // 2:]):
        out.append({"type": "content_block_delta", "index": i,
                    "delta": {"type": "text_delta", "text": part}})
    out.append({"type": "content_block_stop", "index": i})
    return out


def e_tool(i: int, tid: str, name: str, chunks: list[Any], *, stop: bool = True) -> list[Any]:
    out: list[Any] = [{"type": "content_block_start", "index": i,
                       "content_block": {"type": "tool_use", "id": tid, "name": name,
                                         "input": {}}}]
    for c in chunks:
        if isinstance(c, str):
            out.append({"type": "content_block_delta", "index": i,
                        "delta": {"type": "input_json_delta", "partial_json": c}})
        else:
            out.append(c)  # a callable / pause marker
    if stop:
        out.append({"type": "content_block_stop", "index": i})
    return out


def e_end(stop: str = "tool_use", **usage: int) -> list[Any]:
    return [{"type": "message_delta", "delta": {"stop_reason": stop, "stop_sequence": None},
             "usage": {"output_tokens": 20, **usage}}, {"type": "message_stop"}]


def turn(*parts: Any, stop: str = "tool_use") -> list[Any]:
    events: list[Any] = [e_start()]
    for p in parts:
        events.extend(p)
    events.extend(e_end(stop))
    return events


def tool_turn(name: str, args: dict[str, Any], tid: str = "toolu_1", text: str = "") -> list[Any]:
    raw = json.dumps(args)
    cut = len(raw) // 2
    parts: list[Any] = [e_text(0, text)] if text else []
    parts.append(e_tool(len(parts), tid, name, [raw[:cut], raw[cut:]]))
    return turn(*parts)


class FakeStream:
    def __init__(self, events: list[Any]) -> None:
        self.events = events
        self.closed = False

    def __aiter__(self) -> FakeStream:
        self._it = iter(self.events)
        return self

    async def __anext__(self) -> Any:
        for ev in self._it:
            if isinstance(ev, (int, float)):
                await asyncio.sleep(ev)  # lets the step runner make progress
                continue
            if callable(ev):
                ev()
                continue
            await asyncio.sleep(0)
            return ev
        raise StopAsyncIteration

    async def close(self) -> None:
        self.closed = True


class FakeMessages:
    def __init__(self, scripts: list[Any]) -> None:
        self.scripts = list(scripts)
        self.requests: list[dict[str, Any]] = []

    async def create(self, **kw: Any) -> FakeStream:
        self.requests.append(copy.deepcopy(kw))
        if not self.scripts:
            raise AssertionError("unexpected extra request")
        script = self.scripts.pop(0)
        if isinstance(script, BaseException):
            raise script
        return FakeStream(script)


class FakeClient:
    def __init__(self, scripts: list[Any], **kw: Any) -> None:
        self.messages = FakeMessages(scripts)
        self.kw = kw
        self.closed = False

    async def close(self) -> None:
        self.closed = True


def status_error(cls: type[anthropic.APIStatusError], status: int,
                 headers: dict[str, str] | None = None,
                 body: object | None = None) -> anthropic.APIStatusError:
    req = httpx2.Request("POST", "https://example.invalid/v1/messages")
    return cls("boom", response=httpx2.Response(status, request=req, headers=headers), body=body)


def limited(retry_after: str | None = None, code: str | None = None) -> anthropic.APIStatusError:
    error: dict[str, Any] = {"type": "rate_limit_error", "message": "slow down"}
    if code:
        error["details"] = {"error_code": code}
    return status_error(anthropic.RateLimitError, 429,
                        {"retry-after": retry_after} if retry_after else None,
                        {"type": "error", "error": error})


# ------------------------------------------------------------------ rigs


class Env:
    def __init__(self, scripts: list[Any], *, real_executor: bool = False,
                 streamed: bool = True, cfg: Config | None = None) -> None:
        self.cfg = cfg or Config()
        self.screen = FakeScreen()
        self.inspector = FakeInspector()
        self.surface = FakeSurface()
        self.reviewer = FakeReviewer()
        self.watch = FakeWatch()
        self.control = Control()
        self.events: list[dict[str, Any]] = []
        self.driver = FakeDriver()
        self.order: list[str] = []
        self.guardian: Any = StubGuardian(Review(Verdict.ALLOW))
        self.executor: Any
        if real_executor:
            self.executor = Executor(
                driver=self.driver, inspector=self.inspector, guardian=self.guardian,
                reviewer=self.reviewer, surface=self.surface, watch=self.watch,
                control=self.control, settings=ExecutorSettings(move_s=0),
                secure_desktop=lambda: False, secure_poll_s=0.001, secure_timeout_s=0.05,
            )
            self.driver.on_call = lambda name: self.order.append(f"driver:{name}")
        else:
            self.executor = FakeExecutor()
        self.client = FakeClient(scripts)
        self.brain = ApiBrain(
            cfg=self.cfg, screen=self.screen, executor=self.executor,
            inspector=self.inspector, surface=self.surface, reviewer=self.reviewer,
            watch=self.watch, control=self.control, event_log=self.events.append,
            api_key="sk-test", client_factory=self.factory, streamed_execution=streamed,
            retry_delays_s=(0.0, 0.0), secure_desktop=lambda: False,
        )

    def factory(self, **kw: Any) -> FakeClient:
        self.client.kw = kw
        return self.client

    @property
    def requests(self) -> list[dict[str, Any]]:
        return self.client.messages.requests


def last_user_blocks(req: dict[str, Any]) -> list[dict[str, Any]]:
    return [m for m in req["messages"] if m["role"] == "user"][-1]["content"]


def mark(env: Env, label: str) -> Callable[[], None]:
    return lambda: env.order.append(label)


# ------------------------------------------------------------------ definitions / conversion


def test_tool_definitions_match_brain_and_schema() -> None:
    defs = ab.tool_definitions()
    assert tuple(d["name"] for d in defs) == TOOL_NAMES
    by_name = {d["name"]: d for d in defs}
    act_def = by_name["act"]
    assert act_def["eager_input_streaming"] is True
    assert act_def["input_schema"]["properties"]["actions"] == act.ACTIONS_JSON_SCHEMA
    assert act_def["input_schema"]["required"] == ["frame", "actions"]
    assert "monitor" in by_name["screenshot"]["input_schema"]["properties"]
    assert all("eager_input_streaming" not in d for n, d in by_name.items() if n != "act")
    json.dumps(defs)  # serialisable


def test_image_converted_to_api_shape() -> None:
    res = {"content": [{"type": "text", "text": "hi"},
                       {"type": "image", "data": "QUJD", "mimeType": "image/jpeg"}]}
    out = to_tool_result("toolu_9", res)
    assert out == {"type": "tool_result", "tool_use_id": "toolu_9", "content": [
        {"type": "text", "text": "hi"},
        {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                     "data": "QUJD"}}]}
    err = to_tool_result("t", {"content": [{"type": "text", "text": "no"}], "is_error": True})
    assert err["is_error"] is True


def test_thinking_selection_per_model() -> None:
    haiku, sonnet, opus = (MODELS[tier][0] for tier in TIERS)
    assert ab.thinking_for(haiku, "low") == {"type": "disabled"}
    assert ab.thinking_for(haiku, "xhigh") is None  # "disabled" is rejected above "high"
    assert ab.thinking_for(sonnet, "low") is ab.thinking_for(opus, "medium") is None


# ------------------------------------------------------------------ scanner


ACT_INPUT = json.dumps({"frame": 3, "actions": [
    "click 10,20", {"action": "type", "text": 'he said "hi" {[}'}, "key Return"],
    "done": "ok"})


def test_scanner_every_split_gives_a_prefix_of_the_final_scan() -> None:
    final = scan_act_input(ACT_INPUT)
    assert final.frame == 3 and final.closed and len(final.items) == 3
    seen_frame = False
    for cut in range(len(ACT_INPUT) + 1):
        part = scan_act_input(ACT_INPUT[:cut])
        assert part.items == final.items[: len(part.items)]
        if part.frame is not scan_act_input("").frame:
            seen_frame = True
            assert part.frame == 3
    assert seen_frame


def test_scanner_waits_for_complete_values() -> None:
    s = scan_act_input('{"frame": 12')  # a number can still grow
    assert s.frame is scan_act_input("").frame
    s = scan_act_input('{"frame": 12, "actions": ["click 1,2", "cli')
    assert s.frame == 12 and s.items == ['"click 1,2"'] and not s.closed
    s = scan_act_input('{"actions": [{"action": "key", "text": "a"}, {"action": "ty')
    assert s.items == ['{"action": "key", "text": "a"}']


# ------------------------------------------------------------------ the loop


async def test_loop_runs_tool_and_sends_results_in_api_shape() -> None:
    env = Env([tool_turn("screenshot", {}, text="Looking"),
               turn(e_text(0, "All set"), stop="end_turn")])
    res = await env.brain.run_task("open notepad")
    assert res.ok and res.text == "All set" and res.turns == 2 and not res.stopped

    first, second = env.requests
    assert first["model"] == env.cfg.model and first["stream"] is True
    assert first["output_config"] == {"effort": "low"}
    # first message: task text, frame header, screenshot as an API image block
    blocks = first["messages"][0]["content"]
    assert blocks[0] == {"type": "text", "text": "open notepad"}
    assert blocks[1]["text"].startswith("Frame 1")
    assert blocks[2]["type"] == "image" and blocks[2]["source"]["type"] == "base64"
    # second request carries the assistant turn and a tool_result with a fresh frame image
    asst = second["messages"][1]
    assert asst["role"] == "assistant"
    assert [b["type"] for b in asst["content"]] == ["text", "tool_use"]
    assert asst["content"][1]["input"] == {}
    tr = second["messages"][2]["content"][0]
    assert tr["type"] == "tool_result" and tr["tool_use_id"] == "toolu_1"
    assert [c["type"] for c in tr["content"]] == ["text", "image"]
    assert tr["content"][1]["source"]["media_type"] == "image/jpeg"
    assert "Frame 2" in tr["content"][0]["text"]
    assert env.client.kw["api_key"] == "sk-test"
    assert any(k == "narrate" for k, _ in env.surface.events)
    done = next(e for e in env.events if e["event"] == "done")
    assert done["ok"] and done["tools"] == {"screenshot": 1} and done["turns"] == 2
    assert [e["event"] for e in env.events][:2] == ["task", "first_look"]


async def test_screenshot_monitor_arg_is_passed_to_handler() -> None:
    env = Env([tool_turn("screenshot", {"monitor": 2}), turn(e_text(0, "ok"), stop="end_turn")])
    seen: list[dict[str, Any]] = []
    orig = env.brain.t_screenshot

    async def spy(args: dict[str, Any]) -> dict[str, Any]:
        seen.append(args)
        return await orig(args)

    env.brain.t_screenshot = spy  # type: ignore[method-assign]
    await env.brain.run_task("x")
    assert seen == [{"monitor": 2}]


@pytest.mark.parametrize("streamed", [False, True])
async def test_done_ends_task_without_another_request(streamed: bool) -> None:
    env = Env([tool_turn("act", {"frame": 1, "actions": ["key ctrl+s"], "done": "Saved it"})],
              streamed=streamed)
    res = await env.brain.run_task("save")
    assert res.ok and res.text == "Saved it"
    assert len(env.requests) == 1
    assert env.brain._finished == "Saved it"
    assert len(env.executor.calls) == 1  # FakeExecutor: the non-streamed fallback ran it
    assert env.brain._messages[-1] == {"role": "assistant",
                                       "content": [{"type": "text", "text": "done"}]}
    # conversation stays valid for a follow-up: tool_result then assistant "done"
    assert env.brain._messages[-2]["content"][0]["type"] == "tool_result"


async def test_stop_during_stream_returns_stopped() -> None:
    env = Env([])
    holder: dict[str, Any] = {}

    async def stopper() -> None:
        await holder["brain"].stop()

    tasks: list[asyncio.Future[None]] = []

    def fire() -> None:
        tasks.append(asyncio.ensure_future(stopper()))

    holder["brain"] = env.brain
    env.client.messages.scripts.append(turn(e_text(0, "thinking"), [fire], [5.0],
                                            e_text(1, "never")))
    res = await asyncio.wait_for(env.brain.run_task("x"), 3)
    assert res.stopped and not res.ok
    assert env.control.stopped
    assert len(env.requests) == 1


async def test_stop_before_next_turn_gives_stopped_error_results() -> None:
    env = Env([turn(e_tool(0, "t1", "screenshot", ["{}"]),
                    e_tool(1, "t2", "screenshot", ["{}"]))])
    orig = env.brain.t_screenshot

    async def first_then_stop(args: dict[str, Any]) -> dict[str, Any]:
        r = await orig(args)
        env.control.stop()
        return r

    env.brain.t_screenshot = first_then_stop  # type: ignore[method-assign]
    res = await env.brain.run_task("x")
    assert res.stopped
    results = env.brain._messages[-1]["content"]
    assert [r["tool_use_id"] for r in results] == ["t1", "t2"]  # no dangling tool_use
    assert results[1]["is_error"] is True


async def test_steer_rides_next_request() -> None:
    env = Env([tool_turn("inspect", {"frame": 99}),  # text-only error result
               turn(e_text(0, "ok"), stop="end_turn")])
    orig = env.brain.t_inspect

    async def steering(args: dict[str, Any]) -> dict[str, Any]:
        assert await env.brain.steer("use the blue one")
        return await orig(args)

    env.brain.t_inspect = steering  # type: ignore[method-assign]
    await env.brain.run_task("pick")
    blocks = last_user_blocks(env.requests[1])
    assert blocks[0]["type"] == "tool_result"
    assert blocks[-1] == {"type": "text", "text": "use the blue one",
                          "cache_control": {"type": "ephemeral"}}


async def test_what_they_say_never_goes_inside_a_tool_result() -> None:
    """There Claude can take it for text on the screen and ignore it."""
    env = Env([tool_turn("act", {"frame": 1, "actions": ["wait 0.1"]}),
               turn(e_text(0, "ok"), stop="end_turn")], streamed=False)
    env.brain._notes.append("(Note from tandem.)")
    look = env.brain._look

    async def looking(*a: Any) -> Any:  # they speak while tandem looks at the result
        if len(env.requests) == 1:
            assert await env.brain.steer("also  save it")
        return await look(*a)

    env.brain._look = looking  # type: ignore[method-assign]
    await env.brain.run_task("pick")
    result, *rest = last_user_blocks(env.requests[1])
    assert result["type"] == "tool_result" and "save" not in json.dumps(result)
    assert [b["text"] for b in rest] == ["also save it"]  # their words, and nothing else
    assert env.brain._steers == []


async def test_follow_up_keeps_conversation_and_new_conversation_resets() -> None:
    env = Env([turn(e_text(0, "one"), stop="end_turn"), turn(e_text(0, "two"), stop="end_turn")])
    await env.brain.run_task("first")
    await env.brain.run_task("second")
    msgs = env.requests[1]["messages"]
    assert [m["role"] for m in msgs] == ["user", "assistant", "user"]
    assert msgs[2]["content"][0]["text"] == "second"
    await env.brain.new_conversation()
    assert env.brain._messages == []


# ------------------------------------------------------------------ caching & pruning


async def test_cache_control_placement() -> None:
    env = Env([tool_turn("screenshot", {}), tool_turn("screenshot", {}, "t2"),
               turn(e_text(0, "ok"), stop="end_turn")])
    await env.brain.run_task("x")
    for req in env.requests:
        assert req["tools"][-1]["cache_control"] == {"type": "ephemeral", "ttl": "1h"}
        assert req["system"][0]["cache_control"]["ttl"] == "1h"
        assert not any("cache_control" in t for t in req["tools"][:-1])
        marked = [(i, m) for i, m in enumerate(req["messages"])
                  if m["role"] == "user" and "cache_control" in m["content"][-1]]
        users = [i for i, m in enumerate(req["messages"]) if m["role"] == "user"]
        assert [i for i, _ in marked] == users[-2:]
        total = 2 + len(marked)
        assert total <= 4
    # the breakpoint sits on the last tool_result of the newest turn, and moves each turn
    third = env.requests[2]
    assert third["messages"][-1]["content"][-1]["type"] == "tool_result"
    assert third["messages"][-1]["content"][-1]["cache_control"] == {"type": "ephemeral"}
    # stored history carries no stale markers
    assert not any("cache_control" in b for m in env.brain._messages for b in m["content"])


def _img_msg(n: int) -> dict[str, Any]:
    return {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": f"t{n}", "content": [
            {"type": "text", "text": f"f{n}"},
            {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                         "data": "QQ=="}}]}]}


def _count_images(brain: ApiBrain) -> int:
    return len(brain._image_slots())


def test_pruning_keeps_three_and_is_batched() -> None:
    env = Env([])
    b = env.brain
    for n in range(ab.KEEP_IMAGES + ab.PRUNE_BATCH):  # 13 images: nothing yet
        b._messages.append(_img_msg(n))
        b._messages.append({"role": "assistant", "content": [{"type": "text", "text": "a"}]})
        assert b.prune_images() is False
    assert _count_images(b) == 13
    b._messages.append(_img_msg(99))  # the 14th tips it over: prune in bulk
    assert b.prune_images() is True
    assert _count_images(b) == ab.KEEP_IMAGES
    # the survivors are the newest three; the rest are text placeholders
    kept = [m["content"][0]["tool_use_id"] for m in b._messages
            if m["role"] == "user" and any(c["type"] == "image"
                                           for c in m["content"][0]["content"])]
    assert kept == ["t11", "t12", "t99"]
    assert b._messages[0]["content"][0]["content"][1] == {
        "type": "text", "text": ab.IMAGE_PLACEHOLDER}
    # the very next turn does not prune again (cache stays warm between batches)
    b._messages.append(_img_msg(100))
    assert b.prune_images() is False


def test_pruning_drops_thinking_after_first_pruned_image_when_thinking_is_adaptive() -> None:
    from dataclasses import replace
    env = Env([], cfg=replace(Config(), speed="careful"))  # Opus: adaptive thinking
    b = env.brain
    b._messages.append({"role": "assistant", "content": [
        {"type": "thinking", "thinking": "", "signature": "S0"},
        {"type": "text", "text": "before"}]})
    for n in range(ab.KEEP_IMAGES + ab.PRUNE_BATCH + 1):
        b._messages.append(_img_msg(n))
        b._messages.append({"role": "assistant", "content": [
            {"type": "thinking", "thinking": "", "signature": f"S{n}"},
            {"type": "text", "text": "a"}]})
    # a new request: everything above belongs to finished tool loops
    b._messages.append({"role": "user", "content": [{"type": "text", "text": "next"}]})
    assert b.prune_images()
    types = [[blk["type"] for blk in m["content"]]
             for m in b._messages if m["role"] == "assistant"]
    assert types[0] == ["thinking", "text"]  # before the first pruned screenshot: untouched
    assert all(t == ["text"] for t in types[1:])


# ------------------------------------------------------------------ streamed execution


def real_env(scripts: list[Any], **kw: Any) -> Env:
    return Env(scripts, real_executor=True, **kw)


def _waits(env: Env) -> None:
    """A screen where nothing moves, so that only the end of the batch can end a wait."""
    ex = env.brain.executor
    ex.settings = dataclasses.replace(ex.settings, max_wait_s=3.0)
    ex.probe = lambda: b"still"


async def _timed_batch(env: Env, chunks: list[Any]) -> float:
    _waits(env)
    env.client.messages.scripts.append(turn(e_tool(0, "t1", "act", chunks), stop="tool_use"))
    env.client.messages.scripts.append(turn(e_text(0, "ok"), stop="end_turn"))
    t0 = time.monotonic()
    res = await env.brain.run_task("x")
    assert res.ok, res.text
    return time.monotonic() - t0


async def test_a_streamed_wait_at_the_end_is_not_waited_out() -> None:
    env = real_env([])  # the wait is under way before Claude has finished the batch
    took = await _timed_batch(env, ['{"frame": 1, "actions": ["key Return", "wait 2"', 0.3, "]}"])
    assert 0.3 <= took < 1.5
    env = real_env([])  # ...or the whole batch arrives at once
    took = await _timed_batch(env, ['{"frame": 1, "actions": ["key Return", "wait 2", "wait 2"]}'])
    assert took < 1.2
    assert "2 wait step(s) were skipped" in str(env.requests[-1]["messages"])


async def test_taking_over_before_a_skipped_wait_still_counts() -> None:
    env = real_env([])
    _waits(env)
    env.driver.on_call = lambda name: env.control.takeover("mouse")  # as the last step runs
    env.client.messages.scripts.append(turn(e_tool(
        0, "t1", "act", ['{"frame": 1, "actions": ["key Return", "wait 2"], "done": "Sent"}']),
        stop="tool_use"))
    env.client.messages.scripts.append(turn(e_text(0, "ok"), stop="end_turn"))
    task = asyncio.ensure_future(env.brain.run_task("x"))
    await asyncio.sleep(0.6)
    assert not task.done() and len(env.requests) == 1  # waits for them to hand back
    env.control.resume()
    await asyncio.wait_for(task, 5)
    assert "took control" in str(env.requests[1]["messages"][-1])


async def test_skipped_waits_are_not_reported_as_steps_that_ran() -> None:
    env = real_env([])
    _waits(env)

    def boom() -> None:
        raise status_error(anthropic.InternalServerError, 529)

    env.client.messages.scripts.append([
        e_start(), *e_tool(0, "t1", "act",
                           ['{"frame": 1, "actions": ["key Return", "wait 2"]}']), 0.2, boom])
    res = await env.brain.run_task("x")
    assert not res.ok
    note = env.brain._notes[-1]
    assert "key 'Return'" in note and "wait" not in note.split("repeating any of them.")[1]


async def test_a_streamed_wait_with_a_step_after_it_is_kept() -> None:
    env = real_env([])
    took = await _timed_batch(
        env, ['{"frame": 1, "actions": ["key Return", "wait 0.8", ', 0.1, '"key Tab", "wait 2"]}'])
    assert 0.8 <= took < 2.0 and env.driver.names() == ["key", "key"]


async def test_a_streamed_batch_that_only_waits_does_wait() -> None:
    took = await _timed_batch(real_env([]), ['{"frame": 1, "actions": ["wait 0.8", "wait 2"]}'])
    assert 0.8 <= took < 2.0


async def test_streamed_step_runs_before_the_tool_block_completes() -> None:
    env = real_env([])
    body_a = '{"frame": 1, "actions": ["click 10,20", '
    body_b = '"key Return"], "done": "Sent"}'
    chunks: list[Any] = [body_a, 0.15, body_b]
    stop_marker = {"type": "content_block_stop", "index": 0}
    events = [e_start(),
              *e_tool(0, "t1", "act", chunks, stop=False),
              mark(env, "block_stop"), stop_marker, *e_end("tool_use")]
    env.client.messages.scripts.append(events)
    res = await env.brain.run_task("press it")
    assert res.ok and res.text == "Sent"
    assert len(env.requests) == 1
    assert env.order.index("driver:click") < env.order.index("block_stop"), env.order
    # step 2 only existed after the pause, so it ran after step 1, once its text arrived
    assert env.driver.names() == ["click", "key"]
    # the tool_result is exactly what t_act would have produced
    tr = env.brain._messages[-2]["content"][0]
    text = tr["content"][0]["text"]
    assert text.startswith("COMPLETED: All 2 steps ran.")
    assert "[0] ok" in text and "[1] ok" in text and text.rstrip().endswith("word: done")
    act_event = next(e for e in env.events if e["event"] == "act")
    assert act_event["streamed"] is True and act_event["done"] is True


async def test_streamed_result_matches_non_streamed_text() -> None:
    args = {"frame": 1, "actions": ["click 10,20", "key Return"]}
    texts = []
    for streamed in (True, False):
        env = real_env([tool_turn("act", args), turn(e_text(0, "ok"), stop="end_turn")],
                       streamed=streamed)
        await env.brain.run_task("x")
        tr = env.requests[1]["messages"][-1]["content"][0]
        texts.append(tr["content"][0]["text"])
        assert "Frame 2" in texts[-1]
    assert texts[0] == texts[1]


async def test_streamed_mismatch_guard_stops_and_reports() -> None:
    env = real_env([])
    # the final JSON is an object with a different step 0 than the streamed one: simulate by a
    # stream whose deltas first show "click 10,20" then the block is closed with rewritten text
    events = [e_start(),
              {"type": "content_block_start", "index": 0,
               "content_block": {"type": "tool_use", "id": "t1", "name": "act", "input": {}}},
              {"type": "content_block_delta", "index": 0,
               "delta": {"type": "input_json_delta",
                         "partial_json": '{"frame": 1, "actions": ["click 10,20"'}},
              0.1,
              # the stream "restarts" the string: the accumulated text is now not a prefix match
              {"type": "content_block_delta", "index": 0,
               "delta": {"type": "input_json_delta", "partial_json": ', "key Return"]}'}},
              {"type": "content_block_stop", "index": 0},
              *e_end("tool_use")]
    # sanity: this input is legitimate, so it must NOT trip the guard
    env.client.messages.scripts.append(events)
    env.client.messages.scripts.append(turn(e_text(0, "fine"), stop="end_turn"))
    res = await env.brain.run_task("x")
    assert res.ok and env.driver.names() == ["click", "key"]

    # a real disagreement: frame differs from the cited one in the final object
    env2 = real_env([])
    sa_holder: dict[str, ab.StreamedAct] = {}
    original_init = ab.StreamedAct.__init__

    def grab(self: ab.StreamedAct, brain: ApiBrain) -> None:
        original_init(self, brain)
        sa_holder["sa"] = self

    ab.StreamedAct.__init__ = grab  # type: ignore[method-assign]
    try:
        # the first click is slow, so the second step is still waiting when the block closes
        env2.driver.on_call = lambda name: time.sleep(0.3) if name == "click" else None
        stream_text = '{"frame": 1, "actions": ["click 10,20", "key Return"]}'
        env2.client.messages.scripts.append(turn(
            e_tool(0, "t1", "act", [PARTIAL_ACT, 0.1, stream_text[len(PARTIAL_ACT):]],
                   stop=False),
            [lambda: setattr(sa_holder["sa"], "buf", sa_holder["sa"].buf)],
            [{"type": "content_block_stop", "index": 0}]))
        env2.client.messages.scripts.append(turn(e_text(0, "ok"), stop="end_turn"))
        # sabotage: pretend a different step was streamed than the final input holds
        orig_close = ab.StreamedAct.close_input

        async def sabotage(self: ab.StreamedAct, final: Any, raw: str) -> None:
            self.raw_items[0] = '"click 99,99"'
            await orig_close(self, final, raw)

        ab.StreamedAct.close_input = sabotage  # type: ignore[method-assign]
        try:
            await env2.brain.run_task("x")
        finally:
            ab.StreamedAct.close_input = orig_close  # type: ignore[method-assign]
    finally:
        ab.StreamedAct.__init__ = original_init  # type: ignore[method-assign]
    tr = env2.requests[1]["messages"][-1]["content"][0]
    assert env2.driver.names() == ["click"]  # nothing more ran once they disagreed
    assert "INPUT PROBLEM" in tr["content"][0]["text"]
    assert "differs from the step that was executed" in tr["content"][0]["text"]
    assert "Frame" in tr["content"][0]["text"]  # a fresh look so Claude can re-plan
    assert any(c["type"] == "image" for c in tr["content"])


async def test_streamed_truncated_input_reports_invalid_json() -> None:
    env = real_env([])
    cut = '{"frame": 1, "actions": ["click 10,20", "key Ret'
    env.client.messages.scripts.append(turn(e_tool(0, "t1", "act", [cut, 0.05]),
                                            stop="max_tokens"))
    env.client.messages.scripts.append(turn(e_text(0, "ok"), stop="end_turn"))
    # stop_reason max_tokens ends the task before tools run; the click already happened
    res = await env.brain.run_task("x")
    assert env.driver.names() == ["click"]
    assert not res.ok  # the turn was cut off


async def test_streamed_invalid_step_after_valid_one_reports_what_ran() -> None:
    env = real_env([])
    raw = '{"frame": 1, "actions": ["click 10,20", "frobnicate 3"]}'
    env.client.messages.scripts.append(
        turn(e_tool(0, "t1", "act", [raw[:30], 0.1, raw[30:]])))
    env.client.messages.scripts.append(turn(e_text(0, "ok"), stop="end_turn"))
    await env.brain.run_task("x")
    assert env.driver.names() == ["click"]
    text = env.requests[1]["messages"][-1]["content"][0]["content"][0]["text"]
    assert text.startswith("FAILED: Step 1 was invalid")
    assert "[0] ok" in text


async def test_stale_frame_is_not_streamed_and_falls_back_to_t_act() -> None:
    env = real_env([tool_turn("act", {"frame": 7, "actions": ["click 10,20"]}),
                    turn(e_text(0, "ok"), stop="end_turn")])
    await env.brain.run_task("x")
    assert env.driver.names() == []  # nothing ran
    text = env.requests[1]["messages"][-1]["content"][0]["content"][0]["text"]
    assert text.startswith("STALE")


async def test_fence_violation_falls_back_to_t_act() -> None:
    env = real_env([])
    env.watch.last_physical_input = 10**9  # user touched the keyboard after the frame
    env.client.messages.scripts += [tool_turn("act", {"frame": 1, "actions": ["key a"]}),
                                    turn(e_text(0, "ok"), stop="end_turn")]
    await env.brain.run_task("x")
    assert env.driver.names() == []
    text = env.requests[1]["messages"][-1]["content"][0]["content"][0]["text"]
    assert text.startswith("STALE:")  # Executor's own stale outcome via t_act


async def test_streaming_disabled_runs_only_after_block_completes() -> None:
    env = real_env([], streamed=False)
    stop_marker = {"type": "content_block_stop", "index": 0}
    env.client.messages.scripts.append([
        e_start(), *e_tool(0, "t1", "act", ['{"frame": 1, "actions": ["click 10,20"]}', 0.05],
                           stop=False),
        mark(env, "block_stop"), stop_marker, *e_end("tool_use")])
    env.client.messages.scripts.append(turn(e_text(0, "ok"), stop="end_turn"))
    await env.brain.run_task("x")
    assert env.order.index("block_stop") < env.order.index("driver:click")


async def test_user_takeover_mid_stream_is_reported_as_interrupted() -> None:
    env = real_env([])
    env.driver.on_call = lambda name: (env.order.append(name), env.control.takeover("mouse"))
    raw = '{"frame": 1, "actions": ["click 10,20", "key Return"]}'
    env.client.messages.scripts.append(turn(e_tool(0, "t1", "act", [raw[:30], 0.1, raw[30:]])))
    env.client.messages.scripts.append(turn(e_text(0, "ok"), stop="end_turn"))

    async def hand_back() -> None:
        await asyncio.sleep(0.4)
        env.control.resume()

    task = asyncio.ensure_future(hand_back())
    await asyncio.wait_for(env.brain.run_task("x"), 5)
    await task
    text = env.requests[1]["messages"][-1]["content"][0]["content"][0]["text"]
    assert text.startswith("INTERRUPTED")
    assert "handed control back" in text


async def test_a_takeover_in_the_last_step_shows_resume_until_they_are_done() -> None:
    env = real_env([])
    env.driver.on_call = lambda name: env.control.takeover("mouse")
    env.client.messages.scripts.append(
        turn(e_tool(0, "t1", "act", ['{"frame": 1, "actions": ["click 10,20"]}'])))
    env.client.messages.scripts.append(turn(e_text(0, "ok"), stop="end_turn"))
    task = asyncio.ensure_future(env.brain.run_task("x"))
    await asyncio.sleep(0.6)
    assert env.control.paused and len(env.requests) == 1
    assert env.surface.states()[-1] is SessionState.PAUSED
    env.driver.on_call = lambda name: None
    env.control.resume()
    await asyncio.wait_for(task, 5)
    text = env.requests[1]["messages"][-1]["content"][0]["content"][0]["text"]
    assert text.startswith("COMPLETED") and "cut short" in text


# ------------------------------------------------------------------ errors


async def test_overloaded_is_retried_then_succeeds() -> None:
    err = status_error(anthropic.InternalServerError, 529)
    env = Env([err, err, turn(e_text(0, "fine"), stop="end_turn")])
    res = await env.brain.run_task("x")
    assert res.ok and res.text == "fine"
    assert len(env.requests) == 3


async def test_overloaded_gives_up_after_two_retries_with_friendly_text() -> None:
    err = status_error(anthropic.InternalServerError, 529)
    env = Env([err, err, err])
    res = await env.brain.run_task("x")
    assert not res.ok and "overloaded" in res.text.lower()
    assert len(env.requests) == 3
    assert ("set_state") in [k for k, _ in env.surface.events]
    assert env.surface.states()[-1].name == "ERROR"


async def test_auth_errors_are_friendly_and_not_retried() -> None:
    env = Env([status_error(anthropic.AuthenticationError, 401)])
    res = await env.brain.run_task("x")
    assert not res.ok and "choose Setup" in res.text and len(env.requests) == 1


async def test_a_rate_limit_is_waited_out(monkeypatch: pytest.MonkeyPatch) -> None:
    waited: list[float] = []

    async def wait(self: Any, seconds: float) -> None:
        waited.append(seconds)

    monkeypatch.setattr(ab.ApiBrain, "_wait_out_limit", wait)
    env = Env([limited("12"), limited("30"), limited(), turn(e_text(0, "ok"), stop="end_turn")])
    res = await env.brain.run_task("x")
    assert res.ok and waited == [12.0, 30.0, ab.LIMIT_DEFAULT_WAIT_S]
    # ...but never for longer in all than someone watching would accept
    waited.clear()
    env = Env([limited("40"), limited("40")])
    res = await env.brain.run_task("x")
    assert not res.ok and waited == [40.0] and "limit per minute" in res.text
    waited.clear()
    env = Env([limited("600")])
    res = await env.brain.run_task("x")
    assert not res.ok and waited == [] and "10 minutes" in res.text


async def test_the_monthly_spending_cap_is_not_waited_out() -> None:
    env = Env([limited(code="enforced_spend_limit_reached")])
    res = await asyncio.wait_for(env.brain.run_task("x"), 3)
    assert not res.ok and "spending limit" in res.text and len(env.requests) == 1


async def test_words_said_while_waiting_for_a_limit_go_along() -> None:
    env = Env([limited("1"), turn(e_text(0, "ok"), stop="end_turn")])
    task = asyncio.ensure_future(env.brain.run_task("send it"))
    while not any("Going on in" in str(v) for _, v in env.surface.events):
        await asyncio.sleep(0.01)
    assert await env.brain.steer("don't send it")
    res = await asyncio.wait_for(task, 5)
    assert res.ok and len(env.requests) == 2
    assert "don't send it" in str(env.requests[1]["messages"][-1])
    assert "don't send it" not in str(env.requests[0]["messages"])
    said = [str(v) for k, v in env.surface.events if k == "narrate"]
    last = max(i for i, line in enumerate(said) if "limit" in line)
    assert "Going on…" in said[last + 1]  # the pill stops mentioning the limit


async def test_waiting_for_a_limit_counts_down_and_stop_ends_it() -> None:
    env = Env([limited("30"), turn(e_text(0, "never"), stop="end_turn")])
    task = asyncio.ensure_future(env.brain.run_task("x"))
    while not any("30 s" in str(v) for _, v in env.surface.events):
        await asyncio.sleep(0.01)
    await env.brain.stop()
    res = await asyncio.wait_for(task, 1)
    assert res.stopped and len(env.requests) == 1


async def test_missing_key_is_friendly() -> None:
    env = Env([])
    env.brain._api_key = ""
    res = await env.brain.run_task("x")
    assert not res.ok and "choose Setup" in res.text


@pytest.mark.parametrize("err", [status_error(anthropic.InternalServerError, 529),
                                 limited("1")])
async def test_no_retry_once_streamed_steps_have_run(err: anthropic.APIStatusError) -> None:
    env = real_env([])

    def boom() -> None:
        raise err

    raw = '{"frame": 1, "actions": ["click 10,20", "key Return"]}'
    env.client.messages.scripts.append(
        [e_start(), *e_tool(0, "t1", "act", [raw[:40], 0.1], stop=False), boom])
    res = await env.brain.run_task("x")
    assert not res.ok and len(env.requests) == 1  # a retry would have repeated the click
    assert env.driver.names() == ["click"]


async def test_close_closes_the_client_and_reconnect_works() -> None:
    env = Env([turn(e_text(0, "a"), stop="end_turn")])
    await env.brain.run_task("x")
    await env.brain.close()
    assert env.client.closed and env.brain._api is None
    env.client.messages.scripts.append(turn(e_text(0, "b"), stop="end_turn"))
    res = await env.brain.run_task("y")
    assert res.text == "b"
    assert [m["role"] for m in env.requests[1]["messages"]] == ["user"]  # fresh conversation


def test_api_brain_is_a_brain_and_guardian_types_import() -> None:
    assert issubclass(ApiBrain, Brain)
    assert GuardianConfig() and Guardian  # keep the real Guardian importable alongside the stub


# ------------------------------------------------------------------ cleanup & history validity


def _assert_no_dangling(messages: list[dict[str, Any]]) -> None:
    for i, m in enumerate(messages):
        ids = [b["id"] for b in m["content"] if b.get("type") == "tool_use"]
        if ids:
            answered = [b.get("tool_use_id") for b in messages[i + 1]["content"]]
            assert all(t in answered for t in ids), messages


def _capture_runners(monkeypatch: pytest.MonkeyPatch) -> list[ab.StreamedAct]:
    made: list[ab.StreamedAct] = []
    original = ab.StreamedAct.__init__

    def grab(self: ab.StreamedAct, brain: ApiBrain) -> None:
        original(self, brain)
        made.append(self)

    monkeypatch.setattr(ab.StreamedAct, "__init__", grab)
    return made


PARTIAL_ACT = '{"frame": 1, "actions": ["click 10,20", '


async def test_mid_stream_error_cancels_idle_runner(monkeypatch: pytest.MonkeyPatch) -> None:
    runners = _capture_runners(monkeypatch)
    env = real_env([])

    def boom() -> None:
        raise status_error(anthropic.BadRequestError, 400)

    env.client.messages.scripts.append(
        [e_start(), *e_tool(0, "t1", "act", [PARTIAL_ACT, 0.1], stop=False), boom])
    res = await asyncio.wait_for(env.brain.run_task("x"), 3)
    assert not res.ok
    task = runners[0].task
    assert task is not None and task.done()
    assert env.driver.release_calls >= 1
    await runners[0].cancel()  # idempotent
    await ab.StreamedAct(env.brain).cancel()  # never started


async def test_stop_mid_stream_cancels_runner(monkeypatch: pytest.MonkeyPatch) -> None:
    runners = _capture_runners(monkeypatch)
    env = real_env([])
    tasks: list[asyncio.Future[None]] = []

    def fire() -> None:
        tasks.append(asyncio.ensure_future(env.brain.stop()))

    env.client.messages.scripts.append(
        [e_start(), *e_tool(0, "t1", "act", [PARTIAL_ACT, 0.1], stop=False), fire, 5.0])
    res = await asyncio.wait_for(env.brain.run_task("x"), 3)
    assert res.stopped
    assert runners[0].task is not None and runners[0].task.done()
    assert env.driver.release_calls >= 1
    assert env.driver.names() == ["click"]


@pytest.mark.parametrize("stop", ["tool_use", "end_turn"])
async def test_stream_ending_without_block_stop_cancels_runner(
        stop: str, monkeypatch: pytest.MonkeyPatch) -> None:
    runners = _capture_runners(monkeypatch)
    env = real_env([])
    env.client.messages.scripts.append(
        turn(e_tool(0, "t1", "act", [PARTIAL_ACT, 0.1], stop=False), stop=stop))
    env.client.messages.scripts.append(turn(e_text(0, "ok"), stop="end_turn"))
    await asyncio.wait_for(env.brain.run_task("x"), 3)
    assert runners[0].task is not None and runners[0].task.done()
    _assert_no_dangling(env.brain._messages)


@pytest.mark.parametrize("stop", ["max_tokens", "refusal"])
async def test_cut_off_tool_use_is_not_left_in_history(stop: str) -> None:
    env = Env([turn(e_tool(0, "t1", "act", ['{"frame": 1, "actio']), stop=stop),
               turn(e_text(0, "ok"), stop="end_turn")])
    res = await env.brain.run_task("x")
    assert not res.ok
    await env.brain.run_task("y")
    msgs = env.requests[1]["messages"]
    assert not any(b.get("type") == "tool_use" for m in msgs for b in m["content"])
    assert [m["role"] for m in msgs] == ["user", "assistant", "user"]


async def test_act_streamed_raising_gives_error_tool_result() -> None:
    env = real_env([tool_turn("act", {"frame": 1, "actions": ["click 10,20"]}),
                    turn(e_text(0, "ok"), stop="end_turn")])

    async def broken(sa: ab.StreamedAct) -> dict[str, Any]:
        raise RuntimeError("no camera")

    env.brain._act_streamed = broken  # type: ignore[method-assign]
    res = await env.brain.run_task("x")
    assert res.ok
    tr = env.requests[1]["messages"][-1]["content"][0]
    assert tr["is_error"] is True and "no camera" in tr["content"][0]["text"]


async def test_escaping_exception_still_answers_every_tool_use() -> None:
    env = Env([turn(e_tool(0, "t1", "screenshot", ["{}"]),
                    e_tool(1, "t2", "screenshot", ["{}"]))])

    async def broken(block: dict[str, Any], t: ab.Turn) -> dict[str, Any]:
        raise RuntimeError("escaped")

    env.brain._run_tool = broken  # type: ignore[method-assign]
    res = await env.brain.run_task("x")
    assert not res.ok
    _assert_no_dangling(env.brain._messages)
    assert all(r["is_error"] for r in env.brain._messages[-1]["content"])


async def test_steer_during_final_reply_runs_another_turn() -> None:
    env = Env([])

    def say() -> None:
        env.brain._steers.append("also save it")

    env.client.messages.scripts.append(turn(e_text(0, "one"), [say], stop="end_turn"))
    env.client.messages.scripts.append(turn(e_text(0, "two"), stop="end_turn"))
    res = await env.brain.run_task("x")
    assert res.ok and res.text == "two" and res.turns == 2
    msgs = env.requests[1]["messages"]
    assert [m["role"] for m in msgs] == ["user", "assistant", "user"]
    assert "also save it" in msgs[-1]["content"][0]["text"]


# ------------------------------------------------------------------ several acts in one reply


async def test_second_act_in_one_reply_never_borrows_the_first_ones_results() -> None:
    env = real_env([turn(
        e_tool(0, "t1", "act", ['{"frame": 1, "actions": ["click 10,20"]}']),
        e_tool(1, "t2", "act", ['{"frame": 1, "actions": ["key ctrl+s"], "done": "Saved"}'])),
        turn(e_text(0, "ok"), stop="end_turn")])
    res = await env.brain.run_task("x")
    first, second = env.requests[1]["messages"][-1]["content"]
    assert first["tool_use_id"] == "t1" and "COMPLETED" in first["content"][0]["text"]
    # planned from a frame the first act already changed: refused, and said so
    assert second["tool_use_id"] == "t2" and "STALE" in second["content"][0]["text"]
    assert env.driver.names() == ["click"]
    assert res.text == "ok"  # and its `done` did not end the task


async def test_streamed_batch_stops_at_the_step_limit() -> None:
    raw = json.dumps({"frame": 1, "actions": ["click 10,20"] * (act.MAX_STEPS + 15)})
    env = real_env([turn(e_tool(0, "t1", "act", [raw[:200], raw[200:]])),
                    turn(e_text(0, "ok"), stop="end_turn")])
    await env.brain.run_task("x")
    assert len(env.driver.names()) == act.MAX_STEPS
    text = env.requests[1]["messages"][-1]["content"][0]["content"][0]["text"]
    assert text.startswith("FAILED") and f"at most {act.MAX_STEPS} steps" in text


async def test_streamed_batch_with_a_bad_first_step_says_nothing_ran() -> None:
    env = real_env([tool_turn("act", {"frame": 1, "actions": ["frobnicate 3", "key a"]}),
                    turn(e_text(0, "ok"), stop="end_turn")])
    await env.brain.run_task("x")
    assert env.driver.names() == []
    text = env.requests[1]["messages"][-1]["content"][0]["content"][0]["text"]
    assert "nothing was run" in text and "-1" not in text


# ------------------------------------------------------------------ the real SDK's stream


def _sse(events: list[dict[str, Any]]) -> bytes:
    return b"".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n".encode() for e in events)


def _use_real_sdk(env: Env, bodies: list[bytes]) -> list[dict[str, Any]]:
    """Drive the brain through the installed SDK over an in-memory transport."""
    sent: list[dict[str, Any]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        sent.append(json.loads(request.content))
        return httpx2.Response(200, headers={"content-type": "text/event-stream"},
                               content=bodies.pop(0))

    env.brain._client_factory = lambda **kw: anthropic.AsyncAnthropic(
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler)), **kw)
    return sent


def _full_start() -> dict[str, Any]:
    return {"type": "message_start", "message": {
        "id": "msg_1", "type": "message", "role": "assistant", "model": "m", "content": [],
        "stop_reason": None, "stop_sequence": None,
        "usage": {"input_tokens": 1, "output_tokens": 1}}}


def _error_event(kind: str) -> dict[str, Any]:
    return {"type": "error", "error": {"type": kind, "message": "boom"}}


@pytest.mark.parametrize("kind", ["overloaded_error", "api_error"])
async def test_real_sdk_mid_stream_server_errors_are_retried(kind: str) -> None:
    env = Env([])
    sent = _use_real_sdk(env, [
        _sse([_full_start(), _error_event(kind)]),
        _sse([_full_start(), *e_text(0, "fine"), *e_end("end_turn")])])
    res = await env.brain.run_task("x")
    assert res.ok and res.text == "fine" and len(sent) == 2


@pytest.mark.parametrize(("kind", "says"), [("overloaded_error", "overloaded"),
                                            ("rate_limit_error", "limit per minute"),
                                            ("api_error", "had a problem")])
async def test_real_sdk_mid_stream_errors_read_as_sentences(
        kind: str, says: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ab, "LIMIT_WAIT_S", 0.0)
    env = Env([])
    _use_real_sdk(env, [_sse([_full_start(), _error_event(kind)])] * 3)
    res = await env.brain.run_task("x")
    assert not res.ok and says in res.text.lower() and "{" not in res.text


async def test_real_sdk_blocks_go_back_without_null_fields() -> None:
    env = Env([])
    sent = _use_real_sdk(env, [
        _sse([_full_start(), *e_text(0, "Looking"), *e_tool(1, "t1", "screenshot", ["{}"]),
              *e_end("tool_use")]),
        _sse([_full_start(), *e_text(0, "ok"), *e_end("end_turn")])])
    res = await env.brain.run_task("x")
    assert res.ok
    assert sent[1]["messages"][1]["content"] == [
        {"type": "text", "text": "Looking"},
        {"type": "tool_use", "id": "t1", "name": "screenshot", "input": {}}]


# ------------------------------------------------------------------ steps that already ran


def _texts(blocks: list[dict[str, Any]]) -> str:
    return "\n".join(b.get("text", "") for b in blocks)


async def _next_request_says(env: Env, prompt: str = "continue") -> str:
    env.control.begin_task()
    env.client.messages.scripts = [turn(e_text(0, "ok"), stop="end_turn")]
    await env.brain.run_task(prompt)
    return _texts(last_user_blocks(env.requests[-1]))


async def test_after_stop_the_next_request_knows_what_already_ran() -> None:
    env = real_env([])
    tasks: list[asyncio.Future[None]] = []
    env.client.messages.scripts.append(
        [e_start(), *e_tool(0, "t1", "act", [PARTIAL_ACT, 0.1], stop=False),
         lambda: tasks.append(asyncio.ensure_future(env.brain.stop())), 5.0])
    assert (await asyncio.wait_for(env.brain.run_task("x"), 3)).stopped
    said = await _next_request_says(env)
    assert "already run" in said and "click" in said and "(10, 20)" in said
    # told once, not on every later request
    assert "already run" not in await _next_request_says(env, "again")


@pytest.mark.parametrize("stop", ["max_tokens", "refusal"])
async def test_after_a_cut_off_reply_the_next_request_knows_what_already_ran(stop: str) -> None:
    env = real_env([turn(e_tool(0, "t1", "act", [PARTIAL_ACT, 0.1], stop=False), stop=stop)])
    res = await env.brain.run_task("x")
    assert not res.ok and "1 step had already run" in res.text
    said = await _next_request_says(env)
    assert "already run" in said and "click" in said


async def test_after_a_stream_error_the_user_and_the_next_request_know_what_ran() -> None:
    env = real_env([])

    def boom() -> None:
        raise status_error(anthropic.InternalServerError, 529)

    env.client.messages.scripts.append(
        [e_start(), *e_tool(0, "t1", "act", [PARTIAL_ACT, 0.1], stop=False), boom])
    res = await env.brain.run_task("fill the form")
    assert not res.ok and "1 step had already run" in res.text
    said = await _next_request_says(env)
    assert "already run" in said and "click" in said
    # the conversation is intact, so "continue" still has something to refer to
    assert "fill the form" in _texts(env.requests[-1]["messages"][0]["content"])


async def test_a_rejected_request_starts_over_but_keeps_the_thread() -> None:
    env = real_env([tool_turn("act", {"frame": 1, "actions": ["click 10,20"]}),
                    status_error(anthropic.BadRequestError, 400)])
    res = await env.brain.run_task("fill the form")
    assert not res.ok and env.brain._messages == []
    said = await _next_request_says(env)
    assert len(env.requests[-1]["messages"]) == 1
    assert "fill the form" in said and "check the screen" in said.lower()


async def test_new_conversation_forgets_what_ran() -> None:
    env = real_env([turn(e_tool(0, "t1", "act", [PARTIAL_ACT, 0.1], stop=False),
                         stop="max_tokens")])
    await env.brain.run_task("x")
    await env.brain.new_conversation()
    assert "already run" not in await _next_request_says(env)


async def test_stop_while_a_finished_batch_still_runs_records_its_steps() -> None:
    env = real_env([tool_turn("act", {"frame": 1, "actions": ["click 10,20", "key a"]})])
    calls: list[str] = []

    def stop_on_second(name: str) -> None:
        calls.append(name)
        if name == "key":
            env.control.stop()

    env.driver.on_call = stop_on_second
    res = await env.brain.run_task("x")
    assert res.stopped
    _assert_no_dangling(env.brain._messages)
    text = _texts(env.brain._messages[-1]["content"][0]["content"])
    assert "Stopped" in text and "[0] ok" in text


async def test_a_step_in_progress_finishes_and_is_counted_when_the_stream_breaks() -> None:
    env = real_env([])
    started, ended = threading.Event(), threading.Event()

    def slow(name: str) -> None:
        if name == "click":
            started.set()
            time.sleep(0.3)
            ended.set()

    env.driver.on_call = slow

    def boom() -> None:
        assert started.is_set() and not ended.is_set()  # mid-click
        raise status_error(anthropic.InternalServerError, 529)

    raw = '{"frame": 1, "actions": ["click 10,20", "key Return", '
    env.client.messages.scripts.append(
        [e_start(), *e_tool(0, "t1", "act", [raw, 0.1], stop=False), boom])
    res = await env.brain.run_task("x")
    assert ended.is_set() and env.driver.names() == ["click"]  # nothing after it ran
    assert "1 step had already run" in res.text


async def test_a_step_that_never_returns_is_abandoned_and_reported(
        monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ab, "CANCEL_GRACE_S", 0.05)
    env = real_env([])
    release = threading.Event()
    env.driver.on_call = lambda name: release.wait(3) if name == "click" else None

    def boom() -> None:
        raise status_error(anthropic.InternalServerError, 529)

    env.client.messages.scripts.append(
        [e_start(), *e_tool(0, "t1", "act", [PARTIAL_ACT, 0.1], stop=False), boom])
    t0 = time.monotonic()
    try:
        res = await env.brain.run_task("x")
        assert time.monotonic() - t0 < 2
    finally:
        release.set()
    assert "1 step had already run" in res.text
    assert "may have" in await _next_request_says(env)


async def test_a_review_card_closes_when_the_stream_breaks() -> None:
    env = real_env([])
    env.guardian.reviews = [Review(Verdict.APPROVE, "sends a message")]

    class Card(HangingReviewer):
        def cancel_pending(self) -> None:
            self.release(ReviewDecision.CANCEL)

    reviewer = Card()
    env.executor.reviewer = env.brain.reviewer = reviewer

    def boom() -> None:
        assert reviewer.calls
        raise status_error(anthropic.InternalServerError, 529)

    env.client.messages.scripts.append(
        [e_start(), *e_tool(0, "t1", "act", [PARTIAL_ACT, 0.1], stop=False), boom])
    res = await asyncio.wait_for(env.brain.run_task("x"), 3)
    assert not res.ok and env.driver.names() == []
    assert reviewer.future is not None and reviewer.future.done()


@pytest.mark.parametrize("how", ["error", "stop"])
async def test_a_batch_cut_off_during_the_lookup_opens_no_card(how: str) -> None:
    """The card doesn't exist yet when the batch is cut off, so there is none to close."""
    env = real_env([])
    env.guardian.reviews = [Review(Verdict.REVIEW, "sends a message")]
    look = env.inspector.target_at

    def slow_look(p: Any) -> Any:
        time.sleep(0.25)
        return look(p)

    env.inspector.target_at = slow_look  # type: ignore[method-assign]
    pressed: list[asyncio.Future[None]] = []

    def cut() -> None:
        if how == "stop":
            pressed.append(asyncio.ensure_future(env.brain.stop()))
        else:
            raise status_error(anthropic.InternalServerError, 529)

    env.client.messages.scripts.append(
        [e_start(), *e_tool(0, "t1", "act", [PARTIAL_ACT, 0.1], stop=False), cut, 3.0])
    res = await asyncio.wait_for(env.brain.run_task("x"), 3)
    assert not res.ok and env.driver.names() == [] and env.reviewer.calls == []
    assert "may have" not in " ".join(env.brain._notes)  # nothing ran, and that's certain


async def test_a_second_stop_does_not_lose_a_step_under_way() -> None:
    env = real_env([])
    env.driver.on_call = lambda name: time.sleep(0.3) if name == "click" else None
    first: list[asyncio.Future[None]] = []

    async def again() -> None:
        while not first:
            await asyncio.sleep(0.01)
        for _ in range(3):
            await asyncio.sleep(0.05)
            await env.brain.stop()

    env.client.messages.scripts.append(
        [e_start(), *e_tool(0, "t1", "act", [PARTIAL_ACT, 0.1], stop=False),
         lambda: first.append(asyncio.ensure_future(env.brain.stop())), 0.1, 3.0])
    more = asyncio.ensure_future(again())
    res = await asyncio.wait_for(env.brain.run_task("x"), 3)
    assert res.stopped and env.driver.names() == ["click"]  # it had finished by then
    await more
    assert "left_click at (10, 20): ok" in " ".join(env.brain._notes)


async def test_being_cancelled_still_waits_for_the_step_under_way() -> None:
    env = real_env([])
    env.driver.on_call = lambda name: time.sleep(0.3) if name == "click" else None
    env.client.messages.scripts.append(
        [e_start(), *e_tool(0, "t1", "act", [PARTIAL_ACT, 0.1], stop=False), 3.0])
    task = asyncio.ensure_future(env.brain.run_task("x"))
    await asyncio.sleep(0.15)
    for _ in range(3):
        task.cancel()
        await asyncio.sleep(0.02)
    with pytest.raises(asyncio.CancelledError):
        await task
    assert env.driver.names() == ["click"]


async def test_being_cancelled_after_the_reply_ended_keeps_track_of_the_step(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """Now it is the finished batch that is waited for, not the stream."""
    runners = _capture_runners(monkeypatch)
    env = real_env([])
    env.driver.on_call = lambda name: time.sleep(0.4) if name == "click" else None
    env.client.messages.scripts.append(turn(
        e_tool(0, "t1", "act", ['{"frame": 1, "actions": ["click 10,20", "key Return"]}'])))
    task = asyncio.ensure_future(env.brain.run_task("x"))
    await asyncio.sleep(0.2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert env.driver.names() == ["click"]  # finished, noted, and nothing after it
    assert [s.ok for s in runners[0].done_steps][:1] == [True]


async def test_overload_after_steps_ran_does_not_claim_retries() -> None:
    env = real_env([])

    def boom() -> None:
        raise status_error(anthropic.InternalServerError, 529)

    env.client.messages.scripts.append(
        [e_start(), *e_tool(0, "t1", "act", [PARTIAL_ACT, 0.1], stop=False), boom])
    res = await env.brain.run_task("x")
    assert "overloaded" in res.text and "retried" not in res.text


# ------------------------------------------------------------------ stop, steering, sessions


async def test_stop_during_the_retry_pause_sends_nothing_more() -> None:
    env = Env([status_error(anthropic.InternalServerError, 529),
               turn(e_text(0, "never"), stop="end_turn")])
    env.brain._retry_delays = (0.2,)
    task = asyncio.ensure_future(env.brain.run_task("x"))
    while not env.requests:
        await asyncio.sleep(0.01)
    await asyncio.sleep(0.05)
    await env.brain.stop()
    res = await asyncio.wait_for(task, 3)
    assert res.stopped and len(env.requests) == 1


async def test_steer_during_the_first_look_is_kept() -> None:
    env = Env([turn(e_text(0, "one"), stop="end_turn"), turn(e_text(0, "two"), stop="end_turn")])
    await env.brain.run_task("first")
    env.brain._finished = "left over from the last task"
    look = env.brain._look

    async def looking(quiet_s: float | None = None) -> Any:
        assert await env.brain.steer("the blue one")
        return await look(quiet_s)

    env.brain._look = looking  # type: ignore[method-assign]
    await env.brain.run_task("second")
    assert "the blue one" in _texts(last_user_blocks(env.requests[1]))


@pytest.mark.parametrize("stop", ["max_tokens", "refusal"])
async def test_steer_before_a_cut_off_reply_gets_an_answer(stop: str) -> None:
    env = Env([])
    env.client.messages.scripts += [
        turn(e_text(0, "one"), [lambda: env.brain._steers.append("shorter")], stop=stop),
        turn(e_text(0, "two"), stop="end_turn")]
    res = await env.brain.run_task("x")
    assert res.ok and res.text == "two"
    assert "shorter" in _texts(last_user_blocks(env.requests[1]))


async def test_steer_left_over_from_a_failed_task_reaches_the_next_one() -> None:
    env = Env([])

    def boom() -> None:
        env.brain._steers.append("use the blue one")
        raise status_error(anthropic.PermissionDeniedError, 403)

    env.client.messages.scripts.append([e_start(), boom])
    assert not (await env.brain.run_task("x")).ok
    assert "use the blue one" in await _next_request_says(env)


async def test_new_conversation_rebuilds_the_system_prompt(
        tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    prefs = tmp_path / "preferences.md"
    monkeypatch.setattr(ab, "preferences_path", lambda: prefs)
    monkeypatch.setattr("tandem.brain.preferences_path", lambda: prefs)
    env = Env([turn(e_text(0, "a"), stop="end_turn"), turn(e_text(0, "b"), stop="end_turn")])
    await env.brain.run_task("x")
    prefs.write_text("Prefers metric units", encoding="utf-8")
    await env.brain.new_conversation()
    await env.brain.run_task("y")
    assert "Prefers metric units" in env.requests[1]["system"][0]["text"]


# ------------------------------------------------------------------ pruning, continued


@pytest.mark.parametrize("speed", ["fastest", "default", "careful"])
def test_pruning_strips_every_later_thinking_block_on_every_model(speed: str) -> None:
    env = Env([], cfg=_speed(speed))
    b = env.brain
    b._messages.append({"role": "user", "content": [{"type": "text", "text": "task"}]})
    b._messages.append({"role": "assistant", "content": [
        {"type": "thinking", "thinking": "", "signature": "kept"},
        {"type": "tool_use", "id": "t-1", "name": "screenshot", "input": {}}]})
    for n in range(ab.KEEP_IMAGES + ab.PRUNE_BATCH + 1):
        b._messages.append(_img_msg(n))
        kind = "redacted_thinking" if n % 2 else "thinking"
        b._messages.append({"role": "assistant", "content": [
            {"type": kind, "data": "x"},
            {"type": "tool_use", "id": f"t{n + 1}", "name": "screenshot", "input": {}}]})
    b._messages.append({"role": "assistant", "content": [{"type": "thinking", "thinking": ""}]})
    assert b.prune_images()
    asst = [m["content"] for m in b._messages if m["role"] == "assistant"]
    # written before the first removed screenshot, so what came before it is unchanged
    assert asst[0][0]["signature"] == "kept"
    assert all([blk["type"] for blk in c] == ["tool_use"] for c in asst[1:])  # none left empty


def _speed(speed: str) -> Config:
    from dataclasses import replace
    return replace(Config(), speed=speed)  # type: ignore[arg-type]


def test_pruning_never_removes_the_newest_full_screenshot() -> None:
    env = Env([])
    b = env.brain

    def img() -> dict[str, Any]:
        return {"type": "image", "source": {"type": "base64", "data": "QQ=="}}

    for n in range(5):  # one screenshot plus three other-monitor thumbnails each time
        b._messages.append({"role": "user", "content": [{
            "type": "tool_result", "tool_use_id": f"t{n}", "content": [
                {"type": "text", "text": f"COMPLETED\nFrame {n + 1} · 1280x720 · front window"},
                img(), *[x for k in (2, 3, 4) for x in (
                    {"type": "text", "text": f"Monitor {k} (thumbnail, not clickable)"},
                    img())]]}]})
    assert b.prune_images()
    newest = b._messages[-1]["content"][0]["content"]
    assert newest[1]["type"] == "image"
    assert b._messages[0]["content"][0]["content"][1]["type"] == "text"
