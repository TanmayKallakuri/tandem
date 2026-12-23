"""Run by check_msi.ps1 with the Python inside the unpacked .msi.

    check_msi.py <app folder> load                     every import and every library
    check_msi.py <app folder> app <result file>        the app's first start, on a pretend screen
    check_msi.py <app folder> speech <wav or nothing>  an array through the speech code
"""

from __future__ import annotations

import ctypes
import importlib
import importlib.util
import json
import os
import pkgutil
import re
import sys
import wave
import zipfile
from ctypes import wintypes
from pathlib import Path

APP = Path(sys.argv[1]).resolve()
SITE = APP / "runtime" / "Lib" / "site-packages"


def loaded_modules() -> list[str]:
    k32 = ctypes.WinDLL("kernel32")
    psapi = ctypes.WinDLL("psapi")
    k32.GetCurrentProcess.restype = wintypes.HANDLE
    psapi.EnumProcessModules.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD,
                                         ctypes.c_void_p]
    k32.GetModuleFileNameW.argtypes = [ctypes.c_void_p, wintypes.LPWSTR, wintypes.DWORD]
    handles = (ctypes.c_void_p * 4096)()
    needed = wintypes.DWORD()
    psapi.EnumProcessModules(k32.GetCurrentProcess(), handles, ctypes.sizeof(handles),
                             ctypes.byref(needed))
    paths = []
    for handle in handles[: needed.value // ctypes.sizeof(ctypes.c_void_p)]:
        path = ctypes.create_unicode_buffer(1024)
        k32.GetModuleFileNameW(handle, path, 1024)
        paths.append(path.value)
    return paths


def runtime_must_be_ours() -> None:
    """A Visual C++ library from Windows here means a PC without it would not start tandem."""
    ours = str(APP).lower() + "\\"
    used = [p for p in loaded_modules()
            if re.match(r"(msvcp|vcruntime|concrt|vcomp)\d+.*\.dll$", Path(p).name.lower())]
    outside = [p for p in used if not p.lower().startswith(ours)]
    assert used and not outside, f"Visual C++ libraries from outside tandem: {outside}"
    print("ok: the Visual C++ runtime is tandem's own:", *sorted({Path(p).name for p in used}))


def anthropic_from_its_archive() -> int:
    """Also the modules it only loads when they are used: Python doesn't find every kind of
    folder in an archive."""
    archive = APP / "runtime" / "anthropic.zip"
    spec = importlib.util.find_spec("anthropic")
    assert spec and Path(spec.origin or "").is_relative_to(archive), spec
    with zipfile.ZipFile(archive) as z:
        inside = {n.removesuffix(".pyc").removesuffix("/__init__").replace("/", ".")
                  for n in z.namelist() if n.endswith(".pyc")}
    for name in sorted(n for n in inside if not n.endswith("__main__")):
        try:
            importlib.import_module(name)
        except ImportError as exc:  # some are for other companies' clouds, with their packages
            assert not (exc.name or "").startswith("anthropic"), f"{name}: {exc}"
    return len(inside)


def load() -> None:
    assert Path(sys.executable).is_relative_to(APP), sys.executable
    assert all(Path(p).is_relative_to(APP) for p in sys.path if p), sys.path
    names = set()
    for entry in SITE.iterdir():
        if entry.name in ("__pycache__",) or entry.suffix in (".dist-info", ".libs"):
            continue
        if entry.is_dir() or entry.suffix in (".py", ".pyd"):
            names.add(entry.name.split(".")[0])
    import tandem

    names |= {m.name for m in pkgutil.walk_packages(tandem.__path__, "tandem.")
              if not m.name.startswith("tandem.mac.")}  # those need Apple's frameworks
    names |= {"PySide6.QtCore", "PySide6.QtGui", "PySide6.QtWidgets", "shiboken6.Shiboken"}
    for name in sorted(names):
        importlib.import_module(name)
    print(f"ok: {len(names)} imports, and {anthropic_from_its_archive()} modules of anthropic")
    search = 0x00000100 | 0x00001000  # the library's own folder and the usual ones
    libraries = [p for p in (APP / "runtime").rglob("*") if p.suffix.lower() in (".dll", ".pyd")]
    for path in libraries:
        ctypes.WinDLL(str(path), winmode=search)
    print(f"ok: {len(libraries)} libraries load")
    runtime_must_be_ours()
    from tandem.login import find_ant

    assert find_ant() == APP / "tools" / "ant.exe", find_ant()
    print("ok: the login finds the ant tool in the .msi")
    try:
        import av

        av.open  # noqa: B018
    except RuntimeError as exc:
        print("ok: the av stand-in says:", exc)
    else:
        raise AssertionError("this is not the av stand-in")


def app(result: Path) -> int:
    """The real first start, but with no key read or written and under another name, so that
    a tandem in use notices nothing."""
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    from tandem.win import credentials, single

    credentials.read_stored_key = lambda: None
    credentials.store_key = lambda key: False
    credentials.delete_key = lambda: False
    single.TrayServer.__init__.__defaults__ = single.ask_running.__defaults__ = ("tandem-check",)
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication

    import tandem.app
    from tandem.__main__ import main

    run_app = tandem.app.run_app

    def watched(*args: object, **kwargs: object) -> int:
        qt = QApplication.instance() or QApplication(["tandem"])

        def look() -> None:
            windows = [w.windowTitle() for w in QApplication.topLevelWidgets() if w.isVisible()]
            result.write_text(json.dumps(windows), "utf-8")
            assert single.ask_running(single.QUIT) is True  # what the installer asks

        QTimer.singleShot(8000, look)
        assert isinstance(qt, QApplication)
        return run_app(*args, **kwargs)  # type: ignore[arg-type]

    tandem.app.run_app = watched  # type: ignore[assignment]
    sys.argv = ["tandem"]
    return main()


def speech(sound: str) -> None:
    import numpy as np

    from tandem import onboarding
    from tandem.voice import stt

    if not onboarding.speech_model_ready(onboarding.Hearing.CPU):
        print("SKIPPED: no speech model is cached on this PC, so speech was not tried")
        raise SystemExit(3)
    audio: np.ndarray = np.random.default_rng(0).standard_normal(32000) * 0.02
    if sound:
        with wave.open(sound) as file:
            assert file.getframerate() == stt.SAMPLE_RATE and file.getnchannels() == 1
            frames = file.readframes(file.getnframes())
        audio = np.frombuffer(frames, np.int16).astype(np.float32) / 32768
    listener = stt.Transcriber(stt.CPU_FALLBACK_MODEL, device="cpu")
    listener.start()
    assert listener.wait_ready(90), listener.error
    heard = listener._run(audio)
    print(f"ok: speech recognition ran on an array and heard {heard!r}")
    if sound:
        assert "calculator" in heard.lower(), heard
    runtime_must_be_ours()


if __name__ == "__main__":
    step = sys.argv[2]
    if step == "load":
        load()
    elif step == "app":
        raise SystemExit(app(Path(sys.argv[3])))
    else:
        speech(sys.argv[3] if len(sys.argv) > 3 else "")
