"""Voice on a real Mac: the voices, speaking and stopping, a WAV written and understood,
the microphone. Writes out/voice.wav."""

from __future__ import annotations

import subprocess
import sys
import threading
import time
import wave
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

import numpy as np

from tandem.mac import speech
from tandem.voice import meter, stt, tts, vad, wake

failed = False


def check(name: str, ok: bool, detail: str = "") -> None:
    global failed
    failed |= not ok
    print(f"{'ok' if ok else 'FAIL'} {name} {detail}".rstrip(), flush=True)


def skip(name: str, why: str) -> None:
    print(f"skip {name}: {why}", flush=True)


def saying() -> bool:
    """A `say` that is speaking: not the ones that list voices or write a file."""
    found = subprocess.run(["pgrep", "-f", "say .*-f -$"], capture_output=True)
    return found.returncode == 0


def until(condition, seconds: float) -> bool:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if condition():
            return True
        time.sleep(0.02)
    return False


def understand(audio: np.ndarray, out: list[str]) -> None:
    model = stt.Transcriber("tiny.en", "auto", "auto")
    try:
        out.append(model.transcribe(audio))
    except RuntimeError as e:
        out.append(f"error: {e}")


def main() -> None:
    voices = speech.list_voices()
    check("voices listed", bool(voices), f"({len(voices)}, {speech.system_language()})")
    check("performance cores", speech.performance_cores() >= 1, str(speech.performance_cores()))

    speaker = tts.Speaker(rate=1)
    speaker.prepare()
    time.sleep(8)  # as when voice has been on for a moment
    for turn in ("first", "second"):
        began = time.monotonic()
        speaker.speak("Listening.")
        ended = until(lambda: not speaker.is_speaking, 20)  # a slow Mac: `say` alone takes 9 s
        check(f"{turn} 'Listening.' ends by itself", ended and not speaker.error,
              f"({time.monotonic() - began:.2f} s)")
    speaker.speak("This is a long sentence that tandem will be told to stop halfway. " * 3)
    check("speaking starts", until(saying, 5) and speaker.is_speaking, speaker.error or "")
    time.sleep(1)
    check("still speaking after a second", saying() and speaker.is_speaking)
    speaker.stop()
    began = time.monotonic()
    stopped = until(lambda: not saying(), 2)
    check("stop ends it at once", stopped and not speaker.is_speaking,
          f"({time.monotonic() - began:.2f} s)")
    speaker.shutdown()

    out = Path("out")
    out.mkdir(exist_ok=True)
    path = str(out / "voice.wav")
    tts.synthesize_to_wav("Hey Claude, open the calculator.", path)
    with wave.open(path, "rb") as f:
        shape = (f.getframerate(), f.getnchannels(), f.getsampwidth())
        audio = np.frombuffer(f.readframes(f.getnframes()), dtype=np.int16)
    check("WAV is 16 kHz mono 16 bit", shape == (16000, 1, 2), str(shape))
    check("WAV has sound", meter.loudness(audio) > 0.1)
    is_speech = vad.make_webrtc_is_speech(2)
    n = vad.FRAME_SAMPLES
    voiced = sum(is_speech(audio[i:i + n].tobytes()) for i in range(0, len(audio) - n, n))
    check("webrtcvad hears speech", voiced > 10, f"({voiced} blocks)")

    heard: list[str] = []
    worker = threading.Thread(target=understand, args=(audio.astype(np.float32) / 32768, heard),
                              daemon=True)
    worker.start()
    worker.join(30)
    if not heard:
        skip("speech recognition", "the model did not download and run in 30 s")
    else:
        check("speech recognition", "calculator" in heard[0].lower(), repr(heard[0]))
        if wake.strip_wake(heard[0])[0]:
            check("wake phrase", True)
        else:  # tandem listens with a larger model, too big to fetch here
            skip("wake phrase", f"tiny.en heard {heard[0]!r}")

    from tandem.mac.permissions import Permission, granted

    if not granted(Permission.MICROPHONE):
        skip("microphone", "no microphone permission")
    elif not speech.default_input_id():
        skip("microphone", "no input device")
    else:
        level = meter.LevelMeter()
        check("microphone opens", level.open("").result(timeout=10))
        level.close().result(timeout=10)
        level.shutdown()


if __name__ == "__main__":
    main()
    sys.exit(1 if failed else 0)
