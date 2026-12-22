"""Speed of Whisper models on this CPU, on a few synthesized commands (nothing is played)."""

from __future__ import annotations

import sys
import tempfile
import time
import wave
from pathlib import Path

import numpy as np
from faster_whisper import WhisperModel

from tandem.voice.tts import Speaker

PHRASES = [
    "Hey Claude, open a new Notepad tab and write a haiku about the sea.",
    "Switch to Outlook and reply to the last email from Dana.",
    "Open Spotify and play my liked songs.",
]
PROMPT = "Hey Claude, open Notepad. Switch to Outlook. Spotify, Chrome, File Explorer."


def load_wav(path: Path) -> np.ndarray:
    with wave.open(str(path), "rb") as w:
        rate, n, ch = w.getframerate(), w.getnframes(), w.getnchannels()
        data = np.frombuffer(w.readframes(n), dtype=np.int16).astype(np.float32) / 32768.0
    if ch > 1:
        data = data.reshape(-1, ch).mean(axis=1)
    if rate != 16000:
        idx = np.linspace(0, len(data) - 1, int(len(data) * 16000 / rate))
        data = np.interp(idx, np.arange(len(data)), data).astype(np.float32)
    return data


def main() -> None:
    models = sys.argv[1:] or ["base.en", "large-v3-turbo"]
    tmp = Path(tempfile.mkdtemp())
    sp = Speaker()
    audio = []
    for i, p in enumerate(PHRASES):
        f = tmp / f"p{i}.wav"
        sp.synthesize_to_wav(p, str(f))
        audio.append(load_wav(f))
    sp.close() if hasattr(sp, "close") else None
    for name in models:
        for threads in (8,):
            t = time.perf_counter()
            m = WhisperModel(name, device="cpu", compute_type="int8", cpu_threads=threads)
            load = time.perf_counter() - t
            lat = []
            for a in audio:
                t = time.perf_counter()
                segs, _ = m.transcribe(a, beam_size=1, language="en", without_timestamps=True,
                                       condition_on_previous_text=False, initial_prompt=PROMPT,
                                       vad_filter=True)
                text = " ".join(s.text.strip() for s in segs)
                lat.append(time.perf_counter() - t)
                print(f"  {name:16s} {len(a) / 16000:4.1f}s audio -> {lat[-1]:.2f}s  {text!r}")
            print(f"{name}: load {load:.1f}s, median {sorted(lat)[len(lat) // 2]:.2f}s "
                  f"(threads={threads})\n")


if __name__ == "__main__":
    main()
