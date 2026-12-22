"""The safety gate: every action is judged here, from what is under the pointer or focused,
before it is sent. Pure Python, no Win32.

Verdicts, mildest to strictest: ALLOW, REVIEW (countdown), APPROVE (explicit go-ahead),
HANDOFF (the user does it), BLOCK (never). Blocks and hand-offs are checked first. Of the
rules that ask the user, the strictest match wins, so Claude's own ``review`` note can make
a step stricter but never milder.
"""

from __future__ import annotations

import dataclasses
import re
import unicodedata
from collections.abc import Iterable

from .config import GuardianConfig
from .contracts import CLICK_NAMES, Action, Review, TargetInfo, Verdict

_NEVER = re.compile(r"(?!)")

# Controls that hold text or structure rather than a button-like action.
_NOT_BUTTONLIKE = frozenset({"edit", "document", "pane", "window"})
# Web pages turn any of these into a button. Only a short name makes that likely.
_MAYBE_BUTTON = frozenset({"custom", "group", "text", "image"})
_MAYBE_NAME_LIMIT = 20
# Real buttons count however long their name is; rows and links with long names are content.
_BUTTONS = frozenset({"button", "splitbutton"})
_NAME_LIMIT = 40
# A search result or an article, not something that acts: "How to uninstall Python".
_HEADLINE = re.compile(r"(?:how|why|what|where|when|who|which)\b", re.IGNORECASE)
# Their whole name counts for the strict words, not just the part before ":" or "(". (In a
# list that part is the sender or the title, and the rest is somebody's text.)
_FULL_NAME = _BUTTONS | _MAYBE_BUTTON | {"hyperlink", "menuitem", "checkbox", "radiobutton"}
_AMOUNT = re.compile(
    r"[$€£¥₹]\s?\d|\d\s?(?:€|£|zł|kr\b|usd\b|eur\b|gbp\b|inr\b)|\b(?:usd|eur|gbp|inr|rs)\.?\s?\d",
    re.IGNORECASE)
# A price alone is a fare on a calendar or a product variant. With one of these it is a deal.
_COMMITS = re.compile(
    r"\b(?:continue|confirm|submit|proceed|complete|finish|place|order|book|rent|send|tip|give|"
    r"upgrade|renew|join|start|bid|pledge|add funds|top up)\b")
# How Claude puts it when a step costs money: "Places the order for $129", "Books the flight".
_SPENDS = re.compile(
    r"\b(?:pay(?:s|ing|ments?)?(?! attention)|buy(?:s|ing)?|purchas(?:es?|ing)"
    r"|book(?:s|ing)|reserv(?:es?|ing)|plac(?:es?|ing) (?:\w+ ){0,2}(?:order|bid|bet)|orders"
    r"|subscri(?:bes?|bing|ption)|donat(?:es?|ing|ion)|transfers?|spends?)\b")

# A button that sends something, and names with "send" in them that don't.
_SENDS = re.compile(
    r"\b(?:send(?:s|ing)?|senden|absenden|envoyer|enviar|invia|verzenden)\b")
_SENDS_NOTHING = re.compile(
    r"\b(?:(?:don ?t|do not|undo|cancel|stop) send(?:ing)?|send (?:to (?:back|bottom|background)"
    r"|backwards?|options|receive|feedback)|(?:more )?send options)\b|^send to$")
# Claude's own words for a step are a sentence: "You can't undo sending it" is about sending all
# the same. So only what surely says that nothing is sent is taken out of it.
_NOT_SENT = re.compile(
    r"\b(?:without|don ?t|doesn ?t|do not|does not) send(?:ing)?\b"
    r"|\bsend(?:s|ing)? (?:\w+ ){0,4}to (?:the |your )?(?:printer|trash|bin|recycle bin)$")
# How else it puts sending an email. The noun is no reason to wait: "Deletes 3 emails".
_EMAILS = re.compile(
    r"^e ?mails? (?!(?:are|is|will|from|that|you)\b)|\be ?mailing\b"
    r"|\b(?:this|it|that|which|will|then|and) e ?mails? (?!(?:from|to)\b)"
    r"|\be ?mails (?:the|this|it|them|him|her|your|an?|everyone)\b")
_EMAILS_SOMEONE = re.compile(r"\b[Ee]-?mails (?=[A-Z])")  # "...and so emails Dana the invoice"
_MAILS_ON = re.compile(  # said in a mail app
    r"^(?:reply|forward) |\b(?:repl(?:ies|ying) (?:to|all)|forward(?:s|ing)|go(?:es)? out)\b")

