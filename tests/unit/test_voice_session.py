import threading
import time

import numpy as np
import pytest

from tandem.voice.config import VoiceConfig
from tandem.voice.session import (
    MAX_DELIVERY_AGE_S,
    MAX_UTTERANCE_AGE_S,
    VoiceSession,
    _Captured,
)
from tandem.voice.tts import Speaker, is_echo
from tandem.voice.vad import FRAME_SAMPLES


def frame(amp):
    return np.full(FRAME_SAMPLES, amp, dtype=np.int16)


def is_speech(b):
    return bool(np.abs(np.frombuffer(b, dtype=np.int16)).max() > 0)


class FakeTranscriber:
    def __init__(self, texts=()):
        self.texts = list(texts)
        self.ready = True
        self.calls = 0

    def start(self, on_done=None):
        if on_done:
            on_done(None)

    def transcribe(self, audio):
        self.calls += 1
        return self.texts.pop(0) if self.texts else ""


class FakeSpeaker:
    def __init__(self):
        self.is_speaking = False
        self.said = []
        self.stops = 0
        self.recent = ""

    def speak(self, text):
        self.said.append(text)
        self.is_speaking = True
        self.recent = text

    def stop(self):
        self.stops += 1
        self.is_speaking = False

    def recent_text(self, window_s=5.0):
        return self.recent

    def shutdown(self):
        self.is_speaking = False


class Harness:
    def __init__(self, texts=(), cfg=None, speaker=None):
        self.utts, self.starts, self.states = [], [], []
        self.now = 0.0
        self.speaker = speaker or FakeSpeaker()
        self.stt = FakeTranscriber(texts)
        self.s = VoiceSession(
            cfg or VoiceConfig(enabled=True),
            on_utterance=self.utts.append,
            on_speech_start=lambda: self.starts.append(1),
            on_state=self.states.append,
            transcriber=self.stt,
            speaker=self.speaker,
            stream_factory=lambda dev, cb: FakeStream(),
            device_resolver=lambda name: None,
            is_speech=is_speech,
            clock=lambda: self.now,
        )

    def say(self, amp=3000, frames=12, silence=25):
        """Run speech then silence synchronously through the VAD path; return audio events."""
        for _ in range(frames):
            self.s._process_frame(frame(amp))
        for _ in range(silence):
            self.s._process_frame(frame(0))

    def drain_stt(self):
        while not self.s._stt_q.empty():
            audio = self.s._stt_q.get_nowait()
            self.s._handle_utterance(audio)
            self.s._pending -= 1
        self.s._refresh_state()


class FakeStream:
    def __init__(self):
        self.started = self.stopped = self.closed = False

    def start(self):
        self.started = True

    def stop(self):
        self.stopped = True

    def close(self):
        self.closed = True


def test_state_machine_and_utterance_flow():
    h = Harness(["open the calculator"])
    h.s._running = True
    from tandem.voice.vad import Segmenter

    h.s._seg = Segmenter(is_speech=is_speech)
    h.s._refresh_state()
    assert h.s.state == "listening"
    for _ in range(6):
        h.s._process_frame(frame(3000))
    assert h.s.state == "hearing" and h.starts == [1]
    for _ in range(25):
        h.s._process_frame(frame(0))
    assert h.s.state == "transcribing"
    h.drain_stt()
    assert h.utts == ["open the calculator"]
    assert h.s.state == "listening"
    assert h.states[-3:] == ["hearing", "transcribing", "listening"]


def test_barge_in_stops_speaker_and_fires_speech_start():
    h = Harness()
    h.s._running = True
    from tandem.voice.vad import Segmenter

    h.s._seg = Segmenter(is_speech=is_speech)
    h.s.speak("Opening the calculator now")
    assert h.s.state == "speaking"
    # strict mode: needs 2x start_ms (10 frames) and energy above floor
    for _ in range(9):
        h.s._process_frame(frame(3000))
    assert h.speaker.stops == 0 and h.starts == []
    h.s._process_frame(frame(3000))
    assert h.speaker.stops == 1
    assert h.starts == [1]
    assert not h.speaker.is_speaking
    assert h.s.state == "hearing"


