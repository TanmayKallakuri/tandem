"""The Mac's side of voice: its speech (`say`), microphone permission, which microphone is
the default, and how many fast cores there are for speech recognition."""

from __future__ import annotations

import ctypes
import logging
import os
import re
import subprocess
import tempfile
import time
from collections import deque
from collections.abc import Callable
from typing import NamedTuple

from Foundation import NSLocale

log = logging.getLogger("tandem.voice.tts")

# `say` as a program rather than the speech classes: it needs no run loop, works from any
# thread, and ending it is silence at once.
SAY = "/usr/bin/say"
NORMAL_WPM = 180
_VOICE_LINE = re.compile(r"^(.+?)\s+([a-z]{2,3}[_-][A-Za-z0-9_]+)\s+#")
_QUALITY = ("(premium)", "(enhanced)")  # downloaded voices, best first


class Voice(NamedTuple):
    name: str
    locale: str  # "en_US"


def parse_voices(listing: str) -> list[Voice]:
    """What ``say -v ?`` prints: a name (spaces and brackets and all), a locale, a sample."""
    found = (_VOICE_LINE.match(line) for line in listing.splitlines())
    return [Voice(m[1], m[2]) for m in found if m]


def list_voices() -> list[Voice]:
    try:
        out = subprocess.run([SAY, "-v", "?"], capture_output=True, timeout=10, check=True)
    except (OSError, subprocess.SubprocessError):
        log.warning("could not list the voices", exc_info=True)
        return []
    return parse_voices(out.stdout.decode("utf-8", "replace"))


def system_language() -> str:
    """The language the Mac is set to, like "en-GB"."""
    languages = NSLocale.preferredLanguages()
    return str(languages[0]) if languages else "en-US"


def choose_voice(voices: list[Voice], wanted: str, language: str) -> str:
    """The voice to ask for, or "" for the one chosen in System Settings. The plain voices
    that come with a Mac include joke ones, so only a downloaded better one is picked."""
    if wanted:
        for v in voices:
            if wanted.lower() in v.name.lower():
                return v.name
        log.warning("voice %r not found; using the default", wanted)
        return ""
    parts = language.replace("_", "-").split("-")
    best: tuple[int, int, str] | None = None
    for v in voices:
        tongue, _, region = v.locale.replace("-", "_").partition("_")
        quality = next((i for i, q in enumerate(_QUALITY) if q in v.name.lower()), None)
        if quality is None or tongue != parts[0]:
            continue
        rank = (quality, 0 if region == parts[-1] else 1, v.name)
        best = rank if best is None else min(best, rank)
    return best[2] if best else ""


def _command(voice_name: str, rate: int) -> list[str]:
    """``rate`` is -10..10 as on Windows, where 10 is three times as fast."""
    command = [SAY]
    voice = choose_voice(list_voices(), voice_name, system_language())
    if voice:
        command += ["-v", voice]
    if rate:
        command += ["-r", str(round(NORMAL_WPM * 3 ** (rate / 10)))]
    return command


def _spoken(text: str) -> bytes:
    # "[[" starts an instruction to `say` itself; text from elsewhere must not give any
    return re.sub(r"\[(?=\[)", "[ ", text).encode("utf-8", "replace")


def synthesize_to_wav(text: str, path: str, voice_name: str = "", rate: int = 0) -> None:
    """Render ``text`` to a 16 kHz mono WAV synchronously (no audio is played)."""
    command = [*_command(voice_name, rate), "-o", path, "--file-format=WAVE",
               "--data-format=LEI16@16000", "--channels=1", "-f", "-"]
    subprocess.run(command, input=_spoken(text), capture_output=True, timeout=120, check=True)


def _warm_up(command: list[str]) -> None:
    """The first words after a start take a Mac much longer than later ones: render one to
    a file, which nobody hears, so that the wait is over before there is something to say."""
    try:
        with tempfile.TemporaryDirectory() as folder:
            subprocess.run([*command, "-o", os.path.join(folder, "ready.aiff"), "ready"],
                           capture_output=True, timeout=30, check=True)
    except (OSError, subprocess.SubprocessError):
        log.info("speech was not warmed up", exc_info=True)


