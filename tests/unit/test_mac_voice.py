"""Voice on a Mac, with stand-ins for `say`, the permission and the audio devices."""

import io
import sys
import threading
import time
from types import SimpleNamespace

import numpy as np
import pytest

from tandem.voice import meter, session, stt, tts
from tandem.voice.config import VoiceConfig
from tandem.voice.vad import FRAME_SAMPLES

from .mac_fakes import load

LISTING = """\
Albert              en_US    # Hello! My name is Albert.
Ava (Premium)       en_US    # Hello! My name is Ava.
Daniel (Enhanced)   en_GB    # Hello! My name is Daniel.
Eddy (English (US)) en_US    # Hello! My name is Eddy.
Anna (Premium)      de_DE    # Hallo!
Bad News            en_US    # Hello! My name is Bad News.
"""


class Process:
    def __init__(self, command, **_):
        self.command = command
        self.stdin = io.BytesIO()
        self.stdin.close = lambda: None
        self.code = None

    def poll(self):
        return self.code

    def terminate(self):
        self.code = -15

    kill = terminate

    def wait(self, timeout=None):
        return self.code


@pytest.fixture
def mac(monkeypatch):
    """(tandem.mac.speech, what it sees of the machine)"""
    state = SimpleNamespace(status=3, granted=True, asked=0, started=[])
    speech = load(
        monkeypatch, "speech",
        Foundation=SimpleNamespace(
            NSLocale=SimpleNamespace(preferredLanguages=lambda: ["en-GB"])),
    )

    def ask(permission):
        state.asked += 1

    monkeypatch.setitem(sys.modules, "tandem.mac.avf", SimpleNamespace(
        NOT_ASKED=0, microphone=lambda: state.status))
    monkeypatch.setitem(sys.modules, "tandem.mac.permissions", SimpleNamespace(
        Permission=SimpleNamespace(MICROPHONE="microphone"),
        granted=lambda p: state.granted, ask=ask))

    def popen(command, **kw):
        state.started.append(Process(command, **kw))
        return state.started[-1]

    monkeypatch.setattr(speech.subprocess, "Popen", popen)
    monkeypatch.setattr(speech.subprocess, "run", lambda *a, **kw: SimpleNamespace(
        stdout=LISTING.encode()))
    monkeypatch.setattr(speech.os.path, "exists", lambda p: True)
    monkeypatch.setattr(speech.time, "sleep", lambda s: None)
    return speech, state


def wait_for(condition):
    end = time.monotonic() + 3
    while not condition():
        assert time.monotonic() < end, "timed out"
        time.sleep(0.005)


def test_voice_list_keeps_names_with_spaces_and_brackets(mac):
    names = [v.name for v in mac[0].parse_voices(LISTING)]
    assert names[3:] == ["Eddy (English (US))", "Anna (Premium)", "Bad News"]


@pytest.mark.parametrize(("wanted", "language", "chosen"), [
    ("", "en-GB", "Ava (Premium)"),  # premium beats a closer enhanced one
    ("", "de-DE", "Anna (Premium)"),
    ("", "fr-FR", ""),  # nothing better installed: the one from System Settings
    ("daniel", "en-US", "Daniel (Enhanced)"),
    ("Zira", "en-US", ""),
])
def test_choose_voice(mac, wanted, language, chosen):
    speech = mac[0]
    assert speech.choose_voice(speech.parse_voices(LISTING), wanted, language) == chosen


def test_engine_speaks_one_after_another_and_stops_at_once(mac):
    speech, state = mac
    engine = speech.SayEngine("", 10)
    engine.speak("-v [[rate 1]] [[[slnc 9]] one")
    engine.speak("two")
    assert len(state.started) == 1 and not engine.finished()
    first = state.started[0]
    assert first.command == [speech.SAY, "-v", "Ava (Premium)", "-r", "540", "-f", "-"]
    assert first.stdin.getvalue() == b"-v [ [rate 1]] [ [ [slnc 9]] one"  # no instruction
    first.code = 0
    assert not engine.finished() and len(state.started) == 2
    engine.stop()
    assert state.started[1].code == -15 and engine.finished()


