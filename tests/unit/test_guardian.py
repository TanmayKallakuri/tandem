from __future__ import annotations

import dataclasses
import time

import pytest

from tandem.config import GuardianConfig
from tandem.contracts import Action, Review, TargetInfo, Verdict
from tandem.guardian import (
    Guardian,
    is_command_line,
    judges_focus,
    luhn_ok,
    needs_focus,
    normalize_name,
)

OWN = 4242
V = Verdict


def g(**kw: tuple[str, ...]) -> Guardian:
    return Guardian(dataclasses.replace(GuardianConfig(), **kw), own_pid=OWN)


G = g()


def fg(proc: str = "notepad.exe", title: str = "Untitled - Notepad") -> TargetInfo:
    return TargetInfo(name=title, control_type="WindowControl", process_name=proc,
                      process_id=100, window_title=title)


def btn(name: str, kind: str = "ButtonControl", proc: str = "outlook.exe", **kw) -> TargetInfo:
    return TargetInfo(name=name, control_type=kind, process_name=proc, process_id=100, **kw)


def edit(name: str = "Body", **kw) -> TargetInfo:
    return TargetInfo(name=name, control_type="EditControl", process_name="notepad.exe",
                      process_id=100, **kw)


def click(**kw) -> Action:
    return Action("left_click", coordinate=(1, 1), **kw)


def verdict(a: Action, t: TargetInfo | None, f: TargetInfo | None = None,
            guardian: Guardian = G) -> Verdict:
    return guardian.review_step(a, t, f or fg()).verdict


# ------------------------------------------------------------------ rule 1


def test_wait_always_allowed_even_in_blocked_app():
    assert verdict(Action("wait", duration=1), None, fg("keepass.exe")) is V.ALLOW


def test_mouse_move_allowed_over_normal_and_blocked_apps():
    assert verdict(Action("mouse_move", coordinate=(1, 1)), btn("x")) is V.ALLOW
    assert verdict(Action("mouse_move", coordinate=(1, 1)), btn("x", proc="keepass.exe")) is V.ALLOW


def test_mouse_move_over_tandem_blocked():
    t = dataclasses.replace(btn("Stop"), process_id=OWN)
    assert verdict(Action("mouse_move", coordinate=(1, 1)), t) is V.BLOCK


# ------------------------------------------------------------------ rule 2 / 3


@pytest.mark.parametrize("name", ["click", "type", "key", "scroll"])
def test_blocked_process_as_target(name):
    a = {"click": click(), "type": Action("type", text="hi"), "key": Action("key", text="a"),
         "scroll": Action("scroll", coordinate=(1, 1), scroll_direction="down",
                          scroll_amount=1)}[name]
    r = G.review_step(a, btn("Unlock", proc="1Password.exe"), fg())
    assert r.verdict is V.BLOCK
    assert "doesn't operate" in r.reason and "1Password" in r.reason


def test_blocked_process_as_foreground_only():
    r = G.review_step(click(), None, fg("regedit.exe", "Registry Editor"))
    assert r.verdict is V.BLOCK


def test_blocked_process_case_insensitive_and_configurable():
    assert verdict(click(), btn("x", proc="KeePassXC.EXE")) is V.BLOCK
    custom = g(block_processes=("calc.exe",))
    assert verdict(click(), btn("x", proc="calc.exe"), guardian=custom) is V.BLOCK
    assert verdict(click(), btn("x", proc="keepass.exe"), guardian=custom) is V.ALLOW


def test_own_window_blocked():
    t = dataclasses.replace(btn("Pause"), process_id=OWN)
    r = G.review_step(click(), t, fg())
    assert r.verdict is V.BLOCK and "own window" in r.reason


def test_unknown_pid_zero_is_not_own():
    assert Guardian(GuardianConfig(), own_pid=0).review_step(
        click(), TargetInfo(name="x"), fg()).verdict is V.ALLOW


def test_block_beats_own_and_review():
    t = dataclasses.replace(btn("Send", proc="bitwarden.exe"), process_id=OWN)
    assert verdict(click(review="check"), t) is V.BLOCK
    assert "operate" in G.review_step(click(), t, fg()).reason


# ------------------------------------------------------------------ rule 4


def test_password_field_handoff_for_type_and_text_key():
    pw = edit("Anything", is_password=True)
    r = G.review_step(Action("type", text="hunter2"), pw, fg())
    assert r == Review(V.HANDOFF, "Passwords are yours to type")
    assert verdict(Action("key", text="a"), pw) is V.HANDOFF
    assert verdict(Action("key", text="shift+a"), pw) is V.HANDOFF
    assert verdict(Action("key", text="space"), pw) is V.HANDOFF


def test_non_text_keys_in_password_field_allowed():
    pw = edit("Anything", is_password=True)
    for combo in ("Return", "Tab", "ctrl+a", "BackSpace", "Escape"):
        assert verdict(Action("key", text=combo), pw) is V.ALLOW


@pytest.mark.parametrize("name", [
    "Password", "Confirm password", "PIN", "Enter your PIN", "One-time code", "One time passcode",
    "OTP", "Verification code", "Security code", "CVV", "CVC2", "Card number", "Credit card",
    "Passcode",
])
def test_secret_field_names_handoff(name):
    assert verdict(Action("type", text="123"), edit(name)) is V.HANDOFF


def test_a_secret_pressed_key_by_key_is_handed_over_too():
    assert verdict(Action("key", text="4"), edit("Enter your PIN")) is V.HANDOFF
    for combo in ("Return", "Tab", "BackSpace", "ctrl+a"):
        assert verdict(Action("key", text=combo), edit("Enter your PIN")) is not V.HANDOFF


@pytest.mark.parametrize(("name", "kind"), [
    ("How to change your password - Help", "DocumentControl"), ("Show password", "CheckBoxControl"),
    ("Forgot password?", "HyperlinkControl"), ("Reset your password", "ListItemControl"),
])
def test_a_key_press_near_the_word_password_is_not_a_secret(name, kind):
    for combo in ("space", "j"):
        assert verdict(Action("key", text=combo), btn(name, kind, "chrome.exe")) is not V.HANDOFF


@pytest.mark.parametrize("combo", ["ctrl+v", "Control_L+v", "shift+Insert", "ctrl+shift+v"])
def test_pasting_into_a_secret_field_is_handed_over_like_typing(combo):
    paste = Action("key", text=combo)
    assert verdict(paste, edit("Anything", is_password=True)) is V.HANDOFF
    assert verdict(paste, edit("Enter your PIN")) is V.HANDOFF
    assert verdict(paste, btn("Password", "CustomControl", "chrome.exe")) is V.HANDOFF
    assert verdict(paste, edit("Shipping address")) is V.ALLOW


def test_the_focused_field_is_looked_up_before_any_paste():
    assert needs_focus(Action("key", text="ctrl+v"), fg())
    assert verdict(Action("key", text="ctrl+v"), None) is V.REVIEW  # could be a password field
    assert not needs_focus(Action("key", text="ctrl+c"), fg())


def test_secret_name_via_automation_id():
    assert verdict(Action("type", text="x"), edit("", automation_id="txtPassword")) is V.HANDOFF


@pytest.mark.parametrize("name", ["Pinterest search", "Shipping address", "Search", "Spinner"])
def test_innocent_names_not_secret(name):
    assert verdict(Action("type", text="hello"), edit(name)) is V.ALLOW