def test_quiet_echo_does_not_barge_in():
    h = Harness()
    h.s._running = True
    from tandem.voice.vad import Segmenter

    h.s._seg = Segmenter(is_speech=is_speech)
    h.s.speak("Hello there")
    for _ in range(100):
        h.s._process_frame(frame(200))  # below the strict RMS floor
    assert h.speaker.stops == 0 and h.starts == []


def test_echo_transcript_dropped_but_short_command_kept():
    h = Harness(["I am opening the calculator for you now", "stop"])
    h.s._running = True
    h.speaker.recent = "I am opening the calculator for you now"
    h.s._handle_utterance(np.zeros(16000, dtype=np.float32))
    assert h.utts == []
    h.s._handle_utterance(np.zeros(16000, dtype=np.float32))
    assert h.utts == ["stop"]


def test_echo_guard_off_keeps_echo():
    h = Harness(["I am opening the calculator for you now"], cfg=VoiceConfig(echo_guard=False))
    h.s._running = True
    h.speaker.recent = "I am opening the calculator for you now"
    h.s._handle_utterance(np.zeros(16000, dtype=np.float32))
    assert len(h.utts) == 1


def test_paused_ignores_audio_and_drops_late_transcripts():
    h = Harness(["hello world"])
    h.s._running = True
    from tandem.voice.vad import Segmenter

    h.s._seg = Segmenter(is_speech=is_speech)
    h.s.set_paused(True)
    assert h.s.state == "paused"
    h.say()
    assert h.starts == [] and h.s._stt_q.empty()
    h.s._handle_utterance(np.zeros(16000, dtype=np.float32))
    assert h.utts == []
    h.s.set_paused(False)
    assert h.s.state == "listening"


def test_speak_ignores_empty_and_leaves_policy_to_the_app():
    # speak_replies is the app's policy (only "Yes?" by default); the session speaks
    # whatever it is handed
    h = Harness(cfg=VoiceConfig(speak_replies=False))
    h.s.speak("hello")
    assert h.speaker.said == ["hello"]
    h2 = Harness()
    h2.s.speak("   ")
    assert h2.speaker.said == []
    h2.s.speak("hi")
    h2.s.stop_speaking()
    assert h2.speaker.said == ["hi"] and h2.speaker.stops == 1


def test_callback_exception_does_not_break_session():
    h = Harness(["a b c"])
    h.s._on_utterance = lambda t: 1 / 0
    h.s._running = True
    h.s._handle_utterance(np.zeros(16000, dtype=np.float32))  # must not raise


def test_threaded_start_stop_idempotent_and_releases_mic():
    streams = []

    def factory(dev, cb):
        st = FakeStream()
        st.cb = cb
        streams.append(st)
        return st

    h = Harness(["hello tandem"])
    h.s._stream_factory = factory
    h.s.start()
    h.s.start()  # idempotent
    assert len(streams) == 1 and streams[0].started
    h.now = 100.0
    for _ in range(12):
        streams[0].cb(frame(3000))
    for _ in range(25):
        streams[0].cb(frame(0))
    deadline = time.time() + 3
    while not h.utts and time.time() < deadline:
        time.sleep(0.01)
    assert h.utts == ["hello tandem"]
    h.s.stop()
    h.s.stop()  # idempotent
    assert streams[0].stopped and streams[0].closed
    assert h.s.state == "off"
    assert not any(t.is_alive() for t in threading.enumerate() if t.name.startswith("tandem-voice"))


def test_stream_open_failure_reports_error_state():
    h = Harness()

    def bad(dev, cb):
        raise OSError("no mic")

    h.s._stream_factory = bad
    h.s.start()
    deadline = time.time() + 2
    while h.s.running and time.time() < deadline:
        time.sleep(0.01)
    assert h.states[-1].startswith("error:") and "no mic" in h.states[-1]


def test_stt_load_error_reported():
    h = Harness()
    h.stt.start = lambda on_done=None: on_done("boom")
    h.s.start()
    assert any(s.startswith("error:whisper: boom") or "whisper: boom" in s for s in h.states)
    h.s.stop()


