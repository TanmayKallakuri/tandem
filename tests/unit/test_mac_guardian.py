"""The safety gate as a Mac loads it. The Windows rules are in test_guardian.py."""

from __future__ import annotations

import dataclasses
import time
from collections.abc import Iterator
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

from tandem.contracts import Action, Review, TargetInfo, Verdict

from .test_mac_config import as_on_a_mac

OWN = 4242
V = Verdict


@pytest.fixture(scope="module")
def loaded() -> Iterator[SimpleNamespace]:
    with as_on_a_mac("config", "guardian") as modules:
        yield modules


@pytest.fixture(scope="module")
def rules(loaded) -> ModuleType:
    return loaded.guardian


@pytest.fixture(scope="module")
def judge(loaded) -> Any:
    """``judge(step, target, foreground)``: the verdict, or with ``full=True`` the review."""
    guardian = loaded.guardian.Guardian(loaded.config.GuardianConfig(), own_pid=OWN)

    def ask(step: Action, target: TargetInfo | None, front: TargetInfo,
            full: bool = False) -> Any:
        review = guardian.review_step(step, target, front)
        return review if full else review.verdict

    return ask


def fg(app: str = "textedit", title: str = "Untitled", sort: str = "") -> TargetInfo:
    return TargetInfo(name=title, control_type="WindowControl", process_name=app,
                      process_id=100, window_title=title, window_class=sort)


def on(name: str, kind: str = "Button", app: str = "textedit", **kw: Any) -> TargetInfo:
    return TargetInfo(name=name, control_type=f"{kind}Control", process_name=app,
                      process_id=100, **kw)


def key(combo: str) -> Action:
    return Action("key", text=combo)


def write(text: str) -> Action:
    return Action("type", text=text)


CLICK = Action("left_click", coordinate=(1, 1))
DOUBLE = Action("double_click", coordinate=(1, 1))
BOX = on("Body", "Edit")


# ------------------------------------------------------------------ apps Claude leaves alone


@pytest.mark.parametrize("app", [
    "1password", "1password 7", "1Password.app", "bitwarden", "keepassxc", "passwords",
    "keychain access", "proton pass", "securityagent", "securityagent.bundle",
    "coreautha.bundle", "loginwindow",
])
def test_blocked_apps(judge, app):
    for step in (CLICK, write("hi"), key("a"), key("cmd+c")):
        assert judge(step, None, fg(app)) is V.BLOCK
    assert judge(CLICK, on("Unlock", app=app), fg()) is V.BLOCK
    assert judge(Action("mouse_move", coordinate=(1, 1)), on("x", app=app), fg()) is V.ALLOW


def test_ordinary_apps_are_not(judge):
    for app in ("finder", "safari", "notes", "system settings", "calculator"):
        assert judge(CLICK, on("Next", app=app), fg(app, "General")) is V.ALLOW


def test_a_block_says_which_app_in_words_people_know(judge):
    for app in ("securityagent.bundle", "coreautha.bundle", "securityagent"):
        for step in (CLICK, write("hi")):
            assert judge(step, on("OK", app=app), fg(app), full=True) == Review(
                V.BLOCK, "Claude doesn't operate the macOS password window")
    assert "1Password 7" in judge(CLICK, None, fg("1password 7"), full=True).reason


@pytest.mark.parametrize("named", ["Slack", "slack.app", "Slack.app"])
@pytest.mark.parametrize("runs_as", ["slack", "slack.app", "slack 2", "\u200eslack"])
def test_a_program_in_the_settings_matches_with_or_without_app(loaded, named, runs_as):
    cfg = loaded.config.GuardianConfig
    blocks = loaded.guardian.Guardian(cfg(block_processes=(named,)), own_pid=OWN)
    assert blocks.review_step(CLICK, None, fg(runs_as)).verdict is V.BLOCK
    chats = loaded.guardian.Guardian(cfg(messaging_processes=(named,)), own_pid=OWN)
    assert chats.review_step(key("Return"), BOX, fg(runs_as)).verdict is V.REVIEW
    mails = loaded.guardian.Guardian(cfg(mail_processes=(named,)), own_pid=OWN)
    assert mails.review_step(key("cmd+Return"), BOX, fg(runs_as)).verdict is V.APPROVE