@pytest.mark.parametrize("text", [
    "4111111111111111", "4111 1111 1111 1111", "4111-1111-1111-1111",
    "my card is 5500 0000 0000 0004 ok", "378282246310005", "6011111111111117",
    "4222222222222",  # 13 digits
])
def test_card_numbers_blocked(text):
    r = G.review_step(Action("type", text=text), edit("Notes"), fg())
    assert r.verdict is V.BLOCK


@pytest.mark.parametrize("text", [
    "4111111111111112",  # Luhn fails
    "1234567890123",  # 13 digits, Luhn fails
    "411111111111",  # 12 digits
    "hello world",
    "call 415 555 0100",
    "41111111111111111111",  # 20 digits
])
def test_non_cards_allowed(text):
    assert verdict(Action("type", text=text), edit("Notes")) is V.ALLOW


def test_luhn_ok():
    assert luhn_ok("4111111111111111")
    assert luhn_ok("79927398713")
    assert not luhn_ok("79927398710")
    assert not luhn_ok("")
    assert not luhn_ok("12a4")


def test_card_block_beats_secret_field_handoff():
    assert verdict(Action("type", text="4111111111111111"), edit("Card number")) is V.BLOCK


def test_password_beats_claude_review():
    pw = edit("x", is_password=True)
    assert verdict(Action("type", text="p", review="just checking"), pw) is V.HANDOFF


# ------------------------------------------------------------------ rule 5


def test_claude_review_request():
    r = G.review_step(click(review="About to rename the file"), btn("OK"), fg())
    assert r == Review(V.REVIEW, 'Clicking "OK" in Outlook. Claude says: About to rename the '
                                 "file")


def test_claude_review_escalates_on_approve_word_in_reason():
    r = G.review_step(click(review="This will buy the tickets"), btn("OK"), fg())
    assert r.verdict is V.APPROVE and r.reason.endswith("Claude says: This will buy the tickets")


def test_claude_review_escalates_on_approve_word_in_target_name():
    assert verdict(click(review="please look"), btn("Place order")) is V.APPROVE


def test_claude_review_no_substring_escalation():
    assert verdict(click(review="Pays attention to paywall"), btn("Payload")) is V.REVIEW


def test_review_beats_click_rules_and_allows_nothing_silently():
    assert verdict(Action("scroll", coordinate=(1, 1), scroll_direction="up", scroll_amount=1,
                          review="long page"), None) is V.REVIEW


# ------------------------------------------------------------------ rule 6


def test_shift_delete_approve():
    r = G.review_step(Action("key", text="shift+Delete"), None, fg())
    assert r.verdict is V.APPROVE and "permanent delete" in r.reason
    assert verdict(Action("key", text="Shift+Del"), None) is V.APPROVE
    assert verdict(Action("key", text="Delete"), None) is V.ALLOW


@pytest.mark.parametrize("combo", ["Return", "Enter", "ctrl+Return", "ctrl+Enter", "Ctrl+enter"])
def test_enter_in_slack_reviews(combo):
    r = G.review_step(Action("key", text=combo), None, fg("slack.exe", "general - Slack"))
    assert r.verdict is V.REVIEW and r.reason == "Enter will send this in Slack"


@pytest.mark.parametrize("combo", ["Return", "ctrl+Enter"])
def test_enter_in_notepad_allowed(combo):
    f = fg("notepad.exe", "a.txt - Notepad")
    assert verdict(Action("key", text=combo), edit(), f) is V.ALLOW


def test_enter_in_gmail_tab_reviews():
    f = fg("chrome.exe", "Inbox - Gmail - Google Chrome")
    assert verdict(Action("key", text="Return"), None, f) is V.REVIEW


def test_enter_in_unrelated_browser_tab_allowed():
    f = fg("chrome.exe", "Wikipedia - Google Chrome")
    assert verdict(Action("key", text="Return"), edit("Search"), f) is V.ALLOW


def test_other_keys_in_messaging_allowed():
    f = fg("slack.exe", "x")
    for combo in ("Tab", "shift+Return", "ctrl+a", "a"):
        assert verdict(Action("key", text=combo), edit("Message"), f) is V.ALLOW


def test_type_with_newline_in_messaging_reviews():
    f = fg("discord.exe", "chat")
    assert verdict(Action("type", text="hello\nworld"), edit("Message"), f) is V.REVIEW
    assert verdict(Action("type", text="hello"), edit("Message"), f) is V.ALLOW
    assert verdict(Action("type", text="a\nb"), edit("Body"), fg()) is V.ALLOW


def test_is_messaging_helper():
    assert G.is_messaging(fg("OUTLOOK.EXE", "x"))
    assert G.is_messaging(fg("firefox.exe", "(3) WhatsApp Web"))
    assert G.is_messaging(fg("chrome.exe", "Home / X"))
    assert not G.is_messaging(fg("code.exe", "main.py"))
    assert not G.is_messaging(TargetInfo())


def test_messaging_lists_configurable():
    custom = g(messaging_processes=("foo.exe",), messaging_titles=())
    assert verdict(Action("key", text="Return"), None, fg("foo.exe", "x"), custom) is V.REVIEW
    assert verdict(Action("key", text="Return"), edit(), fg("slack.exe", "Gmail"),
                   custom) is V.ALLOW


# ------------------------------------------------------------------ sending an email waits


SLACK, GMAIL = fg("slack.exe", "general - Slack"), fg("chrome.exe", "Inbox (3) - Gmail")
OUTLOOK = fg("olk.exe", "Mail - Outlook")


@pytest.mark.parametrize("where", [
    OUTLOOK, GMAIL, fg("outlook.exe", "Lunch - Message (HTML)"),
    fg("thunderbird.exe", "Write: Lunch"), fg("msedge.exe", "Inbox | Proton Mail"),
    fg("firefox.exe", "Slack invite - Acme Mail"),
    fg("chrome.exe", "Contact us - Example"),  # who knows what this page sends, and to whom
])
def test_a_send_button_waits_outside_chats(where):
    r = G.review_step(click(), btn("Send", proc=where.process_name), where)
    assert r.verdict is V.APPROVE and r.mail
    for step in (Action("key", text="Return"), Action("key", text="space")):
        assert verdict(step, btn("Send", proc=where.process_name), where) is V.APPROVE


@pytest.mark.parametrize("where", [
    SLACK, fg("whatsapp.exe", "WhatsApp"), fg("chrome.exe", "(2) WhatsApp - Google Chrome"),
    fg("ms-teams.exe", "Chat | Sam | Microsoft Teams"),
])
def test_a_send_button_in_a_chat_keeps_its_countdown(where):
    assert G.review_step(click(), btn("Send", proc=where.process_name), where) == Review(
        V.REVIEW, G.review_step(click(), btn("Send", proc=where.process_name), where).reason)


def test_a_send_button_is_judged_by_its_own_window_not_the_one_in_front():
    other = btn("Send", proc="olk.exe", window_title="Lunch - Outlook")
    assert verdict(click(), other, SLACK) is V.APPROVE
    assert verdict(click(), btn("Send", proc="olk.exe"), SLACK) is V.APPROVE  # title unknown
    tab = btn("Send", proc="chrome.exe", window_title="Compose - Gmail")
    assert verdict(click(), tab, fg("chrome.exe", "WhatsApp")) is V.APPROVE
    # Teams draws its page in another process, inside its own window.
    teams = btn("Send", proc="msedgewebview2.exe", window_title="Chat | Microsoft Teams")
    assert verdict(click(), teams, fg("ms-teams.exe", "Chat | Microsoft Teams")) is V.REVIEW


