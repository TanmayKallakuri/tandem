from __future__ import annotations

import asyncio

from tandem.control import Control, Mode


def test_initial_state():
    c = Control()
    assert c.mode is Mode.RUNNING
    assert not c.halt.is_set()
    assert not c.paused and not c.stopped
    assert c.reason == ""


def test_takeover_pauses_running_task_once():
    c = Control()
    assert c.takeover("mouse") is True
    assert c.mode is Mode.PAUSED and c.paused
    assert c.reason == "mouse"
    assert c.halt.is_set()
    assert c.takeover("keyboard") is False
    assert c.reason == "mouse"  # second takeover does not overwrite


def test_takeover_ignored_when_stopped():
    c = Control()
    c.stop()
    assert c.takeover("mouse") is False
    assert c.stopped and c.reason == "stop"


def test_resume_from_pause():
    c = Control()
    c.takeover("mouse")
    c.resume()
    assert c.mode is Mode.RUNNING
    assert not c.halt.is_set()
    assert c.reason == ""
    assert c.takeover("mouse") is True  # can pause again after resume


def test_resume_when_running_is_noop():
    c = Control()
    c.resume()
    assert c.mode is Mode.RUNNING and not c.halt.is_set()


def test_stop_wins_over_pause_and_resume_cannot_undo_it():
    c = Control()
    c.takeover("mouse")
    c.stop()
    assert c.stopped and c.halt.is_set()
    c.resume()
    assert c.stopped and c.halt.is_set()


def test_stop_from_running():
    c = Control()
    c.stop()
    assert c.stopped and not c.paused and c.halt.is_set() and c.reason == "stop"


def test_begin_task_resets_everything():
    c = Control()
    c.stop()
    c.begin_task()
    assert c.mode is Mode.RUNNING and not c.halt.is_set() and c.reason == ""
    c.takeover("x")
    c.begin_task()
    assert c.mode is Mode.RUNNING and not c.halt.is_set()


async def test_wait_while_paused_running_returns_immediately():
    c = Control()
    assert await asyncio.wait_for(c.wait_while_paused(), 0.5) is True


async def test_wait_while_paused_stopped_returns_false_immediately():
    c = Control()
    c.stop()
    assert await asyncio.wait_for(c.wait_while_paused(), 0.5) is False


async def test_wait_blocks_until_resume():
    c = Control()
    c.takeover("mouse")
    t = asyncio.ensure_future(c.wait_while_paused())
    await asyncio.sleep(0.05)
    assert not t.done()
    c.resume()
    assert await asyncio.wait_for(t, 0.5) is True


async def test_wait_returns_false_after_stop():
    c = Control()
    c.takeover("mouse")
    t = asyncio.ensure_future(c.wait_while_paused())
    await asyncio.sleep(0.05)
    assert not t.done()
    c.stop()
    assert await asyncio.wait_for(t, 0.5) is False


async def test_multiple_waiters_all_released():
    c = Control()
    c.takeover("mouse")
    ts = [asyncio.ensure_future(c.wait_while_paused()) for _ in range(3)]
    await asyncio.sleep(0.05)
    assert not any(t.done() for t in ts)
    c.resume()
    assert await asyncio.wait_for(asyncio.gather(*ts), 0.5) == [True, True, True]


async def test_second_pause_after_resume_blocks_again():
    c = Control()
    c.takeover("a")
    c.resume()
    assert await asyncio.wait_for(c.wait_while_paused(), 0.5) is True
    c.takeover("b")
    t = asyncio.ensure_future(c.wait_while_paused())
    await asyncio.sleep(0.05)
    assert not t.done()
    c.resume()
    assert await asyncio.wait_for(t, 0.5) is True


async def test_pause_then_resume_before_waiter_runs():
    # Resume lands between takeover and the waiter's first look: it must not hang.
    c = Control()
    c.takeover("a")
    c.resume()
    assert await asyncio.wait_for(c.wait_while_paused(), 0.5) is True