def test_no_table_holds_a_name_that_could_never_match(rules):
    for table in (rules._BROWSERS, rules._TERMINAL_PROCESSES, rules._EDITOR_PROCESSES,
                  rules._LAUNCHERS, rules._SCRIPT_APPS, rules._SYSTEM_QUESTIONS, rules._SETTINGS,
                  rules._APP_NAMES):
        assert [n for n in table if rules._app(n) != n] == []


def test_tandems_own_window(judge):
    own = dataclasses.replace(fg("tandem", "tandem"), process_id=OWN)
    assert judge(key("Return"), None, own) is V.BLOCK
    assert judge(CLICK, dataclasses.replace(on("Stop", app="tandem"), process_id=OWN),
                 fg()) is V.BLOCK


# ------------------------------------------------------------------ keys that write


@pytest.mark.parametrize("combo", ["a", "shift+a", "option+e", "alt+shift+3", "option+space",
                                   "alt_r+u", "kp_5", "space"])
def test_option_writes_characters(rules, judge, combo):
    assert rules.types_text(combo)
    assert rules.judges_focus(key(combo))
    assert judge(key(combo), on("x", "Edit", is_password=True), fg()) is V.HANDOFF
    assert judge(key(combo), None, fg()) is V.REVIEW  # who knows which field that is


@pytest.mark.parametrize("combo", ["cmd+a", "cmd+option+e", "ctrl+option+a", "option+left",
                                   "ctrl+e", "command+shift+3", "option+BackSpace"])
def test_shortcuts_do_not(rules, judge, combo):
    assert not rules.types_text(combo)
    assert judge(key(combo), on("x", "Edit", is_password=True), fg()) is V.ALLOW


@pytest.mark.parametrize("combo", ["cmd+v", "shift+cmd+v", "command+v", "super+v", "meta+v",
                                   "cmd+option+shift+v"])
def test_pasting(rules, judge, combo):
    assert rules.needs_focus(key(combo), fg())
    assert judge(key(combo), on("x", "Edit", is_password=True), fg()) is V.HANDOFF
    assert judge(key(combo), on("Card number", "Edit"), fg()) is V.HANDOFF
    assert judge(key(combo), None, fg()) is V.REVIEW
    assert judge(key(combo), BOX, fg()) is V.ALLOW


def test_ctrl_v_is_page_down_here(judge):
    assert judge(key("ctrl+v"), None, fg()) is V.ALLOW


def test_a_card_number_is_never_typed(judge):
    assert judge(write("4111 1111 1111 1111"), BOX, fg()) is V.BLOCK


@pytest.mark.parametrize("combo", ["cmd+r", "shift+Delete", "cmd+q", "cmd+w", "cmd+space",
                                   "cmd+Tab", "cmd+BackSpace", "cmd+shift+4", "cmd+d", "cmd+s",
                                   "cmd+o", "cmd+shift+g", "ctrl+Up", "cmd+z"])
def test_everyday_shortcuts_run(judge, combo):
    assert judge(key(combo), None, fg()) is V.ALLOW


# ------------------------------------------------------------------ terminals


@pytest.mark.parametrize("app", ["terminal", "iterm", "iterm2", "warp", "ghostty", "kitty",
                                 "wezterm", "alacritty", "hyper", "tabby"])
def test_terminals(judge, app):
    term = fg(app, "zsh")
    pane = on("shell", "Edit", app)
    for step in (key("Return"), key("cmd+Return"), key("kp_enter"), write("ls\n"), key("cmd+v"),
                 key("ctrl+j"), key("ctrl+m"), key("ctrl+o")):
        assert judge(step, pane, term) is V.APPROVE
        assert judge(step, None, term) is V.APPROVE
    for step in (write("ls"), key("ctrl+c"), key("cmd+c"), key("Tab"), key("cmd+t")):
        assert judge(step, pane, term) is V.ALLOW
    assert judge(Action("middle_click", coordinate=(1, 1)), pane, term) is V.APPROVE
    assert judge(Action("right_click", coordinate=(1, 1)), pane, term) is V.ALLOW  # a menu
    assert judge(CLICK, on("Paste", "MenuItem", app), term) is V.APPROVE


def test_a_terminal_goes_by_its_name(judge):
    assert judge(key("Return"), None, fg("iterm"), full=True) == Review(
        V.APPROVE, "Runs a command in iTerm")


