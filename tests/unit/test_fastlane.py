"""Fast lane: parser table, resolver against fake windows, try_handle with fake actuators."""

from __future__ import annotations

import pytest

from tandem import fastlane as fl
from tandem.contracts import BatchOutcome
from tandem.fastlane import FastLane, parse
from tandem.host import windows

from .marks import windows_only

WindowInfo = windows.WindowInfo


def W(hwnd: int, title: str, process: str, *, aumid: str | None = None,
      minimized: bool = False, elevated: bool = False) -> WindowInfo:
    return WindowInfo(hwnd, title, 1000 + hwnd, process, aumid, minimized, elevated)


# ---------------------------------------------------------------------------- parser

def _sig(text: str) -> tuple[str, str | None] | None:
    i = parse(text)
    return None if i is None else (i.kind, i.target)


@pytest.mark.parametrize("text,kind,target", [
    ("open outlook", "open", "outlook"),
    ("Open Outlook.", "open", "outlook"),
    ("launch Spotify", "open", "spotify"),
    ("start notepad", "open", "notepad"),
    ("please open the calculator app", "open", "calculator"),
    ("can you open chrome for me", "open", "chrome"),
    ("Could you please launch visual studio code?", "open", "visual studio code"),
    ("hey claude, open slack".replace(",", ""), "open", "slack"),
    ("open file explorer", "open", "file explorer"),
    ("open up discord", "open", "discord"),
    ("switch to outlook", "switch", "outlook"),
    ("Switch to Chrome!", "switch", "chrome"),
    ("go to slack", "switch", "slack"),
    ("show the terminal window", "switch", "terminal"),
    ("switch to my notepad", "switch", "notepad"),
    ("bring up zoom", "switch", "zoom"),
    ("minimize this", "minimize", None),
    ("minimise", "minimize", None),
    ("minimize this window", "minimize", None),
    ("minimize chrome", "minimize", "chrome"),
    ("maximize this", "maximize", None),
    ("maximize the window please", "maximize", None),
    ("maximize outlook", "maximize", "outlook"),
])
def test_parse_targets(text, kind, target):
    assert _sig(text) == (kind, target)


def _keys(text: str) -> tuple[tuple[str, object], ...] | None:
    i = parse(text)
    if i is None or i.kind != "keys":
        return None
    return i.actions[0]


@pytest.mark.parametrize("text,combo", [
    ("copy", "ctrl+c"), ("Copy that", "ctrl+c"), ("please copy", "ctrl+c"),
    ("paste", "ctrl+v"), ("paste it", "ctrl+v"),
    ("undo", "ctrl+z"), ("undo that.", "ctrl+z"),
    ("redo", "ctrl+y"), ("select all", "ctrl+a"), ("Select all!", "ctrl+a"),
    ("save", "ctrl+s"), ("save it", "ctrl+s"), ("save the file", "ctrl+s"),
    ("new tab", "ctrl+t"), ("open a new tab", "ctrl+t"), ("open new tab", "ctrl+t"),
    ("page down", "page_down"), ("page up", "page_up"),
    ("go back", "alt+left"), ("go forward", "alt+right"),
    ("can you go back for me", "alt+left"),
])
@windows_only
def test_parse_keys(text, combo):
    assert _keys(text) == (("action", "key"), ("text", combo))


@pytest.mark.parametrize("text,direction,amount", [
    ("scroll down", "down", 5), ("scroll up", "up", 5),
    ("scroll down 10", "down", 10), ("scroll up 3 times", "up", 3),
    ("scroll down a bit", "down", 2), ("scroll up a little", "up", 2),
    ("scroll down a lot", "down", 15), ("Scroll down, please".replace(",", ""), "down", 5),
    ("scroll down 99", "down", 50),
])
def test_parse_scroll(text, direction, amount):
    i = parse(text)
    assert i is not None and i.kind == "keys"
    assert dict(i.actions[0]) == {
        "action": "scroll", "scroll_direction": direction, "scroll_amount": amount}