class SayEngine:
    """One ``say`` at a time; the rest wait their turn. Used from one thread only."""

    def __init__(self, voice_name: str = "", rate: int = 0) -> None:
        if not os.path.exists(SAY):
            raise FileNotFoundError(SAY)
        command = _command(voice_name, rate)  # the voice is chosen once
        _warm_up(command)
        self._command = [*command, "-f", "-"]
        self._waiting: deque[str] = deque()
        self._process: subprocess.Popen[bytes] | None = None
        self._give_up = 0.0

    def speak(self, text: str) -> None:
        self._waiting.append(text)
        self._advance()

    def finished(self) -> bool:
        self._advance()
        return self._process is None

    def stop(self) -> None:
        self._waiting.clear()
        process, self._process = self._process, None
        if process is None:
            return
        process.terminate()
        try:
            process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()

    close = stop

    def _advance(self) -> None:
        if self._process is not None:
            if self._process.poll() is None:
                if time.monotonic() < self._give_up:
                    return
                log.warning("speech did not end; stopping it")
                self._process.kill()
                self._process.wait()
            self._process = None
        if not self._waiting:
            return
        text = self._waiting.popleft()
        process = subprocess.Popen(self._command, stdin=subprocess.PIPE,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self._process = process
        self._give_up = time.monotonic() + 15 + len(text) / 5  # far slower than any voice
        assert process.stdin is not None
        try:
            process.stdin.write(_spoken(text))
            process.stdin.close()
        except OSError:  # it ended before reading: finished() sees that
            log.warning("speech could not be started", exc_info=True)


# --------------------------------------------------------------------------- microphone


def microphone_allowed(wait_s: float, cancelled: Callable[[], bool] = lambda: False) -> bool:
    """Whether tandem may hear. Without permission macOS delivers silence, not an error.
    The first time, asks and waits up to ``wait_s`` for the answer: not for the main thread."""
    from tandem.mac.avf import NOT_ASKED, microphone
    from tandem.mac.permissions import Permission, ask, granted

    if granted(Permission.MICROPHONE):
        return True
    ask(Permission.MICROPHONE)
    end = time.monotonic() + wait_s
    while microphone() == NOT_ASKED and not cancelled() and time.monotonic() < end:
        time.sleep(0.2)
    return bool(granted(Permission.MICROPHONE))


class _Address(ctypes.Structure):
    _fields_ = [("selector", ctypes.c_uint32), ("scope", ctypes.c_uint32),
                ("element", ctypes.c_uint32)]


def default_input_id() -> int:
    """CoreAudio's number for the default microphone, which changes when the default does.
    0 if there is none or it can't be read."""
    try:
        audio = ctypes.CDLL("/System/Library/Frameworks/CoreAudio.framework/CoreAudio")
    except OSError:
        return 0
    # default input device, global scope, main element, of the system object
    address = _Address(int.from_bytes(b"dIn "), int.from_bytes(b"glob"), 0)
    device, size = ctypes.c_uint32(0), ctypes.c_uint32(4)
    status = audio.AudioObjectGetPropertyData(
        ctypes.c_uint32(1), ctypes.byref(address), ctypes.c_uint32(0), None,
        ctypes.byref(size), ctypes.byref(device))
    return device.value if status == 0 else 0


# --------------------------------------------------------------------------- processor


def _sysctl(name: str) -> int:
    try:
        system = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
    except OSError:
        return 0
    value, size = ctypes.c_int(0), ctypes.c_size_t(4)
    status = system.sysctlbyname(name.encode(), ctypes.byref(value), ctypes.byref(size),
                                 None, ctypes.c_size_t(0))
    return value.value if status == 0 else 0


def performance_cores() -> int:
    """Threads for speech recognition: the fast cores only, as one on a slow core holds up
    all the others. An Intel Mac has no such split."""
    n = _sysctl("hw.perflevel0.physicalcpu") or _sysctl("hw.physicalcpu")
    return max(1, min(8, n or os.cpu_count() or 4))
