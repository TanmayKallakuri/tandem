"""The fast lane as it is on a Mac, and the list of installed apps it opens them from."""

from __future__ import annotations

import contextlib
import plistlib
import subprocess
from types import SimpleNamespace

import pytest

from tandem import fastlane as on_windows
from tandem.contracts import BatchOutcome

from . import mac_fakes
from .marks import windows_only
from .test_mac_config import as_on_a_mac


@pytest.fixture(scope="module")
def fl():
    """A second copy of the module, loaded the way a Mac loads it."""
    with as_on_a_mac("config", "guardian", "fastlane") as modules:
        yield modules.fastlane


def A(process, *shown):
    return SimpleNamespace(path=f"/Applications/{process}.app", process=process,
                           names=shown or (process.title(),),
                           name=(shown or (process.title(),))[0])


def W(hwnd, title, process, app=""):
    return SimpleNamespace(hwnd=hwnd, title=title, pid=hwnd, process=process, aumid=None,
                           minimized=False, elevated=False, app=app)


APPS = [A("finder", "Finder"), A("google chrome", "Google Chrome"),
        A("google chrome canary", "Google Chrome Canary"),
        A("visual studio code", "Visual Studio Code", "Code"),
        A("microsoft word", "Microsoft Word", "Word"), A("notes", "Notizen", "Notes"),
        A("calculator", "Rechner", "Calculator"), A("dictionary", "Wörterbuch", "Dictionary"),
        A("messages", "Nachrichten", "Messages"), A("zoom.us", "zoom.us"),
        A("spotify", "Spotify"), A("1password", "1Password"),
        A("system settings", "Systemeinstellungen", "System Settings"),
        A("install macos", "Install macOS")]


class Rig:
    def __init__(self, fl, windows=(), *, running=(), activate_ok=True, launch_ok=True, fg=0,
                 blocked=("1password",), apps=APPS):
        self.windows, self.is_running = list(windows), set(running)
        self.activate_ok, self.launch_ok = activate_ok, launch_ok
        self.did, self.scans, self.apps = [], 0, apps
        self.lane = fl.FastLane(
            run_actions=self.run, list_windows=lambda: self.windows, foreground=lambda: fg,
            activate=lambda h: self.note("activate", h) and self.activate_ok,
            minimize=lambda h: self.note("minimize", h),
            maximize=lambda h: self.note("maximize", h),
            close=lambda h: self.note("close", h), mac_apps=lambda: self,
            start_menu_names=lambda: pytest.fail("there is no Start menu"),
            block_processes=blocked)

    def note(self, *what):
        self.did.append(what)
        return True

    async def run(self, actions):
        self.note("keys", *(a["text"] for a in actions))
        return BatchOutcome("completed", "")

    # ---- tandem.mac.apps
    def scan(self):
        self.scans += 1
        return self.apps

    def running(self, app):
        return app.process in self.is_running

    def launch(self, app, stopped):
        return self.note("launch", app.path) and self.launch_ok


# ------------------------------------------------------------------------------- shortcuts

@pytest.mark.parametrize(("said", "combo"), [
    ("copy that", "cmd+c"), ("paste", "cmd+v"), ("undo", "cmd+z"), ("redo", "cmd+shift+z"),
    ("select all", "cmd+a"), ("save it", "cmd+s"), ("open a new tab", "cmd+t"),
    ("go back", "cmd+["), ("go forward", "cmd+]"), ("page down", "page_down"),
])
async def test_shortcuts_are_a_macs(fl, said, combo):
    rig = Rig(fl)
    assert (await rig.lane.try_handle(said)).ok
    assert rig.did == [("keys", combo)]


@windows_only
def test_windows_keeps_its_own(fl):
    assert dict(on_windows.parse("redo").actions[0])["text"] == "ctrl+y"
    assert on_windows.PROCESS_ALIASES["word"] == "winword"
    assert "Notepad" in on_windows.BUILTIN_APPS and "Finder" not in on_windows.BUILTIN_APPS
    assert on_windows.parse("open messages") is None
    assert fl.PROCESS_ALIASES["word"] == "microsoft word"


# -------------------------------------------------------------------------------- opening