@pytest.mark.parametrize("text", [
    # compound / conditional / needs judgement
    "open the settings page in chrome",
    "open chrome and search for cats",
    "open outlook and send an email to bob",
    "open chrome, then go to gmail",
    "switch to chrome if it is open",
    "open outlook when the meeting starts",
    "copy this and paste it into notepad",
    "scroll down until you see the footer",
    "scroll down and click login",
    "paste it into the search box",
    "save as pdf",
    "go back to the previous page and refresh",
    "go back to chrome",
    # destructive / never handled
    "close tab", "close all", "close everything", "quit outlook", "exit",
    "close this tab", "close the tab", "close all windows", "close the file",
    "close chrome and firefox", "close chrome then open notepad", "close github.com",
    "close https://example.com", "close the downloads folder", "close all of chrome",
    "close it all", "close c:/windows", "close the window and save",
    "delete the file", "open the delete dialog", "kill notepad",
    "minimize all", "minimize everything", "show me the desktop", "show desktop",
    # sending / buying / passwords / free text
    "send it", "send the email", "buy this", "open password manager",
    "type hello world", "open my passwords",
    # urls / paths / files
    "open google.com", "go to https://example.com", "open c:/windows", "open report.docx",
    "open the file report", "open the downloads folder",
    # degenerate
    "", "   ", "open", "start", "switch to", "show", "open the", "start menu", "open a new window",
    "hello there", "what time is it", "scroll", "scroll left", "scroll to the top",
    "open a b c d e f", "x" * 300,
])
def test_parse_rejects(text):
    assert parse(text) is None


def test_parse_non_string():
    assert parse(None) is None  # type: ignore[arg-type]


def test_parse_case_and_punctuation_insensitive():
    assert parse("  OPEN   OUTLOOK!!! ") == parse("open outlook")


# ---------------------------------------------------------------------------- resolver

CHROME = W(1, "Inbox - Gmail - Google Chrome", "chrome")
CHROME2 = W(2, "GitHub - Google Chrome", "chrome")
OUTLOOK = W(3, "Inbox - me@x.com - Outlook", "outlook")
CODE = W(4, "fastlane.py - tandem - Visual Studio Code", "code")
NOTEPAD = W(5, "Untitled - Notepad", "notepad")
NOTEPAD2 = W(6, "*notes - Notepad", "notepad")
TERM = W(7, "PowerShell", "windowsterminal")
CALC_AUMID = "Microsoft.WindowsCalculator_8wekyb3d8bbwe!App"
CALC = W(8, "Calculator", "applicationframehost", aumid=CALC_AUMID)
CALC_REAL = W(9, "Calculator", "calculatorapp", aumid=CALC_AUMID)
ADMIN = W(10, "Task Manager", "taskmgr", elevated=True)
ALL = [CHROME, CHROME2, OUTLOOK, CODE, NOTEPAD, NOTEPAD2, TERM, CALC, ADMIN]


@pytest.mark.parametrize("query,expected", [
    ("outlook", OUTLOOK),
    ("chrome", CHROME),          # two chrome windows: topmost of the app
    ("google chrome", CHROME),
    ("vs code", CODE),
    ("visual studio code", CODE),
    ("code", CODE),
    ("notepad", NOTEPAD),
    ("terminal", TERM),
    ("calculator", CALC),        # packaged: host window, matched by title/AUMID
    ("gmail", CHROME),           # title word
    ("outlok", OUTLOOK),         # typo
])
@windows_only
def test_resolve_window_hits(query, expected):
    assert fl.resolve_window(query, ALL) is expected


@pytest.mark.parametrize("query", ["slack", "photoshop", "zzzz", "task manager", "win"])
def test_resolve_window_misses(query):
    assert fl.resolve_window(query, ALL) is None


def test_resolve_window_ambiguous_between_apps():
    wins = [W(1, "Notes - Google Chrome", "chrome"), W(2, "Notes - Notepad", "notepad")]
    assert fl.resolve_window("notes", wins) is None


@windows_only
def test_resolve_window_alias_beats_title_mention():
    wins = [W(1, "Word Count - Notepad", "notepad"), W(2, "Document1 - Word", "winword")]
    assert fl.resolve_window("word", wins) is wins[1]


