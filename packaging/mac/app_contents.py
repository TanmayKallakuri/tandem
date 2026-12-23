"""What goes into tandem.app. Runs on any computer."""

from __future__ import annotations

import re
from pathlib import Path

HERE = Path(__file__).resolve().parent
APP_ID = "app.tandem.desktop"
MINIMUM_MACOS = "14.4"  # what its Qt was made for: on an older one Qt ends the program
PUBLISHER = "Tanmay Kallakuri"

# Not in the app, although a package asks for them. The wheel of av carries GPL libraries:
# packaging/windows/msi/av_stub.py stands in. macOS can't load pyobjc's CoreMedia (see
# src/tandem/mac/avf.py), and ScreenCaptureKit works without it.
LEFT_OUT = ("av", "pyobjc-framework-coremedia")
BUILD_ONLY = "# Only to build and test it"  # the line in requirements.txt after which these come

# All of PySide6 that tandem loads.
PYSIDE_KEPT = re.compile(
    r"PySide6/("
    r"Qt(Core|Gui|Widgets)\.abi3\.so"
    r"|libpyside6\.abi3\.[\d.]+\.dylib"
    r"|Qt/lib/Qt(Core|Gui|Widgets|DBus)\.framework/.+"  # QtGui needs QtDBus
    r"|Qt/plugins/platforms/libq(cocoa|offscreen)\.dylib"
    r"|Qt/plugins/styles/libqmacstyle\.dylib"
    r")$")

# Loaded by name while tandem runs, which PyInstaller can't see.
WHOLE_PACKAGES = (
    "tandem", "anthropic", "huggingface_hub", "faster_whisper", "ctranslate2", "opentelemetry",
    "objc", "PyObjCTools", "CoreFoundation", "Foundation", "AppKit", "Quartz", "CoreText",
    "ApplicationServices", "HIServices", "ScreenCaptureKit", "Security", "ServiceManagement",
)
# What check_app.py has the finished app load.
LIBRARIES = (
    "tandem.app", "tandem.host", "tandem.login", "tandem.onboarding", "tandem.voice.session",
    "tandem.voice.tts", "tandem.mac.speech", "PySide6.QtCore", "PySide6.QtGui",
    "PySide6.QtWidgets", "qasync", "PIL.Image", "PIL.JpegImagePlugin", "PIL.PngImagePlugin",
    "anthropic", "anthropic.types.beta", "truststore", "numpy", "sounddevice", "webrtcvad",
    "ctranslate2", "onnxruntime", "tokenizers", "hf_xet", "huggingface_hub.file_download",
    "faster_whisper", "objc", "AppKit", "Quartz", "ApplicationServices", "ScreenCaptureKit",
    "Security", "ServiceManagement",
)

NEVER = ("av", "AVFoundation", "AVFAudio", "CoreAudio", "CoreMedia",
         "tkinter", "_tkinter", "pytest", "_pytest", "claude_agent_sdk",
         "dxcam", "uiautomation", "comtypes", "PyInstaller", "setuptools", "pkg_resources", "pip",
         "torch", "transformers", "matplotlib", "IPython", "altgraph", "ds_store", "iniconfig",
         "mac_alias", "macholib", "pluggy", "pygments")


def wanted(entry: tuple[str, str, str]) -> bool:
    """Whether a file PyInstaller found goes in. A link is only as good as what it points to."""
    name, source, kind = (part.replace("\\", "/") for part in entry)
    if kind == "SYMLINK" and source.startswith("PySide6/") and not PYSIDE_KEPT.match(source):
        return False
    if name.startswith("PySide6/"):
        return PYSIDE_KEPT.match(name) is not None
    folder, _, file = name.rpartition("/")
    return not (folder.endswith(".dist-info")
                and file in ("RECORD", "INSTALLER", "REQUESTED", "direct_url.json"))


def shipped(requirements: str) -> dict[str, str]:
    """Package -> version, of those in the app."""
    ours, line, _ = requirements.partition(BUILD_ONLY)
    if not line:
        raise SystemExit(f"requirements.txt has no line {BUILD_ONLY!r}")
    return {name: version for name, version in pinned(ours).items() if name not in LEFT_OUT}


def pinned(requirements: str, machine: str = "arm64") -> dict[str, str]:
    """Package -> version, for a Mac with this processor."""
    found = {}
    for line in requirements.splitlines():
        need, _, marker = line.partition("#")[0].partition(";")
        only = re.search(r'platform_machine == "(\w+)"', marker)
        if not need.strip() or (only and only[1] != machine):
            continue
        name, exact, version = need.partition("==")
        if not exact:
            raise SystemExit(f"{line!r} doesn't name one version")
        found[name.strip().lower().replace("_", "-")] = version.strip()
    return found


def info_plist(version: str) -> dict[str, object]:
    return {
        "CFBundleVersion": version,
        "CFBundleDevelopmentRegion": "en",
        "LSMinimumSystemVersion": MINIMUM_MACOS,
        "LSApplicationCategoryType": "public.app-category.productivity",
        "LSUIElement": True,  # lives in the menu bar, not in the Dock
        "NSPrincipalClass": "NSApplication",
        "NSHighResolutionCapable": True,
        "NSHumanReadableCopyright": PUBLISHER,
        "NSMicrophoneUsageDescription":
            "tandem listens to the microphone while voice is on, so you can say what you want "
            "done. The sound stays on this Mac.",
    }
