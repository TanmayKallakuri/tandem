"""Local speech-to-text (faster-whisper), loaded on a background thread.

First use downloads the model into the default Hugging Face cache (~150 MB for base.en).
"""

from __future__ import annotations

import contextlib
import ctypes.util
import logging
import os
import re
import threading
import time
from collections.abc import Callable
from typing import Any

import numpy as np

from tandem.names import MAC
from tandem.voice.tts import is_prompt_echo

log = logging.getLogger("tandem.voice.stt")

SAMPLE_RATE = 16000
_TAG = re.compile(r"\[[^\]]*\]|\([^)]*\)|\*[^*]*\*|\u266a[^\u266a]*\u266a?")
_ALWAYS_NOISE = {"you", "bye", "thanks for watching", "thank you for watching"}
_SHORT_NOISE = {"thank you", "thanks", "okay", "so", "uh", "um", "hmm", "mm", "huh", "oh", "ah"}


def clean_transcript(text: str, duration_s: float) -> str:
    """Strip Whisper's noise artefacts. Returns "" when the result is just noise."""
    t = _TAG.sub(" ", text)
    t = re.sub(r"\s+", " ", t).strip()
    bare = re.sub(r"[^a-z0-9' ]", "", t.lower()).strip()
    if not bare:
        return ""
    if bare in _ALWAYS_NOISE:
        return ""
    if duration_s < 0.6 and bare in _SHORT_NOISE:
        return ""
    return t


def has_nvidia_gpu() -> bool:
    if MAC:  # no CUDA on a Mac: don't even load the runtime to ask
        return False
    try:
        import ctranslate2

        return bool(ctranslate2.get_cuda_device_count() > 0)
    except Exception:
        return False


def has_cuda_libraries() -> bool:
    """Whether NVIDIA's cuBLAS can be found: from pip ([gpu]) or installed on the PC."""
    if MAC:
        return False
    register_cuda_dlls()  # puts the ones from pip on PATH, where this looks
    return bool(ctypes.util.find_library("cublas64_12"))


def resolve_device(device: str) -> str:
    """An NVIDIA card is only used if its libraries are there too. Without them the large
    model would be downloaded (1.6 GB) and loaded, only to fail on the first sentence.
    A Mac always uses its processor, whatever the settings say."""
    if MAC:
        return "cpu"
    if device != "auto":
        return device
    return "cuda" if has_nvidia_gpu() and has_cuda_libraries() else "cpu"


