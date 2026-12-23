import threading
from types import SimpleNamespace

import numpy as np
import pytest

from tandem.voice import stt
from tandem.voice.stt import (
    CPU_WINDOW_S,
    Transcriber,
    clean_transcript,
    fit_window,
    resolve_device,
)

from .marks import windows_only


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


@windows_only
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


@windows_only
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


@windows_only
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


def test_window_is_cut_only_when_the_sound_fits():
    padded = np.zeros((80, 3000), dtype=np.float32)
    padded[:, :400] = 1.0
    assert fit_window(padded, CPU_WINDOW_S).shape == (80, 1500)
    assert fit_window(padded, 5).shape == (80, 500)
    padded[:, :1450] = 1.0  # too close to the edge of 15 s: the whole 30 s
    assert fit_window(padded, CPU_WINDOW_S).shape == (80, 3000)


@windows_only
def test_cpu_limits_retries_and_gpu_keeps_the_defaults():
    for device, expected in (("cpu", (0.0, 0.4)), ("cuda", None)):
        model = FakeModel("open notepad")
        t = Transcriber(device=device, model_factory=lambda *_, m=model: m, warm_up=False)
        t.transcribe(np.zeros(16000, dtype=np.float32))
        assert model.kwargs.get("temperature") == expected


@windows_only
def test_early_look_never_waits_and_is_cpu_only():
    audio = np.zeros(16000, dtype=np.float32)
    model = FakeModel("Hey Claude, open")
    t = Transcriber(device="cpu", model_factory=lambda *_: model, warm_up=False)
    assert t.peek(audio) == ""  # not loaded yet
    t.start()
    assert t.wait_ready(2)
    assert t.peek(audio) == "Hey Claude, open"
    assert model.window_s == CPU_WINDOW_S  # put back for the real transcription
    with t._run_lock:
        assert t.peek(audio) == ""
    gpu = Transcriber(device="cuda", model_factory=lambda *_: FakeModel("x"), warm_up=False)
    gpu.start()
    assert gpu.wait_ready(2) and gpu.peek(audio) == ""


def test_an_early_look_that_only_echoes_the_prompt_is_nothing():
    t = Transcriber(device="cpu", model_factory=lambda *_: FakeModel(PROMPT), vocabulary=PROMPT)
    t.start()
    assert t.wait_ready(2) and t.peek(np.zeros(32000, dtype=np.float32)) == ""


@pytest.mark.parametrize(("device", "frames"), [("cpu", 1500), ("cuda", 3000)])
def test_only_the_processor_gets_the_shorter_window(monkeypatch, device, frames):
    faster_whisper = pytest.importorskip("faster_whisper")

    class Model:
        def __init__(self, *_args, **_kwargs):
            pass

        def encode(self, features):
            return features.shape[-1]

    monkeypatch.setattr(faster_whisper, "WhisperModel", Model)
    model = stt._default_factory("small.en", device, "int8")
    assert model.encode(np.zeros((80, 3000), dtype=np.float32)) == frames
