"""What tandem loads before its first window: every module here is time spent looking at nothing."""

from __future__ import annotations

import asyncio
import subprocess
import sys
import threading

import pytest

from tandem import onboarding, sdk
from tandem.api_brain import friendly_error
from tandem.names import pick

SLOW = ("anthropic", "pydantic", "httpx", "httpx2", "numpy", "faster_whisper", "ctranslate2",
        "onnxruntime", "sounddevice", "dxcam")


def test_the_slow_libraries_are_not_loaded_before_the_window():
    # The .msi doesn't come with the Claude Code library, which brings some of these along.
    code = ("import sys; sys.modules['claude_agent_sdk'] = None\n"
            "import tandem.app, tandem.__main__, tandem.ui.setup_window\n"
            f"print(*[m for m in {SLOW!r} if m in sys.modules])")
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                          timeout=60, check=True)
    assert done.stdout.split() == []


@pytest.fixture
def fresh(monkeypatch):
    """As if nothing was loaded yet; returns the threads that did the loading."""
    monkeypatch.setattr(sdk, "_loaded", threading.Event())
    seen: list[str] = []
    monkeypatch.setattr(sdk.importlib, "import_module",
                        lambda name: seen.append(threading.current_thread().name))
    return seen


async def test_load_happens_off_the_ui_thread_and_only_once(fresh):
    await sdk.load()
    await sdk.load()
    assert len(fresh) == 1 and fresh[0] != threading.current_thread().name


async def test_preload_does_it_in_the_background(fresh):
    sdk.preload()
    for _ in range(100):
        if sdk._loaded.is_set():
            break
        await asyncio.sleep(0.01)
    await sdk.load()
    sdk.preload()
    assert fresh == ["tandem-load-sdk"]


async def test_a_library_that_cannot_be_loaded_is_reported_to_whoever_needs_it(
        fresh, monkeypatch):
    def broken(_name: str) -> None:
        raise ImportError("a file is missing")

    monkeypatch.setattr(sdk.importlib, "import_module", broken)
    sdk.preload()  # only logs it
    with pytest.raises(sdk.LoadError, match="a file is missing") as raised:
        await sdk.load()
    assert not sdk._loaded.is_set()
    # ...and nobody tries to load it again just to say so
    monkeypatch.setitem(sys.modules, "anthropic", None)
    assert pick("open its installer again", "download it again") in friendly_error(raised.value)
    assert await onboarding.check_key("sk-ant-example") is onboarding.KeyCheck.FAILED


def test_the_voice_session_can_still_be_imported_from_the_package():
    from tandem import voice
    from tandem.voice.session import VoiceSession

    assert voice.VoiceSession is VoiceSession
    with pytest.raises(AttributeError):
        voice.nothing  # noqa: B018