def test_voice_is_chosen_and_warmed_up_before_the_first_word(mac, monkeypatch):
    calls = []
    monkeypatch.setattr(mac[0].subprocess, "run", lambda command, **kw: calls.append(command)
                        or SimpleNamespace(stdout=LISTING.encode()))
    monkeypatch.setattr(tts, "MAC", True)
    speaker = tts.Speaker()
    speaker.prepare()
    wait_for(lambda: len(calls) == 2)
    assert calls[1][:3] == [mac[0].SAY, "-v", "Ava (Premium)"] and "-o" in calls[1]
    assert not speaker.is_speaking and not mac[1].started  # nothing is heard
    speaker.speak("Listening.")
    wait_for(lambda: mac[1].started)
    assert len(calls) == 2  # the voices are not listed again
    speaker.shutdown()


def test_voice_prepares_speech_when_it_starts(listening, monkeypatch):
    prepared = []
    monkeypatch.setattr(session, "Speaker", lambda *a: SimpleNamespace(
        prepare=lambda: prepared.append(1), is_speaking=False, stop=lambda: None,
        shutdown=lambda: None))
    s = session.VoiceSession(
        VoiceConfig(), on_utterance=lambda t: None, on_speech_start=lambda: None,
        on_state=lambda state: None, transcriber=Idle(), is_speech=lambda b: False)
    s.start()
    s.stop()
    assert prepared == [1]


def test_speaker_uses_say_on_a_mac(mac, monkeypatch):
    state = mac[1]
    monkeypatch.setattr(tts, "MAC", True)
    speaker = tts.Speaker()
    speaker.speak("Listening.")
    wait_for(lambda: state.started)
    assert speaker.is_speaking
    state.started[0].code = 0
    wait_for(lambda: not speaker.is_speaking)
    speaker.speak("again")
    wait_for(lambda: len(state.started) == 2)
    speaker.stop()
    wait_for(lambda: state.started[1].code == -15)
    assert not speaker.is_speaking
    speaker.shutdown()


def test_speaker_without_say_never_claims_to_speak(mac, monkeypatch):
    monkeypatch.setattr(mac[0].os.path, "exists", lambda p: False)
    monkeypatch.setattr(tts, "MAC", True)
    speaker = tts.Speaker()
    speaker.speak("hello")
    wait_for(lambda: speaker.error)
    assert not speaker.is_speaking
    speaker.shutdown()


def test_wav_is_16_khz_mono(mac, monkeypatch):
    calls = []
    monkeypatch.setattr(mac[0].subprocess, "run", lambda command, **kw: calls.append(command)
                        or SimpleNamespace(stdout=b""))
    monkeypatch.setattr(tts, "MAC", True)
    tts.synthesize_to_wav("hi", "x.wav")
    assert "--data-format=LEI16@16000" in calls[-1] and "--channels=1" in calls[-1]
    assert isinstance(calls[-1], list) and calls[-1][-2:] == ["-f", "-"]


def test_no_cuda_on_a_mac(monkeypatch):
    monkeypatch.setattr(stt, "MAC", True)
    monkeypatch.setitem(sys.modules, "ctranslate2", None)
    assert not stt.has_nvidia_gpu() and not stt.has_cuda_libraries()
    t = stt.Transcriber("auto", "cuda", "auto")
    assert (t.device, t.compute, t.model_name) == ("cpu", "int8", "small.en")


def test_thread_count_without_sysctl_is_sensible(mac):
    assert 1 <= mac[0].performance_cores() <= 8


def test_permission_is_asked_once_and_answer_awaited(mac):
    speech, state = mac
    assert speech.microphone_allowed(5) and state.asked == 0
    state.granted, state.status = False, 2  # denied: no waiting
    assert not speech.microphone_allowed(60) and state.asked == 1
    state.status = 0  # undecided, and nobody answers
    assert not speech.microphone_allowed(60, cancelled=lambda: True)


class Stream:
    def __init__(self, device):
        self.device, self.closed = device, False

    def start(self):
        pass

    def stop(self):
        pass

    def close(self):
        self.closed = True


class Idle:
    ready = True

    def start(self, on_done=None):
        on_done(None)


@pytest.fixture
def listening(mac, monkeypatch):
    speech, state = mac
    streams, states = [], []
    default = [7]
    monkeypatch.setattr(session, "MAC", True)
    monkeypatch.setattr(session, "MIC_POLL_S", 0.005)
    monkeypatch.setattr(speech, "default_input_id", lambda: default[0])
    monkeypatch.setattr(session, "_default_stream_factory",
                        lambda device, on_frame: streams.append(Stream(device)) or streams[-1])
    s = session.VoiceSession(
        VoiceConfig(), on_utterance=lambda t: None, on_speech_start=lambda: None,
        on_state=states.append, transcriber=Idle(), speaker=SimpleNamespace(
            is_speaking=False, stop=lambda: None, shutdown=lambda: None),
        device_resolver=lambda name: None, is_speech=lambda b: False)
    yield SimpleNamespace(s=s, streams=streams, states=states, default=default, state=state)
    s.stop()