@pytest.mark.parametrize(("said", "process", "shown"), [
    ("open Chrome", "google chrome", "Google Chrome"),
    ("open vs code", "visual studio code", "Visual Studio Code"),
    ("launch word", "microsoft word", "Microsoft Word"),
    ("open the calculator app", "calculator", "Rechner"),
    ("open Rechner", "calculator", "Rechner"),
    ("open Wörterbuch", "dictionary", "Wörterbuch"),
    ("open messages", "messages", "Nachrichten"),
    ("open settings", "system settings", "Systemeinstellungen"),
    ("open zoom", "zoom.us", "zoom.us"),
    ("start spotify", "spotify", "Spotify"),
    ("open file explorer", "finder", "Finder"),
])
async def test_open_starts_the_app_without_typing(fl, said, process, shown):
    rig = Rig(fl)
    result = await rig.lane.try_handle(said)
    assert result.ok and result.summary == f"Opened {shown}"
    assert rig.did == [("launch", f"/Applications/{process}.app")]


async def test_open_brings_its_window_forward_not_one_that_mentions_it(fl):
    rig = Rig(fl, [W(1, "Notes on whales - Google Chrome", "google chrome"),
                   W(2, "Einkauf", "notes", "Notizen")])
    result = await rig.lane.try_handle("open notes")
    assert result.summary == "Switched to Notizen" and rig.did == [("activate", 2)]


async def test_a_window_that_cannot_come_forward_is_left_to_macos(fl):
    rig = Rig(fl, [W(2, "Einkauf", "notes")], activate_ok=False)
    assert (await rig.lane.try_handle("open notes")).summary == "Opened Notizen"
    assert rig.did == [("activate", 2), ("launch", "/Applications/notes.app")]


@pytest.mark.parametrize("said", ["open 1password", "switch to 1password", "open frobnicator",
                                  "open install macos", "open passwords"])
async def test_blocked_unknown_and_installer_apps_are_not_opened(fl, said):
    rig = Rig(fl, [W(5, "1Password", "1password")], running=["1password"])
    assert await rig.lane.try_handle(said) is None
    assert rig.did == []


@pytest.mark.parametrize(("blocked", "app"), [
    ("Ledger Live.app", "Ledger Live"), ("1password", "1Password Beta"),
    ("bitwarden", "Bitwarden 2"), ("KeePassXC", "KeePassXC copy"), ("1password 8", "1Password"),
])
async def test_what_the_guardian_blocks_is_not_touched_under_another_name(fl, blocked, app):
    window = W(5, "Vault", app.lower(), app)
    for windows in ([], [window]):
        rig = Rig(fl, windows, running=[app.lower()], fg=5, blocked=(blocked,),
                  apps=[A(app.lower(), app)])
        for said in (f"open {app}", f"switch to {app}", f"maximize {app}", f"close {app}",
                     "minimize this", "close this"):
            assert await rig.lane.try_handle(said) is None
        assert rig.did == []


async def test_start_screen_sharing_is_about_the_call(fl):
    sharing = [A("screen sharing", "Screen Sharing")]
    for said in ("start screen sharing", "please start the screen sharing now"):
        assert fl.parse(said) is None
    assert fl.split_open_prefix("start screen sharing and mute my microphone") is None
    rig = Rig(fl, apps=sharing)
    assert (await rig.lane.try_handle("open screen sharing")).summary == "Opened Screen Sharing"


@windows_only
def test_starting_something_is_as_it_was_on_windows():
    assert on_windows.parse("start screen sharing").target == "screen sharing"
    intent, rest = on_windows.split_open_prefix("start screen sharing and mute me")
    assert (intent.kind, intent.target, rest) == ("open", "screen sharing", "mute me")


async def test_a_launch_that_fails_goes_to_claude(fl):
    assert await Rig(fl, launch_ok=False).lane.try_handle("open spotify") is None


async def test_a_stop_opens_nothing(fl):
    rig = Rig(fl)
    assert await rig.lane.try_handle("open spotify", aborted=lambda: True) is None
    assert rig.did == []


async def test_open_then_hands_over_the_rest(fl):
    result, rest = await Rig(fl).lane.open_then("open Wörterbuch and look up Größe")
    assert result.summary == "Opened Wörterbuch" and rest == "look up Größe"