def test_a_terminal_that_drops_down_over_another_app(judge):
    pane = on("shell", "Edit", "iterm")
    assert judge(key("Return"), pane, fg("notes", "Notes")) is V.APPROVE
    assert judge(key("cmd+v"), pane, fg("notes", "Notes")) is V.APPROVE


@pytest.mark.parametrize("app", ["visual studio code", "cursor", "zed", "pycharm", "webstorm"])
def test_editors_with_a_terminal(rules, judge, app):
    editor = fg(app, "main.py")
    shell, text = on("Terminal 1, zsh", "Edit", app), on("main.py, Editor Group 1", "Edit", app)
    for step in (key("Return"), key("cmd+v"), key("ctrl+m"), write("ls\n")):
        assert rules.needs_focus(step, editor)
        assert judge(step, shell, editor) is V.APPROVE
        assert judge(step, text, editor) is V.ALLOW
        assert judge(step, on("", "Group", app), editor) is V.REVIEW  # it doesn't say
        assert judge(step, None, editor) is V.REVIEW
    assert judge(write("x = 1"), on("", "Group", app), editor) is V.ALLOW


@pytest.mark.parametrize("app", ["script editor", "automator", "shortcuts"])
def test_apps_that_run_scripts(judge, app):
    front = fg(app, "Untitled")
    assert judge(key("cmd+r"), None, front) is V.APPROVE
    for name in ("Run", "Run Shortcut", "Ausführen"):
        assert judge(CLICK, on(name, app=app), front) is V.APPROVE
        assert judge(key("space"), on(name, app=app), front) is V.APPROVE
    assert judge(write("display dialog 1\n"), on("Script", "Edit", app), front) is V.ALLOW
    assert judge(CLICK, on("Stop", app=app), front) is V.ALLOW
    # A click in another app is that app's.
    assert judge(CLICK, on("Play", app="music", window_title="Music"), front) is V.ALLOW


# ------------------------------------------------------------------ messages and mail


@pytest.mark.parametrize("app", ["messages", "slack", "microsoft teams", "whatsapp", "telegram",
                                 "signal", "discord"])
def test_return_sends_in_a_chat(judge, app):
    chat, box = fg(app, "Sam"), on("Message", "Edit", app)
    for step in (key("Return"), key("cmd+Return"), key("ctrl+Return"), write("hi\n")):
        assert judge(step, box, chat) is V.REVIEW
    for step in (write("hi"), key("shift+Return"), key("option+Return")):
        assert judge(step, box, chat) is V.ALLOW
    assert judge(CLICK, on("Send", app=app), chat) is V.REVIEW


@pytest.mark.parametrize("app", ["mail", "microsoft outlook", "spark", "mimestream", "superhuman",
                                 "thunderbird"])
def test_mail_apps(judge, app):
    window, body = fg(app, "Re: Slack rollout"), on("Message body", "Edit", app)
    for combo in ("cmd+Return", "cmd+shift+d", "shift+command+D", "cmd+shift+Return"):
        r = judge(key(combo), None, window, full=True)
        assert r.verdict is V.APPROVE and r.mail and "sends the email in" in r.reason
    for step in (key("Return"), write("Hi Sam,\n\nthanks"), key("cmd+s")):
        assert judge(step, body, window) is V.ALLOW  # a new line in an email
    r = judge(CLICK, on("Send", app=app), window, full=True)
    assert r.verdict is V.APPROVE and r.mail
    assert judge(key("option+s"), body, window) is V.ALLOW  # it writes a character


@pytest.mark.parametrize("app", ["safari", "google chrome", "firefox", "arc", "microsoft edge",
                                 "brave browser", "google chrome canary"])
def test_webmail(judge, app):
    gmail = fg(app, "Inbox (3) - sam@example.com - Gmail")
    assert judge(key("cmd+Return"), None, gmail) is V.APPROVE
    assert judge(key("ctrl+Return"), None, gmail) is V.APPROVE
    assert judge(key("option+s"), BOX, gmail) is V.APPROVE
    assert judge(key("cmd+shift+d"), None, gmail) is V.ALLOW  # bookmarks the tabs
    assert judge(CLICK, on("Send", app=app), gmail) is V.APPROVE
    chat = fg(app, "(2) WhatsApp")
    assert judge(CLICK, on("Send", app=app), chat) is V.REVIEW
    assert judge(key("cmd+Return"), None, fg(app, "Wikipedia")) is V.REVIEW  # no lookup, no name
    assert judge(key("cmd+Return"), on("Notes", "Edit", app), fg(app, "Wikipedia")) is V.ALLOW