# ---- echo matching (pure)


def test_is_echo_thresholds():
    said = "Opening the calculator and adding two numbers"
    assert is_echo("opening the calculator and adding two numbers", said)
    assert is_echo("Opening the calculator and adding", said)
    assert not is_echo("open the browser and search for cats", said)
    assert not is_echo("stop", said)  # too short to be treated as echo
    assert not is_echo("opening the calculator", "")
    # 3 of 4 words overlap = 0.75 >= 0.7 ; 2 of 4 = 0.5
    assert is_echo("opening the calculator please", said) is True
    assert is_echo("opening the weather please", said) is False


def test_speaker_recent_text_window():
    clock = {"t": 0.0}
    sp = Speaker(clock=lambda: clock["t"])
    # bypass COM thread: exercise history bookkeeping only
    sp._thread = threading.Thread()  # truthy, never started; stop() only enqueues
    sp._ensure_thread = lambda: None  # type: ignore[method-assign]
    sp.speak("first thing")
    assert sp.is_speaking
    assert "first thing" in sp.recent_text(5)
    clock["t"] = 10.0
    assert "first thing" in sp.recent_text(5)  # still being spoken -> kept
    sp.stop()
    assert not sp.is_speaking
    assert "first thing" in sp.recent_text(5)  # just finished
    clock["t"] = 16.0
    assert sp.recent_text(5) == ""


def test_short_echo_of_own_greeting_is_dropped_but_user_stop_is_not():
    said = "Voice is on. Tell me what you'd like done."
    assert is_echo("Voice is on.", said)
    assert is_echo("like done", said)  # a short contiguous run of what tandem said
    assert not is_echo("stop", said)  # tandem never says control words
    assert not is_echo("on voice", said)  # not contiguous


def test_utterance_carries_the_time_speech_started():
    got = []
    h = Harness(["hello there"])
    h.s = VoiceSession(
        VoiceConfig(enabled=True),
        on_utterance=lambda text, started_at: got.append((text, started_at)),
        on_speech_start=lambda: None, on_state=lambda s: None,
        transcriber=h.stt, speaker=h.speaker, is_speech=is_speech, clock=lambda: h.now,
    )
    from tandem.voice.vad import Segmenter

    h.s._running = True
    h.s._seg = Segmenter(is_speech=is_speech)
    h.now = 50.0
    for _ in range(6):
        h.s._process_frame(frame(3000))
    h.now = 58.0
    for _ in range(25):
        h.s._process_frame(frame(0))
    h.drain_stt()
    assert got == [("hello there", 50.0 - h.s.cfg.start_ms / 1000)]


def test_echo_window_counts_from_capture_not_transcription_end():
    h = Harness(["I am opening the calculator for you now"])
    h.s._running = True
    windows = []
    h.speaker.recent_text = lambda window_s=5.0: windows.append(window_s) or ""
    from tandem.voice.session import ECHO_WINDOW_S, _Captured

    h.now = 30.0
    h.s._handle_utterance(_Captured(np.zeros(16000, dtype=np.float32), 20.0, h.s._generation, 29.0))
    assert windows == [ECHO_WINDOW_S + 10.0]


def test_stop_without_wait_does_not_block_the_caller():
    release, done = threading.Event(), threading.Event()
    h = Harness()

    def slow_shutdown():
        release.wait(3)
        done.set()

    h.speaker.shutdown = slow_shutdown
    h.s.start()
    t0 = time.time()
    h.s.stop(wait=False)
    assert time.time() - t0 < 1 and not done.is_set()
    assert h.s.state == "off" and not h.s.running
    release.set()
    assert done.wait(3)


def _wait(cond):
    deadline = time.time() + 3
    while not cond() and time.time() < deadline:
        time.sleep(0.01)
    assert cond()


def test_restart_after_load_failure_builds_a_new_transcriber(monkeypatch):
    from tandem.voice import session as session_mod

    h = Harness()
    def fail(on_done=None):
        h.stt.error = "boom"
        on_done("boom")

    h.stt.start = fail
    h.s.start()
    _wait(lambda: not h.s.running)
    fresh = FakeTranscriber()
    monkeypatch.setattr(session_mod, "Transcriber", lambda *a, **k: fresh)
    h.s.start()
    assert h.s._transcriber is fresh and h.s.state == "listening"
    h.s.stop()


