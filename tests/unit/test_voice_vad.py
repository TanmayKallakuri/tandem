import numpy as np

from tandem.voice.vad import FRAME_SAMPLES, Segmenter


def frame(amp: int) -> np.ndarray:
    return np.full(FRAME_SAMPLES, amp, dtype=np.int16)


def fake_is_speech(b: bytes) -> bool:
    return bool(np.abs(np.frombuffer(b, dtype=np.int16)).max() > 0)


def seg(**kw) -> Segmenter:
    return Segmenter(is_speech=fake_is_speech, **kw)


def feed(s: Segmenter, amp: int, n: int):
    out = []
    for _ in range(n):
        out += s.feed(frame(amp))
    return out


def kinds(evs):
    return [e.kind for e in evs]


def test_silence_emits_nothing():
    assert feed(seg(), 0, 100) == []


def test_speech_start_after_start_ms():
    s = seg(start_ms=150)
    assert feed(s, 1000, 4) == []  # 120 ms
    assert kinds(s.feed(frame(1000))) == ["speech_start"]  # 150 ms
    assert s.in_speech


def test_blip_shorter_than_start_ms_ignored_and_run_resets():
    s = seg(start_ms=150)
    feed(s, 1000, 4)
    feed(s, 0, 1)
    assert feed(s, 1000, 4) == []  # run restarted, still < 150 ms


def test_utterance_after_end_silence_with_preroll():
    s = seg(start_ms=150, end_silence_ms=600, preroll_ms=300)
    feed(s, 0, 20)  # pre-roll fodder
    ev = feed(s, 1000, 10)
    assert kinds(ev) == ["speech_start"]
    ev = feed(s, 0, 20)  # 600 ms = 20 frames
    assert kinds(ev) == ["utterance"]
    audio = ev[0].audio
    assert audio.dtype == np.float32
    # preroll 10 frames (5 silence + 5 speech counted in run) ... total = 10 preroll cap + 5 + 20
    n_frames = len(audio) // FRAME_SAMPLES
    # 10 pre-roll frames (5 silent + the 5 that triggered), 5 more speech, 20 trailing silence
    assert n_frames == 10 + 5 + 20
    assert abs(audio.max() - 1000 / 32768) < 1e-6
    assert not s.in_speech


def test_preroll_keeps_leading_audio():
    s = seg(start_ms=150, preroll_ms=300)
    feed(s, 0, 30)
    feed(s, 1000, 5)  # start fires on 5th
    audio = feed(s, 0, 20)[0].audio
    # first frames of the utterance are the 5 speech frames' preroll (10 frames incl. 5 silent)
    assert (audio[: 5 * FRAME_SAMPLES] == 0).all()
    assert audio[5 * FRAME_SAMPLES] != 0


def test_short_pause_inside_utterance_does_not_split():
    s = seg(end_silence_ms=600)
    feed(s, 1000, 6)
    assert feed(s, 0, 10) == []  # 300 ms pause
    assert feed(s, 1000, 3) == []
    assert kinds(feed(s, 0, 20)) == ["utterance"]


def test_max_utterance_cap():
    s = seg(max_utterance_s=1.0, end_silence_ms=600)
    ev = feed(s, 1000, 40)
    assert kinds(ev).count("utterance") >= 1


def test_strict_needs_double_start_ms():
    s = seg(start_ms=150, strict_energy_floor=500)
    s.strict = True
    assert feed(s, 1000, 9) == []  # 270 ms < 300
    assert kinds(s.feed(frame(1000))) == ["speech_start"]


def test_strict_energy_floor_rejects_quiet_speech():
    s = seg(start_ms=150, strict_energy_floor=500)
    s.strict = True
    assert feed(s, 300, 50) == []  # is_speech true but too quiet (likely echo)
    s.strict = False
    assert kinds(feed(s, 300, 5)) == ["speech_start"]


def test_strict_does_not_cut_an_open_utterance():
    s = seg(start_ms=150, end_silence_ms=600)
    feed(s, 1000, 5)
    s.strict = True
    assert feed(s, 100, 10) == []  # quiet speech continues the utterance, no silence counted
    assert kinds(feed(s, 0, 20)) == ["utterance"]


def test_reset_clears_state():
    s = seg()
    feed(s, 1000, 6)
    s.reset()
    assert not s.in_speech
    assert feed(s, 0, 30) == []


def test_wrong_frame_size_rejected():
    import pytest

    with pytest.raises(ValueError):
        seg().feed(np.zeros(100, dtype=np.int16))