def test_resolve_window_packaged_by_real_process():
    assert fl.resolve_window("calculator", [CALC_REAL]) is CALC_REAL


def test_resolve_window_aumid_only():
    w = W(1, "Rechner", "applicationframehost",
          aumid="Microsoft.WindowsCalculator_8wekyb3d8bbwe!App")
    assert fl.resolve_window("calculator", [w]) is w


def test_resolve_window_empty():
    assert fl.resolve_window("outlook", []) is None


def test_start_entry_resolution():
    names = ["Outlook", "Visual Studio Code", "Uninstall Outlook", "Zoom Workplace",
             "Word", "Microsoft Word Help"]
    assert fl.resolve_start_entry("outlook", names) == "Outlook"
    assert fl.resolve_start_entry("vs code", names) is None  # alias is for windows only
    assert fl.resolve_start_entry("visual studio code", names) == "Visual Studio Code"
    assert fl.resolve_start_entry("zoom", names) == "Zoom Workplace"
    assert fl.resolve_start_entry("word", names) == "Word"
    assert fl.resolve_start_entry("foobar", names) is None
    assert fl.resolve_start_entry("uninstall outlook", names) is None


def test_start_entry_ambiguous():
    assert fl.resolve_start_entry("office", ["Office Tools", "Office Lens"]) is None


# ---------------------------------------------------------------------------- try_handle

class Rig:
    def __init__(self, windows, *, status="completed", activate_ok=True, start=None):
        self.windows = windows
        self.batches: list[list[dict]] = []
        self.activated: list[int] = []
        self.minimized: list[int] = []
        self.maximized: list[int] = []
        self.status = status
        self.activate_ok = activate_ok
        self.fg = 0
        self.lane = FastLane(
            None, None, None,
            run_actions=self.run,
            list_windows=lambda: self.windows,
            activate=self.activate,
            minimize=lambda h: self.minimized.append(h) or True,
            maximize=lambda h: self.maximized.append(h) or True,
            foreground=lambda: self.fg,
            start_menu_names=lambda: start if start is not None else ["Spotify", "Slack"],
        )

    async def run(self, actions):
        self.batches.append(actions)
        return BatchOutcome(self.status, "all ran" if self.status == "completed" else "nope")  # type: ignore[arg-type]

    def activate(self, hwnd):
        self.activated.append(hwnd)
        return self.activate_ok


async def test_not_a_fast_intent_returns_none():
    rig = Rig(ALL)
    assert await rig.lane.try_handle("open the settings page in chrome") is None
    assert rig.batches == [] and rig.activated == []


async def test_switch_activates_without_input():
    rig = Rig(ALL)
    r = await rig.lane.try_handle("switch to outlook")
    assert r is not None and r.handled and r.ok and r.summary == "Switched to Outlook"
    assert rig.activated == [OUTLOOK.hwnd] and rig.batches == []
    assert r.elapsed_ms >= 0


async def test_switch_unknown_or_ambiguous_falls_back():
    rig = Rig([W(1, "Notes - Google Chrome", "chrome"), W(2, "Notes - Notepad", "notepad")])
    assert await rig.lane.try_handle("switch to notes") is None
    assert await rig.lane.try_handle("switch to slack") is None
    assert rig.activated == []


async def test_switch_activation_failure_falls_back():
    rig = Rig(ALL, activate_ok=False)
    assert await rig.lane.try_handle("switch to outlook") is None


async def test_switch_never_targets_elevated():
    rig = Rig([ADMIN])
    assert await rig.lane.try_handle("switch to task manager") is None
    assert rig.activated == []


@windows_only
async def test_open_existing_window_switches():
    rig = Rig(ALL)
    r = await rig.lane.try_handle("open chrome")
    assert r is not None and r.summary == "Switched to Chrome"
    assert rig.activated == [CHROME.hwnd] and rig.batches == []


