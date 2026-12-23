"""Speech output through the system's own voice: SAPI on Windows, ``say`` on a Mac.

The engine lives on a worker thread (SAPI wants one COM apartment); public methods only
enqueue commands and flip flags, so they are safe (and fast) from any thread. ``stop()``
purges within ~one poll tick.
"""

from __future__ import annotations

import logging
import queue
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

from tandem.names import MAC
from tandem.voice.wake import strip_wake

log = logging.getLogger("tandem.voice.tts")

SVSF_ASYNC = 1
SVSF_PURGE_BEFORE_SPEAK = 2
SSFM_CREATE_FOR_WRITE = 3
SAFT_16KHZ_16BIT_MONO = 18
_POLL_S = 0.03


@dataclass
class _Spoken:
    text: str
    t: float
    done_t: float | None = None


def _norm_tokens(text: str) -> list[str]:
    return re.findall(r"[a-z0-9']+", text.lower().replace("\u2019", "'"))


def is_echo(transcript: str, spoken: str, threshold: float = 0.7, min_tokens: int = 3) -> bool:
    """True when the transcript is (most likely) the microphone hearing tandem's own voice.

    Longer transcripts: >= ``threshold`` of their words appear in what tandem just said.
    Short ones (< ``min_tokens`` words): only if they are a contiguous run of what tandem
    just said. The first live voice run heard its own two-word greeting ("I'm listening")
    and treated it as a task; a short user interruption ("stop") still gets through
    because tandem's spoken prompts never contain the control words.
    """
    words = _norm_tokens(transcript)
    if not words or not spoken:
        return False
    said = _norm_tokens(spoken)
    if len(words) < min_tokens:
        n = len(words)
        return any(said[i:i + n] == words for i in range(len(said) - n + 1))
    vocab = set(said)
    return sum(w in vocab for w in words) / len(words) >= threshold


_ECHO_VERBS = frozenset({
    "open", "switch", "close", "launch", "start", "minimize", "maximize", "go", "show",
    "bring", "focus", "type", "search", "find",
})
_GREETINGS = frozenset({"hey", "hi", "hay", "hei", "okay", "ok", "yo"})


def is_prompt_echo(transcript: str, prompt: str, threshold: float = 0.7,
                   min_tokens: int = 3) -> bool:
    """True when Whisper most likely regurgitated its own prompt (it does on noise).

    Unlike :func:`is_echo`, the prompt holds the wake phrase and app names that real
    requests use too, so a sentence starting with a command verb, or with a word that
    isn't in the prompt, is always kept.
    """
    woke, rest = strip_wake(transcript)
    words = _norm_tokens(rest if woke else transcript)
    # "Claude open ..." with no pause isn't a wake phrase, but it isn't an echo either
    if len(words) > 1 and words[0] in _GREETINGS and words[1] == "claude":
        words = words[2:]
    elif words[:1] == ["claude"]:
        words = words[1:]
    vocab = set(_norm_tokens(prompt))
    if len(words) < min_tokens or words[0] in _ECHO_VERBS or words[0] not in vocab:
        return False
    return sum(w in vocab for w in words) / len(words) >= threshold


def _pick_voice(voice: Any, name: str) -> None:
    if not name:
        return
    want = name.lower()
    voices = voice.GetVoices()
    for i in range(voices.Count):
        v = voices.Item(i)
        if want in v.GetDescription().lower():
            voice.Voice = v
            return
    log.warning("SAPI voice %r not found; using default", name)


def synthesize_to_wav(text: str, path: str, voice_name: str = "", rate: int = 0) -> None:
    """Render ``text`` to a 16 kHz mono WAV synchronously (no audio is played)."""
    if MAC:
        from tandem.mac.speech import synthesize_to_wav as say_to_wav

        say_to_wav(text, path, voice_name, rate)
        return
    import comtypes
    import comtypes.client

    comtypes.CoInitialize()
    try:
        voice = comtypes.client.CreateObject("SAPI.SpVoice")
        _pick_voice(voice, voice_name)
        voice.Rate = rate
        stream = comtypes.client.CreateObject("SAPI.SpFileStream")
        stream.Format.Type = SAFT_16KHZ_16BIT_MONO
        stream.Open(path, SSFM_CREATE_FOR_WRITE, False)
        voice.AudioOutputStream = stream
        voice.Speak(text, 0)
        stream.Close()
    finally:
        comtypes.CoUninitialize()