async def test_installed_apps_are_looked_up_once(fl):
    rig = Rig(fl)
    await rig.lane.try_handle("open spotify")
    await rig.lane.try_handle("open notes")
    assert rig.scans == 1


async def test_a_page_title_still_opens_when_no_app_has_the_name(fl):
    rig = Rig(fl, [W(1, "Inbox - Gmail - Google Chrome", "google chrome")])
    assert (await rig.lane.try_handle("open gmail")).summary == "Switched to Gmail"


# -------------------------------------------------------------- switch, resize and close

async def test_switch_opens_a_window_only_for_an_app_that_runs(fl):
    rig = Rig(fl, running=["spotify"])
    assert (await rig.lane.try_handle("switch to spotify", mid_task=True)).ok
    assert await rig.lane.try_handle("switch to notes") is None
    assert rig.did == [("launch", "/Applications/spotify.app")]


@pytest.mark.parametrize("said", ["close notizen", "close notes", "close the notes window"])
async def test_windows_go_by_either_name_of_their_app(fl, said):
    rig = Rig(fl, [W(1, "Notizen - Google Chrome", "google chrome", "Google Chrome"),
                   W(2, "Einkauf", "notes", "Notizen")])
    assert (await rig.lane.try_handle(said)).ok
    assert rig.did == [("close", 2)]


async def test_close_this_folder_is_finders(fl):
    rig = Rig(fl, [W(3, "Downloads", "finder", "Finder")])
    assert (await rig.lane.try_handle("close this folder")).summary == "Closed Finder"
    assert rig.did == [("close", 3)]


async def test_maximize_and_minimize(fl):
    rig = Rig(fl, [W(1, "Inbox", "google chrome", "Google Chrome")], fg=1)
    assert (await rig.lane.try_handle("maximize chrome")).summary == "Maximized Chrome"
    assert (await rig.lane.try_handle("minimize this")).summary == "Minimized the window"
    assert rig.did == [("maximize", 1), ("minimize", 1)]


@pytest.mark.parametrize("process", [
    "terminal", "iterm2", "ghostty", "warp", "mail", "airmail 5", "messages", "slack", "slack 2",
    "microsoft teams", "microsoft teams (work or school)", "msteams", "discord canary",
    "discord ptb", "whatsapp web", "telegram lite", "zoom.us"])
async def test_a_shell_or_a_chat_is_never_closed_blindly(fl, process):
    rig = Rig(fl, [W(7, "Window", process)], fg=7)
    assert await rig.lane.try_handle("close this") is None
    assert rig.did == []


# -------------------------------------------------------------------- the installed apps

@pytest.fixture
def apps(monkeypatch):
    class Bundle:
        @staticmethod
        def preferredLocalizationsFromArray_forPreferences_(available, wanted):
            return [x for x in wanted if x in available] or list(available)[:1]

    class Dictionary:
        @staticmethod
        def dictionaryWithContentsOfFile_(path):
            try:
                with open(path, "rb") as fh:
                    return plistlib.load(fh)
            except OSError:
                return None

    def shown(path):
        return path.replace("\\", "/").rsplit("/", 1)[1].removesuffix(".app")

    manager = SimpleNamespace(displayNameAtPath_=shown)
    workspace = SimpleNamespace(front=None, running=[])
    workspace.frontmostApplication = lambda: workspace.front
    workspace.runningApplications = lambda: workspace.running
    module = mac_fakes.load(
        monkeypatch, "apps",
        objc=SimpleNamespace(autorelease_pool=contextlib.nullcontext),
        AppKit=SimpleNamespace(NSApplicationActivationPolicyRegular=0,
                               NSWorkspace=SimpleNamespace(sharedWorkspace=lambda: workspace)),
        Foundation=SimpleNamespace(
            NSBundle=Bundle, NSDictionary=Dictionary,
            NSFileManager=SimpleNamespace(defaultManager=lambda: manager),
            NSLocale=SimpleNamespace(preferredLanguages=lambda: ["de", "en"])))
    module.workspace = workspace
    return module


