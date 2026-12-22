"""Pure utterance segmenter over 30 ms / 16 kHz / mono int16 frames.

Feed frames with ``feed``; it returns events. ``speech_start`` fires once enough speech has
accumulated (``start_ms``); ``utterance`` fires after ``end_silence_ms`` of silence (or at the
length cap) carrying float32 audio in [-1, 1] including a pre-roll so first syllables are kept.

``strict`` mode (set while tandem itself is speaking) needs twice the speech and requires each
speech frame to exceed an RMS floor, so the speaker bleeding into the mic rarely opens an
utterance while a real, close, louder voice still does.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable
from dataclasses import dataclass

import numpy as np

SAMPLE_RATE = 16000
FRAME_MS = 30
FRAME_SAMPLES = SAMPLE_RATE * FRAME_MS // 1000  # 480


@dataclass(frozen=True)
class SegEvent:
    kind: str  # "speech_start" | "utterance"
    audio: np.ndarray | None = None


def make_webrtc_is_speech(aggressiveness: int) -> Callable[[bytes], bool]:
    import webrtcvad

    vad = webrtcvad.Vad(max(0, min(3, aggressiveness)))
    return lambda b: bool(vad.is_speech(b, SAMPLE_RATE))


def rms(frame: np.ndarray) -> float:
    if frame.size == 0:
        return 0.0
    f = frame.astype(np.float64)
    return float(np.sqrt(np.mean(f * f)))


class Segmenter:
    def __init__(
        self,
        *,
        is_speech: Callable[[bytes], bool],
        start_ms: int = 150,
        end_silence_ms: int = 600,
        max_utterance_s: float = 20,
        preroll_ms: int = 300,
        strict_energy_floor: float = 600.0,
    ) -> None:
        self._is_speech = is_speech
        self.start_ms = start_ms
        self.end_silence_ms = end_silence_ms
        self.max_frames = int(max_utterance_s * 1000 / FRAME_MS)
        self.strict_energy_floor = strict_energy_floor
        self.strict = False
        self._preroll: deque[np.ndarray] = deque(maxlen=max(1, preroll_ms // FRAME_MS))
        self._run = 0  # consecutive speech frames while idle
        self._frames: list[np.ndarray] = []
        self._silence = 0
        self._active = False

    @property
    def in_speech(self) -> bool:
        return self._active

    def so_far(self, min_ms: int) -> np.ndarray | None:
        """The sentence in progress once it is ``min_ms`` long and they are still talking
        (no pause yet), else None."""
        if not self._active or self._silence or len(self._frames) * FRAME_MS < min_ms:
            return None
        return np.concatenate(self._frames).astype(np.float32) / 32768.0

    def reset(self) -> None:
        self._preroll.clear()
        self._frames = []
        self._run = 0
        self._silence = 0
        self._active = False

    def _need_ms(self) -> int:
        return self.start_ms * 2 if self.strict else self.start_ms

    def feed(self, frame: np.ndarray) -> list[SegEvent]:
        if frame.shape[0] != FRAME_SAMPLES:
            raise ValueError(f"frame must be {FRAME_SAMPLES} samples, got {frame.shape[0]}")
        frame = frame.astype(np.int16, copy=False)
        speech = bool(self._is_speech(frame.tobytes()))
        events: list[SegEvent] = []
        if not self._active:
            if speech and self.strict and rms(frame) < self.strict_energy_floor:
                speech = False
            self._preroll.append(frame)
            self._run = self._run + 1 if speech else 0
            if self._run * FRAME_MS >= self._need_ms():
                self._active = True
                self._frames = list(self._preroll)
                self._preroll.clear()
                self._silence = 0
                events.append(SegEvent("speech_start"))
            return events
        self._frames.append(frame)
        self._silence = 0 if speech else self._silence + 1
        if self._silence * FRAME_MS >= self.end_silence_ms or len(self._frames) >= self.max_frames:
            events.append(SegEvent("utterance", self._finish()))
        return events

    def _finish(self) -> np.ndarray:
        audio = np.concatenate(self._frames).astype(np.float32) / 32768.0
        self.reset()
        return audio