def test_persistent_transcription_failure_reports_error():
    h = Harness()

    def broken(audio):
        raise RuntimeError("cuda died")

    h.stt.transcribe = broken
    h.s.start()
    for _ in range(3):
        h.s._stt_q.put(np.zeros(16000, dtype=np.float32))
    _wait(lambda: not h.s.running)
    assert h.s.state.startswith("error:whisper") and "cuda died" in h.s.state


@pytest.mark.parametrize("heard", ["Stop.", "Hold on."])
def test_echo_filter_never_drops_stop_or_pause(heard):
    h = Harness([heard])
    h.s._running = True
    h.speaker.recent = "I will stop and hold on until the page loads"
    h.s._handle_utterance(np.zeros(16000, dtype=np.float32))
    assert h.utts == [heard]


def test_restart_leaves_one_worker_and_drops_old_speech():
    gate, entered = threading.Event(), threading.Event()
    h = Harness()

    def slow(audio):
        entered.set()
        gate.wait(3)
        return "said before off"

    h.stt.transcribe = slow
    h.s.start()
    old = h.s._threads[1]
    h.s._stt_q.put(np.zeros(16000, dtype=np.float32))
    assert entered.wait(2)
    h.s.stop(wait=False)
    h.s.start()
    gate.set()
    old.join(3)
    assert not old.is_alive() and h.utts == []
    h.s.stop()


def test_load_failure_before_the_threads_start_is_safe():
    h = Harness()
    h.stt.start = lambda on_done=None: on_done("boom")
    opened = []
    h.s._stream_factory = lambda *a: opened.append(a)
    h.s.start()
    assert h.s._threads == [] and opened == []
    h.s.stop()


def test_speaker_without_sapi_never_stays_speaking():
    sp = Speaker()
    sp._thread = threading.Thread()
    sp.error = "OSError: no SAPI"
    sp.speak("hello")
    assert not sp.is_speaking


@pytest.mark.parametrize(("started", "ended", "now", "kept"), [
    (9.0, 11.0, 12.0, False),   # began before the model was ready
    (10.5, 11.0, 12.0, True),
    (11.0, 12.0, 30.0, False),  # waited too long for its turn
    (12.0, 29.0, 31.0, True),   # a long sentence that has only just ended
    (28.0, 29.0, 31.0, True),
])
def test_late_or_warm_up_speech_is_dropped(started, ended, now, kept):
    from tandem.voice.session import _Captured

    h = Harness(["open notepad"])
    h.s._running = True
    h.now = 10.0
    h.s._on_stt_loaded(None)
    h.now = now
    h.s._handle_utterance(
        _Captured(np.zeros(16000, dtype=np.float32), started, h.s._generation, ended))
    assert (h.utts == ["open notepad"]) is kept


@pytest.mark.parametrize(("text", "kept"), [
    ("open notepad", False), ("yes", False), ("stop", True), ("hold on", True),
    ("Hey Cloud, stop.", True), ("cancel", True), ("never mind", True), ("stop listening", True),
])
def test_words_that_took_ages_to_transcribe_are_dropped_unless_they_stop(text, kept):
    """The graphics card failed and the model was rebuilt halfway through, say."""
    from tandem.voice.session import _Captured

    h = Harness()
    h.s._running = True
    h.now = 100.0

    def slow(audio):
        h.now += 90.0
        return text

    h.stt.transcribe = slow
    h.s._handle_utterance(
        _Captured(np.zeros(16000, dtype=np.float32), 98.0, h.s._generation, 99.0))
    assert (h.utts == [text]) is kept


def test_speech_while_loading_is_dropped_without_waiting_for_the_model():
    h = Harness(["open notepad"])
    h.s._running = True
    h.stt.ready = False
    h.s._handle_utterance(np.zeros(16000, dtype=np.float32))
    assert h.utts == [] and h.stt.calls == 0


