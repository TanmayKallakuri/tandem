"""VoiceSession: always-listening mic -> VAD -> Whisper -> callbacks, plus speech out + barge-in.

Threading: ``on_utterance``, ``on_speech_start`` and ``on_state`` are invoked from WORKER
threads (the VAD thread for speech_start/state, the STT thread for utterance/state). They
must be tiny and thread-safe; the app marshals with ``loop.call_soon_threadsafe``.
``start``/``stop``/``set_paused``/``speak``/``stop_speaking`` may be called from any thread.

States reported through ``on_state``: loading, listening, hearing, transcribing, speaking,
paused, off, error:<msg>.
"""

from __future__ import annotations

import contextlib
import inspect
import logging
import queue
import threading
import time
from collections.abc import Callable
from typing import Any, NamedTuple

import numpy as np

from tandem.names import MAC
from tandem.voice.config import VoiceConfig
from tandem.voice.intents import IntentKind, classify
from tandem.voice.stt import Transcriber
from tandem.voice.tts import Speaker, is_echo
from tandem.voice.vad import FRAME_SAMPLES, SAMPLE_RATE, Segmenter, make_webrtc_is_speech
from tandem.voice.wake import strip_wake

log = logging.getLogger("tandem.voice")

ECHO_WINDOW_S = 5.0
STRICT_TAIL_S = 0.3  # keep strict mode briefly after speech ends (room reverb)
STRICT_ENERGY_FLOOR = 600.0
MAX_UTTERANCE_AGE_S = 8.0  # older than this when its turn comes: not "just said"
MAX_DELIVERY_AGE_S = 15.0  # ...and once transcribed (a slow CPU needs a few seconds)
MAX_STT_FAILURES = 3  # this many transcriptions failing in a row turns voice off
EARLY_LOOK_MS = 1200  # this far into a sentence, look whether it starts "Hey Claude"
# A Mac only (see _watch_mic):
MIC_ANSWER_S = 60.0  # how long to wait for an answer to the microphone question
MIC_POLL_S = 1.0
MIC_SILENT_S = 4.0  # no blocks at all for this long: the stream is dead
MAX_MIC_REOPENS = 3  # in a row, without a block arriving
MIC_DENIED = ("tandem may not use the microphone. Allow it in System Settings > "
              "Privacy & Security > Microphone.")

_audio = threading.RLock()
_streams = 0  # open ones: PortAudio must not restart under them

StreamFactory = Callable[[int | None, Callable[[np.ndarray], None]], Any]


class _Captured(NamedTuple):
    audio: np.ndarray
    started_at: float  # clock() when the words began
    generation: int  # which start() captured it
    ended_at: float  # clock() when they finished
    number: int = 0  # counts sentences, to match an early look to its sentence


class _Early(NamedTuple):
    audio: np.ndarray
    number: int


def _takes_two(fn: Callable[..., None]) -> bool:
    try:
        inspect.signature(fn).bind("", 0.0)
    except (TypeError, ValueError):
        return False
    return True


def find_input_device(name: str) -> int | None:
    """Index of the first input device whose name contains ``name`` (case-insensitive)."""
    if MAC:
        _refresh_devices()
    if not name:
        return None
    import sounddevice as sd

    want = name.lower()
    for i, d in enumerate(sd.query_devices()):
        if d["max_input_channels"] > 0 and want in d["name"].lower():
            return i
    raise RuntimeError(f"no input device matching {name!r}")


def _default_stream_factory(device: int | None, on_frame: Callable[[np.ndarray], None]) -> Any:
    import sounddevice as sd

    def cb(indata: np.ndarray, frames: int, t: Any, status: Any) -> None:
        if status:
            log.debug("mic status: %s", status)
        on_frame(indata[:, 0].copy())

    def open_stream() -> Any:
        return sd.InputStream(
            samplerate=SAMPLE_RATE, channels=1, dtype="int16", blocksize=FRAME_SAMPLES,
            device=device, callback=cb,
        )  # fmt: skip

    return _CountedStream(open_stream) if MAC else open_stream()


class _CountedStream:
    def __init__(self, open_stream: Callable[[], Any]) -> None:
        global _streams
        with _audio:
            self._stream = open_stream()
            _streams += 1
        self._open = True

    def start(self) -> None:
        self._stream.start()

    def stop(self) -> None:
        self._stream.stop()

    def close(self) -> None:
        global _streams
        with _audio:
            if self._open:
                self._open = False
                _streams -= 1
                self._stream.close()