def bundle(folder, name, info=None, *, table=None, german=None):
    contents = folder / f"{name}.app" / "Contents"
    (contents / "Resources").mkdir(parents=True)
    (contents / "Info.plist").write_bytes(plistlib.dumps(info or {}))
    if table:
        (contents / "Resources" / "InfoPlist.loctable").write_bytes(plistlib.dumps(table))
    if german:
        (contents / "Resources" / "de.lproj").mkdir()
        (contents / "Resources" / "de.lproj" / "InfoPlist.strings").write_bytes(
            plistlib.dumps(german))


def test_apps_have_all_the_names_people_use(apps, tmp_path, monkeypatch):
    bundle(tmp_path, "Calculator", {"CFBundleName": "Calculator"},
           table={"LocProvenance": {}, "en": {"CFBundleDisplayName": "Calculator"},
                  "de": {"CFBundleDisplayName": "Rechner", "CFBundleName": "Rechner"}})
    bundle(tmp_path, "Visual Studio Code", {"CFBundleName": "Code"})
    bundle(tmp_path / "Suite 2026", "Painter", german={"CFBundleName": "Maler"})
    bundle(tmp_path, "\u200eWhatsApp")
    bundle(tmp_path, "tandem")
    (tmp_path / "Broken.app").mkdir()
    (tmp_path / "notes.txt").write_text("x")
    monkeypatch.setattr(apps, "_FOLDERS", (str(tmp_path), str(tmp_path / "missing")))
    found = {a.process: a.names for a in apps.scan()}
    assert found == {
        "finder": ("Finder",), "calculator": ("Rechner", "Calculator"),
        "visual studio code": ("Visual Studio Code", "Code"), "painter": ("Painter", "Maler"),
        "whatsapp": ("WhatsApp",), "broken": ("Broken",)}


def running(path, policy=0):
    return SimpleNamespace(bundleURL=lambda: SimpleNamespace(path=lambda: path),
                           isFinishedLaunching=lambda: True, activationPolicy=lambda: policy)


def test_opening_uses_no_shell_and_keeps_our_environment_to_ourselves(apps, monkeypatch):
    calls = []

    def run(command, **kw):
        calls.append((command, kw))
        apps.workspace.front = running("/Applications/A; rm.app")
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(apps.subprocess, "run", run)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "not a real one")
    monkeypatch.setenv("LANG", "de_DE.UTF-8")
    assert apps.launch(apps.App("/Applications/A; rm.app", "a; rm", ("A",)))
    (command, kw), = calls
    assert command == ["/usr/bin/open", "-a", "/Applications/A; rm.app"]
    assert "shell" not in kw and kw["timeout"] and "LANG" in kw["env"]
    assert "ANTHROPIC_API_KEY" not in kw["env"]


@pytest.mark.parametrize("outcome", [1, subprocess.TimeoutExpired("open", 1), OSError()])
def test_an_app_macos_did_not_open(apps, monkeypatch, outcome):
    def run(*_a, **_k):
        if isinstance(outcome, Exception):
            raise outcome
        return SimpleNamespace(returncode=outcome)

    monkeypatch.setattr(apps.subprocess, "run", run)
    assert apps.launch(apps.App("/Applications/A.app", "a", ("A",))) is False


def test_waiting_for_an_app_ends(apps, monkeypatch):
    app = apps.App("/Applications/A.app", "a", ("A",))
    monkeypatch.setattr(apps, "open_bundle", lambda path: True)
    monkeypatch.setattr(apps, "_FRONT_S", 0.01)
    assert apps.launch(app) is False
    apps.workspace.running = [running("/Applications/A.app")]
    assert apps.launch(app, lambda: True)  # starting, but not in front yet
    monkeypatch.setattr(apps, "_FRONT_S", 60)
    apps.workspace.running = [running("/Applications/A.app", policy=1)]
    assert apps.launch(app)  # lives in the menu bar


def test_voice_hears_the_installed_apps_without_reading_them(fl, apps, tmp_path, monkeypatch):
    for name in ("Spotify", "\u200eWhatsApp", "tandem"):
        bundle(tmp_path, name)
    monkeypatch.setattr(apps, "_FOLDERS", (str(tmp_path),))
    monkeypatch.setattr(apps, "_names", lambda path: pytest.fail("that takes too long"))
    monkeypatch.setattr(fl, "_mac_apps", lambda: apps)
    heard = fl.scan_start_menu()
    assert heard[0] == "Finder" and heard[-2:] == ["Spotify", "WhatsApp"]