@windows_only
async def test_open_launches_via_start_menu():
    rig = Rig(ALL)
    r = await rig.lane.try_handle("please launch spotify")
    assert r is not None and r.ok and r.summary == "Opened Spotify"
    assert rig.batches == [[
        {"action": "key", "text": "super"},
        {"action": "wait", "duration": 0.4},
        {"action": "type", "text": "Spotify"},
        {"action": "wait", "duration": 0.8},
        {"action": "key", "text": "Return"},
    ]]
    assert rig.activated == []


async def test_open_unknown_app_falls_back_instead_of_web_search():
    rig = Rig(ALL)
    assert await rig.lane.try_handle("open frobnicator") is None
    assert rig.batches == []


async def test_open_ambiguous_running_apps_does_not_launch():
    rig = Rig([W(1, "Notes - Google Chrome", "chrome"), W(2, "Notes - Notepad", "notepad")],
              start=["Notes"])
    assert await rig.lane.try_handle("open notes") is None
    assert rig.batches == []


@windows_only
async def test_start_menu_cache_reused():
    calls = []
    rig = Rig([])
    rig.lane._start_menu_names = lambda: calls.append(1) or ["Spotify"]
    await rig.lane.try_handle("open spotify")
    await rig.lane.try_handle("open spotify")
    assert len(calls) == 1


@windows_only
async def test_keys_go_through_run_actions():
    rig = Rig(ALL)
    r = await rig.lane.try_handle("undo")
    assert r is not None and r.summary == "Undid that"
    assert rig.batches == [[{"action": "key", "text": "ctrl+z"}]]
    r = await rig.lane.try_handle("scroll down a lot")
    assert rig.batches[-1] == [
        {"action": "scroll", "scroll_direction": "down", "scroll_amount": 15}]
    assert r is not None and r.summary == "Scrolled down"


async def test_failed_batch_is_reported_not_resent():
    rig = Rig(ALL, status="blocked")
    r = await rig.lane.try_handle("paste")
    assert r is not None and r.handled and not r.ok and r.summary == "nope"


async def test_a_step_the_user_did_themselves_is_not_told_in_words_meant_for_claude():
    r = await Rig(ALL, status="handoff").lane.try_handle("paste")
    assert r is not None and r.ok and r.summary == "You did that one yourself"


async def test_minimize_this_uses_foreground():
    rig = Rig(ALL)
    rig.fg = NOTEPAD.hwnd
    r = await rig.lane.try_handle("minimize this")
    assert r is not None and r.summary == "Minimized the window"
    assert rig.minimized == [NOTEPAD.hwnd]


async def test_minimize_this_ignores_unlisted_foreground():
    rig = Rig(ALL)
    rig.fg = 999  # e.g. tandem's own overlay or the desktop
    assert await rig.lane.try_handle("minimize this") is None
    assert rig.minimized == []


async def test_maximize_named():
    rig = Rig(ALL)
    r = await rig.lane.try_handle("maximize outlook")
    assert r is not None and r.summary == "Maximized Outlook"
    assert rig.maximized == [OUTLOOK.hwnd]


async def test_exceptions_fall_back_to_claude():
    rig = Rig(ALL)

    def boom():
        raise OSError("x")

    rig.lane._list_windows = boom
    assert await rig.lane.try_handle("switch to outlook") is None


# ------------------------------------------------------------------- split_open_prefix

@pytest.mark.parametrize("text,kind,target,rest", [
    ("open notepad and write a haiku about snow", "open", "notepad", "write a haiku about snow"),
    ("Hey, open Chrome then search for flights to Delhi", "open", "chrome",
     "search for flights to Delhi"),
    ("open chrome, search for flights to Delhi", "open", "chrome", "search for flights to Delhi"),
    ("open chrome, and then search for flights", "open", "chrome", "search for flights"),
    ("open chrome and then search for flights", "open", "chrome", "search for flights"),
    ("open chrome, then type hello world", "open", "chrome", "type hello world"),
    ("launch spotify and play some jazz", "open", "spotify", "play some jazz"),
    ("start notepad and type Hello There", "open", "notepad", "type Hello There"),
    ("please open the calculator app and add 2 and 2", "open", "calculator", "add 2 and 2"),
    ("hey claude, open slack and message Alex hi", "open", "slack", "message Alex hi"),
    ("Okay open visual studio code and create a new file", "open", "visual studio code",
     "create a new file"),
    ("can you open file explorer and show downloads", "open", "file explorer", "show downloads"),
    ("switch to outlook and read my latest mail", "switch", "outlook", "read my latest mail"),
    ("go to chrome then open a new window", "switch", "chrome", "open a new window"),
    ("open up discord and join the voice channel", "open", "discord", "join the voice channel"),
    ("OPEN NOTEPAD AND Write Notes Now", "open", "notepad", "Write Notes Now"),
    ("open notepad and write a, b and c", "open", "notepad", "write a, b and c"),
])
def test_split_open_prefix_hits(text, kind, target, rest):
    got = fl.split_open_prefix(text)
    assert got is not None
    intent, remainder = got
    assert (intent.kind, intent.target, remainder) == (kind, target, rest)