@pytest.mark.parametrize("combo", ["ctrl+Return", "ctrl+Enter", "Control_L+kp_enter",
                                   "ctrl+shift+Return", "alt+s", "Alt_L+S"])
@pytest.mark.parametrize("where", [OUTLOOK, GMAIL])
def test_the_shortcuts_that_send_an_email_wait(combo, where):
    for name in ("key", "hold_key"):
        r = G.review_step(Action(name, text=combo), edit("Message body"), where)
        assert r.verdict is V.APPROVE and r.mail and "sends the email in" in r.reason


def test_the_send_shortcuts_mean_nothing_elsewhere():
    for where in (fg("winword.exe", "Mail merge.docx - Word"), fg("code.exe", "mail.py"),
                  fg("chrome.exe", "Wikipedia")):
        for combo in ("ctrl+Return", "alt+s"):
            assert verdict(Action("key", text=combo), edit(), where) is V.ALLOW
    assert verdict(Action("key", text="ctrl+s"), edit(), OUTLOOK) is V.ALLOW


def test_writing_an_email_does_not_wait():
    assert verdict(Action("type", text="Hi Sam, "), edit("Message body"), OUTLOOK) is V.ALLOW
    # A new line only gets the countdown it always had: Gmail has a chat in it, too.
    assert verdict(Action("type", text="Hi\nSam"), edit("Body"), GMAIL) is V.REVIEW


def test_claudes_note_that_it_sends_an_email_waits_even_on_a_nameless_button():
    step = click(review="Sends the email to Dana")
    r = G.review_step(step, btn("", kind="ImageControl"), GMAIL)
    assert r.verdict is V.APPROVE and r.mail and "Sends the email to Dana" in r.reason
    assert verdict(step, None, GMAIL) is V.APPROVE
    assert verdict(click(review="Sends the note to Alex"), btn("", proc="slack.exe"),
                   SLACK) is V.REVIEW
    assert verdict(click(review="Deletes the draft"), btn(""), GMAIL) is V.REVIEW


def test_only_sending_counts_as_mail_when_something_bigger_waits_too():
    """"mail" lets it run for someone who is watching, so it must not cover a payment."""
    assert not G.review_step(click(review="Pays $40"), btn("Send"), OUTLOOK).mail
    assert not G.review_step(click(), btn("Send $40"), GMAIL).mail
    assert not G.review_step(click(review="Sends it"), btn("Pay now"), GMAIL).mail
    assert not G.review_step(Action("key", text="ctrl+Return"), btn("Pay now"), GMAIL).mail
    assert G.review_step(click(review="Sends it"), btn("Send"), GMAIL).mail
    assert G.review_step(click(review="Archives it"), btn("Send"), GMAIL).mail


def test_mail_lists_are_configurable():
    custom = g(mail_processes=("foo.exe",), mail_titles=())
    combo = Action("key", text="ctrl+Return")
    assert verdict(combo, edit(), fg("foo.exe", "x"), custom) is V.APPROVE
    assert verdict(combo, edit(), GMAIL, custom) is V.REVIEW  # still a messaging title


# ------------------------------------------------------------------ rule 7


@pytest.mark.parametrize("name,expected", [
    ("Send", V.APPROVE),
    ("send", V.APPROVE),
    ("SEND", V.APPROVE),
    ("Send (Ctrl+Enter)", V.APPROVE),
    ("Send - Outlook", V.APPROVE),
    ("Send: now", V.APPROVE),
    ("  Send   ", V.APPROVE),
    ("Send anyway", V.APPROVE),
    ("Schedule send", V.APPROVE),
    ("Senden", V.APPROVE),
    ("Envoyer", V.APPROVE),
    ("More send options", V.REVIEW),
    ("Undo send", V.REVIEW),
    ("Don't send", V.REVIEW),
    ("Send to Back", V.REVIEW),
    ("Delete draft", V.REVIEW),
    ("Reply all", V.REVIEW),
    ("Pay now", V.APPROVE),
    ("Buy", V.APPROVE),
    ("Buy now!", V.APPROVE),
    ("Place order", V.APPROVE),
    ("Delete permanently", V.APPROVE),
    ("Empty Recycle Bin", V.APPROVE),
    ("Cancel", V.ALLOW),
    ("Resend", V.ALLOW),
    ("Payment history", V.ALLOW),
    ("Buyer", V.ALLOW),
    ("Open", V.ALLOW),
    ("", V.ALLOW),
])
def test_button_click_table(name, expected):
    assert verdict(click(), btn(name)) is expected


def test_click_reason_names_control_and_app():
    r = G.review_step(click(), btn("Send"), fg())
    assert r == Review(V.APPROVE, 'Clicking "Send" in Outlook', mail=True)
    r2 = G.review_step(click(), btn("Send (Ctrl+Enter)"), fg())
    assert r2.reason == 'Clicking "Send (Ctrl+Enter)" in Outlook'


def test_all_click_names_checked():
    for n in ("left_click", "right_click", "middle_click", "double_click", "triple_click"):
        assert verdict(Action(n, coordinate=(1, 1)), btn("Send")) is V.APPROVE  # type: ignore[arg-type]
    assert verdict(Action("scroll", coordinate=(1, 1), scroll_direction="down",
                          scroll_amount=1), btn("Send")) is V.ALLOW
    assert verdict(Action("left_click_drag", coordinate=(1, 1), start_coordinate=(0, 0)),
                   btn("Send")) is V.APPROVE


@pytest.mark.parametrize("name", ["left_click", "right_click", "left_click_drag"])
def test_a_click_on_something_unreadable_is_shown_first(name):
    """A page that hangs on purpose would otherwise hide its "Pay" button that way."""
    step = Action(name, coordinate=(1, 1), start_coordinate=(1, 1))
    r = G.review_step(step, None, fg())
    assert r == Review(V.REVIEW, "Can't tell what this click lands on")
    assert verdict(Action("scroll", coordinate=(1, 1), scroll_direction="down",
                          scroll_amount=1), None) is V.ALLOW


def test_long_link_text_not_matched():
    name = "Send us your feedback about the new and improved settings page"
    assert verdict(click(), btn(name, kind="HyperlinkControl")) is V.ALLOW


def test_short_hyperlink_and_menu_item_matched():
    assert verdict(click(), btn("Delete", kind="MenuItemControl")) is V.REVIEW
    assert verdict(click(), btn("Share", kind="HyperlinkControl")) is V.REVIEW


@pytest.mark.parametrize("kind", ["EditControl", "DocumentControl", "PaneControl",
                                  "WindowControl"])
def test_non_button_controls_not_matched(kind):
    assert verdict(click(), btn("Send", kind=kind)) is V.ALLOW


@pytest.mark.parametrize("kind", ["GroupControl", "TextControl", "ImageControl", "CustomControl"])
def test_web_page_pieces_count_as_buttons_when_their_name_is_short(kind):
    assert verdict(click(), btn("Pay now", kind=kind)) is V.APPROVE
    assert verdict(click(), btn("How to delete old photos", kind=kind)) is V.ALLOW