CPU_THREADS = max(4, min(8, (os.cpu_count() or 8) // 2))
# "auto" picks by hardware. Measured (per sentence): large-v3-turbo 0.2-0.4 s
# on a recent NVIDIA GPU but 9.3 s on a CPU; small.en 1.9 s on the CPU.
GPU_MODEL = "large-v3-turbo"
CPU_FALLBACK_MODEL = "small.en"

# Whisper's encoder always works through 30 s of audio, mostly padding for a spoken
# command. On the CPU it gets 15 s when the sentence fits: under half the time, and in
# tests about as accurate. 5-10 s were quicker still but repeated words ("No. No.") and
# misheard commands over background talk.
FRAMES_PER_S = 100
CPU_WINDOW_S = 15
EARLY_WINDOW_S = 5  # the early look for the wake phrase only reads the first words
# A second try is enough: six (the default) took up to 25 s on a noisy clip.
CPU_TEMPERATURES = (0.0, 0.4)


def fit_window(features: np.ndarray, window_s: int) -> np.ndarray:
    """``features`` (mel bins x frames, padded with zeros to 30 s) cut to ``window_s``,
    unless the sound in it needs more."""
    used = np.flatnonzero(features.reshape(-1, features.shape[-1]).any(axis=0))
    frames = int(used[-1]) + 1 if used.size else 0
    window = window_s * FRAMES_PER_S
    return features[..., :window] if frames + FRAMES_PER_S <= window else features


def register_cuda_dlls() -> list[str]:
    """Let CTranslate2 find NVIDIA's cuBLAS/cuDNN DLLs installed from pip
    (nvidia-cublas-cu12, nvidia-cudnn-cu12) inside this environment. Idempotent."""
    added: list[str] = []
    try:
        import nvidia  # namespace package from the pip wheels
    except ImportError:
        return added
    for root in getattr(nvidia, "__path__", []):
        for sub in ("cublas", "cudnn", "cuda_runtime", "cuda_nvrtc"):
            d = os.path.join(root, sub, "bin")
            if os.path.isdir(d) and d not in os.environ.get("PATH", ""):
                with contextlib.suppress(OSError, AttributeError):
                    os.add_dll_directory(d)
                os.environ["PATH"] = d + os.pathsep + os.environ.get("PATH", "")
                added.append(d)
    return added


register_cuda_dlls()


def _default_factory(model: str, device: str, compute: str) -> Any:
    from faster_whisper import WhisperModel

    class ShortWindowModel(WhisperModel):  # type: ignore[misc]
        window_s = CPU_WINDOW_S

        def encode(self, features: np.ndarray) -> Any:
            return super().encode(fit_window(features, self.window_s))

    cls = ShortWindowModel if device == "cpu" else WhisperModel
    # 8 threads measured fastest with 16 logical CPUs for small/base models
    threads = CPU_THREADS
    if MAC:
        from tandem.mac.speech import performance_cores

        threads = performance_cores()
    return cls(model, device=device, compute_type=compute, cpu_threads=threads)


class Transcriber:
    def __init__(
        self,
        model_name: str = "base.en",
        device: str = "auto",
        compute: str = "int8",
        *,
        hotwords: str | None = None,
        vocabulary: str | None = None,
        model_factory: Callable[[str, str, str], Any] | None = None,
        warm_up: bool = True,
    ) -> None:
        self._warm_up = warm_up
        self._hotwords = hotwords or None
        # A short "previous text" of words this user says (wake phrase, their app names):
        # Whisper leans toward them, which helps most with accents and proper nouns.
        self._prompt = vocabulary or None
        self.device = resolve_device(device)
        self._auto_model = model_name == "auto"
        self.model_name = (GPU_MODEL if self.device == "cuda" else CPU_FALLBACK_MODEL) \
            if self._auto_model else model_name
        if compute == "auto":
            compute = "float16" if self.device == "cuda" else "int8"
        self.compute = "int8_float16" if (self.device == "cuda" and compute == "int8") else compute
        self._factory = model_factory or _default_factory
        self._model: Any = None
        self._ready = threading.Event()
        self._started = False
        self._lock = threading.Lock()
        self._run_lock = threading.Lock()  # a restarted session may overlap the old one
        self.error: str | None = None
        self.load_seconds: float | None = None
        self.last_latency_s: float | None = None

    @property
    def ready(self) -> bool:
        return self._ready.is_set() and self.error is None

    def start(self, on_done: Callable[[str | None], None] | None = None) -> None:
        """Begin loading on a daemon thread (idempotent). ``on_done(error_or_None)`` runs there."""
        with self._lock:
            if self._started:
                return
            self._started = True
        threading.Thread(
            target=self._load, args=(on_done,), name="tandem-stt-load", daemon=True
        ).start()

    def _load(self, on_done: Callable[[str | None], None] | None) -> None:
        t0 = time.perf_counter()
        try:
            try:
                self._model = self._factory(self.model_name, self.device, self.compute)
                if self.device == "cuda" and self._warm_up:
                    # The first GPU run JIT-compiles kernels (up to 20 s) and
                    # loads the VAD model: pay that here, not on the user's first sentence.
                    self._warm()
            except Exception:
                if self.device != "cuda":
                    raise
                log.warning("whisper: GPU unavailable (%s); using %s on the CPU",
                            "load or warm-up failed", CPU_FALLBACK_MODEL, exc_info=True)
                self.device, self.compute = "cpu", "int8"
                if self._auto_model:
                    self.model_name = CPU_FALLBACK_MODEL
                self._model = self._factory(self.model_name, "cpu", "int8")
            self.load_seconds = time.perf_counter() - t0
            log.info("whisper %s loaded on %s/%s in %.2fs", self.model_name, self.device,
                     self.compute, self.load_seconds)  # fmt: skip
        except Exception as e:
            self.error = f"{type(e).__name__}: {e}"
            log.error("whisper load failed: %s", self.error)
        finally:
            self._ready.set()
        if on_done is not None:
            try:
                on_done(self.error)
            except Exception:
                log.exception("on_done failed")

    def wait_ready(self, timeout: float | None = None) -> bool:
        return self._ready.wait(timeout) and self.error is None

    def _warm(self) -> None:
        """Run the full model once (no VAD, so the encoder really runs) and once with VAD
        (loads Silero), on a second of quiet noise."""
        noise = (np.random.default_rng(0).standard_normal(SAMPLE_RATE) * 0.02).astype(np.float32)
        segments, _ = self._model.transcribe(noise, beam_size=1, language="en",
                                             without_timestamps=True, vad_filter=False)
        list(segments)
        self._run(noise)

    def peek(self, audio: np.ndarray) -> str:
        """The first words of a sentence still being spoken, to show early that it was
        heard. CPU only. Returns "" rather than wait for the model."""
        if not self.ready or self.device != "cpu" or not self._run_lock.acquire(blocking=False):
            return ""
        try:
            self._model.window_s = EARLY_WINDOW_S
            text = self._run(audio, temperature=0.0, max_new_tokens=8)
        finally:
            self._model.window_s = CPU_WINDOW_S
            self._run_lock.release()
        log.debug("stt early: %r", text)
        return "" if self._prompt and is_prompt_echo(text, self._prompt) else text

    def _run(self, audio: np.ndarray, **options: Any) -> str:
        if self.device == "cpu":
            options.setdefault("temperature", CPU_TEMPERATURES)
        segments, _info = self._model.transcribe(
            audio.astype(np.float32, copy=False),
            beam_size=1,
            language="en",
            without_timestamps=True,
            condition_on_previous_text=False,
            hotwords=self._hotwords,
            initial_prompt=self._prompt,
            # Silero VAD inside faster-whisper skips music/video/noise before decoding:
            # base.en otherwise "hears" "Thank you." / "Thanks for watching." in it.
            vad_filter=True,
            vad_parameters={"min_silence_duration_ms": 300, "speech_pad_ms": 200},
            **options,
        )
        return " ".join(s.text.strip() for s in segments).strip()

    def _rebuild_on_cpu(self) -> None:
        self.device, self.compute = "cpu", "int8"
        self.model_name = CPU_FALLBACK_MODEL
        self._model = None
        try:
            self._model = self._factory(self.model_name, self.device, self.compute)
        except Exception as e:
            self.error = f"{type(e).__name__}: {e}"
            log.error("whisper CPU fallback failed: %s", self.error)
            raise

    def transcribe(self, audio: np.ndarray) -> str:
        """Call this from a worker thread. After a GPU run on the main thread, the CUDA
        libraries crash the process when it exits (0xC0000409), after everything is done."""
        if not self._started:
            self.start()
        self._ready.wait()
        if self.error is not None or self._model is None:
            raise RuntimeError(f"whisper unavailable: {self.error}")
        duration = len(audio) / SAMPLE_RATE
        t0 = time.perf_counter()
        with self._run_lock:
            try:
                raw = self._run(audio)
            except Exception:
                if self.device != "cuda":
                    raise
                log.warning("whisper: GPU transcription failed; using %s on the CPU",
                            CPU_FALLBACK_MODEL, exc_info=True)
                self._rebuild_on_cpu()
                raw = self._run(audio)
        self.last_latency_s = time.perf_counter() - t0
        if self.last_latency_s > 10.0:
            log.warning("transcription took %.1fs for %.1fs of audio (CPU starved or stalled)",
                        self.last_latency_s, duration)
        text = clean_transcript(raw, duration)
        if text and self._prompt and is_prompt_echo(text, self._prompt):
            log.info("dropped a transcript that only echoed the prompt (%d chars)", len(text))
            text = ""
        # What you said stays out of the log unless you ask for it (-v): only timings.
        log.info("stt %.2fs audio -> %.2fs, %d chars", duration, self.last_latency_s, len(text))
        log.debug("stt text: %r%s", text, "" if text == raw else f" (raw {raw!r})")
        return text