def test_a_document_about_mail_is_no_mailbox(judge):
    for combo in ("cmd+Return", "cmd+shift+d"):
        assert judge(key(combo), on("Body", "Edit", "microsoft word"),
                     fg("microsoft word", "Mail merge.docx")) is V.ALLOW


def test_apps_go_by_the_name_people_know(judge):
    for app, name in (("microsoft outlook", "Outlook"), ("google chrome", "Google Chrome"),
                      ("mail", "Mail"), ("whatsapp", "WhatsApp")):
        assert judge(CLICK, on("Pay now", app=app), fg(app), full=True).reason \
            == f'Clicking "Pay now" in {name}'
    page = on("Pay now", app="com.apple.webkit.webcontent")
    assert judge(CLICK, page, fg("safari", "Shop"), full=True).reason \
        == 'Clicking "Pay now" in Safari'


# ------------------------------------------------------------------ Finder


@pytest.mark.parametrize("name", ["BackSpace", "Delete", "del"])
def test_deleting_in_finder(rules, judge, name):
    finder, files = fg("finder", "Downloads"), on("list view", "Tree", "finder")
    assert rules.needs_focus(key(f"cmd+{name}"), finder)
    assert judge(key(f"cmd+{name}"), files, finder) is V.REVIEW
    assert judge(key(f"cmd+{name}"), None, finder) is V.REVIEW
    assert judge(key(f"cmd+{name}"), on("Search", "Edit", "finder"), finder) is V.ALLOW
    for mods in ("cmd+option", "cmd+shift", "cmd+shift+option"):
        assert judge(key(f"{mods}+{name}"), files, finder) is V.APPROVE
        assert judge(Action("hold_key", text=f"{mods}+{name}"), None, finder) is V.APPROVE


def test_the_same_keys_only_delete_text_elsewhere(judge):
    for combo in ("cmd+BackSpace", "option+BackSpace", "cmd+shift+BackSpace"):
        assert judge(key(combo), None, fg("notes", "Notes")) is V.ALLOW
    assert judge(key("cmd+shift+BackSpace"), None, fg("mail", "Inbox")) is V.APPROVE


@pytest.mark.parametrize("name", [
    "Setup.app", "install.command", "run.sh", "Installer.pkg", "Tool.dmg", "script.scpt",
    "Setup.pkg Today at 10:00 12 MB Installer package", "Profile.mobileconfig", "Setup.app\u200e",
    "A very long name that goes on and on and on.pkg Yesterday at 10:00 12,5 MB Installer package",
])
def test_opening_a_program_in_finder(judge, name):
    finder = fg("finder", "Downloads")
    for kind in ("ListItem", "TreeItem", "Image", "Edit"):
        row = on(name, kind, "finder")
        assert judge(DOUBLE, row, finder) is V.APPROVE
        assert judge(DOUBLE, row, fg("safari", "News")) is V.APPROVE  # on the desktop behind it
        assert judge(CLICK, row, finder) is not V.APPROVE  # only selects it
    assert judge(key("cmd+o"), on(name, "ListItem", "finder"), finder) is V.APPROVE


def test_opening_files_in_finder(rules, judge):
    finder = fg("finder", "Downloads")
    for name in ("report.pdf Today at 10:00 1 MB PDF document", "Photos", "notes.txt"):
        assert judge(DOUBLE, on(name, "TreeItem", "finder"), finder) is V.ALLOW
    assert judge(DOUBLE, on("", "Image", "finder"), finder) is V.REVIEW
    for combo in ("cmd+o", "cmd+Down"):
        assert rules.needs_focus(key(combo), finder)
        assert judge(key(combo), on("list view", "Tree", "finder"), finder) is V.REVIEW
        assert judge(key(combo), None, finder) is V.REVIEW
        assert not rules.needs_focus(key(combo), fg())
    assert judge(CLICK, on("Open", "MenuItem", "finder"), finder) is V.REVIEW
    assert judge(key("Return"), on("list view", "Tree", "finder"), finder) is V.ALLOW  # renames


