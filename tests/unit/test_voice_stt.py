import threading
from types import SimpleNamespace

import numpy as np
import pytest

from tandem.voice import stt
from tandem.voice.stt import Transcriber, clean_transcript, resolve_device


@pytest.mark.parametrize(
    ("raw", "dur", "want"),
    [
        ("", 2.0, ""),
        ("you", 3.0, ""),
        ("You.", 3.0, ""),
        ("Thank you.", 0.4, ""),
        ("Thank you.", 2.0, "Thank you."),
        ("[Music]", 2.0, ""),
        ("(applause)", 2.0, ""),
        ("[BLANK_AUDIO]", 5.0, ""),
        ("*sigh*", 1.0, ""),
        ("[Music] open notepad", 2.0, "open notepad"),
        ("...", 1.0, ""),
        ("Thanks for watching!", 4.0, ""),
        ("open the calculator", 1.5, "open the calculator"),
        ("  hello   there ", 1.0, "hello there"),
    ],
)
def test_clean_transcript(raw, dur, want):
    assert clean_transcript(raw, dur) == want


class FakeModel:
    def __init__(self, text):
        self.text = text
        self.kwargs = None

    def transcribe(self, audio, **kw):
        self.kwargs = kw
        return iter([SimpleNamespace(text=f" {self.text} ")]), SimpleNamespace()


def test_transcribe_uses_fast_options_and_filters():
    model = FakeModel("open the calculator")
    t = Transcriber(device="cpu", model_factory=lambda *_: model)
    done = threading.Event()
    t.start(lambda err: done.set())
    assert done.wait(2) and t.ready
    out = t.transcribe(np.zeros(16000, dtype=np.float32))
    assert out == "open the calculator"
    assert model.kwargs["beam_size"] == 1
    assert model.kwargs["language"] == "en"
    assert model.kwargs["vad_filter"] is True  # skips music and noise before decoding
    assert model.kwargs["without_timestamps"] is True
    assert t.last_latency_s is not None and t.load_seconds is not None


def test_noise_result_dropped():
    t = Transcriber(device="cpu", model_factory=lambda *_: FakeModel("Thank you."))
    assert t.transcribe(np.zeros(int(0.4 * 16000), dtype=np.float32)) == ""


def test_transcribe_blocks_until_loaded():
    gate = threading.Event()

    def factory(*_):
        gate.wait(2)
        return FakeModel("hi")

    t = Transcriber(device="cpu", model_factory=factory)
    t.start()
    assert not t.ready
    threading.Timer(0.1, gate.set).start()
    assert t.transcribe(np.zeros(16000, dtype=np.float32)) == "hi"


def test_load_failure_reported():
    def boom(*_):
        raise OSError("no network")

    errs = []
    done = threading.Event()
    t = Transcriber(device="cpu", model_factory=boom)
    t.start(lambda e: (errs.append(e), done.set()))
    assert done.wait(2)
    assert "no network" in errs[0] and not t.ready
    with pytest.raises(RuntimeError):
        t.transcribe(np.zeros(16000, dtype=np.float32))


def test_cuda_failure_falls_back_to_cpu():
    calls = []

    def factory(model, device, compute):
        calls.append((device, compute))
        if device == "cuda":
            raise RuntimeError("cuda missing")
        return FakeModel("x")

    t = Transcriber(device="cuda", compute="int8", model_factory=factory)
    assert t.wait_ready(0) is False
    t.start()
    assert t.wait_ready(2)
    assert calls == [("cuda", "int8_float16"), ("cpu", "int8")]
    assert t.device == "cpu"


def test_resolve_device_explicit_passthrough():
    assert resolve_device("cpu") == "cpu"
    assert resolve_device("auto") in ("cpu", "cuda")


def test_a_card_without_its_libraries_doesnt_fetch_the_large_model(monkeypatch):
    monkeypatch.setattr(stt, "has_nvidia_gpu", lambda: True)
    monkeypatch.setattr(stt.ctypes.util, "find_library", lambda n: None)
    built = []
    t = Transcriber("auto", "auto", "auto",
                    model_factory=lambda *a: built.append(a) or FakeModel("hi"))
    t.start()
    assert t.wait_ready(2) and built == [("small.en", "cpu", "int8")]


def test_hotwords_off_by_default_because_they_swallow_the_wake_phrase():
    from tandem.voice.config import VoiceConfig
    assert VoiceConfig().hotwords == ""


def test_cuda_transcribe_error_rebuilds_on_cpu_once():
    built = []

    class Broken(FakeModel):
        def transcribe(self, audio, **kw):
            raise RuntimeError("cuBLAS missing")

    def factory(model, device, compute):
        built.append((model, device, compute))
        return Broken("") if device == "cuda" else FakeModel("open notepad")

    t = Transcriber(device="cuda", model_factory=factory, warm_up=False)
    assert t.transcribe(np.zeros(16000, dtype=np.float32)) == "open notepad"
    assert built[-1] == ("small.en", "cpu", "int8") and len(built) == 2
    assert t.device == "cpu" and t.ready


def test_cpu_rebuild_failure_is_recorded():
    class Broken(FakeModel):
        def transcribe(self, audio, **kw):
            raise RuntimeError("gpu gone")

    def factory(model, device, compute):
        if device == "cpu":
            raise OSError("no model")
        return Broken("")

    t = Transcriber(device="cuda", model_factory=factory, warm_up=False)
    with pytest.raises(OSError):
        t.transcribe(np.zeros(16000, dtype=np.float32))
    assert t.error is not None and "no model" in t.error


PROMPT = ("Outlook, Paint, Photos, Visual Studio Code. "
          "Words you may hear: Hey Claude, Notepad, Outlook, File Explorer.")


@pytest.mark.parametrize(("heard", "dropped"), [
    ("Words you may hear: Hey Claude, Notepad", True),
    ("Outlook, Paint, Photos.", True),
    ("Hey Claude, Notepad, Outlook, File Explorer.", True),
    ("Hey Claude, open Notepad", False),
    ("Hey Claude", False),
    ("open Visual Studio Code", False),
    ("Notepad", False),
])
def test_prompt_echo_is_dropped(heard, dropped):
    t = Transcriber(device="cpu", model_factory=lambda *_: FakeModel(heard), vocabulary=PROMPT)
    assert (t.transcribe(np.zeros(32000, dtype=np.float32)) == "") is dropped