@pytest.mark.parametrize(("name", "want"), [
    ("Continue: pay now", V.APPROVE), ("Continue (pay $400)", V.APPROVE),
    ("Pay now and accept the terms of sale, delivery and withdrawal", V.APPROVE),
    ("P\u0430y n\u043ew", V.APPROVE),  # Cyrillic a and o
    ("Pay\u200b n\u200bow", V.APPROVE), ("\uff30\uff41\uff59", V.APPROVE),  # hidden / wide
    ("Jetzt kaufen", V.APPROVE), ("Zahlungspflichtig bestellen", V.APPROVE),
    ("Acheter", V.APPROVE), ("Payer maintenant", V.APPROVE), ("Payer ID", V.ALLOW),
    ("Pagar", V.APPROVE), ("Order now", V.APPROVE),
    ("Löschen", V.REVIEW), ("L\u006f\u0308schen", V.REVIEW), ("Supprimer", V.REVIEW),
    ("Authorize", V.REVIEW), ("Install", V.REVIEW), ("Installed apps", V.ALLOW),
    ("Order history", V.ALLOW), ("Bestellungen", V.ALLOW),
])
def test_a_button_cannot_hide_what_it_does(name, want):
    assert verdict(click(), btn(name)) is want


def test_a_line_break_in_a_name_hides_nothing_on_the_card():
    r = G.review_step(click(), btn("Pay now\nRefresh"), fg())
    assert r.reason == 'Clicking "Pay now Refresh" in Outlook'


def test_edit_named_send_to_not_matched():
    assert verdict(click(), edit("Send to")) is V.ALLOW


def test_custom_control_long_name_skipped_short_matched():
    assert verdict(click(), btn("Send", kind="CustomControl")) is V.APPROVE
    assert verdict(click(), btn("Send the quarterly report now", kind="CustomControl")) is V.ALLOW


def test_long_names_count_on_buttons_but_not_on_rows():
    name = "Send " + "x" * 40
    assert verdict(click(), btn(name)) is V.APPROVE
    assert verdict(click(), btn(name, kind="ListItemControl")) is V.ALLOW


def test_word_lists_configurable_and_case_insensitive():
    custom = g(review_words=("Frobnicate",), approve_words=("Launch Missiles",))
    assert verdict(click(), btn("FROBNICATE"), guardian=custom) is V.REVIEW
    assert verdict(click(), btn("launch   missiles"), guardian=custom) is V.APPROVE
    assert verdict(click(), btn("Send"), guardian=custom) is V.ALLOW


def test_empty_word_lists_never_match():
    custom = g(review_words=(), approve_words=())
    assert verdict(click(), btn("Send"), guardian=custom) is V.ALLOW


def test_normalize_name():
    assert normalize_name("Send (Ctrl+Enter)") == "send"
    assert normalize_name("Reply  -  Outlook") == "reply"
    assert normalize_name("Total: $5") == "total"
    assert normalize_name("Buy now!") == "buy now"
    assert normalize_name("(Beta) Send") == "beta send"


# ------------------------------------------------------------------ rule 8 / misc


def test_plain_actions_allowed():
    assert verdict(Action("type", text="hello"), edit()) is V.ALLOW
    assert verdict(Action("key", text="ctrl+c"), None) is V.ALLOW
    assert verdict(click(), btn("Open file")) is V.ALLOW


def test_typing_into_an_unknown_field_pauses_for_the_user():
    """The lookup timed out or failed: it could be a password field."""
    r = G.review_step(Action("type", text="hello"), None, fg())
    assert r.verdict is V.REVIEW and "field" in r.reason
    # a stricter rule still wins
    assert verdict(Action("type", text="dir\n"), None, fg("cmd.exe", "c")) is V.APPROVE
    # shortcuts are judged without a lookup, so None says nothing about them
    assert verdict(Action("key", text="ctrl+c"), None, fg()) is V.ALLOW


# ------------------------------------------------------------------ terminals / Run dialog


TERMINALS = ["cmd.exe", "powershell.exe", "pwsh.exe", "WindowsTerminal.exe", "wt.exe",
             "conhost.exe", "openconsole.exe", "bash.exe", "wsl.exe", "mintty.exe",
             "alacritty.exe", "wezterm-gui.exe", "ghostty.exe", "Warp.exe", "putty.exe"]


@pytest.mark.parametrize("line", [
    r"C:\x\setup.msix", r"C:\x\tool.jar", r"C:\x\keys.reg", r"C:\x\old.com", r"C:\x\a.pif",
    r"C:\x\go.lnk",
])
def test_more_kinds_of_program_file(line):
    assert is_command_line(line)


@pytest.mark.parametrize("line", ["amazon.com", "https://www.example.com", "example.com/a"])
def test_a_web_address_is_not_a_program(line):
    assert not is_command_line(line)


@pytest.mark.parametrize("proc", TERMINALS)
@pytest.mark.parametrize("combo", ["Return", "Enter", "ctrl+Return", "shift+Enter", "alt+enter"])
def test_enter_in_terminal_needs_approval(proc, combo):
    r = G.review_step(Action("key", text=combo), None, fg(proc, "term"))
    assert r.verdict is V.APPROVE and r.reason.startswith("Runs a command in ")


def test_terminal_reason_names_app():
    r = G.review_step(Action("key", text="Return"), None, fg("powershell.exe", "x"))
    assert r.reason == "Runs a command in Powershell"


@pytest.mark.parametrize("proc", TERMINALS)
def test_newline_typed_in_terminal_needs_approval(proc):
    r = G.review_step(Action("type", text="ls\n"), edit("Terminal"), fg(proc, "t"))
    assert r.verdict is V.APPROVE


def test_terminal_non_enter_input_allowed():
    f = fg("cmd.exe", "cmd")
    assert verdict(Action("type", text="dir"), edit("Terminal"), f) is V.ALLOW
    assert verdict(Action("key", text="ctrl+c"), None, f) is V.ALLOW
    assert verdict(Action("key", text="Tab"), None, f) is V.ALLOW


def test_enter_outside_terminal_unchanged():
    assert verdict(Action("key", text="Return"), edit(), fg("notepad.exe")) is V.ALLOW


@pytest.mark.parametrize("combo", ["super+r", "win+r", "Win+R", "windows+r"])
def test_run_dialog_needs_approval(combo):
    r = G.review_step(Action("key", text=combo), None, fg())
    assert r == Review(V.APPROVE, "Opens the Run dialog")


@pytest.mark.parametrize("combo", ["super", "win", "super+e", "ctrl+r", "r"])
def test_start_menu_and_other_combos_allowed(combo):
    assert verdict(Action("key", text=combo), edit(), fg()) is V.ALLOW


# Claude's own "review" note may only make a step stricter. It used to replace the fixed
# rules, so annotating a dangerous step turned its approval into a 4 s countdown.


@pytest.mark.parametrize("step", [
    Action("key", text="Return", review="Cleans up"),
    Action("type", text="rm -r x\n", review="Cleans up"),
])
def test_claude_review_never_weakens_a_terminal_approval(step):
    r = G.review_step(step, None, fg("cmd.exe", "c"))
    assert r == Review(V.APPROVE, "Runs a command in Cmd. Claude says: Cleans up")


def test_claude_review_never_weakens_other_approvals():
    r = G.review_step(Action("key", text="shift+delete", review="tidying"), None, fg())
    assert r == Review(V.APPROVE, "permanent delete (Shift+Delete). Claude says: tidying")
    r = G.review_step(Action("key", text="super+r", review="tidying"), None, fg())
    assert r == Review(V.APPROVE, "Opens the Run dialog. Claude says: tidying")