_TEXT_MODIFIERS = frozenset({"shift"})
# Keys with a name that still write a character.
_TEXT_KEYS = frozenset({
    "space", "minus", "equal", "plus", "comma", "period", "slash", "semicolon", "apostrophe",
    "quote", "bracketleft", "bracketright", "backslash", "grave", *(f"kp_{n}" for n in range(10)),
})
_SAME_KEY = {"control": "ctrl", "ins": "insert", "del": "delete", "option": "alt", "win": "super",
             "windows": "super", "cmd": "super", "command": "super", "meta": "super"}
_NON_TEXT_MODIFIERS = frozenset(
    {"ctrl", "control", "alt", "cmd", "command", "super", "win", "windows", "meta", "option"}
)
_ENTER_NAMES = frozenset({"return", "enter", "kp_enter"})
_SEND_COMBOS = frozenset(
    frozenset({*mods, enter})
    for enter in _ENTER_NAMES for mods in ((), ("ctrl",), ("control",))
)

# Where a window's title is the page's. A document called "Mail merge" is no mailbox.
_BROWSERS = frozenset({
    "chrome.exe", "msedge.exe", "firefox.exe", "brave.exe", "opera.exe", "opera_gx.exe",
    "vivaldi.exe", "arc.exe", "chromium.exe", "librewolf.exe", "waterfox.exe", "zen.exe",
    "floorp.exe", "duckduckgo.exe", "comet.exe", "dia.exe", "applicationframehost.exe",
    "msedgewebview2.exe", "",
})
_TERMINAL_PROCESSES = frozenset({
    "cmd.exe", "powershell.exe", "pwsh.exe", "windowsterminal.exe", "wt.exe", "conhost.exe",
    "openconsole.exe", "bash.exe", "wsl.exe", "mintty.exe", "alacritty.exe", "wezterm-gui.exe",
    "powershell_ise.exe", "wezterm.exe", "ghostty.exe", "warp.exe", "tabby.exe", "hyper.exe",
    "rio.exe", "contour.exe", "kitty.exe", "putty.exe", "conemu.exe", "conemu64.exe",
    "mobaxterm.exe", "securecrt.exe", "git-bash.exe", "nu.exe", "ubuntu.exe", "debian.exe",
})
# Editors with a terminal inside: there, the focused control says which one has the keys.
_EDITOR_PROCESSES = frozenset({
    "code.exe", "code - insiders.exe", "vscodium.exe", "cursor.exe", "windsurf.exe",
    "devenv.exe", "idea64.exe", "pycharm64.exe", "webstorm64.exe", "rider64.exe",
    "goland64.exe", "clion64.exe", "phpstorm64.exe", "rubymine64.exe", "datagrip64.exe",
    "studio64.exe", "zed.exe", "trae.exe", "antigravity.exe", "positron.exe",
})
_TERMINAL_NAME = re.compile(r"^\W*terminal\b(?!\.\w)", re.IGNORECASE)  # not "terminal.py"
_CONSOLE_CLASS = "ConsoleWindowClass"  # python.exe, ssh.exe... in a window of their own
_TERMINAL_ENTER = (frozenset({"ctrl", "m"}), frozenset({"ctrl", "j"}))
_PASTE = (frozenset({"ctrl", "v"}), frozenset({"shift", "insert"}))
# Places where a line of text can start a program: Start search, File Explorer's address bar,
# the Run dialog and the address bar of every Open and Save dialog. Opening an app by name is
# fine; a program file or a command line is not.
_SEARCH = frozenset({"searchhost.exe", "searchapp.exe", "startmenuexperiencehost.exe"})
_LAUNCHERS = _SEARCH | {"explorer.exe"}
_BOXES = frozenset({"edit", "combobox", "document"})
# "File name:" in a Save and an Open dialog. A name in there is saved or opened, not run.
_FILE_NAME_IDS = frozenset({"1001", "1148"})
_PROGRAM_TYPES = (r"\.(?:exe|bat|cmd|ps1|vbs|vbe|jse|wsf|msi|msp|msix|msixbundle|appx|"
                  r"appxbundle|hta|scr|cpl|msc|pif|jar|reg|lnk)\b")
_PROGRAM_FILE = re.compile(
    rf"[\w)%\"-]{_PROGRAM_TYPES}"
    r"|[\\/][^\\/\r\n]*\.js\b"  # a path to a script; "node.js" is a product
    r"|\\[^\\/\r\n]*\.com\b",  # an old program in a folder; "example.com" is a web page
    re.IGNORECASE)
