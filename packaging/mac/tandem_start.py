"""What tandem.app runs.

A failure while loading happens before tandem's own log and windows exist. This writes it down,
and tells whoever opened the app from Finder, where nobody sees what a program prints.

    tandem --check-libraries [sound.wav]    for check_app.py: load everything there is in the app
                                            and, with a sound, write down what is said in it
"""

import contextlib
import importlib
import multiprocessing
import os
import subprocess
import sys
import time
import traceback

import av_stub
from app_contents import LIBRARIES

sys.modules["av"] = av_stub  # the real one isn't in the app: see av_stub.py

BEGUN = time.monotonic()
STARTING_S = 60  # after that it was up, and what went wrong is not about starting
MESSAGE_S = 600  # then the message goes away by itself
FILES = "~/Library/Application Support/tandem"


def check_libraries(sounds: list[str]) -> int:
    bad = 0
    for name in LIBRARIES:
        try:
            importlib.import_module(name)
            print("ok", name)
        except Exception as exc:
            bad += 1
            print("FAIL", name, f"{type(exc).__name__}: {exc}")
    for sound in sounds:
        print("heard", repr(hear(sound)))
    return 1 if bad else 0


def hear(sound: str) -> str:
    import wave

    import numpy as np

    from tandem.voice import stt

    with wave.open(sound) as file:
        audio = np.frombuffer(file.readframes(file.getnframes()), np.int16)
    listener = stt.Transcriber(stt.CPU_FALLBACK_MODEL, device="cpu")
    listener.start()
    if not listener.wait_ready(600):  # it downloads the speech model first
        raise RuntimeError(f"speech recognition didn't start: {listener.error}")
    return listener.transcribe(audio.astype(np.float32) / 32768)


def settings_problem() -> str:
    """What is wrong with the settings file, or ""."""
    try:
        from tandem.config import load
    except Exception:
        return ""
    try:
        load()
    except Exception as exc:  # a wrong name, a missing quote, a number where a word belongs...
        return str(exc) or type(exc).__name__
    return ""


def opened_by_a_person() -> bool:
    """From Finder, or by tandem itself when it restarts: not with a command in Terminal."""
    words = [word for word in sys.argv[1:] if not word.startswith("-psn_")]
    return words in ([], ["setup"]) and not (sys.stderr and sys.stderr.isatty())


def write_down(what: str) -> None:
    logs = os.path.expanduser(f"{FILES}/logs")
    with contextlib.suppress(OSError):
        os.makedirs(logs, exist_ok=True)
        with open(os.path.join(logs, "startup.log"), "a", encoding="utf-8") as log:
            log.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S')} tandem failed to start\n{what}\n")


def tell(settings: str) -> None:
    """macOS shows this message, so it needs nothing of tandem's that may be broken."""
    if settings:
        file = f"{FILES}/config.toml"
        text = (f"tandem couldn't read your settings file: {settings}\n\n"
                f"Fix or delete {file}, then open tandem again.")
    else:
        file = f"{FILES}/logs/startup.log"
        text = ("tandem stopped while it was starting. The log may say why.\n\n"
                f"It is {file}.")
    try:
        import CoreFoundation as cf

        _, button = cf.CFUserNotificationDisplayAlert(
            MESSAGE_S, cf.kCFUserNotificationStopAlertLevel, None, None, None,
            "tandem couldn't start", text, "OK", "Show in Finder", None, None)
        if button & 3 == cf.kCFUserNotificationAlternateResponse:
            subprocess.run(["/usr/bin/open", "-R", os.path.expanduser(file)], timeout=20)
    except Exception:
        write_down(traceback.format_exc())


def run() -> int:
    failure = ""
    try:
        if sys.argv[1:2] == ["--check-libraries"]:
            return check_libraries(sys.argv[2:])
        from tandem.__main__ import main

        code = main()
    except SystemExit:
        raise
    except BaseException:
        code, failure = 1, traceback.format_exc()
        print(failure, file=sys.stderr)
    settings = settings_problem() if failure or code == 2 else ""
    if failure or settings:
        write_down(failure or f"the settings file: {settings}")
        if opened_by_a_person() and time.monotonic() - BEGUN < STARTING_S:
            tell(settings)
    return code


if __name__ == "__main__":
    multiprocessing.freeze_support()  # helpers of multiprocessing start the app's own program
    sys.exit(run())