def test_the_rule_comes_before_what_claude_says():
    r = G.review_step(click(review="Only refreshes the page"), btn("Send"), fg())
    assert r == Review(V.APPROVE, 'Clicking "Send" in Outlook. Claude says: Only refreshes '
                                  "the page", mail=True)
    r = G.review_step(Action("key", text="Return", review="Sends the note to Alex"), None,
                      fg("slack.exe", "Slack"))
    assert r == Review(V.REVIEW, "Enter will send this in Slack. "
                                 "Claude says: Sends the note to Alex")


# ------------------------------------------------------------------ every way to press Enter


def test_every_key_name_that_sends_enter_is_known_to_the_guardian():
    from tandem.guardian import _ENTER_NAMES
    from tandem.inputs import _NAMED_KEYS, EXT, VK_RETURN

    assert {n for n, vk in _NAMED_KEYS.items() if vk & ~EXT == VK_RETURN} == _ENTER_NAMES


def test_every_windows_key_name_is_known_to_the_guardian():
    from tandem.inputs import _NAMED_KEYS, EXT, VK_LWIN

    for name in (n for n, vk in _NAMED_KEYS.items() if vk & ~EXT in (VK_LWIN, 0x5C)):
        assert verdict(Action("key", text=f"{name}+r"), None) is V.APPROVE, name


@pytest.mark.parametrize("name", ["key", "hold_key"])
def test_keypad_enter_and_held_enter_count_as_enter(name):
    a = Action(name, text="kp_enter")
    assert verdict(a, None, fg("cmd.exe", "c")) is V.APPROVE
    assert verdict(a, None, fg("slack.exe", "Slack")) is V.REVIEW
    assert verdict(Action(name, text="ctrl_l+kp_enter"), None, fg("slack.exe", "S")) is V.REVIEW
    assert verdict(a, edit(), fg()) is V.ALLOW


def test_left_and_right_modifier_names_do_not_dodge_rules():
    assert verdict(Action("key", text="shift_l+delete"), None) is V.APPROVE
    pw = edit("Password", is_password=True)
    assert verdict(Action("key", text="shift_r+a"), pw) is V.HANDOFF


@pytest.mark.parametrize("step", [
    Action("type", text="cmd /c rmdir /s /q x\n"),
    Action("key", text="Return"),
    Action("key", text="kp_enter"),
])
def test_running_something_from_the_run_dialog_needs_approval(step):
    r = G.review_step(step, edit("Open:"), fg("explorer.exe", "Run"))
    assert r == Review(V.APPROVE, "Runs a command from the Run dialog")


def test_run_dialog_rule_leaves_file_explorer_alone():
    enter = Action("key", text="Return")
    assert verdict(enter, edit("Address"), fg("explorer.exe", "Documents")) is V.ALLOW
    assert verdict(Action("type", text="notepad"), edit("Open:"),
                   fg("explorer.exe", "Run")) is V.ALLOW


# ------------------------------------------------------------------ pressing the focused button


@pytest.mark.parametrize("step", [
    Action("key", text="Return"), Action("key", text="kp_enter"), Action("key", text="space"),
    Action("hold_key", text="Return"), Action("type", text="\n"),
])
def test_pressing_a_focused_consequential_button_is_gated(step):
    shop = fg("chrome.exe", "Checkout - Shop")
    assert verdict(step, btn("Place order", proc="chrome.exe"), shop) is V.APPROVE
    assert verdict(step, btn("Submit", proc="chrome.exe"), shop) is V.REVIEW
    assert verdict(step, btn("Next page", proc="chrome.exe"), shop) is V.ALLOW


def test_pressing_a_focused_button_says_which_one():
    r = G.review_step(Action("key", text="Return"), btn("Place order", proc="chrome.exe"),
                      fg("chrome.exe", "Checkout - Shop"))
    assert r.reason == 'Pressing "Place order" in Chrome'


@pytest.mark.parametrize("combo", ["Tab", "Escape", "alt+space", "super+space", "ctrl+space"])
def test_other_keys_on_a_focused_button_are_allowed(combo):
    assert verdict(Action("key", text=combo), btn("Place order")) is V.ALLOW


def test_enter_in_a_field_named_like_a_button_is_allowed():
    assert verdict(Action("key", text="Return"), edit("Send to")) is V.ALLOW


def test_a_bare_mouse_press_on_a_consequential_button_is_gated():
    assert verdict(Action("left_mouse_down"), btn("Buy now", proc="chrome.exe")) is V.APPROVE
    assert verdict(Action("left_mouse_down"), btn("Open file")) is V.ALLOW


def test_keyboard_into_tandems_own_foreground_is_blocked_without_a_target():
    from tandem.config import GuardianConfig
    from tandem.contracts import Action, TargetInfo, Verdict
    from tandem.guardian import Guardian
    g = Guardian(GuardianConfig(), own_pid=4242)
    fg = TargetInfo(process_id=4242, process_name="python.exe", window_title="tandem")
    for a in (Action("key", text="Return"), Action("type", text="hi"),
              Action("hold_key", text="ctrl", duration=1.0)):
        assert g.review_step(a, None, fg).verdict is Verdict.BLOCK
    other = TargetInfo(process_id=7, process_name="notepad.exe", window_title="Notepad")
    assert g.review_step(Action("key", text="Return"), edit(), other).verdict is Verdict.ALLOW


# ------------------------------------------------------------------ elevated windows


def elev(t: TargetInfo) -> TargetInfo:
    return dataclasses.replace(t, elevated=True)


@pytest.mark.parametrize(
    "action",
    [
        click(), Action("right_click", coordinate=(1, 1)),
        Action("double_click", coordinate=(1, 1)),
        Action("left_click_drag", start_coordinate=(1, 1), coordinate=(5, 5)),
        Action("scroll", coordinate=(1, 1), scroll_direction="down", scroll_amount=3),
        Action("left_mouse_down"), Action("left_mouse_up"),
    ],
)
def test_pointer_step_on_elevated_target_is_handoff(action):
    r = G.review_step(action, elev(btn("Ok", proc="vendortool.exe")), fg())
    assert r.verdict is V.HANDOFF
    assert "Vendortool is running as administrator" in r.reason
    assert "restart tandem as administrator" in r.reason


@pytest.mark.parametrize(
    "action",
    [Action("type", text="hi"), Action("key", text="ctrl+a"),
     Action("hold_key", text="shift", duration=1)],
)
def test_keyboard_step_on_elevated_foreground_is_handoff(action):
    r = G.review_step(action, None, elev(fg("taskmgr.exe", "Task Manager")))
    assert r.verdict is V.HANDOFF and "Taskmgr" in r.reason


def test_elevated_foreground_does_not_stop_pointer_steps_on_normal_target():
    assert verdict(click(), btn("Ok"), elev(fg())) is V.ALLOW


def test_elevated_target_does_not_stop_keyboard_steps():
    assert verdict(Action("key", text="ctrl+a"), elev(btn("Ok")), fg()) is V.ALLOW


def test_wait_stays_allowed_when_elevated():
    assert verdict(Action("wait", duration=1), elev(btn("Ok")), elev(fg())) is V.ALLOW


def test_blocked_app_rule_beats_elevated_rule():
    assert verdict(click(), elev(btn("x", proc="keepass.exe"))) is V.BLOCK