_PROGRAM_ITEM = re.compile(rf"(?:{_PROGRAM_TYPES}|\.js|\.com)$", re.IGNORECASE)
_RUNNER = re.compile(
    r"(?:^|[\\/])(?:(?P<shell>powershell|pwsh|bash|wsl|wt)|(?P<tool>cmd|comspec%|reg|curl|winget|"
    r"ftp|ssh|pythonw?|py|node|perl|ruby)|"
    r"wscript|cscript|mshta|rundll32|regsvr32|msiexec|certutil|bitsadmin|schtasks|conhost|"
    r"""forfiles|wmic)["']?(?:\s+|(?=/))(?P<rest>\S.*)$""", re.IGNORECASE)
_LEADING_PUNCT = re.compile(r"^\W+")
# A shell takes any words after it, except the ones people search for: "PowerShell ISE".
_PRODUCT_WORDS = re.compile(
    r"(?:(?:ise|core|settings|preview|prompt|terminal|profile|version|tutorial|commands?|"
    r"scripts?|scripting|docs?|help|on|in|vs|and|[\d.]+(?:-preview)?|\(x(?:86|64)\))"
    r"(?:\s+(?:[\w.]+|\(x(?:86|64)\)))*)$",
    re.IGNORECASE)
_ARGUMENTS = re.compile(r"(?:^|\s)[-/]\S|[\\:/\"'|;&]")
_DIALOG_CLASS = "#32770"
_RUN_FIELD_IDS = frozenset({"1001", "12298"})  # the Run dialog's "Open:" box
_OK_ID = "1"
_POINTER_STEPS = frozenset(CLICK_NAMES) | {
    "left_click_drag", "mouse_move", "scroll", "left_mouse_down", "left_mouse_up",
}
_PRESSES_POINTER = frozenset(CLICK_NAMES) | {"left_click_drag", "left_mouse_down"}
_KEYBOARD_STEPS = frozenset({"type", "key", "hold_key"})
_KEY_STEPS = frozenset({"key", "hold_key"})
# "shift_l", "ctrl_r", "super_l"... are the same key as far as the rules care.
_SIDED_MODIFIERS = frozenset({"shift", "ctrl", "control", "alt", "super"})
_ASKING_ORDER = (Verdict.REVIEW, Verdict.APPROVE)  # milder first

_SECRET_FIELD = re.compile(
    r"pass\s?word|passcode|passwd|\bpin\b|\bpin\s?code\b|one[\s-]?time|\botp\b|\b2fa\b"
    r"|verification\s+code|security\s+code|authenticat\w*\s+code|\bcvv2?\b|\bcvc2?\b"
    r"|card\s*(?:number|no\b|num\b)|credit\s+card|debit\s+card|\bpasskey\b",
    re.IGNORECASE,
)
_CARD_CANDIDATE = re.compile(r"(?<!\d)\d(?:[ -]?\d){12,18}(?!\d)")
_PUNCT = re.compile(r"[^\w\s]")
_SPACES = re.compile(r"\s+")
_LOOKALIKE_CAPITALS = str.maketrans("\u0412\u041d\u0423\u0392\u0397\u03a5\u039d", "BHYBHYN")
# Cyrillic and Greek letters that pass for Latin ones.
_LOOKALIKES = str.maketrans(
    "\u0430\u0432\u0441\u0435\u04bb\u0456\u0458\u043a\u043c\u043d\u043e\u0440\u051b\u0455\u0442\u0443\u0445"
    "\u03b1\u03b2\u03b5\u03b9\u03ba\u03bd\u03bf\u03c1\u03c4\u03c5\u03c7\u03c2",
    "abcehijkmhopqstyx" "abeikvoptuxc")


def luhn_ok(digits: str) -> bool:
    """True if ``digits`` (digits only) passes the Luhn checksum."""
    if not digits or not digits.isdigit():
        return False
    total = 0
    for i, ch in enumerate(reversed(digits)):
        n = int(ch)
        if i % 2 == 1:
            n *= 2
            if n > 9:
                n -= 9
        total += n
    return total % 10 == 0


def _fold(text: str) -> str:
    """Lowercase plain letters: no accents, invisible characters or look-alike alphabets."""
    plain = "".join(c for c in unicodedata.normalize("NFKD", text)
                    if unicodedata.category(c) not in ("Mn", "Cf"))
    return plain.translate(_LOOKALIKE_CAPITALS).lower().translate(_LOOKALIKES)


def _compile_words(words: tuple[str, ...]) -> re.Pattern[str]:
    cleaned = sorted(
        {_SPACES.sub(" ", _fold(w.strip())) for w in words if w.strip()}, key=len, reverse=True
    )
    if not cleaned:
        return _NEVER
    alts = "|".join(r"\s+".join(re.escape(p) for p in w.split(" ")) for w in cleaned)
    return re.compile(rf"(?<!\w)(?:{alts})(?!\w)")


