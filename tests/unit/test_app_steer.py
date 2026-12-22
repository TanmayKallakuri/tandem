"""App._steer_or_start without Qt: a steer that finds no running task is submitted
as a new request (fast lane first, then Claude)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

pytest.importorskip("PySide6")

from tandem.app import App


async def _run(steer_result: bool):
    started: list[tuple[str, str]] = []

    async def steer(text):
        return steer_result

    async def submit(text, speed=None, asked=None):  # fast lane first, then Claude
        started.append((text, speed))

    stub = SimpleNamespace(brain=SimpleNamespace(steer=steer), _submit=submit, running=False,
                           _interrupts=0, control=SimpleNamespace(stopped=False))
    await App._steer_or_start(stub, "do it", "fast")  # type: ignore[arg-type]
    return started


async def test_steer_queued_does_not_start_a_task():
    assert await _run(True) == []


async def test_steer_after_task_ended_starts_a_new_task():
    assert await _run(False) == [("do it", "fast")]