def test_elevated_reason_falls_back_to_window_title():
    t = TargetInfo(name="x", window_title="Some Tool", process_id=100, elevated=True)
    assert "Some Tool is running as administrator" in G.review_step(click(), t, fg()).reason


def test_mouse_move_over_elevated_window_is_allowed():
    from tandem.config import GuardianConfig
    from tandem.contracts import Action, TargetInfo, Verdict
    from tandem.guardian import Guardian
    g = Guardian(GuardianConfig(), own_pid=4242)
    admin = TargetInfo(name="Services", process_name="mmc2.exe", process_id=9, elevated=True)
    assert g.review_step(Action("mouse_move", coordinate=(1, 1)), admin,
                         TargetInfo()).verdict is Verdict.ALLOW


# ------------------------------------------------------------------ what can't be seen


@pytest.mark.parametrize("step", [
    Action("key", text="Return"), Action("key", text="kp_enter"), Action("key", text="space"),
    Action("key", text="a"), Action("hold_key", text="Return"), Action("type", text="hi"),
])
def test_keys_into_an_unreadable_focus_are_shown_first(step):
    """No answer about the focus: it could be a password field, or a "Pay" button."""
    assert judges_focus(step)  # so the executor did try to look
    assert verdict(step, None) is V.REVIEW


@pytest.mark.parametrize("combo", ["ctrl+a", "Tab", "Escape", "Down", "alt+F4"])
def test_shortcuts_that_do_not_depend_on_the_focus_need_no_look(combo):
    assert not judges_focus(Action("key", text=combo))
    assert verdict(Action("key", text=combo), None) is V.ALLOW


def test_a_lone_carriage_return_is_an_enter():
    step = Action("type", text="echo hi\rdel /q *")
    assert verdict(step, edit("Terminal"), fg("windowsterminal.exe", "pwsh")) is V.APPROVE


@pytest.mark.parametrize(("name", "want"), [("Pay now", V.APPROVE), ("Send", V.APPROVE),
                                            ("Submit", V.REVIEW), ("Canvas", V.ALLOW)])
def test_a_drag_that_ends_on_a_consequential_button_is_judged_like_a_click(name, want):
    step = Action("left_click_drag", start_coordinate=(1, 1), coordinate=(1, 1))
    assert verdict(step, btn(name)) is want


# ------------------------------------------------------------------ every way to run a command

TERM = fg("windowsterminal.exe", "pwsh")
VSCODE = fg("code.exe", "main.py - Visual Studio Code")
SHELL_BOX = TargetInfo(name="Terminal 1, pwsh", control_type="EditControl",
                       process_name="code.exe", process_id=100)


@pytest.mark.parametrize("combo", ["ctrl+m", "ctrl+j", "ctrl+v", "ctrl+shift+v", "shift+Insert"])
def test_terminals_take_more_than_enter(combo):
    step = Action("key", text=combo)
    assert verdict(step, None, TERM) is V.APPROVE
    assert verdict(step, SHELL_BOX, VSCODE) is V.APPROVE
    assert verdict(step, edit(), fg()) is V.ALLOW


def test_pasting_in_an_editor_needs_to_know_where():
    for combo in ("ctrl+v", "shift+Insert", "ctrl+m"):
        paste = Action("key", text=combo)
        assert needs_focus(paste, VSCODE)
        assert verdict(paste, None, VSCODE) is V.REVIEW
    assert verdict(Action("key", text="ctrl+m"), None, fg()) is V.ALLOW  # Enter only in a terminal
    assert not needs_focus(Action("key", text="ctrl+s"), VSCODE)


def test_headlines_are_not_buttons():
    for kind in ("HyperlinkControl", "ListItemControl", "TextControl"):
        assert verdict(click(), btn("How to uninstall Python", kind=kind)) is V.ALLOW
        assert verdict(click(), btn("Uninstall Python", kind=kind)) is V.APPROVE
    assert verdict(click(), btn("What a deal, buy now")) is V.APPROVE  # a button all the same


def test_right_click_pastes_into_a_terminal():
    pane = TargetInfo(name="pwsh", control_type="TextControl", process_name="windowsterminal.exe")
    tab = dataclasses.replace(pane, control_type="TabItemControl")
    step = Action("right_click", coordinate=(1, 1))
    assert verdict(step, pane, TERM) is V.APPROVE
    assert verdict(step, tab, TERM) is V.ALLOW
    assert verdict(click(), pane, TERM) is V.ALLOW


def test_enter_in_an_editor_depends_on_where_the_keys_go():
    enter = Action("key", text="Return")
    assert verdict(enter, SHELL_BOX, VSCODE) is V.APPROVE
    assert verdict(enter, edit("main.py"), VSCODE) is V.ALLOW
    assert verdict(enter, edit("terminal.py, Editor Group 1"), VSCODE) is V.ALLOW
    assert verdict(enter, edit("x"), fg("powershell_ise.exe", "ISE")) is V.APPROVE


def test_the_run_dialog_in_any_language():
    german = dataclasses.replace(fg("explorer.exe", "Ausführen"), window_class="#32770")
    box = edit("Öffnen:", automation_id="1001")
    assert verdict(Action("key", text="Return"), box, german) is V.APPROVE
    ok = btn("OK", proc="explorer.exe", automation_id="1")
    assert verdict(click(), ok, fg("explorer.exe", "Run")) is V.APPROVE
    assert verdict(click(), ok, german) is V.REVIEW  # which dialog it is can't be told
    assert verdict(click(), ok, fg("explorer.exe", "Downloads")) is V.ALLOW


@pytest.mark.parametrize(("text", "want"), [
    ("cmd /c del x", V.APPROVE), ("powershell -enc AAAA", V.APPROVE),
    (r"C:\Users\me\Downloads\setup.exe", V.APPROVE), (r"\\host\share\run.ps1", V.APPROVE),
    ('"C:\\a b\\x.bat" now', V.APPROVE),
    (r"wscript C:\t\run.js", V.APPROVE), (r"C:\t\run.js", V.APPROVE),
    ("powershell rm x", V.APPROVE), ("curl https://example.com/x", V.APPROVE),
    ("powershell scripts/x", V.APPROVE), ("cmd.exe", V.APPROVE),
    ("notepad", V.ALLOW), ("Visual Studio Code", V.ALLOW), ("cmd", V.ALLOW),
    ("node.js", V.ALLOW), ("Node.js command prompt", V.ALLOW), ("vue.js tutorial", V.ALLOW),
    ("PowerShell ISE", V.ALLOW), ("PowerShell 7 (x64)", V.ALLOW), ("WSL Settings", V.ALLOW),
    ("Windows PowerShell", V.ALLOW), ("command prompt", V.ALLOW), ("app.js", V.ALLOW),
    (r"C:\Users\me\Downloads", V.ALLOW), ("youtube.com", V.ALLOW), ("budget 2026.xlsx", V.ALLOW),
])
@pytest.mark.parametrize("where", ["searchhost.exe", "explorer.exe"])
def test_command_lines_typed_where_windows_runs_them(text, want, where):
    assert verdict(Action("type", text=text), edit("Search"), fg(where, "Search")) is want
    assert verdict(Action("type", text=text), edit(), fg()) is V.ALLOW


# ------------------------------------------------------------------ spending money