def _squash(text: str) -> str:
    return _SPACES.sub(" ", _PUNCT.sub(" ", _fold(text))).strip()


def normalize_name(name: str) -> str:
    """Lowercase, cut at the first '(' / ' - ' / ':', drop punctuation, collapse spaces."""
    low = _fold(name)
    cut = len(low)
    for marker in ("(", " - ", ":"):
        i = low.find(marker)
        if i != -1:
            cut = min(cut, i)
    head = _squash(low[:cut])
    return head or _squash(low)


# Where the program's name isn't what people call it.
_APP_NAMES = {
    "olk.exe": "Outlook", "hxoutlook.exe": "Mail", "msedge.exe": "Edge", "winword.exe": "Word",
    "powerpnt.exe": "PowerPoint", "ms-teams.exe": "Teams", "whatsapp.root.exe": "WhatsApp",
    "whatsapp.exe": "WhatsApp", "mailclient.exe": "eM Client", "mspaint.exe": "Paint",
}


def _app_name(*targets: TargetInfo | None) -> str:
    for t in targets:
        if t is None:
            continue
        if t.process_name:
            known = _APP_NAMES.get(t.process_name.lower())
            return known or t.process_name.removesuffix(".exe").strip().title() or t.process_name
        if t.window_title:
            return t.window_title
    return "this app"


def _parse_combo(combo: str) -> frozenset[str]:
    """The keys of a combo, each under one name however it was written."""
    keys = (p.strip().lower() for p in combo.split("+") if p.strip())
    either = (k[:-2] if k.endswith(("_l", "_r")) and k[:-2] in _SIDED_MODIFIERS else k
              for k in keys)
    return frozenset(_SAME_KEY.get(k, k) for k in either)


def _presses_enter(action: Action) -> bool:
    """An Enter key in any form, including a line break in typed text."""
    if action.name in _KEY_STEPS:
        return bool(_parse_combo(action.text or "") & _ENTER_NAMES)
    return action.name == "type" and any(c in (action.text or "") for c in "\r\n")


def _presses_focused_button(action: Action) -> bool:
    """Enter or a plain Space: they click whichever button has the keyboard focus."""
    return _presses_enter(action) or (
        action.name in _KEY_STEPS
        and _parse_combo(action.text or "") - _TEXT_MODIFIERS == {"space"})


def types_text(combo: str) -> bool:
    """A key press that writes a character: "a", "shift+1", "space", "kp_5"."""
    parts = _parse_combo(combo)
    return not parts & _NON_TEXT_MODIFIERS and any(
        len(k) == 1 or k in _TEXT_KEYS for k in parts)


def judges_focus(action: Action) -> bool:
    """Steps judged by the focused control: text, typed or pasted (is it a password field?) and
    Enter or Space (which button do they press?)."""
    if action.name == "type":
        return bool(action.text)
    return _presses_focused_button(action) or _pastes(action) or (
        action.name in _KEY_STEPS and types_text(action.text or ""))


def _combo(action: Action) -> frozenset[str]:
    return _parse_combo(action.text or "") if action.name in _KEY_STEPS else frozenset()


def _has(combo: frozenset[str], any_of: tuple[frozenset[str], ...]) -> bool:
    return any(keys <= combo for keys in any_of)  # "ctrl+v+a" pastes too


def _pastes(action: Action) -> bool:
    return _has(_combo(action), _PASTE)


def needs_focus(action: Action, foreground: TargetInfo) -> bool:
    """Whether the executor has to look up the focused control to have this step judged."""
    if judges_focus(action):
        return True
    # Into an editor's terminal, or its text?
    return (foreground.process_name.lower() in _EDITOR_PROCESSES
            and _has(_combo(action), _TERMINAL_ENTER))


def starts_programs(process_name: str, window_class: str) -> bool:
    """Whether Enter in a text box of this window can run what is in the box."""
    return process_name.lower() in _LAUNCHERS or window_class == _DIALOG_CLASS


def is_command_line(text: str) -> bool:
    """Whether Windows would run something else than an app of that name."""
    for line in text.splitlines():
        if _PROGRAM_FILE.search(line):
            return True
        m = _RUNNER.search(_LEADING_PUNCT.sub("", line))
        if m is None:
            continue
        rest = m["rest"]
        if m["shell"]:
            if not _PRODUCT_WORDS.match(rest):
                return True
        elif not m["tool"] or _ARGUMENTS.search(rest):
            return True
    return False