class EarlyTranscriber(FakeTranscriber):
    device = "cpu"

    def __init__(self, texts=(), early=""):
        super().__init__(texts)
        self.early, self.looks = early, 0

    def peek(self, audio):
        self.looks += 1
        return self.early


def cpu_harness(early="", texts=()):
    from tandem.voice.vad import Segmenter

    h = Harness()
    h.notices = []
    h.stt = EarlyTranscriber(texts, early)
    h.s._transcriber = h.stt
    h.s._on_notice = h.notices.append
    h.s._running = True
    h.s._seg = Segmenter(is_speech=is_speech)
    return h


def speak_frames(h, n):
    for _ in range(n):
        h.s._process_frame(frame(3000))


@pytest.mark.parametrize(("early", "notices"), [("Hey Claude, open", ["wake"]),
                                                ("and then we sanded it", [])])
def test_one_early_look_while_still_speaking_and_it_never_delivers(early, notices):
    h = cpu_harness(early)
    speak_frames(h, 60)
    assert h.s._stt_q.qsize() == 1
    h.s._handle_early(h.s._stt_q.get_nowait())
    speak_frames(h, 60)
    assert h.s._stt_q.empty() and h.stt.looks == 1
    assert h.notices == notices and h.utts == []


def test_early_look_is_skipped_once_the_sentence_is_over():
    h = cpu_harness("Hey Claude")
    speak_frames(h, 60)
    early = h.s._stt_q.get_nowait()
    for _ in range(25):
        h.s._process_frame(frame(0))
    h.s._handle_early(early)
    assert h.stt.looks == 0 and h.notices == []


def test_no_early_look_on_a_gpu():
    h = cpu_harness("Hey Claude")
    h.stt.device = "cuda"
    speak_frames(h, 80)
    assert h.s._stt_q.empty()


def test_a_sentence_seen_to_be_for_claude_is_not_dropped_as_old():
    h = cpu_harness("Hey Claude, open", ["Hey Claude, open Notepad."])
    speak_frames(h, 60)
    h.s._handle_early(h.s._stt_q.get_nowait())
    for _ in range(25):
        h.s._process_frame(frame(0))
    h.now += MAX_UTTERANCE_AGE_S + 1
    h.drain_stt()
    assert h.utts == ["Hey Claude, open Notepad."]


def test_dropped_speech_says_so():
    h = cpu_harness(texts=["open notepad"])
    h.now = MAX_UTTERANCE_AGE_S + 1
    h.s._handle_utterance(_Captured(np.zeros(16000, dtype=np.float32), 0.0, 0, 0.0, 1))
    assert h.utts == [] and h.notices == ["behind"]
    h.stt.ready = False
    speak_frames(h, 10)
    assert h.notices[-1] == "loading"


def test_losing_a_sentence_seen_to_be_for_claude_says_so_as_such():
    h = cpu_harness(texts=["open notepad"])
    h.s._woken = 3
    h.now = MAX_DELIVERY_AGE_S + 1
    h.s._handle_utterance(_Captured(np.zeros(16000, dtype=np.float32), 0.0, 0, 0.0, 3))
    assert h.utts == [] and h.notices == ["behind_wake"]


def test_what_was_said_first_is_handled_first():
    """A "stop" that overtook the request before it would stop nothing."""
    h = cpu_harness(texts=["open notepad and write a long letter", "stop", "never mind"])
    for number, seconds in ((1, 6.0), (2, 1.0), (3, 1.0)):
        audio = np.zeros(int(seconds * 16000), dtype=np.float32)
        h.s._stt_q.put(_Captured(audio, 0.0, 0, 0.0, number))
    h.s._stt_q.put(None)
    h.s._stt_loop(h.s._stt_q)
    assert h.utts == ["open notepad and write a long letter", "stop", "never mind"]


def test_while_loading_the_pill_does_not_say_it_listens():
    h = cpu_harness()
    starts = []
    h.s._on_speech_start = lambda: starts.append(1)
    h.stt.ready = False
    speak_frames(h, 10)
    assert h.notices == ["loading"] and starts == []
