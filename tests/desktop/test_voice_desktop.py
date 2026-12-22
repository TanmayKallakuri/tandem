import os
import time
import wave
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import pytest

from tandem.voice.stt import Transcriber
from tandem.voice.tts import synthesize_to_wav

pytestmark = [
    pytest.mark.desktop,
    pytest.mark.skipif(os.environ.get("TANDEM_DESKTOP") != "1", reason="set TANDEM_DESKTOP=1"),
]


def test_sapi_wav_roundtrips_through_real_whisper(tmp_path, capsys):
    wav = str(tmp_path / "say.wav")
    synthesize_to_wav("open the calculator and add two numbers", wav)  # file only, no playback
    with wave.open(wav, "rb") as w:
        assert w.getframerate() == 16000 and w.getnchannels() == 1
        audio = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16)
    audio = audio.astype(np.float32) / 32768.0

    t = Transcriber("base.en", "auto", "int8")
    t0 = time.perf_counter()
    t.start()
    assert t.wait_ready(900), t.error
    load_s = time.perf_counter() - t0
    with ThreadPoolExecutor(1) as worker:  # as the app does: see Transcriber.transcribe
        text = worker.submit(t.transcribe, audio).result()
        first = t.last_latency_s
        worker.submit(t.transcribe, audio).result()  # warm run
    with capsys.disabled():
        print(
            f"\n[voice] device={t.device}/{t.compute} audio={len(audio) / 16000:.2f}s "
            f"load={load_s:.2f}s (model init {t.load_seconds:.2f}s) first={first:.2f}s "
            f"warm={t.last_latency_s:.2f}s text={text!r}"
        )
    assert "calculator" in text.lower()