@pytest.mark.parametrize("text", [
    "open the file and print it",
    "close chrome and open edge",
    "open notepad",
    "open notepad and",
    "open notepad and write",       # one-word remainder is ambiguous, leave to Claude
    "open notepad, ",
    "write a haiku and open notepad",
    "open chrome.com and search flights",
    "open my email and reply to Alex",
    "open all windows and close them",
    "open the settings page and scroll down",
    "delete everything and open notepad",
    "",
    "   ",
    "hey claude",
    "open and write something",
    "open some random long application name here and then go",
])
def test_split_open_prefix_misses(text):
    assert fl.split_open_prefix(text) is None


def test_split_open_prefix_non_string_and_huge():
    assert fl.split_open_prefix(None) is None  # type: ignore[arg-type]
    assert fl.split_open_prefix("open notepad and " + "x " * 400) is None


# ---------------------------------------------------------------- open_then / mid_task

async def test_open_then_switches_and_returns_remainder():
    rig = Rig(ALL)
    got = await rig.lane.open_then("open outlook and read my latest mail")
    assert got is not None
    result, rest = got
    assert result.ok and result.summary == "Switched to Outlook"
    assert rest == "read my latest mail"
    assert rig.activated == [OUTLOOK.hwnd] and rig.batches == []


@windows_only
async def test_open_then_launches_via_start_menu():
    rig = Rig([], start=["Spotify"])
    got = await rig.lane.open_then("open spotify and play some jazz")
    assert got is not None and got[1] == "play some jazz"
    assert got[0].summary == "Opened Spotify" and len(rig.batches) == 1


async def test_open_then_none_when_not_splittable_or_unresolved():
    rig = Rig(ALL)
    assert await rig.lane.open_then("open outlook") is None
    assert await rig.lane.open_then("open zzzzapp and do something useful") is None
    assert rig.activated == [] and rig.batches == []


async def test_open_then_none_when_activation_fails():
    rig = Rig(ALL, activate_ok=False)
    assert await rig.lane.open_then("switch to outlook and read my mail") is None


async def test_mid_task_allows_window_intents():
    rig = Rig(ALL)
    r = await rig.lane.try_handle("switch to outlook", mid_task=True)
    assert r is not None and r.ok
    r = await rig.lane.try_handle("maximize outlook", mid_task=True)
    assert r is not None and rig.maximized == [OUTLOOK.hwnd]


@pytest.mark.parametrize("text", ["copy", "paste that", "scroll down", "undo", "new tab"])
async def test_mid_task_blocks_input_intents(text):
    rig = Rig(ALL)
    assert await rig.lane.try_handle(text, mid_task=True) is None
    assert rig.batches == []
    r = await rig.lane.try_handle(text)  # same text is fine when idle
    assert r is not None and len(rig.batches) == 1


# ---------------------------------------------------------------------------- close

