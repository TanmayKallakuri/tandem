"""Auto: which Claude is at work, and how a stronger one takes over in the middle of a job."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import anthropic
import pytest

from tandem import api_brain as ab
from tandem.config import CLAUDES, MODELS, TIERS, Config
from tandem.contracts import BatchOutcome
from tandem.prompt import build_system_prompt

from .test_api_brain import (
    Env,
    e_text,
    e_tool,
    last_user_blocks,
    limited,
    status_error,
    tool_turn,
    turn,
)

HAIKU, SONNET, OPUS = TIERS


def says(text: str = "ok") -> list[Any]:
    return turn(e_text(0, text), stop="end_turn")


def acts(frame: int, **more: Any) -> list[Any]:
    return tool_turn("act", {"frame": frame, "actions": ["wait 0.1"], **more}, tid=f"t{frame}")


def pinned(speed: str) -> Config:
    return replace(Config(), speed=speed)  # type: ignore[arg-type]


def who(env: Env) -> list[str]:
    names = {MODELS[tier][0]: tier for tier in TIERS}
    return [names[r["model"]] for r in env.requests]


def settings(req: dict[str, Any]) -> tuple[Any, Any]:
    return req.get("thinking"), req["output_config"]["effort"]


def notes(env: Env, n: int) -> list[str]:
    return [b["text"] for b in last_user_blocks(env.requests[n]) if b["type"] == "text"]


def failing(env: Env, times: int) -> None:
    run, left = env.executor.run, [times]

    async def fails(*a: Any, **kw: Any) -> BatchOutcome:
        out = await run(*a, **kw)
        left[0] -= 1
        return BatchOutcome("failed", "it didn't work", out.steps) if left[0] >= 0 else out

    env.executor.run = fails


# ------------------------------------------------------------------ by what they say


async def test_each_request_goes_to_the_right_claude_in_one_conversation() -> None:
    env = Env([says(), says(), says(), says()])
    for text in ("scroll down a bit", "compare these two", "that's wrong", "now close it"):
        await env.brain.run_task(text)
    assert who(env) == [HAIKU, SONNET, OPUS, HAIKU]
    assert settings(env.requests[0]) == ({"type": "disabled"}, "low")
    assert settings(env.requests[2]) == (None, MODELS[OPUS][1])
    last = env.requests[-1]
    assert len([m for m in last["messages"] if m["role"] == "user"]) == 4  # nothing forgotten
    # what comes first stays the same, or Claude's earlier thoughts would be refused
    assert all((r["system"], r["tools"]) == (last["system"], last["tools"]) for r in env.requests)


async def test_a_fresh_conversation_has_nothing_to_be_wrong() -> None:
    env = Env([says(), says()])
    await env.brain.run_task("compare these two")
    await env.brain.new_conversation()
    await env.brain.run_task("try again")
    assert who(env) == [SONNET, HAIKU]


@pytest.mark.parametrize("speed", TIERS)
async def test_a_picked_speed_is_kept_whatever_they_say(speed: str) -> None:
    env = Env([acts(1), acts(2), acts(3), says()], cfg=pinned(speed), streamed=False)
    failing(env, 3)
    await env.brain.run_task("take your time and compare these")
    assert who(env) == [speed] * 4
    names = [t["name"] for t in env.requests[0]["tools"]]
    assert "hand_over" not in names and "hand_over" not in env.requests[0]["system"][0]["text"]


async def test_switching_auto_on_and_off() -> None:
    env = Env([says(), says(), says()])
    await env.brain.run_task("compare these two")
    await env.brain.set_speed("fastest")
    await env.brain.run_task("compare these two")
    await env.brain.set_speed("auto")
    await env.brain.run_task("compare these two")
    assert who(env) == [SONNET, HAIKU, SONNET]
    offered = [any(t["name"] == "hand_over" for t in r["tools"]) for r in env.requests]
    assert offered == [True, False, True]


async def test_claude_is_told_who_starts() -> None:
    env = Env([says(), says()])
    await env.brain.run_task("scroll down a bit")
    await env.brain.run_task("compare these two")
    assert "Claude Haiku starts" in notes(env, 0)[-1]
    assert "Claude Sonnet starts" in notes(env, 1)[-1]
    env = Env([says()], cfg=pinned(SONNET))
    await env.brain.run_task("compare these two")
    assert not any("starts on this" in n for n in notes(env, 0))


# ------------------------------------------------------------------ in the middle of a job


async def test_the_quick_one_hands_over_and_the_stronger_one_goes_on() -> None:
    env = Env([tool_turn("hand_over", {}), acts(1), says("Done.")], streamed=False)
    res = await env.brain.run_task("do my homework")
    assert res.ok and res.text == "Done."
    assert who(env) == [HAIKU, SONNET, SONNET]
    assert env.surface.of("narrate")[0] == f"{CLAUDES[SONNET]} is taking over"
    *_, asked, result, over, note = env.requests[1]["messages"]
    assert asked["content"][0]["name"] == "hand_over" and not result["content"][0].get("is_error")
    assert over == {"role": "assistant", "content": [
        {"type": "text", "text": "Claude Sonnet takes over from here."}]}
    assert "Claude Sonnet goes on with this now." in note["content"][0]["text"]
    moves = [e for e in env.events if e["event"] == "switch"]
    assert moves == [{"event": "switch", "from": HAIKU, "to": SONNET, "why": "asked", "turn": 1}]


async def test_the_strongest_has_nobody_to_hand_to() -> None:
    env = Env([tool_turn("hand_over", {}), says()])
    await env.brain.run_task("use opus")
    assert who(env) == [OPUS, OPUS]
    assert last_user_blocks(env.requests[1])[0]["is_error"]


@pytest.mark.parametrize("first", [
    [acts(1), acts(2)],
    [turn(e_tool(0, "t0", "act", ['{"frame": 1, "actions": ['])), acts(1)],  # broken input
])
async def test_trouble_twice_in_a_row_brings_in_a_stronger_one(first: list[Any]) -> None:
    n = 3 if first[0] == acts(1) else 2  # the frame they see next
    env = Env([*first, acts(n), acts(n + 1), says()], streamed=False)
    failing(env, 4)
    await env.brain.run_task("press the button")
    assert who(env) == [HAIKU, HAIKU, SONNET, SONNET, OPUS]
    assert notes(env, 1) == [] and "didn't work" in notes(env, 2)[-1]
    assert notes(env, 2)[-1].startswith("(From tandem, not from the user:")


async def test_trouble_that_passes_is_no_reason() -> None:
    env = Env([acts(n) for n in range(1, 5)] + [says()], streamed=False)
    run, calls = env.executor.run, []

    async def every_other(*a: Any, **kw: Any) -> BatchOutcome:
        out = await run(*a, **kw)
        calls.append(1)
        return BatchOutcome("failed", "no", out.steps) if len(calls) % 2 else out

    env.executor.run = every_other
    await env.brain.run_task("press the button")
    assert set(who(env)) == {HAIKU}


async def test_a_long_job_moves_up_once() -> None:
    n = ab.QUICK_TURNS + 8
    env = Env([acts(k) for k in range(1, n + 1)] + [says()], streamed=False)
    await env.brain.run_task("press the button")
    assert who(env) == [HAIKU] * ab.QUICK_TURNS + [SONNET] * (n + 1 - ab.QUICK_TURNS)


async def test_a_correction_while_it_works_brings_in_a_stronger_one() -> None:
    env = Env([acts(1), says()], streamed=False)
    look = env.brain._look

    async def looking(*a: Any) -> Any:
        if len(env.requests) == 1:
            assert await env.brain.steer("no, the other one")
        return await look(*a)

    env.brain._look = looking  # type: ignore[method-assign]
    await env.brain.run_task("press the button")
    assert who(env) == [HAIKU, SONNET]
    assert notes(env, 1) == ["no, the other one"]  # their words, without a note from us


async def test_whoever_they_name_keeps_the_job() -> None:
    n = ab.QUICK_TURNS + 2
    env = Env([tool_turn("hand_over", {}), *[acts(k) for k in range(1, n)], says()],
              streamed=False)
    failing(env, n)
    await env.brain.run_task("use haiku and compare these two")
    assert set(who(env)) == {HAIKU}
    assert "by name" in last_user_blocks(env.requests[1])[0]["content"][0]["text"]


async def test_naming_another_one_while_it_works() -> None:
    env = Env([acts(1), acts(2), says(), says()], streamed=False)
    look, said = env.brain._look, {1: "use haiku", 2: "no, the other one"}

    async def looking(*a: Any) -> Any:
        if words := said.get(len(env.requests)):
            assert await env.brain.steer(words)
        return await look(*a)

    env.brain._look = looking  # type: ignore[method-assign]
    await env.brain.run_task("compare these two")
    assert who(env) == [SONNET, HAIKU, HAIKU]  # and there it stays
    await env.brain.run_task("compare those two")
    assert who(env)[-1] == SONNET  # that was for the last job only


async def test_what_they_say_before_the_first_request_counts() -> None:
    env = Env([says()])
    look = env.brain._look

    async def looking(*a: Any) -> Any:
        assert await env.brain.steer("be careful with this")
        return await look(*a)

    env.brain._look = looking  # type: ignore[method-assign]
    await env.brain.run_task("close it")
    assert who(env) == [OPUS] and "Claude Opus starts" in str(notes(env, 0))


@pytest.mark.parametrize("said", [("no the blue one", "use opus"), ("use opus", "no the blue one")])
async def test_several_remarks_at_once_all_count(said: tuple[str, str]) -> None:
    env = Env([acts(1), says()], streamed=False)
    look = env.brain._look

    async def looking(*a: Any) -> Any:
        if len(env.requests) == 1:
            for words in said:
                assert await env.brain.steer(words)
        return await look(*a)

    env.brain._look = looking  # type: ignore[method-assign]
    await env.brain.run_task("close it")
    assert who(env) == [HAIKU, OPUS] and env.brain._asked_for
    assert notes(env, 1) == list(said)


async def test_what_they_say_while_waiting_for_the_limit_counts() -> None:
    env = Env([limited("0.01"), says()])
    wait = env.brain._wait_out_limit

    async def waiting(s: float) -> None:
        assert await env.brain.steer("use opus")
        await wait(s)

    env.brain._wait_out_limit = waiting  # type: ignore[method-assign]
    await env.brain.run_task("close it")
    assert who(env) == [HAIKU, OPUS] and notes(env, 1)[-1] == "use opus"


async def test_stop_right_after_a_hand_over_leaves_nothing_behind() -> None:
    both = tool_turn("hand_over", {})
    env = Env([both, says()], streamed=False)
    switch = env.brain._switch

    def and_stop(*a: Any) -> bool:
        env.control.stop()
        return switch(*a)

    env.brain._switch = and_stop  # type: ignore[method-assign]
    assert (await env.brain.run_task("press the button")).stopped
    env.control.begin_task()
    env.brain._switch = switch  # type: ignore[method-assign]
    await env.brain.run_task("close the window")
    assert who(env) == [HAIKU, HAIKU]
    assert [n for n in notes(env, 1) if "From tandem" in n] == [
        "(From tandem, not from the user: Claude Haiku starts on this.)"]


async def test_a_take_over_that_is_turned_down_names_who_really_goes_on() -> None:
    env = Env([tool_turn("hand_over", {}), status_error(anthropic.NotFoundError, 404), says()])
    await env.brain.run_task("press the button")
    assert who(env) == [HAIKU, SONNET, HAIKU]
    assert "Claude Haiku goes on with this now." in notes(env, 2)[-1]


def open_tool_loop(req: dict[str, Any]) -> bool:
    return any(b["type"] == "tool_result" for b in last_user_blocks(req))


async def test_whoever_takes_over_starts_a_turn_of_its_own() -> None:
    """In the turn of one that works without thinking, the next one couldn't think either."""
    env = Env([*[acts(k) for k in range(1, 4)], says()], streamed=False)
    failing(env, 2)
    await env.brain.run_task("press the button")
    assert who(env) == [HAIKU, HAIKU, SONNET, SONNET]
    assert [open_tool_loop(r) for r in env.requests] == [False, True, False, True]
    roles = [m["role"] for m in env.requests[-1]["messages"]]
    assert roles == ["user", "assistant"] * (len(roles) // 2) + ["user"]


@pytest.mark.parametrize("speed", ["auto", SONNET])
async def test_after_stop_the_next_request_starts_a_turn_of_its_own(speed: str) -> None:
    env = Env([acts(1), says()], cfg=pinned(speed), streamed=False)
    env.executor.on_run = env.control.stop
    assert (await env.brain.run_task("press the button")).stopped
    env.executor.on_run = None
    env.control.begin_task()
    await env.brain.run_task("that's wrong")
    assert who(env)[-1] == SONNET and not open_tool_loop(env.requests[1])
    assert [m["role"] for m in env.requests[1]["messages"]] == [
        "user", "assistant", "user", "assistant", "user"]


# ------------------------------------------------------------------ an account without it


async def test_without_the_middle_one_the_strongest_takes_over() -> None:
    env = Env([status_error(anthropic.NotFoundError, 404), says(), tool_turn("hand_over", {}),
               says(), says()])
    await env.brain.run_task("compare these")  # nobody else has started: the quickest does
    await env.brain.run_task("scroll down")
    await env.brain.run_task("compare those")
    assert who(env) == [SONNET, HAIKU, HAIKU, OPUS, OPUS]
    assert notes(env, 0) == notes(env, 1)[:-1] + notes(env, 0)[-1:]
    assert "Claude Haiku starts" in notes(env, 1)[-1]  # who really does


async def test_a_new_conversation_asks_again_for_what_was_turned_down() -> None:
    env = Env([status_error(anthropic.BadRequestError, 400), says(), says()])
    await env.brain.run_task("compare these")
    await env.brain.new_conversation()
    await env.brain.run_task("compare those")
    assert who(env) == [SONNET, HAIKU, SONNET]


@pytest.mark.parametrize(("cls", "status"), [
    (anthropic.NotFoundError, 404), (anthropic.PermissionDeniedError, 403),
    (anthropic.BadRequestError, 400)])
async def test_an_account_that_cannot_use_one_goes_on_with_the_next(cls: Any, status: int) -> None:
    env = Env([status_error(cls, status), says("first"), says("second"), says("third")])
    res = await env.brain.run_task("use opus")
    assert res.ok and res.text == "first"
    await env.brain.run_task("use opus")
    await env.brain.run_task("that's wrong")
    assert who(env) == [OPUS, SONNET, SONNET, SONNET]  # it isn't asked again


async def test_a_request_nobody_accepts_is_not_held_against_the_model() -> None:
    bad = [status_error(anthropic.BadRequestError, 400) for _ in range(2)]
    env = Env([*bad, says(), says()])
    assert not (await env.brain.run_task("compare these")).ok
    await env.brain.run_task("scroll down")
    await env.brain.run_task("compare these")
    assert who(env) == [SONNET, HAIKU, HAIKU, SONNET]


async def test_one_that_has_answered_before_is_not_replaced() -> None:
    env = Env([says(), status_error(anthropic.BadRequestError, 400)])
    await env.brain.run_task("compare these")
    assert not (await env.brain.run_task("compare those")).ok
    assert who(env) == [SONNET, SONNET]


async def test_a_picked_speed_the_account_cannot_use_says_so() -> None:
    env = Env([status_error(anthropic.PermissionDeniedError, 403)], cfg=pinned(OPUS))
    res = await env.brain.run_task("hi")
    assert not res.ok and "isn't allowed to use this model" in res.text


# ------------------------------------------------------------------ looking before "done"


async def test_a_quick_job_ends_without_another_look() -> None:
    env = Env([acts(1, done="Closed it")], streamed=False)
    assert (await env.brain.run_task("close it")).text == "Closed it"


@pytest.mark.parametrize("streamed", [True, False])
@pytest.mark.parametrize("text", ["compare these two", "use opus"])
async def test_a_harder_job_is_checked_before_it_ends(text: str, streamed: bool) -> None:
    env = Env([acts(1, done="Sorted"), says("All sorted.")], streamed=streamed)
    res = await env.brain.run_task(text)
    assert res.ok and res.text == "All sorted."
    seen = last_user_blocks(env.requests[1])[0]["content"]
    assert ab.LOOK_FIRST in seen[0]["text"] and seen[1]["type"] == "image"


async def test_so_is_a_long_one() -> None:
    env = Env([acts(1), acts(2), acts(3, done="Done"), says("Really done.")], streamed=False)
    assert (await env.brain.run_task("close it")).text == "Really done."


async def test_the_look_comes_at_a_picked_speed_too_when_it_took_longer() -> None:
    env = Env([acts(1), acts(2), acts(3, done="Done"), says("Really done.")],
              cfg=pinned(HAIKU), streamed=False)
    assert (await env.brain.run_task("close it")).text == "Really done."


async def test_a_picked_quick_speed_still_ends_quickly() -> None:
    env = Env([acts(1, done="Closed it")], cfg=pinned(SONNET), streamed=False)
    assert (await env.brain.run_task("close it")).text == "Closed it"


def test_the_instructions_speak_of_handing_over_only_where_it_exists() -> None:
    plain = build_system_prompt(monitor_desc="", preferences="")
    assert "hand_over" not in plain
    assert "hand_over" in build_system_prompt(monitor_desc="", preferences="", hand_over=True)


def test_only_where_tandem_looks_again_do_the_instructions_say_so() -> None:
    assert "once more" not in build_system_prompt(monitor_desc="", preferences="")
    assert "once more" in Env([]).brain._build_system()
