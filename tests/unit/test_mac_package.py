"""What packaging/mac makes tandem.app of. The build itself only runs on a Mac."""

from __future__ import annotations

import ast
import importlib
import marshal
import plistlib
import re
import sys
import tomllib
from pathlib import Path, PurePosixPath
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

import tandem

REPO = Path(__file__).resolve().parents[2]
MAC = REPO / "packaging" / "mac"
WINDOWS = REPO / "packaging" / "windows"
REQUIREMENTS = (MAC / "requirements.txt").read_text("ascii")
PROJECT = tomllib.loads((REPO / "pyproject.toml").read_text("utf-8"))["project"]
LOCKS = [(WINDOWS / name).read_text("ascii") for name in ("requirements.txt",
                                                          "requirements-gpu.txt")]


@pytest.fixture
def packaging(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Imports a module of packaging/mac, and forgets it afterwards."""
    before = set(sys.modules)
    for folder in (WINDOWS / "msi", WINDOWS, MAC):
        monkeypatch.syspath_prepend(str(folder))
    yield importlib.import_module
    for name in set(sys.modules) - before:
        if str(getattr(sys.modules[name], "__file__", "")).startswith(str(REPO / "packaging")):
            del sys.modules[name]


# --------------------------------------------------------------------------- versions


def test_one_version_everywhere() -> None:
    assert PROJECT["version"] == tandem.__version__ == "0.1.3"


def test_the_windows_lock_still_covers_what_windows_needs(packaging: Any) -> None:
    check_locked = packaging("build_package").check_locked
    check_locked(PROJECT, *LOCKS)
    missing = {**PROJECT, "dependencies": ["newthing==1.0; sys_platform == 'win32'"]}
    with pytest.raises(SystemExit, match=r"newthing==1\.0"):
        check_locked(missing, *LOCKS)
    other = {**PROJECT, "dependencies": ["mss==9.9.9; sys_platform == 'win32'"]}
    with pytest.raises(SystemExit, match=r"mss==9\.9\.9"):
        check_locked(other, *LOCKS)


def test_the_mac_lock_has_a_checksum_for_everything_on_the_list(packaging: Any) -> None:
    contents = packaging("app_contents")
    lock = (MAC / "lock.txt").read_text("ascii")
    joined = lock.replace("\\\n", " ")
    lines = [line for line in joined.splitlines() if not line.startswith("#")]
    assert all(re.search(r" --hash=sha256:[0-9a-f]{64}( |$)", line) for line in lines)
    bare = "\n".join(line.partition("--hash")[0] for line in lines)
    for machine in ("arm64", "x86_64"):
        assert contents.pinned(bare, machine) == contents.pinned(REQUIREMENTS, machine)
    workflow = yaml.safe_load((REPO / ".github" / "workflows" / "mac.yml").read_text("utf-8"))
    commands = [step.get("run", "") for step in workflow["jobs"]["mac"]["steps"]]
    assert any("--require-hashes --only-binary :all: -r packaging/mac/lock.txt" in c
               for c in commands)


def test_the_mac_list_covers_what_a_mac_needs(packaging: Any) -> None:
    build = packaging("build_app")
    for machine in ("arm64", "x86_64"):
        pins = build.check_pins(PROJECT, REQUIREMENTS, machine)
        assert "pyobjc-core" in pins and "dxcam" not in pins
    with pytest.raises(SystemExit, match=r"anthropic==1\.0"):
        build.check_pins({"dependencies": ["anthropic==1.0"]}, REQUIREMENTS, "arm64")


def test_shared_packages_are_the_same_on_both_systems(packaging: Any) -> None:
    ours = packaging("app_contents").shipped(REQUIREMENTS)
    theirs = dict(line.split(" ")[0].split("==") for line in LOCKS[0].splitlines())
    assert {n: v for n, v in ours.items() if n in theirs} == {
        n: v for n, v in theirs.items() if n in ours}
    assert set(theirs) - set(ours) == {"av", "colorama", "comtypes", "dxcam", "mss",
                                       "uiautomation"}


def test_every_requirement_names_one_version(packaging: Any) -> None:
    contents = packaging("app_contents")
    assert contents.pinned(REQUIREMENTS)["onnxruntime"] != \
        contents.pinned(REQUIREMENTS, "x86_64")["onnxruntime"]
    assert "pyinstaller" in contents.pinned(REQUIREMENTS)
    assert not {"pyinstaller", "pytest", "av", "pyobjc-framework-coremedia"} & set(
        contents.shipped(REQUIREMENTS))
    with pytest.raises(SystemExit):
        contents.pinned("numpy>=2")


# --------------------------------------------------------------------------- contents


def test_only_the_parts_of_qt_that_are_used(packaging: Any) -> None:
    wanted = packaging("app_contents").wanted
    core = "PySide6/Qt/lib/QtCore.framework"
    for name in ("PySide6/QtWidgets.abi3.so", "PySide6/libpyside6.abi3.6.12.dylib",
                 f"{core}/Versions/A/QtCore", f"{core}/Versions/A/Resources/Info.plist",
                 "PySide6/Qt/lib/QtDBus.framework/Versions/A/QtDBus",
                 "PySide6/Qt/plugins/platforms/libqcocoa.dylib",
                 "shiboken6/Shiboken.abi3.so", "numpy/_core/x.so"):
        assert wanted((name, "/somewhere", "BINARY")), name
    for name in ("PySide6/QtNetwork.abi3.so", "PySide6/Qt/lib/QtPdf.framework/Versions/A/QtPdf",
                 "PySide6/Qt/plugins/imageformats/libqpdf.dylib",
                 "PySide6/Qt/translations/qt_de.qm", "tqdm-4.70.2.dist-info/RECORD"):
        assert not wanted((name, "/somewhere", "DATA")), name


def test_no_link_to_something_left_out(packaging: Any) -> None:
    wanted = packaging("app_contents").wanted
    where = "PySide6/Qt/lib/{0}.framework/Versions/A/{0}"
    assert wanted(("QtGui", where.format("QtGui"), "SYMLINK"))
    assert not wanted(("QtSvg", where.format("QtSvg"), "SYMLINK"))
    assert wanted(("PySide6/Qt/lib/QtGui.framework/Versions/Current", "A", "SYMLINK"))
    assert not wanted(("PySide6/Qt/lib/QtSvg.framework/Versions/Current", "A", "SYMLINK"))


def test_the_apple_frameworks_tandem_imports_are_in_the_app(packaging: Any) -> None:
    contents = packaging("app_contents")
    used = set()
    for file in (REPO / "src" / "tandem" / "mac").glob("*.py"):
        for node in ast.walk(ast.parse(file.read_text("utf-8"))):
            if isinstance(node, ast.Import):
                used |= {name.name.split(".")[0] for name in node.names}
            elif isinstance(node, ast.ImportFrom) and not node.level:
                used.add((node.module or "").split(".")[0])
    apple = used - sys.stdlib_module_names - {"tandem", "PIL", "PySide6", "numpy"}
    assert "Quartz" in apple
    assert apple <= set(contents.WHOLE_PACKAGES)


def test_what_macos_cannot_load_stays_out(packaging: Any) -> None:
    contents = packaging("app_contents")
    broken = {"AVFoundation", "AVFAudio", "CoreMedia"}  # the last one takes the others along
    assert broken <= set(contents.NEVER)
    assert not set(contents.NEVER) & {*contents.WHOLE_PACKAGES, *contents.LIBRARIES}
    asked_for = REQUIREMENTS + " ".join(PROJECT["dependencies"])
    assert "AVFoundation" not in asked_for and "CoreAudio" not in asked_for


def test_the_oldest_macos_is_the_one_qt_accepts(
        packaging: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    build = packaging("build_app")
    inside = tmp_path / "Contents" / "Frameworks"
    qt = inside / "PySide6" / "Qt" / "lib" / "QtCore.framework" / "Versions" / "A" / "QtCore"
    needs = {qt: (14, 4), inside / "PySide6" / "QtCore.abi3.so": (26, 0),
             inside / "PySide6" / "libpyside6.abi3.6.12.dylib": (26, 0),
             inside / "shiboken6" / "Shiboken.abi3.so": (26, 0)}
    for file in (*needs, *(inside / name for name in (
            "PySide6/QtGui.abi3.so", "PySide6/QtWidgets.abi3.so", "x/libqcocoa.dylib",
            "x/libqmacstyle.dylib", "x/libportaudio.dylib"))):
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(b"\xcf\xfa\xed\xfe")
    monkeypatch.setattr(build, "made_for", lambda file: [("arm64", needs.get(file, (11, 0)))])
    build.check_contents(tmp_path, "arm64")
    needs[qt] = (15, 0)
    with pytest.raises(SystemExit, match=r"/QtCore: needs macOS 15\.0"):
        build.check_contents(tmp_path, "arm64")


def test_what_the_app_is_asked_to_load_exists(packaging: Any) -> None:
    for name in packaging("app_contents").LIBRARIES:
        if name.startswith("tandem"):
            path = REPO / "src" / Path(*name.split("."))
            assert path.with_suffix(".py").is_file() or (path / "__init__.py").is_file(), name


def test_info_plist(packaging: Any) -> None:
    contents = packaging("app_contents")
    info = contents.info_plist("1.2.3")
    assert plistlib.loads(plistlib.dumps(info)) == info
    assert contents.APP_ID == "app.tandem.desktop"
    assert info["LSUIElement"] is True and info["LSMinimumSystemVersion"] == "14.4"
    assert info["CFBundleVersion"] == "1.2.3" and info["NSMicrophoneUsageDescription"]


def test_every_licence_text_is_there(packaging: Any) -> None:
    texts = packaging("build_app").TEXTS
    assert {"pyside6-essentials", "shiboken6", "sounddevice", "ctranslate2"} <= set(texts)
    assert all(file.is_file() for files in texts.values() for file in files)


def test_the_read_me_is_filled_in(packaging: Any) -> None:
    text = packaging("build_app").read_me("1.2.3", "arm64")
    assert text.startswith("tandem 1.2.3 for Mac") and "Apple silicon" in text
    assert "Open Anyway" in text and not re.search(r"[{}]", text)
    assert max(map(len, text.splitlines())) <= 80
    assert f"macOS {packaging('app_contents').MINIMUM_MACOS} or newer" in text


def test_the_read_me_names_what_is_really_there(packaging: Any) -> None:
    text = " ".join(packaging("build_app").read_me("1.2.3", "arm64").split())
    source = "\n".join((REPO / "src" / "tandem" / name).read_text("utf-8") for name in (
        "app.py", "mac/credentials.py", "mac/permissions.py", "ui/setup_window.py"))
    for name in ("Start when I log in", "Log out", "tandem: Anthropic API key",
                 "Screen Recording", "Screen & System Audio Recording"):
        assert name in text and name in source, name
    assert "500 MB" in text and ".cache/huggingface" in text


def test_the_icon(packaging: Any, tmp_path: Path) -> None:
    from PIL import Image

    file = tmp_path / "tandem.icns"
    packaging("make_icon").write(str(file))
    with Image.open(file) as icon:
        assert icon.format == "ICNS" and icon.size == (1024, 1024)
        rgba = icon.convert("RGBA")

    def colour(x: int, y: int) -> bytes:
        return rgba.crop((x, y, x + 1, y + 1)).tobytes()

    assert colour(5, 5)[3] == 0  # around the shape
    assert colour(512, 200)[3] == 255
    left, right = colour(252, 502), colour(772, 502)
    assert left[0] > 150 > left[2] and max(right[:3]) < 80  # the red ring and the dark one


# --------------------------------------------------------------------------- the build


def test_traces_of_the_builder_are_found(packaging: Any, tmp_path: Path) -> None:
    build = packaging("build_app")

    def found(name: str, body: bytes, *, ci: bool = True) -> list[str]:
        return build.scan([(name, body)], {"private word 1": "hush"}, tmp_path, ci)

    assert found("tandem.app", b"import os") == []
    assert found("tandem.app", b"/Users/somebody/x") == ["tandem.app: home path"]
    assert found("tandem.app", b"it is Hush") == ["tandem.app: private word 1"]
    assert found("Contents/Info.plist", b"me@example.org")
    assert found("tandem", b"sk-ant-abcdefgh123") == ["tandem: API key"]
    # Other people's files may say what they like, but not where this was built.
    assert found("numpy.core", b"/Users/runner/hush me@example.org") == []
    assert found("numpy.core", str(tmp_path).encode()) == ["numpy.core: build folder"]
    assert found("numpy.core", str(Path.home()).encode(), ci=False)
    assert found("tandemonium.x", b"me@example.org") == []


def test_compiled_python_is_searched_for_addresses_in_its_texts_only(
        packaging: Any, tmp_path: Path) -> None:
    build = packaging("build_app")

    def found(source: str) -> list[str]:
        body = marshal.dumps(compile(source, "tandem/x.py", "exec"))
        return build.scan([("tandem.x", body)], {}, tmp_path, True)

    assert found("def f(a, b='me@example.org'): pass") == ["tandem.x: email address"]
    assert found("class A:\n def f(s):\n  return ('hush', {'x': b'me@example.org'})")
    # The instructions of this one look like S-r@S.rAS.
    plain = (REPO / "src" / "tandem" / "inputs.py").read_text("utf-8")
    assert found(plain) == []


@pytest.fixture
def signed(packaging: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    """Signs a small pretend app and returns the commands it took."""
    build = packaging("build_app")
    app = tmp_path / "tandem.app"
    frameworks = app / "Contents" / "Frameworks"
    for name in ("Contents/MacOS/tandem", "Contents/Frameworks/numpy/a.so",
                 "Contents/Frameworks/Python.framework/Versions/3.13/Python"):
        (app / name).parent.mkdir(parents=True, exist_ok=True)
        (app / name).write_bytes(b"\xcf\xfa\xed\xfe rest")
    (frameworks / "numpy" / "notes.txt").write_text("no code")

    def go(identity: str) -> list[list[str]]:
        commands: list[list[str]] = []

        def run(*command: object, **_: object) -> str:
            commands.append([str(part) for part in command])
            return ""

        monkeypatch.setattr(build, "run", run)
        build.sign(app, identity, tmp_path)
        return [c for c in commands if c[0].endswith("codesign") and "--sign" in c]

    return go


def test_signing_goes_from_the_inside_out(signed: Any) -> None:
    last = [Path(command[-1]).name for command in signed("")]
    assert last == ["a.so", "Python.framework", "tandem.app"]


def test_without_a_certificate_the_app_may_load_its_own_libraries(signed: Any) -> None:
    for command in signed(""):
        assert command[command.index("--sign") + 1] == "-"
        assert "runtime" not in command and "--entitlements" not in command


def test_with_a_certificate_it_can_be_notarized(signed: Any) -> None:
    commands = signed("Developer ID Application: Someone")
    assert all("runtime" in c and "--timestamp" in c for c in commands)
    assert ["--entitlements" in c for c in commands] == [False, False, True]


# --------------------------------------------------------------------------- starting and checking


def test_the_app_starts_without_the_av_package(
        packaging: Any, monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setitem(sys.modules, "av", None)
    start = packaging("tandem_start")
    assert sys.modules["av"].__name__ == "av_stub"
    monkeypatch.setattr(start, "LIBRARIES", ("json", "not_there"))
    monkeypatch.setattr(sys, "argv", ["tandem", "--check-libraries"])
    assert start.run() == 1
    said = capsys.readouterr().out
    assert "ok json" in said and "FAIL not_there ModuleNotFoundError" in said


@pytest.fixture
def opened(packaging: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    """Starts the app the way Finder does. Returns its exit code, what macOS was asked to show
    and what startup.log says."""
    import tandem.__main__ as program
    from tandem import config

    start = packaging("tandem_start")
    monkeypatch.setattr(start, "FILES", tmp_path.as_posix())
    monkeypatch.setattr(config, "config_dir", lambda: tmp_path)
    shown: list[str] = []
    commands: list[list[str]] = []
    button = 0

    def alert(*arguments: Any) -> tuple[int, int]:
        assert len(arguments) == 11 and arguments[0] > 0  # it goes away by itself
        shown.append(arguments[6])
        return 0, button

    monkeypatch.setitem(sys.modules, "CoreFoundation", SimpleNamespace(
        CFUserNotificationDisplayAlert=alert, kCFUserNotificationStopAlertLevel=0,
        kCFUserNotificationAlternateResponse=1))
    monkeypatch.setattr(start, "subprocess", SimpleNamespace(
        run=lambda command, **_: commands.append(command)))

    def go(main: Any, *words: str, press: int = 0, terminal: bool = False
           ) -> tuple[int, list[str], str, list[list[str]]]:
        nonlocal button
        button = press
        monkeypatch.setattr(program, "main", main)
        monkeypatch.setattr(sys, "argv", ["tandem", *words])
        monkeypatch.setattr(sys.stderr, "isatty", lambda: terminal, raising=False)
        code = start.run()
        log = tmp_path / "logs" / "startup.log"
        return code, shown, log.read_text("utf-8") if log.is_file() else "", commands

    return go


def broken() -> int:
    raise ImportError("Library not loaded: libexample.dylib")


def read_settings() -> int:
    """As tandem's own main() does it."""
    from tandem.config import ConfigError, load

    try:
        load()
    except ConfigError:
        return 2
    return 0


def test_a_failed_start_is_said_and_written_down(opened: Any, tmp_path: Path) -> None:
    code, shown, log, commands = opened(broken, press=1)
    assert code == 1 and "libexample.dylib" in log
    assert len(shown) == 1 and "stopped while it was starting" in shown[0]
    assert commands == [["/usr/bin/open", "-R", f"{tmp_path.as_posix()}/logs/startup.log"]]


@pytest.mark.parametrize("settings, code, why", [
    ('hotkye = "x"\n', 2, "hotkye"), ('hotkey = "ctrl+shift+space\n', 1, "line 1")])
def test_broken_settings_are_said_with_the_reason(
        opened: Any, tmp_path: Path, settings: str, code: int, why: str) -> None:
    (tmp_path / "config.toml").write_text(settings)
    ended, shown, log, commands = opened(read_settings)
    assert ended == code and why in log and not commands
    assert len(shown) == 1 and "couldn't read your settings file" in shown[0]
    assert why in shown[0] and "config.toml" in shown[0]


def test_no_message_when_nothing_is_wrong_or_somebody_reads_along(opened: Any) -> None:
    assert opened(lambda: 0)[:3] == (0, [], "")
    assert opened(lambda: 2)[:3] == (2, [], "")  # a command that says itself what is wrong
    assert opened(broken, terminal=True)[1] == []
    assert opened(broken, "doctor")[1] == []
    assert len(opened(broken, "setup")[1]) == 1  # how tandem restarts itself


def test_no_message_about_starting_hours_later(
        opened: Any, packaging: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(packaging("tandem_start"), "BEGUN", -1e6)
    code, shown, log, _ = opened(broken)
    assert code == 1 and shown == [] and "libexample.dylib" in log


def test_the_check_never_waits_for_ever(packaging: Any) -> None:
    check = packaging("check_app")
    code, said = check.ask(sys.executable, "-c",
                           "import time; print('begun', flush=True); time.sleep(60)", timeout=3)
    assert code == -1 and "no end after 3 s" in said


def test_the_check_sees_a_fault_in_the_log(packaging: Any) -> None:
    check = packaging("check_app")
    assert check.BAD_LINE.search('Traceback (most recent call last):\n  File "a.py"\nOSError\n')
    assert not check.BAD_LINE.search("INFO tandem.app: input hooks wait for a permission: x\n")


def test_the_check_finds_the_process(packaging: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    check = packaging("check_app")
    program = "/var/folders/x/tandem.app/Contents/MacOS/tandem"
    listed = f"  12 /sbin/launchd\n 345 /private{program}\n 346 {program}-other\n 9\n"
    monkeypatch.setattr(check, "ask", lambda *_a, **_k: (0, listed))
    assert check.running(PurePosixPath(program)) == [345]