@pytest.mark.parametrize("text,target", [
    ("close chrome", "chrome"),
    ("Close Chrome.", "chrome"),
    ("close the notepad", "notepad"),
    ("please close outlook", "outlook"),
    ("can you close slack for me", "slack"),
    ("close the windows explorer", "file explorer"),
    ("close windows explorer", "file explorer"),
    ("close explorer", "file explorer"),
    ("close file explorer", "file explorer"),
    ("close the file explorer window", "file explorer"),
    ("close this folder", "file explorer"),
    ("close visual studio code", "visual studio code"),
    ("close this", None),
    ("close this window", None),
    ("close", None),
    ("hey claude close the current window", None),
])
@windows_only
def test_parse_close(text, target):
    assert _sig(text) == ("close", target)


def test_quit_is_not_close():
    assert parse("quit chrome") is None


class CloseRig:
    def __init__(self, windows, *, fg=0, close_ok=True, **kw):
        self.windows = windows
        self.fg = fg
        self.closed: list[int] = []
        self.close_ok = close_ok
        self.lane = FastLane(
            None, None, None,
            run_actions=self.run,
            list_windows=lambda: self.windows,
            foreground=lambda: self.fg,
            close=self.close,
            **kw,
        )

    async def run(self, actions):  # pragma: no cover - close must never inject input
        raise AssertionError("close must not run actions")

    def close(self, hwnd):
        self.closed.append(hwnd)
        return self.close_ok


EXPLORER = W(11, "Downloads", "explorer")
EXPLORER2 = W(12, "Documents", "explorer")
ADMIN_EXPLORER = W(13, "Windows", "explorer", elevated=True)


@windows_only
async def test_close_explorer_posts_to_topmost_only():
    rig = CloseRig([EXPLORER, CHROME, EXPLORER2])
    r = await rig.lane.try_handle("close the windows explorer")
    assert r is not None and r.ok and r.summary == "Closed File Explorer"
    assert rig.closed == [EXPLORER.hwnd]


async def test_close_named_app_topmost_window_only():
    rig = CloseRig(ALL)
    r = await rig.lane.try_handle("close chrome")
    assert r is not None and r.summary == "Closed Chrome"
    assert rig.closed == [CHROME.hwnd]


async def test_close_ambiguous_or_unknown_falls_back():
    rig = CloseRig([W(1, "Notes - Google Chrome", "chrome"), W(2, "Notes - Notepad", "notepad")])
    assert await rig.lane.try_handle("close notes") is None
    assert await rig.lane.try_handle("close slack") is None
    assert rig.closed == []


async def test_close_never_targets_elevated():
    rig = CloseRig([ADMIN, ADMIN_EXPLORER])
    assert await rig.lane.try_handle("close task manager") is None
    assert await rig.lane.try_handle("close explorer") is None
    assert rig.closed == []


async def test_close_this_uses_foreground():
    rig = CloseRig(ALL, fg=NOTEPAD.hwnd)
    r = await rig.lane.try_handle("close this window")
    assert r is not None and r.summary == "Closed the window"
    assert rig.closed == [NOTEPAD.hwnd]


async def test_close_this_ignores_unlisted_or_elevated_foreground():
    rig = CloseRig(ALL, fg=999)  # tandem's own overlay, desktop
    assert await rig.lane.try_handle("close this") is None
    rig.fg = ADMIN.hwnd
    assert await rig.lane.try_handle("close this") is None
    rig.fg = 0
    assert await rig.lane.try_handle("close this") is None
    assert rig.closed == []


async def test_close_post_failure_falls_back():
    rig = CloseRig(ALL, close_ok=False)
    assert await rig.lane.try_handle("close chrome") is None


async def test_close_disabled_by_allow_close_false():
    rig = CloseRig(ALL, fg=NOTEPAD.hwnd, allow_close=False)
    assert await rig.lane.try_handle("close chrome") is None
    assert await rig.lane.try_handle("close this") is None
    assert rig.closed == []


async def test_close_allowed_mid_task():
    rig = CloseRig(ALL)
    r = await rig.lane.try_handle("close outlook", mid_task=True)
    assert r is not None and rig.closed == [OUTLOOK.hwnd]


@pytest.mark.parametrize("process", ["windowsterminal", "powershell", "slack", "olk"])
@windows_only
async def test_blind_close_refuses_terminals_and_messaging(process):
    win = W(77, "Window", process)
    rig = CloseRig([win], fg=77)
    assert await rig.lane.try_handle("close this") is None
    assert rig.closed == []