def _is_run_dialog(target: TargetInfo | None, foreground: TargetInfo) -> bool:
    """By its title, or in other languages by the box you type into."""
    return foreground.process_name.lower() == "explorer.exe" and (
        foreground.window_title.strip().lower() == "run"
        or (foreground.window_class == _DIALOG_CLASS and target is not None
            and target.automation_id in _RUN_FIELD_IDS))


def _kind(t: TargetInfo) -> str:
    return t.control_type.removesuffix("Control").lower()


def _shown(name: str, because: str = "") -> str:
    """A control's name as the card shows it: one line, nothing invisible, not endless, and
    always with the words it was stopped for."""
    line = _SPACES.sub(" ", "".join(
        c for c in name if unicodedata.category(c) != "Cf")).strip()
    if len(line) <= 90:
        return line
    short = f"{line[:60]} … {line[-25:]}"
    return short if because in _squash(short) else f"{line[:60]} … {because} …"


def _any_of(names: Iterable[str]) -> str:
    """A pattern for any of these names; without any, it matches nothing."""
    return "|".join(re.escape(n.strip()) for n in names if n.strip()) or r"(?!)"


def _chat_title(names: Iterable[str]) -> re.Pattern[str]:
    """A chat's name where a page's title has it: "general - Acme - Slack", "(2) WhatsApp",
    "Home / X", and Edge's "Messenger and 2 more pages". Not "Re: Slack rollout"."""
    names = [n.lower() for n in names]
    after_slash = _any_of(n for n in names if n.strip().startswith("/"))
    others = _any_of(n for n in names if not n.strip().startswith("/"))
    between = r"\s[-\u2013\u2014|/]\s"
    return re.compile(
        rf"(?:(?:^|{between})\W*(?:\d+\+?\)\s*)?(?:{others})|\s(?:{after_slash}))"
        rf"(?: business| web\b[^-|]*?)?(?: and \d+ more pages?)?(?=\s*$|{between})")