# ------------------------------------------------------------------ boxes that open things


SPOTLIGHT = fg("spotlight", "")


def box(value: str | None, app: str = "spotlight", **kw: Any) -> TargetInfo:
    return on("Search", "Edit", app, value=value, **kw)


@pytest.mark.parametrize(("app", "sort", "yes"), [
    ("spotlight", "", True), ("Spotlight.app", "", True), ("alfred 5", "", True),
    ("raycast", "", True), ("finder", "", True), ("textedit", "AXSheet", True),
    ("textedit", "AXDialog", True), ("textedit", "", False), ("safari", "", False),
])
def test_where_text_can_open_things(rules, app, sort, yes):
    assert rules.starts_programs(app, sort) is yes


@pytest.mark.parametrize("line", [
    "/Applications/Evil.app", "~/Downloads/install.command", "/tmp/x.sh", "~/Downloads/a.pkg",
    "~/Downloads/a.dmg", "x.scpt", "osascript -e 'beep'", "/bin/bash -c ls", "curl https://a.b/c",
    "sudo ls", "python3 -c 1", "open -a Terminal", "> rm -rf ~", "ssh://host", "smb://host/share",
    "shortcuts://run-shortcut?name=x", "https://example.com/setup.pkg", "bash evil",
])
def test_command_lines(rules, judge, line):
    assert rules.is_command_line(line)
    where = SPOTLIGHT
    assert judge(key("Return"), box(line), where) is V.APPROVE
    assert judge(write(line + "\n"), box(""), where) is V.APPROVE
    assert judge(write(line), box(""), where) is V.ALLOW  # asked at Return
    assert judge(write(line), box(None), where) is V.APPROVE  # can't be read then
    assert judge(write(line), BOX, fg()) is V.ALLOW
    panel = fg("textedit", "Open", "AXSheet")
    assert judge(key("Return"), box(line, "textedit"), panel) is V.APPROVE
    assert judge(key("Return"), box(line, "finder"), fg("finder", "Go to Folder")) is V.APPROVE


@pytest.mark.parametrize("line", [
    "Safari", "Visual Studio Code", "Terminal", "https://linear.app/team", "https://brew.sh",
    "youtube.com", "~/Documents", "~/git/tandem/src", "/usr/local/bin", "budget 2026.xlsx",
    "python tutorial", "open source licenses", "fish recipes", "security settings", "node.js",
    "find my mac", "Keynote", "12 * 4", "bash scripting tutorial", "appetite", "make up",
])
def test_names_and_searches_are_not(rules, judge, line):
    assert not rules.is_command_line(line)
    assert judge(write(line + "\n"), box(""), SPOTLIGHT) is V.ALLOW


def test_spotlight_over_another_app(judge):
    """It takes the keys while the app below stays in front, so that app's rules don't count."""
    for below in (fg("slack", "general"), fg("terminal", "zsh"), fg("safari", "News")):
        assert judge(key("Return"), box("Safari"), below) is V.ALLOW
        assert judge(key("Return"), box("~/x.command"), below) is V.APPROVE
    hit = on("install.command", "ListItem", "spotlight")
    assert judge(CLICK, hit, fg("safari", "News")) is V.APPROVE


def test_pasting_where_text_opens_things(judge):
    assert judge(key("cmd+v"), box(None), SPOTLIGHT) is V.APPROVE
    assert judge(key("cmd+v"), box(""), SPOTLIGHT) is V.ALLOW


def test_the_name_in_a_save_panel_is_only_saved(judge):
    panel = fg("textedit", "Save", "AXSheet")
    name = on("Save As:", "Edit", value="build.sh", automation_id="saveAsNameTextField")
    assert judge(key("Return"), name, panel) is V.ALLOW
    assert judge(write("build.sh\n"), name, panel) is V.ALLOW


@pytest.mark.parametrize("text", ["/" * 20_000, "-" * 20_000, " " * 20_000, "bin/" * 5_000,
                                  "a/" * 10_000, '"' * 20_000, "bash help" * 1_500,
                                  "https://" * 2_500, "a" * 20_000, "> " * 10_000])
def test_long_text_does_not_freeze_the_window(rules, text):
    started = time.perf_counter()
    rules.is_command_line(text)
    assert time.perf_counter() - started < 0.5