async def test_mid_task_never_closes_blindly_or_launches():
    rig = CloseRig(ALL, fg=NOTEPAD.hwnd)
    assert await rig.lane.try_handle("close this", mid_task=True) is None
    assert rig.closed == []
    rig2 = Rig([], start=["Spotify"])
    assert await rig2.lane.try_handle("open spotify", mid_task=True) is None
    assert rig2.batches == []


@pytest.mark.parametrize("text", ["close the report", "close chat", "minimize the report"])
async def test_close_and_minimize_ignore_fuzzy_title_matches(text):
    wins = [W(1, "Quarterly report.docx - Word", "winword"),
            W(2, "ChatGPT chat - Google Chrome", "chrome")]
    rig = CloseRig(wins, minimize=lambda h: pytest.fail("minimized"))
    assert await rig.lane.try_handle(text) is None
    assert rig.closed == []


async def test_close_accepts_an_exact_title():
    rig = CloseRig([W(3, "Scratchpad", "python")])
    assert await rig.lane.try_handle("close scratchpad") is not None
    assert rig.closed == [3]


@pytest.mark.parametrize("text", ["close 1password", "switch to 1password", "open 1password",
                                  "minimize 1password", "maximize 1password", "close this",
                                  "minimize this", "maximize this"])
async def test_window_intents_refuse_blocked_processes(text):
    def never(h):
        pytest.fail("touched a blocked window")

    rig = CloseRig([W(5, "1Password", "1password")], fg=5, activate=never, minimize=never,
                   maximize=never)
    assert await rig.lane.try_handle(text) is None
    assert rig.closed == []


async def test_failure_log_leaves_out_what_was_said(caplog):
    def boom():
        raise RuntimeError("nope")

    lane = FastLane(run_actions=None, list_windows=boom)  # type: ignore[arg-type]
    with caplog.at_level("INFO"):
        assert await lane.try_handle("close secretproject") is None
    assert "secretproject" not in caplog.text and "close" in caplog.text


@pytest.mark.parametrize("text", ["close note", "close team", "minimize note", "maximize pad"])
async def test_strict_match_refuses_part_of_a_process_name(text):
    def never(h):
        pytest.fail("acted")

    rig = CloseRig([W(1, "Untitled", "notepad"), W(2, "Chat", "ms-teams")], minimize=never,
                   maximize=never)
    assert await rig.lane.try_handle(text) is None
    assert rig.closed == []


@pytest.mark.parametrize("text,hwnd", [("close notepad", 1), ("close teams", 2)])
async def test_strict_match_takes_app_names(text, hwnd):
    rig = CloseRig([W(1, "Untitled", "notepad"), W(2, "Chat", "ms-teams")])
    assert await rig.lane.try_handle(text) is not None
    assert rig.closed == [hwnd]


@pytest.mark.parametrize("text", ["switch to outlook", "minimize outlook", "maximize outlook",
                                  "open outlook"])
async def test_a_stop_while_looking_at_windows_leaves_them_alone(text):
    rig = Rig(ALL)
    assert await rig.lane.try_handle(text, aborted=lambda: True) is None
    assert rig.activated == rig.minimized == rig.maximized == [] and rig.batches == []


async def test_a_stop_while_looking_at_windows_closes_nothing():
    rig = CloseRig(ALL)
    assert await rig.lane.try_handle("close chrome", aborted=lambda: True) is None
    assert rig.closed == []


async def test_a_stop_before_open_then_opens_nothing():
    rig = Rig(ALL)
    assert await rig.lane.open_then("open spotify and play jazz", aborted=lambda: True) is None
    assert rig.batches == [] and rig.activated == []


@pytest.mark.parametrize("text", ["minimize this", "maximize this window"])
async def test_mid_task_this_is_claudes_window_not_a_target(text):
    rig = Rig(ALL)
    rig.fg = NOTEPAD.hwnd
    assert await rig.lane.try_handle(text, mid_task=True) is None
    assert rig.minimized == rig.maximized == []