class Guardian:
    def __init__(self, cfg: GuardianConfig, own_pid: int) -> None:
        self._own_pid = own_pid
        self._block = frozenset(p.lower() for p in cfg.block_processes)
        self._messaging_procs = frozenset(p.lower() for p in cfg.messaging_processes)
        self._messaging_titles = tuple(t.lower() for t in cfg.messaging_titles if t)
        self._mail_procs = frozenset(p.lower() for p in cfg.mail_processes)
        self._mail_titles = tuple(t.lower() for t in cfg.mail_titles if t)
        # "Gmail" or "Acme Mail", but not a channel called "email-team"
        self._mailbox_re = re.compile(
            rf"(?<!\w)(?!e-?mail)\w*(?:{_any_of(self._mail_titles)})(?!\w)")
        self._chat_title_re = _chat_title(cfg.messaging_titles)
        self._review_re = _compile_words(cfg.review_words)
        self._approve_re = _compile_words(cfg.approve_words)

    # ------------------------------------------------------------------ helpers

    def is_messaging(self, foreground: TargetInfo | None) -> bool:
        if foreground is None:
            return False
        if foreground.process_name.lower() in self._messaging_procs:
            return True
        title = foreground.window_title.lower() or foreground.name.lower()
        return any(t in title for t in self._messaging_titles)

    def is_mail(self, foreground: TargetInfo) -> bool:
        app = foreground.process_name.lower()
        title = foreground.window_title.lower() or foreground.name.lower()
        return app in self._mail_procs or (
            app in _BROWSERS and any(t in title for t in self._mail_titles)
            and not self._is_chat(foreground))

    def _is_chat(self, place: TargetInfo) -> bool:
        """Surely a chat, and not an email about one."""
        app = place.process_name.lower()
        title = place.window_title.lower() or place.name.lower()
        if app in self._mail_procs:
            return False
        return app in self._messaging_procs or bool(
            self._chat_title_re.search(title) and not self._mailbox_re.search(title))

    @staticmethod
    def _place(target: TargetInfo | None, foreground: TargetInfo) -> TargetInfo | None:
        """The window a step happens in: the control's own, which needn't be the one in front.
        None if that can't be told."""
        if target is None:
            return foreground
        place = target if target.window_title else foreground
        return place if target.process_name.lower() in ("", place.process_name.lower()) else None

    def _waits_to_send(self, target: TargetInfo | None, foreground: TargetInfo) -> bool:
        """Whether something sent here waits for a go-ahead. Only what is surely a chat gets by
        with a countdown: webmail can have any title."""
        place = self._place(target, foreground)
        return place is None or not self._is_chat(place)

    def _own_foreground(self, foreground: TargetInfo) -> bool:
        return bool(self._own_pid and foreground.process_id == self._own_pid)

    def _is_own(self, t: TargetInfo | None) -> bool:
        return t is not None and t.process_id != 0 and t.process_id == self._own_pid

    @staticmethod
    def _buttonlike(t: TargetInfo) -> bool:
        kind, name = _kind(t), t.name.strip()
        if not name or kind in _NOT_BUTTONLIKE:
            return False
        if kind not in _BUTTONS and _HEADLINE.match(name) and not re.search(r"[?!:]\s*\w", name):
            return False
        return kind in _BUTTONS or len(name) <= (
            _MAYBE_NAME_LIMIT if kind in _MAYBE_BUTTON else _NAME_LIMIT)

    @staticmethod
    def _looks_like_card(text: str) -> bool:
        for m in _CARD_CANDIDATE.finditer(text):
            digits = re.sub(r"\D", "", m.group())
            if 13 <= len(digits) <= 19 and luhn_ok(digits):
                return True
        return False

    @staticmethod
    def elevated_review(t: TargetInfo) -> Review:
        return Review(
            Verdict.HANDOFF,
            f"{_app_name(t)} is running as administrator, so Windows won't let tandem "
            "control it. Do this step yourself, or restart tandem as administrator "
            "from the tray.",
        )

    # ------------------------------------------------------------------ the gate

    def review_step(
        self, action: Action, target: TargetInfo | None, foreground: TargetInfo
    ) -> Review:
        name = action.name

        # 1. waiting and plain pointer moves
        if name == "wait":
            return Review(Verdict.ALLOW)
        if name == "mouse_move":
            if self._is_own(target):
                return Review(Verdict.BLOCK, "that's tandem's own window")
            # moving the cursor over an admin window is fine: UIPI blocks input messages
            # to it, not the pointer itself
            return Review(Verdict.ALLOW)

        # 2. apps Claude never operates
        for t in (target, foreground):
            if t is not None and t.process_name.lower() in self._block:
                return Review(Verdict.BLOCK, f"Claude doesn't operate {_app_name(t)}")

        # 2b. windows of elevated processes: Windows drops our input to them (UIPI)
        pointer = name in _POINTER_STEPS
        keyboard = name in _KEYBOARD_STEPS
        for t, applies in ((target, pointer), (foreground, keyboard)):
            if applies and t is not None and t.elevated:
                return self.elevated_review(t)

        # 3. tandem's own window (keystrokes go wherever focus is, so for keyboard steps a
        #    tandem foreground is enough, even if no element was looked up)
        if self._is_own(target):
            return Review(Verdict.BLOCK, "that's tandem's own window")
        if name in ("type", "key", "hold_key") and self._own_foreground(foreground):
            return Review(Verdict.BLOCK, "tandem's own window has the keyboard focus")

        # 4. secrets
        typing = name == "type" and bool(action.text)
        keying_text = name in _KEY_STEPS and types_text(action.text or "")
        pasting = _pastes(action)
        if typing or keying_text or pasting:
            if target is not None and target.is_password:
                return Review(Verdict.HANDOFF, "Passwords are yours to type")
            if typing and self._looks_like_card(action.text or ""):
                return Review(Verdict.BLOCK, "Claude won't type a payment card number")
            # A single key also scrolls a page about passwords or ticks "Show password".
            into_text = typing or pasting or (
                target is not None and _kind(target) in {"edit", "combobox"})
            if target is not None and into_text and _SECRET_FIELD.search(
                f"{target.name} {target.automation_id}"
            ):
                return Review(
                    Verdict.HANDOFF,
                    f'"{target.name or target.automation_id}" is a secret field; you type this one',
                )

        # 5. steps the user gets to see first
        rule = self._asking_rule(action, target, foreground)
        note = self._claude_review(action, target, foreground)
        if note is None:
            return rule or Review(Verdict.ALLOW)
        # What is really there comes first: Claude's words may repeat what a web page told it.
        seen = rule.reason if rule else self._plainly(action, target, foreground)
        both = [r for r in (rule, note) if r is not None]
        asks = max((r.verdict for r in both), key=_ASKING_ORDER.index)
        return Review(asks, f"{seen}. Claude says: {note.reason}",
                      mail=all(r.mail for r in both if r.verdict is asks))

    @staticmethod
    def _plainly(action: Action, target: TargetInfo | None, foreground: TargetInfo) -> str:
        """What a step does, in tandem's own words."""
        if action.name in _KEY_STEPS:
            return f"Pressing {_shown(action.text or '')} in {_app_name(foreground)}"
        if action.name == "type":
            return f"Typing in {_app_name(foreground)}"
        verb = "Clicking" if action.name in CLICK_NAMES else "Using the mouse on"
        on = f'"{_shown(target.name)}"' if target is not None and target.name.strip() else "a spot"
        return f"{verb} {on} in {_app_name(target, foreground)}"

    def _claude_review(self, action: Action, target: TargetInfo | None,
                       foreground: TargetInfo) -> Review | None:
        """Claude asked for a pause; words like "buy", a price or sending an email make it wait
        for a go-ahead."""
        if not action.review:
            return None
        hay = _squash(action.review)
        tname = normalize_name(target.name) if target is not None else ""
        if (self._approve_re.search(hay) or _SPENDS.search(hay) or _AMOUNT.search(action.review)
                or (tname and self._approve_re.search(tname))):
            return Review(Verdict.APPROVE, action.review)
        said, place = _NOT_SENT.sub(" ", hay), self._place(target, foreground)
        sends = (_SENDS.search(said) or _EMAILS.search(said)
                 or _EMAILS_SOMEONE.search(action.review)
                 or (place is not None and self.is_mail(place) and _MAILS_ON.search(said)))
        if sends and self._waits_to_send(target, foreground):
            return Review(Verdict.APPROVE, action.review, mail=True)
        return Review(Verdict.REVIEW, action.review)

    def _asking_rule(
        self, action: Action, target: TargetInfo | None, foreground: TargetInfo
    ) -> Review | None:
        """The strictest fixed rule that wants the user to look first, whatever Claude said."""
        found = [r for r in (self._command_rule(action, target, foreground),
                             self._send_rule(action, foreground),
                             self._button_rule(action, target, foreground),
                             # last: on a tie, the reason that says more wins
                             self._unknown_field_rule(action, target, foreground)) if r is not None]
        return max(found, key=lambda r: (_ASKING_ORDER.index(r.verdict), not r.mail),
                   default=None)

    @staticmethod
    def _unknown_field_rule(action: Action, target: TargetInfo | None,
                            foreground: TargetInfo) -> Review | None:
        """The control was looked up first. No answer (the app is hung or hides it) means the
        password and button rules had nothing to go on, so the user gets to look."""
        if target is not None:
            return None
        if action.name in _PRESSES_POINTER:
            return Review(Verdict.REVIEW, "Can't tell what this click lands on")
        if not needs_focus(action, foreground):
            return None
        if _presses_focused_button(action):
            return Review(Verdict.REVIEW, "Can't tell what this key press lands on")
        return Review(Verdict.REVIEW, "Can't tell which field this types into")

    @staticmethod
    def _command_rule(action: Action, target: TargetInfo | None,
                      foreground: TargetInfo) -> Review | None:
        """Terminals run what is typed or pasted, the Run dialog runs anything, Start and the
        address bar run command lines, Shift+Delete is final."""
        app = foreground.process_name.lower()
        console = foreground.window_class == _CONSOLE_CLASS
        terminal = app in _TERMINAL_PROCESSES or console or (
            app in _EDITOR_PROCESSES and target is not None
            and bool(_TERMINAL_NAME.search(target.name)))
        combo = _combo(action)
        if combo == {"super", "r"}:
            return Review(Verdict.APPROVE, "Opens the Run dialog")
        if combo == {"shift", "delete"}:
            return Review(Verdict.APPROVE, "permanent delete (Shift+Delete)")
        run_dialog = _is_run_dialog(target, foreground)
        clicks, presses = action.name in _PRESSES_POINTER, _presses_focused_button(action)
        enter, pastes = _presses_enter(action), _has(combo, _PASTE)
        if terminal and (enter or _has(combo, _TERMINAL_ENTER)):
            return Review(Verdict.APPROVE, f"Runs a command in {_app_name(foreground)}")
        # A pasted line break runs the line, and nobody has seen what is on the clipboard.
        if (terminal and pastes) or (
                action.name in ("right_click", "middle_click") and target is not None
                and (target.process_name.lower() in _TERMINAL_PROCESSES
                     or (console and target.process_id == foreground.process_id))
                and _kind(target) not in {"button", "splitbutton", "menuitem", "tabitem",
                                          "hyperlink"}):
            return Review(Verdict.APPROVE, f"Pastes into {_app_name(target, foreground)}, which "
                                           "can run commands")
        if (clicks and target is not None and _kind(target) == "menuitem"
                and target.process_name.lower() in _TERMINAL_PROCESSES
                and normalize_name(target.name).startswith("paste")):
            return Review(Verdict.APPROVE, f"Pastes into {_app_name(target)}, which can run "
                                           "commands")
        if run_dialog and enter:
            return Review(Verdict.APPROVE, "Runs a command from the Run dialog")
        if ((clicks or presses) and target is not None and target.automation_id == _OK_ID
                and app == "explorer.exe"
                and (run_dialog or foreground.window_class == _DIALOG_CLASS)):
            if run_dialog:
                return Review(Verdict.APPROVE, "Runs a command from the Run dialog")
            return Review(Verdict.REVIEW, f'Confirms "{_shown(foreground.window_title)}"')
        if not starts_programs(app, foreground.window_class):
            return None
        name = target.name.strip() if target is not None else ""
        if (clicks or enter) and app in _SEARCH and is_command_line(name):
            return Review(Verdict.APPROVE, f'Runs "{_shown(name)}"')
        if (app == "explorer.exe" and target is not None and _kind(target) not in _BOXES
                and (enter or action.name in ("double_click", "triple_click"))
                and _PROGRAM_ITEM.search(name)):
            return Review(Verdict.APPROVE, f'Opens the program "{_shown(name)}"')
        if (foreground.window_class == _DIALOG_CLASS and not run_dialog and target is not None
                and _kind(target) in _BOXES and target.automation_id in _FILE_NAME_IDS):
            return None
        # Enter runs whatever the box holds by then, however it got there. Where the box can't
        # be read, ask on the way in instead.
        box = target.value if target is not None else None
        typed = (action.text or "") if action.name == "type" else ""
        if enter or (typed and box is None):
            for line in (typed, (box or "") + typed):  # typed over what was there, or after it
                if is_command_line(line):
                    return Review(Verdict.APPROVE, f'Can run "{_shown(line)}" from here')
        if pastes and box is None and target is not None and _kind(target) in _BOXES:
            return Review(Verdict.APPROVE, f"Pastes into {_app_name(foreground)}, which can run "
                                           "commands")
        return None

    def _send_rule(self, action: Action, foreground: TargetInfo) -> Review | None:
        """Enter in a messaging app sends the message (Shift+Enter is only a new line). In an
        email it is a new line too, and Ctrl+Enter or Alt+S sends."""
        combo = _combo(action)
        if self.is_mail(foreground) and (
                combo == {"alt", "s"} or ("ctrl" in combo and combo & _ENTER_NAMES)):
            return Review(Verdict.APPROVE, f"{_shown(action.text or '')} sends the email in "
                                           f"{_app_name(foreground)}", mail=True)
        sends = _presses_enter(action) and (
            action.name == "type" or _parse_combo(action.text or "") in _SEND_COMBOS)
        if sends and self.is_messaging(foreground):
            return Review(Verdict.REVIEW, f"Enter will send this in {_app_name(foreground)}")
        return None

    def _button_rule(
        self, action: Action, target: TargetInfo | None, foreground: TargetInfo
    ) -> Review | None:
        """Clicking a consequential button, or pressing it from the keyboard. For keyboard
        steps ``target`` is the focused element."""
        if action.name in _PRESSES_POINTER and action.name != "left_click_drag":
            verb = "Clicking"
        elif action.name == "left_click_drag":  # one that starts there too is a click
            verb = "Dragging onto"
        elif _presses_focused_button(action):
            verb = "Pressing"
        else:
            return None
        if target is None or not self._buttonlike(target):
            return None
        kind, full = _kind(target), _squash(target.name)
        norm = normalize_name(target.name)

        def ask(verdict: Verdict, because: str) -> Review:
            return Review(verdict, f'{verb} "{_shown(target.name, because)}" in '
                                   f"{_app_name(target, foreground)}")

        if m := self._approve_re.search(full if kind in _FULL_NAME else norm):
            return ask(Verdict.APPROVE, m.group())
        if kind in _BUTTONS:
            deal = _COMMITS.search(full) if _AMOUNT.search(target.name) else None
            if deal or norm == "reserve":  # not every "Federal Reserve"
                return ask(Verdict.APPROVE, deal.group() if deal else norm)
        words = full if kind in _BUTTONS else norm
        if m := self._review_re.search(words):
            sends = _SENDS.search(words) and not _SENDS_NOTHING.search(words)
            if sends and self._waits_to_send(target, foreground):
                return dataclasses.replace(ask(Verdict.APPROVE, m.group()), mail=True)
            return ask(Verdict.REVIEW, m.group())
        if norm == "allow":  # a site asking for the camera, an app asking for access
            return ask(Verdict.REVIEW, norm)
        return None