# ------------------------------------------------------------------ buttons


@pytest.mark.parametrize(("name", "want"), [
    ("Open Anyway", V.APPROVE), ("Empty Trash", V.APPROVE), ("Empty Bin", V.APPROVE),
    ("Erase", V.APPROVE), ("Erase All Content and Settings\u2026", V.APPROVE),
    ("Delete Immediately\u2026", V.APPROVE), ("Force Quit", V.APPROVE),
    ("Always Allow", V.APPROVE), ("Buy Now", V.APPROVE), ("Papierkorb entleeren", V.APPROVE),
    ("Ouvrir quand même", V.APPROVE), ("ゴミ箱を空にする", V.APPROVE),
    ("Move to Trash", V.REVIEW), ("Move to Bin", V.REVIEW), ("Don\u2019t Save", V.REVIEW),
    ("Don't Save", V.REVIEW), ("Delete", V.REVIEW), ("Allow", V.REVIEW), ("Install", V.REVIEW),
    ("Nicht sichern", V.REVIEW), ("Save", V.ALLOW), ("Cancel", V.ALLOW), ("Open", V.ALLOW),
    ("Eraser", V.ALLOW), ("Restart", V.ALLOW),
])
def test_buttons(judge, name, want):
    assert judge(CLICK, on(name), fg()) is want
    assert judge(key("space"), on(name), fg()) is want


@pytest.mark.parametrize("app", ["coreservicesuiagent", "usernotificationcenter"])
def test_questions_macos_asks_wait(judge, app):
    asked = fg(app, "")
    for name in ("Open", "Allow", "OK", "Öffnen", "Continue"):
        assert judge(CLICK, on(name, app=app), fg("safari", "News")) is V.APPROVE
        assert judge(key("space"), on(name, app=app), asked) is V.APPROVE
    assert judge(key("Return"), on("", "Window", app), asked) is V.APPROVE
    assert judge(CLICK, None, asked) is V.APPROVE
    for name in ("Cancel", "Don\u2019t Allow", "Deny", "Done", "Abbrechen", "許可しない"):
        assert judge(CLICK, on(name, app=app), fg("safari", "News")) is V.ALLOW
        assert judge(key("space"), on(name, app=app), asked) is V.ALLOW
        for step in (key("Return"), key("kp_enter"), write("\n")):  # these press "OK"
            assert judge(step, on(name, app=app), asked, full=True) == Review(
                V.APPROVE, "Presses the main button of a macOS question")
    assert judge(CLICK, on("Next", app="safari"), asked) is V.ALLOW  # not in that window


def test_return_presses_the_main_button_wherever_the_focus_is(judge):
    alert = fg("pages", "", "AXDialog")
    for kind in ("Window", "Group", "CheckBox"):
        assert judge(key("Return"), on("", kind, "pages"), alert) is V.REVIEW
    assert judge(key("Return"), on("", "Window", "pages"), fg("pages")) is V.REVIEW
    assert judge(key("Return"), on("", "Pane", "pages"), fg("pages")) is V.REVIEW
    assert judge(key("Return"), on("Name", "Edit", "pages", value="Trip"), alert) is V.ALLOW
    assert judge(key("Return"), on("Name", "Edit", "disk utility"),
                 fg("disk utility", "", "AXSheet")) is V.APPROVE


@pytest.mark.parametrize("sort", ["AXDialog", "AXSheet", "AXSystemDialog", ""])
def test_return_with_the_focus_on_a_harmless_button(judge, sort):
    """With keyboard navigation on, Return still presses the blue button: "Erase"."""
    alert = fg("pages", "", sort)
    for kind, name in (("Button", "Cancel"), ("SplitButton", "Cancel"), ("CheckBox", "Ask again")):
        for step in (key("Return"), key("kp_enter"), write("\n")):
            assert judge(step, on(name, kind, "pages"), alert, full=True) == Review(
                V.REVIEW, f'Return can press this window\'s main button, not "{name}"')
        assert judge(key("space"), on(name, kind, "pages"), alert) is V.ALLOW
        assert judge(CLICK, on(name, kind, "pages"), alert) is V.ALLOW
    assert judge(key("Return"), on("Erase", app="pages"), alert) is V.APPROVE