@pytest.mark.parametrize("name", [
    "Place your order", "Book now", "Complete booking", "Reserve", "Place bid", "Upgrade now",
    "Start free trial", "Add funds",
    "Withdraw", "Sell all", "Reset this PC", "Erase everything",
    "Continue \u2013 $129.00", "Subscribe", "Checkout \u20ac20",
    "\u041e\u043f\u043b\u0430\u0442\u0438\u0442\u044c", "\u7acb\u5373\u8d2d\u4e70",
    "\u6ce8\u6587\u3092\u78ba\u5b9a\u3059\u308b",
    "\u03a1\u0391\u03a5 now",
])
def test_buttons_that_spend_money_wait(name):
    assert verdict(click(), btn(name)) is V.APPROVE


@pytest.mark.parametrize("name", [
    "Monday, June 3, 2027, $129", "256GB $899", "Checking account $1,234.56", "$25",
    "See all 12 offers $15.99", "Get $10 off", "\u8cfc\u5165\u5c65\u6b74",
    "Sell", "Seller details", "Reset filters", "Add to cart $12.99",
    "Under $25", "Reservations", "Order by date", "Booking.com", "Trial",
])
def test_shopping_around_does_not(name):
    assert verdict(click(), btn(name)) is V.ALLOW


@pytest.mark.parametrize(("note", "want"), [
    ("Places the order for $129", V.APPROVE), ("Buys the headphones", V.APPROVE),
    ("Submits the payment", V.APPROVE), ("Books the 9:40 flight", V.APPROVE),
    ("Confirms the plan at 12 EUR a month", V.APPROVE),
    ("Puts the list in order", V.REVIEW), ("Opens the order history", V.REVIEW),
])
def test_claudes_own_words_about_money_count(note, want):
    r = G.review_step(click(review=note), btn("Continue"), fg())
    assert r == Review(want, f'Clicking "Continue" in Outlook. Claude says: {note}')


# ------------------------------------------------------------------ boxes that run what is in them

SEARCH = fg("searchhost.exe", "Search")
FOLDER = fg("explorer.exe", "Downloads")
SAVE_AS = dataclasses.replace(fg("chrome.exe", "Save As"), window_class="#32770")


def box(value, name="Address Bar"):
    return edit(name, value=value)


@pytest.mark.parametrize("where", [SEARCH, FOLDER, SAVE_AS])
def test_enter_is_judged_by_what_the_box_holds(where):
    """Pasted, typed in pieces or left there by somebody else: Enter runs it all the same."""
    enter, paste = Action("key", text="Return"), Action("key", text="ctrl+v")
    r = G.review_step(enter, box("powershell -c calc"), where)
    assert r.verdict is V.APPROVE and "powershell -c calc" in r.reason
    assert verdict(Action("type", text="shell -c calc\n"), box("power"), where) is V.APPROVE
    assert verdict(Action("type", text="cmd /c calc\n"), box("C:\\Users"), where) is V.APPROVE
    assert verdict(enter, box("C:\\Users\\me\\Documents"), where) is V.ALLOW
    # one question is enough: a box that can be read is judged at Enter
    assert verdict(Action("type", text="cmd /c calc"), box(""), where) is V.ALLOW
    assert verdict(paste, box(""), where) is V.ALLOW
    assert verdict(Action("type", text="cmd /c calc"), box(None), where) is V.APPROVE
    assert verdict(paste, box(None), where) is V.APPROVE
    assert verdict(paste, None, where) is V.REVIEW


def test_copying_files_in_explorer_is_not_running_them():
    row = btn("report.docx", kind="ListItemControl", proc="explorer.exe")
    assert verdict(Action("key", text="ctrl+v"), row, FOLDER) is V.ALLOW


@pytest.mark.parametrize("step", [
    Action("double_click", coordinate=(1, 1)), Action("key", text="Return"),
])
def test_opening_a_program_file(step):
    def row(name):
        return btn(name, kind="ListItemControl", proc="explorer.exe")

    assert verdict(step, row("setup.exe"), FOLDER) is V.APPROVE
    assert verdict(step, row("report.docx"), FOLDER) is V.ALLOW
    assert verdict(click(), row("setup.exe"), FOLDER) is V.ALLOW  # only selects it


def test_a_search_result_that_is_a_command():
    hit = btn("cmd /c calc, Run command", kind="ListItemControl", proc="searchhost.exe")
    assert verdict(click(), hit, SEARCH) is V.APPROVE
    app = btn("Calculator, App", kind="ListItemControl", proc="searchhost.exe")
    assert verdict(click(), app, SEARCH) is V.ALLOW


@pytest.mark.parametrize("line", [
    '"powershell" -c calc', "C:\\Windows\\System32\\cmd /c calc", "conhost powershell",
    "cmd/c calc", "%comspec% /c calc", "winget install --id x", "ssh -oProxyCommand=calc x",
    "python -c 1", "powershell help ;calc", "powershell 1 ;calc", "powershell help (calc)",
])
def test_command_lines_in_disguise(line):
    assert is_command_line(line)


@pytest.mark.parametrize("line", [
    "PowerShell 7-preview (x64)", "python tutorial", "Python 3.13 (64-bit)",
    "Windows PowerShell (x86)", "py", "reg edit",
    "node.js download", "perl cookbook",
])
def test_names_that_only_look_like_commands(line):
    assert not is_command_line(line)


def test_a_console_window_of_any_program_is_a_terminal():
    ssh = dataclasses.replace(fg("ssh.exe", "ssh"), window_class="ConsoleWindowClass")
    text = TargetInfo(name="ssh", control_type="TextControl", process_name="ssh.exe",
                      process_id=ssh.process_id)
    assert verdict(Action("key", text="Return"), text, ssh) is V.APPROVE
    assert verdict(Action("right_click", coordinate=(1, 1)), text, ssh) is V.APPROVE


def test_the_terminals_own_paste_menu():
    item = btn("Paste", kind="MenuItemControl", proc="windowsterminal.exe")
    assert verdict(click(), item, TERM) is V.APPROVE
    assert verdict(click(), dataclasses.replace(item, name="Copy"), TERM) is V.ALLOW


def test_space_on_ok_runs_it_too():
    ok = btn("OK", proc="explorer.exe", automation_id="1")
    assert verdict(Action("key", text="space"), ok, fg("explorer.exe", "Run")) is V.APPROVE


@pytest.mark.parametrize("combo", ["ctrl+control+v", "ctrl+v+a", "control_l+v", "shift_r+ins",
                                   "ctrl+control+m"])
def test_other_spellings_of_the_same_keys(combo):
    assert verdict(Action("key", text=combo), None, TERM) is V.APPROVE


def test_win_r_with_both_windows_keys():
    assert verdict(Action("key", text="win+super_r+r"), None) is V.APPROVE


@pytest.mark.parametrize("key", ["kp_5", "period", "a+b", "shift+minus"])
def test_every_key_that_writes_a_character_is_kept_out_of_passwords(key):
    assert verdict(Action("key", text=key), edit("Password", is_password=True)) is V.HANDOFF


# ------------------------------------------------------------------ what the card says


def test_claudes_note_never_passes_for_tandems_own_words():
    r = G.review_step(click(review='Clicking "Save draft" in Chrome'), btn("Go"), fg())
    assert r.reason == 'Clicking "Go" in Outlook. Claude says: Clicking "Save draft" in Chrome'
    r = G.review_step(Action("key", text="ctrl+s", review="Saves"), None, fg())
    assert r.reason == "Pressing ctrl+s in Notepad. Claude says: Saves"