def _refresh_devices() -> None:
    """PortAudio lists devices, and the default, as they were when it started. Restart it,
    when no stream is open, so that headphones plugged in since then are found."""
    import sounddevice as sd

    with _audio:
        if _streams:
            return
        try:
            sd._terminate()
            sd._initialize()
        except Exception:
            log.warning("could not look for new audio devices", exc_info=True)


class VoiceSession:
    def __init__(
        self,
        cfg: VoiceConfig,
        *,
        on_utterance: Callable[..., None],  # (text) or (text, started_at)
        on_speech_start: Callable[[], None],
        on_state: Callable[[str], None],
        transcriber: Transcriber | Any = None,
        speaker: Speaker | Any = None,
        stream_factory: StreamFactory | None = None,
        device_resolver: Callable[[str], int | None] = find_input_device,
        is_speech: Callable[[bytes], bool] | None = None,
        clock: Callable[[], float] = time.monotonic,
        # "wake": the sentence being spoken starts "Hey Claude". "loading", "behind":
        # something said was (or will be) missed; "behind_wake": one that had that start.
        on_notice: Callable[[str], None] | None = None,
    ) -> None:
        self.cfg = cfg
        self._on_notice = on_notice
        self._number = 0  # of the sentence now being spoken, or last spoken
        self._looked = 0  # the last sentence that had its early look
        self._woken = 0  # the last one found to start with the wake phrase
        self._on_utterance = on_utterance
        self._pass_started_at = _takes_two(on_utterance)
        self._owns_speaker = speaker is None
        self._speech_t = 0.0
        self._generation = 0
        self._stt_failures = 0
        self._stt_broken = False
        self._ready_at: float | None = None  # when the speech model finished loading
        self._on_speech_start = on_speech_start
        self._on_state = on_state
        self._transcriber = transcriber
        self._speaker = speaker
        self._stream_factory = stream_factory or _default_stream_factory
        self._device_resolver = device_resolver
        self._is_speech = is_speech
        self._clock = clock
        self._seg: Segmenter | None = None
        self._frames: queue.Queue[np.ndarray | None] = queue.Queue(maxsize=400)  # ~12 s
        self._stt_q: queue.Queue[_Captured | _Early | None] = queue.Queue()
        self._stream: Any = None
        self._heard_at = 0.0  # time.monotonic() of the latest block from the microphone
        self._threads: list[threading.Thread] = []
        self._lock = threading.RLock()
        self._running = False
        self._paused = False
        self._in_speech = False
        self._pending = 0
        self._strict_until = 0.0
        self._state = "off"
        self._error: str | None = None

    # ----- lifecycle

    @property
    def state(self) -> str:
        return self._state

    @property
    def running(self) -> bool:
        return self._running

    def start(self) -> None:
        with self._lock:
            if self._running:
                return
            self._running = True
            self._error = None
            self._paused = False
            self._in_speech = False
            self._pending = 0
            self._generation += 1
        self._set_state("loading")
        if self._transcriber is not None and (
            self._stt_broken or getattr(self._transcriber, "error", None)
        ):
            self._transcriber = None  # it failed last time: toggling voice retries
            self._ready_at = None
        self._stt_broken = False
        self._stt_failures = 0
        try:
            self._seg = Segmenter(
                is_speech=self._is_speech or make_webrtc_is_speech(self.cfg.vad_aggressiveness),
                start_ms=self.cfg.start_ms,
                end_silence_ms=self.cfg.end_silence_ms,
                max_utterance_s=self.cfg.max_utterance_s,
                strict_energy_floor=STRICT_ENERGY_FLOOR,
            )
            if self._transcriber is None:
                self._transcriber = Transcriber(
                    self.cfg.whisper_model, self.cfg.whisper_device, self.cfg.whisper_compute,
                    hotwords=self.cfg.hotwords, vocabulary=self.cfg.vocabulary or None,
                )
            self._transcriber.start(self._on_stt_loaded)
            if MAC and self._owns_speaker:  # or the first "Listening." comes late
                self._ensure_speaker().prepare()
            # Under the lock, so a failure's stop() can't run halfway through this.
            with self._lock:
                if self._error or not self._running:
                    return
                self._threads = [
                    threading.Thread(target=self._vad_loop, args=(self._frames,),
                                     name="tandem-voice-vad", daemon=True),
                    threading.Thread(target=self._stt_loop, args=(self._stt_q,),
                                     name="tandem-voice-stt", daemon=True),
                ]
                for t in self._threads:
                    t.start()
                if MAC and self._stream_factory is _default_stream_factory:
                    threading.Thread(target=self._watch_mic, args=(self._generation,),
                                     name="tandem-voice-mic", daemon=True).start()
                else:
                    self._stream = self._open_chosen(fallback=False)
        except Exception as e:
            log.exception("voice start failed")
            self._fail(f"{type(e).__name__}: {e}")

    def _open_mic(self, device: int | None) -> Any:
        stream = self._stream_factory(device, self._on_frame)
        try:
            stream.start()
        except Exception:
            self._close_mic(stream)
            raise
        return stream

    def _open_chosen(self, *, fallback: bool) -> Any:
        """The chosen microphone, open. With ``fallback``, the default one if that fails."""
        try:
            return self._open_mic(self._device_resolver(self.cfg.mic_name))
        except Exception:
            if not (fallback and self.cfg.mic_name):
                raise
            log.warning("the chosen microphone is gone; using the default", exc_info=True)
            return self._open_mic(None)

    @staticmethod
    def _close_mic(stream: Any) -> None:
        if stream is None:
            return
        for fn in (stream.stop, stream.close):
            try:
                fn()
            except Exception:  # a device that has gone may complain
                log.debug("stream shutdown error", exc_info=True)

    def _watch_mic(self, generation: int) -> None:
        """A Mac: ask for the microphone without holding up the app, open it, and open it
        again when the default changes or the stream goes dead (headphones, sleep), which
        PortAudio doesn't report. Opening can take seconds, so never under the lock: the
        main thread takes it too."""
        from tandem.mac.speech import default_input_id, microphone_allowed

        def over() -> bool:
            return not self._running or generation != self._generation

        if not microphone_allowed(MIC_ANSWER_S, over):
            if not over():
                self._fail(MIC_DENIED)
            return
        default, opened_at, tries = 0, 0.0, 0
        worked = False  # a stream has sent sound: only then may another microphone stand in
        while True:
            with self._lock:
                if over():
                    return
                if self._stream is not None and self._heard_at > opened_at:
                    worked, tries = True, 0
                silent = time.monotonic() - max(self._heard_at, opened_at) > MIC_SILENT_S
                moved = not self.cfg.mic_name and default_input_id() != default
                reopen = self._stream is None or silent or moved
                if reopen:
                    old, self._stream = self._stream, None
            if reopen:
                self._close_mic(old)
                stream = None
                tries += 1
                try:
                    if tries > MAX_MIC_REOPENS:
                        raise RuntimeError("the microphone stopped sending sound")
                    stream = self._open_chosen(fallback=worked)
                except Exception as e:
                    log.warning("could not open the microphone", exc_info=True)
                    if tries >= MAX_MIC_REOPENS:
                        if not over():
                            self._fail(f"{type(e).__name__}: {e}")
                        return
                default, opened_at = default_input_id(), time.monotonic()
                with self._lock:
                    if not over():
                        self._stream, stream = stream, None
                self._close_mic(stream)  # voice was turned off meanwhile
            time.sleep(MIC_POLL_S)

    def stop(self, *, wait: bool = True) -> None:
        """Stop listening. With ``wait=False`` the slow part (closing the mic, joining the
        workers, shutting the speaker down) happens on a helper thread."""
        with self._lock:
            if not self._running and not self._threads and self._stream is None:
                return
            self._running = False
            # Detach everything, so a start() during the teardown gets its own.
            stream, self._stream = self._stream, None
            threads, self._threads = self._threads, []
            frames, self._frames = self._frames, queue.Queue(maxsize=400)
            stt_q, self._stt_q = self._stt_q, queue.Queue()
            speaker = self._speaker
            if self._owns_speaker:
                self._speaker = None

        def teardown() -> None:
            self._close_mic(stream)
            self._drain(frames)
            self._drain(stt_q)
            frames.put(None)
            stt_q.put(None)
            for t in threads:
                if t is not threading.current_thread() and t.ident is not None:
                    t.join(timeout=3.0)
            if speaker is not None:
                speaker.shutdown()

        if wait:
            teardown()
        else:
            threading.Thread(target=teardown, name="tandem-voice-teardown", daemon=True).start()
        if not self._error:  # keep an "error:..." state visible after the auto-stop
            self._set_state("off")

    def set_paused(self, paused: bool) -> None:
        with self._lock:
            self._paused = paused
            if paused:
                self._in_speech = False
                if self._seg is not None:
                    self._seg.reset()
        self._refresh_state()

    # ----- speaking

    def speak(self, text: str) -> None:
        # What gets spoken is the app's policy (voice.speak_replies: only the wake
        # acknowledgement by default); the session speaks whatever it is handed.
        if not text.strip():
            return
        self._ensure_speaker().speak(text)
        self._refresh_state()

    def stop_speaking(self) -> None:
        if self._speaker is not None:
            self._speaker.stop()
        self._refresh_state()

    @property
    def is_speaking(self) -> bool:
        return bool(self._speaker is not None and self._speaker.is_speaking)

    def _ensure_speaker(self) -> Any:
        if self._speaker is None:
            self._speaker = Speaker(self.cfg.voice_name, self.cfg.rate)
        return self._speaker

    # ----- internals

    def _on_frame(self, frame: np.ndarray) -> None:  # audio callback thread: keep tiny
        self._heard_at = time.monotonic()
        with contextlib.suppress(queue.Full):  # stalled VAD: dropping beats blocking the driver
            self._frames.put_nowait(frame)

    @staticmethod
    def _drain(q: queue.Queue[Any]) -> None:
        try:
            while True:
                q.get_nowait()
        except queue.Empty:
            pass

    def _vad_loop(self, frames: queue.Queue[np.ndarray | None]) -> None:
        while True:
            frame = frames.get()
            if frame is None or not self._running or frames is not self._frames:
                return
            try:
                self._process_frame(frame)
            except Exception:
                log.exception("vad frame failed")

    def _process_frame(self, frame: np.ndarray) -> None:
        seg = self._seg
        if seg is None or self._paused:
            return
        now = self._clock()
        if self.is_speaking:
            self._strict_until = now + STRICT_TAIL_S
        seg.strict = self.cfg.echo_guard and now < self._strict_until
        for ev in seg.feed(frame):
            if ev.kind == "speech_start":
                if self.is_speaking:  # barge-in
                    self._speaker.stop()  # type: ignore[union-attr]
                with self._lock:
                    self._in_speech = True
                # the event fires only once start_ms of speech has been heard
                self._speech_t = now - self.cfg.start_ms / 1000.0
                self._number += 1
                self._refresh_state()
                if getattr(self._transcriber, "ready", True):
                    self._safe(self._on_speech_start)
                else:  # these words will be dropped: nobody is listening yet
                    self._notice("loading")
            elif ev.kind == "utterance" and ev.audio is not None:
                with self._lock:
                    self._in_speech = False
                    self._pending += 1
                self._stt_q.put(
                    _Captured(ev.audio, self._speech_t, self._generation, now, self._number))
        self._look_early()
        self._refresh_state()

    def _on_cpu(self) -> bool:
        return getattr(self._transcriber, "device", None) == "cpu"

    def _look_early(self) -> None:
        """Queue one look at the start of the sentence being spoken, if the model is idle."""
        if (
            self._seg is None
            or self._looked == self._number
            or self._pending
            or self.is_speaking
            or not self._on_cpu()
            or not getattr(self._transcriber, "ready", False)
        ):
            return
        audio = self._seg.so_far(EARLY_LOOK_MS)
        if audio is not None:
            self._looked = self._number
            self._stt_q.put(_Early(audio, self._number))

    def _handle_early(self, item: _Early) -> None:
        # Over already, or another sentence waiting: the real transcription comes first.
        if self._pending or not self._in_speech or item.number != self._number or self._paused:
            return
        try:
            text = self._transcriber.peek(item.audio)
        except Exception:
            log.debug("early look failed", exc_info=True)
            return
        if strip_wake(text)[0]:  # only shows it was heard: the whole sentence decides
            self._woken = item.number
            self._notice("wake")

    def _notice(self, kind: str) -> None:
        if self._on_notice is not None:
            self._safe(self._on_notice, kind)

    def _missed(self, why: str, *, woken: bool = False) -> None:
        log.info("missed something said: %s", why)
        if self._on_cpu():
            self._notice("behind_wake" if woken else "behind")

    def _stt_loop(self, stt_q: queue.Queue[_Captured | _Early | None]) -> None:
        # stt_q is this start()'s own queue: once it is replaced, this worker is done.
        # Always in the order they were said: a "stop" that overtook the request before it
        # would find nothing to stop, and the request would start after it.
        while True:
            item = stt_q.get()
            if item is None or not self._running or stt_q is not self._stt_q:
                return
            if isinstance(item, _Early):
                self._handle_early(item)
                continue
            try:
                self._handle_utterance(item)
                self._stt_failures = 0
            except Exception as e:
                log.exception("transcription failed")
                if stt_q is not self._stt_q:
                    return
                self._stt_failures += 1
                error = getattr(self._transcriber, "error", None)
                if error or self._stt_failures >= MAX_STT_FAILURES:
                    self._stt_broken = True
                    self._fail(f"whisper: {error or f'{type(e).__name__}: {e}'}")
            finally:
                if stt_q is self._stt_q:
                    with self._lock:
                        self._pending = max(0, self._pending - 1)
                    self._refresh_state()

    def _handle_utterance(self, item: _Captured | np.ndarray) -> None:
        if not isinstance(item, _Captured):
            now = self._clock()
            item = _Captured(item, now, self._generation, now)
        self._refresh_state()
        # Anything said during warm-up, or left waiting, would act as if said just now.
        # (Age counts from the end, so a long sentence isn't stale for being long.)
        if not getattr(self._transcriber, "ready", True) or (
            self._ready_at is not None and item.started_at < self._ready_at
        ):
            log.info("missed something said: the speech model was still loading")
            self._notice("loading")
            return
        # One already seen to start "Hey Claude" keeps the longer limit below.
        woken = bool(item.number) and item.number == self._woken
        if not woken and self._clock() - item.ended_at > MAX_UTTERANCE_AGE_S:
            self._missed("it waited too long")
            return
        text = self._transcriber.transcribe(item.audio)
        if not text or item.generation != self._generation:
            return
        kind = classify(strip_wake(text)[1] or text).kind
        halts = kind in (IntentKind.STOP, IntentKind.PAUSE)
        ends = halts or kind in (IntentKind.DECLINE, IntentKind.MUTE)  # never too late to end
        if not ends and self._clock() - item.ended_at > MAX_DELIVERY_AGE_S:
            self._missed("transcribing took too long", woken=woken)
            return
        speaker = self._speaker
        # Echo window counts back from when the words were captured, however long
        # transcription took.
        window = ECHO_WINDOW_S + max(0.0, self._clock() - item.started_at)
        if (
            self.cfg.echo_guard
            and not halts  # a real "stop" must never be mistaken for our own voice
            and speaker is not None
            and is_echo(text, speaker.recent_text(window))
        ):
            log.info("dropped an echo of tandem's own speech (%d chars)", len(text))
            return
        if self._paused or not self._running:
            return
        if self._pass_started_at:
            self._safe(self._on_utterance, text, item.started_at)
        else:
            self._safe(self._on_utterance, text)

    def _on_stt_loaded(self, error: str | None) -> None:
        if error:
            self._fail(f"whisper: {error}")
        else:
            self._ready_at = self._clock()
            self._refresh_state()

    def _fail(self, msg: str) -> None:
        self._error = msg
        self._set_state(f"error:{msg}")
        threading.Thread(target=self.stop, name="tandem-voice-fail", daemon=True).start()

    def _compute_state(self) -> str:
        if not self._running:
            return "off"
        if self._paused:
            return "paused"
        if self._in_speech:
            return "hearing"
        if self._pending > 0:
            return "transcribing"
        if self.is_speaking:
            return "speaking"
        if self._transcriber is not None and not self._transcriber.ready:
            return "loading"
        return "listening"

    def _refresh_state(self) -> None:
        if self._error:
            return
        self._set_state(self._compute_state())

    def _set_state(self, state: str) -> None:
        with self._lock:
            if state == self._state:
                return
            self._state = state
        self._safe(self._on_state, state)

    @staticmethod
    def _safe(fn: Callable[..., None], *args: object) -> None:
        try:
            fn(*args)
        except Exception:
            log.exception("voice callback failed")