class _Engine(Protocol):
    """A system voice, used from the speaker's thread only."""

    def speak(self, text: str) -> None: ...  # after whatever is being said

    def stop(self) -> None: ...

    def finished(self) -> bool: ...

    def close(self) -> None: ...


class _Sapi:
    def __init__(self, voice_name: str, rate: int) -> None:
        import comtypes
        import comtypes.client

        comtypes.CoInitialize()
        try:
            self._voice = comtypes.client.CreateObject("SAPI.SpVoice")
            _pick_voice(self._voice, voice_name)
            self._voice.Rate = rate
        except Exception:
            comtypes.CoUninitialize()
            raise

    def speak(self, text: str) -> None:
        self._voice.Speak(text, SVSF_ASYNC)

    def stop(self) -> None:
        self._voice.Speak("", SVSF_ASYNC | SVSF_PURGE_BEFORE_SPEAK)

    def finished(self) -> bool:
        return bool(self._voice.WaitUntilDone(0))

    def close(self) -> None:
        import comtypes

        comtypes.CoUninitialize()


def _open_engine(voice_name: str, rate: int) -> _Engine:
    if MAC:
        from tandem.mac.speech import SayEngine

        return SayEngine(voice_name, rate)
    return _Sapi(voice_name, rate)


class Speaker:
    def __init__(
        self,
        voice_name: str = "",
        rate: int = 0,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._voice_name = voice_name
        self._rate = max(-10, min(10, rate))
        self._clock = clock
        self._q: queue.Queue[tuple[str, str]] = queue.Queue()
        self._lock = threading.Lock()
        self._speaking = False
        self._history: list[_Spoken] = []
        self._thread: threading.Thread | None = None
        self.error: str | None = None

    # ----- public (any thread)

    @property
    def is_speaking(self) -> bool:
        return self._speaking

    def prepare(self) -> None:
        """Open the voice now, on its thread: on a Mac the first time takes seconds."""
        self._ensure_thread()

    def speak(self, text: str) -> None:
        text = text.strip()
        if not text:
            return
        self._ensure_thread()
        with self._lock:
            if self.error is not None:  # no voice: never claim to be speaking
                self._speaking = False
                return
            self._history.append(_Spoken(text, self._clock()))
            self._history = self._history[-20:]
            self._speaking = True
        self._q.put(("speak", text))

    def stop(self) -> None:
        """Cut speech immediately: drop queued utterances and purge the one in flight."""
        with self._lock:
            self._speaking = False
            now = self._clock()
            for h in self._history:
                if h.done_t is None:
                    h.done_t = now
        try:
            while True:
                self._q.get_nowait()
        except queue.Empty:
            pass
        if self._thread is not None:
            self._q.put(("stop", ""))

    def recent_text(self, window_s: float = 5.0) -> str:
        """Everything spoken within ``window_s`` (including anything still being said)."""
        now = self._clock()
        with self._lock:
            return " ".join(
                h.text for h in self._history if h.done_t is None or now - h.done_t <= window_s
            )

    def shutdown(self) -> None:
        t = self._thread
        if t is None:
            return
        self.stop()
        self._q.put(("quit", ""))
        t.join(timeout=2.0)
        self._thread = None

    def synthesize_to_wav(self, text: str, path: str) -> None:
        synthesize_to_wav(text, path, self._voice_name, self._rate)

    # ----- worker

    def _ensure_thread(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name="tandem-speech", daemon=True)
            self._thread.start()

    def _mark_done(self) -> None:
        with self._lock:
            self._speaking = False
            now = self._clock()
            for h in self._history:
                if h.done_t is None:
                    h.done_t = now

    def _run(self) -> None:
        try:
            engine = _open_engine(self._voice_name, self._rate)
        except Exception as e:
            self.error = f"{type(e).__name__}: {e}"
            log.error("speech unavailable: %s", self.error)
            self._mark_done()
            return
        active = False
        try:
            while True:
                try:
                    cmd, arg = self._q.get(timeout=_POLL_S)
                except queue.Empty:
                    cmd, arg = "", ""
                if cmd == "quit":
                    break
                try:
                    if cmd == "speak":
                        engine.speak(arg)
                        active = True
                    elif cmd == "stop":
                        engine.stop()
                        active = False
                    if active and engine.finished() and self._q.empty():
                        active = False
                        self._mark_done()
                except Exception:
                    log.exception("speech call failed")
                    active = False
                    self._mark_done()
        finally:
            engine.close()