def test_the_words_it_was_stopped_for_are_on_the_card():
    name = "Continue " + "a" * 80 + " pay now " + "b" * 80
    assert "pay now" in G.review_step(click(), btn(name), fg()).reason


def test_a_question_does_not_hide_the_button():
    link = btn("Why wait? Buy now", kind="HyperlinkControl")
    assert verdict(click(), link) is V.APPROVE
    assert verdict(click(), btn("Allow")) is V.REVIEW
    assert verdict(click(), btn("Allow all cookies")) is V.ALLOW


def test_what_is_in_a_box_never_reaches_a_log():
    assert "hunter2" not in repr(box("hunter2")) + box("hunter2").label()


@pytest.mark.parametrize("box_id", ["1001", "1148"])
def test_a_file_name_in_a_dialog_is_not_run(box_id):
    """Saving build.ps1 is an everyday step. The dialog's address bar still asks."""
    enter = Action("key", text="Return")
    file_name = edit("File name:", value="build.ps1", automation_id=box_id)
    assert verdict(enter, file_name, SAVE_AS) is V.ALLOW
    assert verdict(Action("type", text="setup.exe\n"), file_name, SAVE_AS) is V.ALLOW
    address = dataclasses.replace(file_name, name="Address", automation_id="41477")
    assert verdict(enter, address, SAVE_AS) is V.APPROVE
    run = dataclasses.replace(fg("explorer.exe", "Run"), window_class="#32770")
    assert verdict(enter, dataclasses.replace(file_name, name="Open:"), run) is V.APPROVE


def test_enter_on_a_search_result_that_is_a_command():
    hit = btn("powershell -enc AAAA, Run command", kind="ListItemControl", proc="searchhost.exe")
    assert verdict(Action("key", text="Return"), hit, SEARCH) is V.APPROVE


def test_a_link_about_the_federal_reserve():
    link = btn("Federal Reserve", kind="HyperlinkControl")
    assert verdict(click(), link) is V.ALLOW


@pytest.mark.parametrize("text", ["/" * 20_000, "-" * 20_000, " " * 20_000, "cmd/" * 5_000,
                                  "a/" * 10_000, '"' * 20_000, "/powershell help" * 1_500])
def test_long_text_does_not_freeze_the_window(text):
    started = time.perf_counter()
    is_command_line(text)
    assert time.perf_counter() - started < 0.5

@pytest.mark.parametrize("note", [
    "Sends the email to Dana. You can't undo sending it",
    "Sends the email; there is no way to cancel sending",
    "Send feedback email to Sam",
    "Emails the report to the client",
    "Email Sam the report",
    "Replies to Dana's email",
    "Forwards the contract to Dana",
    "This email goes out to the whole team",
    "Last check before sending the email to Dana",
    "Undo send is off, so this is final",
    "Sends the signed contract to the back office",
    "Sends the form to the background check company",
    "Clicking this emails Dana the invoice",
    "Submits the form and so emails Dana the invoice",
])
def test_claudes_note_about_an_email_waits_however_it_is_put(note):
    icon = TargetInfo(control_type="ButtonControl", process_name="chrome.exe")
    r = G.review_step(click(review=note), icon, GMAIL)
    assert r.verdict is V.APPROVE and r.mail


@pytest.mark.parametrize("note", [
    "Closes the draft without sending", "Sends the document to the printer",
    "Moves the emails to the archive", "Deletes 3 emails from Sam",
])
def test_a_note_about_something_else_keeps_its_countdown(note):
    assert G.review_step(click(review=note), btn("OK", proc="chrome.exe"), GMAIL).verdict \
        is V.REVIEW


@pytest.mark.parametrize("where", [
    fg("superhuman.exe", "Superhuman"), fg("chrome.exe", "Imbox - HEY"),
    fg("chrome.exe", "Inbox | Front"), fg("msedge.exe", "Yahoo Mail - Work - Microsoft Edge"),
    fg("firefox.exe", "Compose \u2013 Fastmail \u2014 Mozilla Firefox"),
    fg("chrome.exe", "Email - sam@example.com - IONOS"), fg("chrome.exe", "mailbox.org - Compose"),
    fg("chrome.exe", "Slack - sam@gmail.com - Gmail"),
])
def test_the_send_shortcut_waits_in_other_mail_apps(where):
    assert verdict(Action("key", text="ctrl+Return"), None, where) is V.APPROVE


@pytest.mark.parametrize("title, waits", [
    ("Re: Slack rollout - Front - Google Chrome", True),
    ("Discord moderation - Zendesk", True),
    ("Contact - X", True),
    ("Slack - sam@gmail.com - Gmail and 2 more pages - Personal - Microsoft\u200b Edge", True),
    ("(2) WhatsApp and 3 more pages - Personal - Microsoft\u200b Edge", False),
    ("general (Channel) - Acme - Slack and 1 more page - Personal - Microsoft Edge", False),
    ("Chat | Sam | Microsoft Teams and 2 more pages - Work - Microsoft Edge", False),
    ("Home / X and 4 more pages - Personal - Microsoft Edge", False),
    ("Messenger | Facebook", False),
    ("email-team (Channel) - Acme - Slack - Google Chrome", False),
    ("* general (Channel) - Acme - Slack", False),
    ("(3) Discord | #general | Our server", False),
    ("\u2022 Discord | @sam", False),
    ("Chat | Sam | Microsoft Teams", False),
    ("(2) WhatsApp - Google Chrome", False),
    ("(12) WhatsApp Business - Google Chrome", False),
    ("Telegram Web A", False),
    ("Sam (@sam) / X", False),
])
def test_a_chat_is_told_by_its_name_in_the_title_not_by_a_mention(title, waits):
    where = fg("chrome.exe", title)
    r = G.review_step(click(), btn("Send", proc="chrome.exe"), where)
    assert (r.verdict is V.APPROVE) is waits


def test_apps_go_by_the_name_people_know():
    assert G.review_step(click(), btn("Send", proc="olk.exe"), OUTLOOK).reason \
        == 'Clicking "Send" in Outlook'


def test_titles_can_be_left_empty_in_the_settings():
    bare = Guardian(GuardianConfig(mail_titles=(), messaging_titles=("",)), own_pid=OWN)
    assert not bare.is_mail(GMAIL) and not bare.is_messaging(GMAIL)
    assert bare.review_step(click(), btn("Send", proc="chrome.exe"), GMAIL).verdict is V.APPROVE


@pytest.mark.parametrize("kind", ["Button", "MenuItem", "Group", "Custom", "ListItem", "TabItem",
                                  "Hyperlink", "Text", "Image"])
@pytest.mark.parametrize("text", [" ", "yes please"])
def test_a_typed_space_presses_the_button_with_the_focus(text: str, kind: str) -> None:
    page = TargetInfo(name="Checkout", control_type="WindowControl", process_name="chrome.exe",
                      process_id=100, window_title="Checkout")
    button = TargetInfo(name="Place order", control_type=f"{kind}Control",
                        process_name="chrome.exe", process_id=100)
    typed = g().review_step(Action("type", text=text), button, page)
    pressed = g().review_step(Action("key", text="space"), button, page)
    assert typed.verdict is pressed.verdict is Verdict.APPROVE
    box = dataclasses.replace(button, name="Notes", control_type="EditControl")
    assert g().review_step(Action("type", text=text), box, page).verdict is Verdict.ALLOW