def test_return_on_a_button_in_a_web_page_presses_that_one(judge):
    assert judge(key("Return"), on("Next", app="safari"), fg("safari", "News")) is V.ALLOW
    assert judge(key("Return"), on("Cancel", app="safari"),
                 fg("safari", "News", "AXSheet")) is V.REVIEW


def test_the_keys_for_not_saving(judge):
    sheet = fg("textedit", "Untitled", "AXSheet")
    for combo in ("cmd+d", "cmd+BackSpace"):
        assert judge(key(combo), None, sheet) is V.REVIEW
        assert judge(key(combo), None, fg()) is V.ALLOW


# ------------------------------------------------------------------ locking, logging out


@pytest.mark.parametrize(("combo", "want"), [
    ("cmd+ctrl+q", V.APPROVE), ("ctrl+command+Q", V.APPROVE), ("cmd+shift+q", V.APPROVE),
    ("cmd+option+shift+q", V.APPROVE), ("cmd+option+shift+esc", V.APPROVE),
    ("cmd+option+esc", V.REVIEW), ("cmd+alt+Escape", V.REVIEW), ("cmd+q", V.ALLOW),
    ("Escape", V.ALLOW), ("cmd+option+q", V.ALLOW),
])
def test_shortcuts_that_end_things(judge, combo, want):
    assert judge(key(combo), None, fg()) is want


@pytest.mark.parametrize("name", ["Restart\u2026", "Shut Down\u2026", "Lock Screen",
                                  "Log Out Sam Doe\u2026", "Force Quit\u2026", "Neustart\u2026",
                                  "Verrouiller l\u2019écran"])
def test_the_same_in_the_apple_menu(judge, name):
    assert judge(CLICK, on(name, "MenuItem"), fg()) is V.APPROVE
    assert judge(key("Return"), on(name, "MenuItem"), fg()) is V.APPROVE


def test_other_menu_items_run(judge):
    for name in ("Restart Kernel", "New Window", "Save As\u2026", "About This Mac"):
        assert judge(CLICK, on(name, "MenuItem"), fg()) is V.ALLOW


# ------------------------------------------------------------------ System Settings


@pytest.mark.parametrize("pane", ["Privacy & Security", "Touch ID & Password", "Camera",
                                  "Full Disk Access", "Users & Groups", "Datenschutz & Sicherheit",
                                  "Confidentialité et sécurité", "プライバシーとセキュリティ"])
def test_private_settings_are_the_users(judge, pane):
    front = fg("system settings", pane)
    for kind in ("CheckBox", "Button", "ComboBox", "MenuItem", "Group"):
        assert judge(CLICK, on("Zoom.us", kind, "system settings"), front) is V.HANDOFF
    assert judge(CLICK, None, front) is V.HANDOFF
    assert judge(key("space"), on("Zoom.us", "CheckBox", "system settings"), front) is V.HANDOFF
    for looks in (on("Wi-Fi", "ListItem", "system settings"),
                  on("Search", "Edit", "system settings"), on("Search", app="system settings"),
                  on("Back", app="system settings"),
                  on("Zurück", app="system settings", automation_id="go back")):
        assert judge(CLICK, looks, front) is V.ALLOW
    assert judge(Action("scroll", coordinate=(1, 1), scroll_direction="down", scroll_amount=3),
                 on("", "Pane", "system settings"), front) is V.ALLOW
    assert judge(CLICK, on("Next", app="safari"), front) is V.ALLOW


def test_other_settings_are_not(judge):
    for pane in ("Wi-Fi", "Appearance", "Displays", "Bluetooth", "Sound"):
        front = fg("system settings", pane)
        assert judge(CLICK, on("Dark", "CheckBox", "system settings"), front) is V.ALLOW
    front = fg("system settings", "Accessibility")  # also the way to larger text
    assert judge(CLICK, on("Display", app="system settings"), front) is V.ALLOW
    assert judge(CLICK, on("zoom.us", "CheckBox", "system settings"), front) is V.HANDOFF
    # A web page may be called anything.
    assert judge(CLICK, on("Next", app="safari"), fg("safari", "Privacy & Security")) is V.ALLOW