def test_denied_microphone_is_said_not_heard_as_silence(listening):
    listening.state.granted, listening.state.status = False, 2
    listening.s.start()
    wait_for(lambda: any("Privacy & Security" in x for x in listening.states))
    assert not listening.streams


def test_follows_the_default_microphone(listening):
    listening.s.start()
    wait_for(lambda: len(listening.streams) == 1)
    listening.s._on_frame(np.zeros(FRAME_SAMPLES, dtype=np.int16))
    listening.default[0] = 9
    wait_for(lambda: len(listening.streams) == 2)
    assert listening.streams[0].closed


def test_a_dead_stream_is_reopened_and_then_given_up(listening, monkeypatch):
    monkeypatch.setattr(session, "MIC_SILENT_S", 0.02)
    listening.s.start()
    wait_for(lambda: any("stopped sending sound" in x for x in listening.states))
    assert len(listening.streams) == session.MAX_MIC_REOPENS


def choose(listening, monkeypatch, missing):
    """A microphone picked in Setup, that is not there while ``missing`` is non-empty."""
    def resolve(name):
        if missing:
            raise RuntimeError(f"no input device matching {name!r}")
        return 3

    monkeypatch.setattr(listening.s, "cfg", VoiceConfig(mic_name="Headset"))
    monkeypatch.setattr(listening.s, "_device_resolver", resolve)


def test_a_chosen_microphone_missing_at_start_is_said(listening, monkeypatch):
    choose(listening, monkeypatch, [True])
    listening.s.start()
    wait_for(lambda: any("no input device matching" in x for x in listening.states))
    assert not listening.streams  # never another one without telling


def test_a_chosen_microphone_that_goes_away_is_replaced(listening, monkeypatch):
    missing = []
    choose(listening, monkeypatch, missing)
    monkeypatch.setattr(session, "MIC_SILENT_S", 0.2)
    listening.s.start()
    wait_for(lambda: len(listening.streams) == 1)
    listening.s._on_frame(np.zeros(FRAME_SAMPLES, dtype=np.int16))
    time.sleep(0.05)
    missing.append(True)
    wait_for(lambda: len(listening.streams) == 2)
    assert [x.device for x in listening.streams] == [3, None] and listening.streams[0].closed


def test_a_stream_that_will_not_start_is_closed(listening, monkeypatch):
    def fail(self):
        if self.device == 3:
            raise OSError("cannot start")

    monkeypatch.setattr(Stream, "start", fail)
    choose(listening, monkeypatch, [])
    with pytest.raises(OSError):
        listening.s._open_chosen(fallback=False)
    assert listening.s._open_chosen(fallback=True).device is None
    assert [x.closed for x in listening.streams] == [True, True, False]


def test_opening_the_microphone_does_not_hold_up_the_app(listening, monkeypatch):
    entered, release = threading.Event(), threading.Event()

    def slow(self):
        entered.set()
        release.wait(3)

    monkeypatch.setattr(Stream, "start", slow)
    listening.s.start()
    assert entered.wait(3)
    began = time.monotonic()
    listening.s.set_paused(True)
    listening.s.stop(wait=False)
    assert time.monotonic() - began < 1
    release.set()
    wait_for(lambda: listening.streams[0].closed)  # opened too late: closed again
    assert listening.s._stream is None


def test_devices_are_listed_again_only_with_no_stream_open(monkeypatch):
    calls = []
    sd = SimpleNamespace(_terminate=lambda: calls.append("end"),
                         _initialize=lambda: calls.append("start"),
                         InputStream=lambda **kw: Stream(kw["device"]))
    monkeypatch.setitem(sys.modules, "sounddevice", sd)
    monkeypatch.setattr(session, "MAC", True)
    stream = session._default_stream_factory(None, lambda f: None)
    assert session.find_input_device("") is None and not calls
    stream.close()
    stream.close()  # counted once
    assert session.find_input_device("") is None and calls == ["end", "start"]
    assert session._streams == 0


def test_meter_does_not_open_without_permission(mac, monkeypatch):
    mac[1].granted, mac[1].status = False, 2
    monkeypatch.setattr(meter, "MAC", True)
    level = meter.LevelMeter()
    assert level.open("").result(timeout=3) is False
    level.shutdown()

