"""Voice settings (all defaults are safe: voice is off unless enabled)."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class VoiceConfig:
    enabled: bool = False
    mic_name: str = ""  # substring of the input device name; "" = the system's default input
    # small.en: ~1.9 s a sentence on a CPU and far better with accents than base.en
    # (0.6 s); large-v3-turbo is best but ~9 s on CPU, so only with a GPU.
    whisper_model: str = "auto"  # large-v3-turbo on a GPU, small.en on the CPU
    whisper_device: str = "auto"  # "auto" = cuda if ctranslate2 sees one, else cpu (a Mac: cpu)
    whisper_compute: str = "auto"  # float16 on a GPU, int8 on the CPU
    vad_aggressiveness: int = 2  # webrtcvad 0..3
    start_ms: int = 150  # speech needed to open an utterance
    end_silence_ms: int = 450  # pause that ends a sentence  # silence that closes it
    max_utterance_s: int = 20
    voice_name: str = ""  # part of a voice's name; "" = default voice
    rate: int = 1  # speed -10..10
    # Only the wake acknowledgement ("Listening.") is spoken by default; results, reviews and
    # errors show on the pill. Set true to hear everything.
    speak_replies: bool = False
    echo_guard: bool = True
    hotkey: str = "ctrl+alt+v"  # on a Mac control+option+V, which macOS leaves free
    # New requests must start with the wake phrase ("Hey Claude, open Notepad"), so
    # talk in the room doesn't become instructions. Control words ("stop", "pause")
    # and follow-ups shortly after tandem spoke don't need it.
    require_wake_word: bool = True
    followup_window_s: float = 8.0
    # Whisper "hotwords" made large-v3-turbo drop the wake phrase it was told about
    # ("Hey Claude, switch to Outlook" -> "Switch to Outlook"), so it's off; the vocabulary
    # prompt below primes the same words without that side effect.
    hotwords: str = ""
    vocabulary: str = ""  # extra words to prime Whisper with; the app adds your app names