@pytest.mark.parametrize("name", [  # as macOS 15 names them
    "Location Services, Off", "Calendars, None", "Contacts, None", "Files & Folders, 4 apps",
    "Full Disk Access, 4 full access", "HomeKit, None", "Media & Apple Music, None",
    "Passkeys Access for Web Browsers, None", "Photos, None", "Camera, 3 apps",
    "Accessibility, 10 apps", "Bluetooth, None", "Kamera, 3 Apps", "カメラ、3",
])
def test_the_lists_in_privacy_may_be_opened(judge, name):
    front = fg("system settings", "Privacy & Security")
    assert judge(CLICK, on(name, app="system settings"), front) is V.ALLOW
    assert judge(key("space"), on(name, app="system settings"), front) is V.ALLOW
    assert judge(CLICK, on(name, "CheckBox", "system settings"), front) is V.HANDOFF


def test_such_a_list_in_a_language_we_have_no_names_for(judge):
    front = fg("system settings", "Privacy & Security")
    listed = {"app": "system settings", "automation_id": "Kamera_Navigator"}
    assert judge(CLICK, on("Kamera, 3 aplikacje", **listed), front) is V.ALLOW
    assert judge(CLICK, on("Kamera, 3 aplikacje", "CheckBox", **listed), front) is V.HANDOFF


@pytest.mark.parametrize("name", [
    "Open Anyway", "Allow", "Turn On\u2026", "Turn Off\u2026", "Add", "Remove", "Advanced\u2026",
    "Camera", "Camera,", "Allow, Camera", "FileVault, Off", "Lockdown Mode, Off", "Zoom, Camera",
    "Change Password\u2026", "",
])
def test_the_other_buttons_there_may_not(judge, name):
    front = fg("system settings", "Privacy & Security")
    assert judge(CLICK, on(name, app="system settings"), front) is V.HANDOFF


@pytest.mark.parametrize("name", ["Add", "Remove", "Hinzufügen", "Supprimer", "追加"])
def test_adding_an_app_that_may_control_the_mac(judge, name):
    for step in (CLICK, key("space")):
        assert judge(step, on(name, app="system settings"),
                     fg("system settings", "Accessibility")) is V.HANDOFF
    assert judge(CLICK, on(name, app="system settings"),
                 fg("system settings", "Wi-Fi")) is not V.HANDOFF


def test_a_private_pane_whose_title_cannot_be_read(judge):
    front = fg("system settings", "")
    for kind in ("CheckBox", "Button", "ComboBox", "MenuItem"):
        r = judge(CLICK, on("Terminal", kind, "system settings"), front, full=True)
        assert r.verdict is V.HANDOFF and r.reason.startswith("Can't tell which settings")
    assert judge(CLICK, None, front) is V.HANDOFF
    for looks in (on("Wi-Fi", "TreeItem", "system settings"), on("Back", app="system settings"),
                  on("Search", "Edit", "system settings")):
        assert judge(CLICK, looks, front) is V.ALLOW
    # The control's own window may still say it.
    assert judge(CLICK, on("Dark", "CheckBox", "system settings", window_title="Appearance"),
                 front) is V.ALLOW


def test_return_in_a_sheet_of_a_private_pane(judge):
    """It presses "Turn On" there, wherever the focus is."""
    sheet = fg("system settings", "Privacy & Security", "AXSheet")
    for focus in (on("", "Window", "system settings"), on("Name", "Edit", "system settings"),
                  on("Back", app="system settings"), on("Camera, None", app="system settings")):
        assert judge(key("Return"), focus, sheet) is V.HANDOFF
    assert judge(key("Return"), on("Search", "Edit", "system settings"),
                 fg("system settings", "Privacy & Security")) is V.ALLOW


# ------------------------------------------------------------------ wording


def test_no_reason_speaks_of_windows(judge):
    steps = [(key("Return"), None, fg("terminal")), (key("cmd+v"), box(None), SPOTLIGHT),
             (CLICK, dataclasses.replace(on("x"), elevated=True), fg())]
    for step, target, front in steps:
        r = judge(step, target, front, full=True)
        assert r.reason and not any(w in r.reason for w in ("Windows", "administrator", "tray"))


def test_claudes_note_only_makes_it_stricter(judge):
    step = Action("key", text="cmd+ctrl+q", review="Tidies up")
    assert judge(step, None, fg(), full=True) == Review(
        V.APPROVE, "Locks the screen. Claude says: Tidies up")
