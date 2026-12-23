"""Fast lane: simple commands that skip Claude entirely and act in well under a second.

``parse`` is pure and deliberately narrow: it returns an intent only when the WHOLE utterance is
one simple command. Anything compound, conditional, destructive, or needing judgement returns
None and goes to Claude. ``FastLane.try_handle`` then resolves the target (fuzzy window match,
Start-menu app match) and runs it. It returns None whenever it is not sure, so the caller can
fall back to Claude with nothing having happened.

On a Mac an app is opened by its place on the disk, so nothing is typed: only installed apps
are opened, and never one the Guardian blocks.

Integration (caller owns this):

    lane = FastLane(driver, inspector, guardian, run_actions=run_actions)
    result = await lane.try_handle(text)
    if result is None:
        ...send the task to Claude as before...
    else:
        show(result.summary)   # result.ok False means "tried, did not work; do not re-send"

``run_actions(list[dict]) -> BatchOutcome`` must run raw action dicts (the same vocabulary Claude
sends: ``{"action": "key", "text": "ctrl+c"}``) through the normal Executor path, so the
Guardian still gates every step. Key presses and Start-menu launches go through it; window
switching, minimizing, maximizing and closing use Win32 directly and never inject input.
Closing posts WM_CLOSE (what the X button does), so apps with unsaved work still prompt.
"""

from __future__ import annotations

import asyncio
import difflib
import logging
import os
import re
import time
import unicodedata
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal

from .config import GuardianConfig
from .contracts import BatchOutcome
from .guardian import _TERMINAL_PROCESSES, _app
from .names import MAC, pick

log = logging.getLogger(__name__)

IntentKind = Literal["open", "switch", "minimize", "maximize", "close", "keys"]
ActionDict = dict[str, Any]


@dataclass(frozen=True)
class FastIntent:
    kind: IntentKind
    target: str | None = None  # app / window name; None means "the current window"
    actions: tuple[tuple[tuple[str, Any], ...], ...] = ()  # for "keys": frozen action dicts
    label: str = ""  # human summary for "keys", e.g. "Copied"

    def action_dicts(self) -> list[ActionDict]:
        return [dict(a) for a in self.actions]


@dataclass(frozen=True)
class FastResult:
    handled: bool
    summary: str
    elapsed_ms: int
    ok: bool = True  # False: the fast lane tried and failed; do not silently re-send to Claude


# ------------------------------------------------------------------------------- parsing

_PREAMBLE = re.compile(
    r"^(?:(?:hey|hi|ok|okay|yo)\s+)?(?:(?:claude|tandem)\s+)?"
    r"(?:(?:please|kindly)\s+|(?:can|could|would|will)\s+you\s+(?:please\s+)?"
    r"|i\s+(?:want|need)\s+you\s+to\s+|i(?:'d| would)\s+like\s+(?:you\s+)?to\s+"
    r"|let(?:'s|s)\s+|go\s+ahead\s+and\s+)"
)
_GREETING = re.compile(r"^(?:(?:hey|hi|ok|okay|yo)\s+)?(?:(?:claude|tandem)\s+)")
_POSTAMBLE = re.compile(
    r"\s+(?:for\s+me|please|now|right\s+now|real\s+quick|quickly|thanks|thank\s+you)$"
)

# Whole-word tokens that mean the utterance is compound, conditional, or risky when they appear
# inside a target name.
_NAME_BLOCK = frozenset({
     "the", "a", "an", "up", "and", "then", "after", "before", "if", "when", "while", "but",
     "or", "so", "in", "on", "at", "with", "to", "for", "from", "that", "which", "of", "into",
     "onto", "about", "by", "as", "like", "is", "it", "its", "them", "they", "there", "here",
     "this", "these", "those", "me", "my", "us", "we", "you", "your", "all", "everything",
     "something", "anything", "nothing", "one", "some", "any", "another", "next", "previous",
     "page", "website", "site", "link", "url", "tab", "tabs", "document", "doc", "file",
     "folder", "message", "messages", "email", "text", "send", "sends", "sending", "sent",
     "delete", "deletes", "deleting", "remove", "removing", "close", "closing", "quit", "exit",
     "kill", "buy", "buying", "purchase", "purchasing", "order", "ordering", "pay", "paying",
     "payment", "password", "passwords", "passcode", "submit", "erase", "format", "uninstall",
     "shutdown", "restart", "reboot", "install", "transfer", "checkout", "login", "logout",
})
_NAME_ALLOW_PHRASES = pick(  # contain a blocked word but are real apps
    frozenset({"file explorer"}),
    frozenset({"file explorer", "messages", "find my", "text edit", "one drive", "one note",
               "microsoft to do"}))
_NAME_FORBIDDEN_WHOLE = frozenset(
    {"menu", "start menu", "start", "run", "search", "new", "a new", "desktop"}
)
_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9 +#'-]*$")
_MAX_NAME_WORDS = 4
_MAX_NAME_CHARS = 40

_KEYS: dict[str, tuple[str, str]] = {
    "copy": (pick("ctrl+c", "cmd+c"), "Copied"),
    "paste": (pick("ctrl+v", "cmd+v"), "Pasted"),
    "undo": (pick("ctrl+z", "cmd+z"), "Undid that"),
    "redo": (pick("ctrl+y", "cmd+shift+z"), "Redid that"),
    "select all": (pick("ctrl+a", "cmd+a"), "Selected all"),
    "save": (pick("ctrl+s", "cmd+s"), "Saved"),
    "new tab": (pick("ctrl+t", "cmd+t"), "Opened a new tab"),
    "page up": ("page_up", "Paged up"),
    "page down": ("page_down", "Paged down"),
    "go back": (pick("alt+left", "cmd+["), "Went back"),
    "go forward": (pick("alt+right", "cmd+]"), "Went forward"),
}
_KEY_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"^copy(?: (?:that|this|it|the selection|selection))?$"), "copy"),
    (re.compile(r"^paste(?: (?:that|this|it|here|the clipboard|clipboard))?$"), "paste"),
    (re.compile(r"^undo(?: (?:that|this|it))?$"), "undo"),
    (re.compile(r"^redo(?: (?:that|this|it))?$"), "redo"),
    (re.compile(r"^select all$"), "select all"),
    (re.compile(r"^save(?: (?:that|this|it|the file|the document|file|document))?$"), "save"),
    (re.compile(r"^(?:(?:open|make|create)\s+)?(?:a\s+|another\s+)?new tab$"), "new tab"),
    (re.compile(r"^page up$"), "page up"),
    (re.compile(r"^page down$"), "page down"),
    (re.compile(r"^go back$"), "go back"),
    (re.compile(r"^go forward$"), "go forward"),
]
_SCROLL = re.compile(
    r"^scroll (?P<dir>up|down)(?: (?:by )?(?:(?P<n>\d{1,2})(?: (?:times|clicks|notches|lines))?"
    r"|(?P<small>a bit|a little|a little bit|slightly|a tad)|(?P<big>a lot|way|far|a ton)))?$"
)
_SCROLL_DEFAULT, _SCROLL_SMALL, _SCROLL_BIG = 5, 2, 15

_OPEN = re.compile(r"^(?P<verb>open|launch|start)(?: up)? (?P<name>.+)$")
_SWITCH = re.compile(r"^(?:switch to|go to|show|bring up|focus on|focus) (?P<name>.+)$")
_MIN = re.compile(r"^minimi[sz]e(?: (?P<name>.+))?$")
_MAX = re.compile(r"^maximi[sz]e(?: (?P<name>.+))?$")
_CLOSE = re.compile(r"^close(?: (?P<name>.+))?$")
_CLOSE_THIS = frozenset({"this", "this window", "the window", "window", "current window",
                         "the current window", "this app"})
_EXPLORER_NAMES = frozenset({"explorer", "file explorer", "windows explorer",
                             "windows file explorer", "this folder", "this folder window",
                             "the folder window"})
_FOLDER_APP = pick("file explorer", "finder")  # what shows "this folder"
_THIS = frozenset({"this", "this window", "the window", "window", "current window",
                   "the current window", "this app", "it"})
_NAME_SUFFIX = re.compile(r"\s+(?:window|app|application|program)$")
_NAME_PREFIX = re.compile(r"^(?:the|my|up)\s+")
# "Start" one of these in a call, and it isn't the app of that name that is meant.
_ACTIVITIES = pick(frozenset[str](), frozenset({"screen sharing"}))


def _plain(text: str) -> str:
    """On a Mac apps have names in its language, which are compared without accents."""
    if not MAC:
        return text
    return "".join(c for c in unicodedata.normalize("NFKD", text)
                   if unicodedata.category(c) != "Mn")


def _normalize(text: str) -> str | None:
    s = _plain(text).lower().replace("\u2019", "'").replace("&", " and ")
    s = s.strip()
    s = re.sub(r"[.!?\s]+$", "", s)
    if re.search(r"[,;]", s):
        return None
    s = re.sub(r"[^a-z0-9 .+#'/:@-]", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    prev = None
    while prev != s:
        prev = s
        s = _PREAMBLE.sub("", s, count=1)
        s = _GREETING.sub("", s, count=1)
        s = _POSTAMBLE.sub("", s)
        s = s.strip()
    return s or None


def _clean_name(name: str) -> str | None:
    """A safe, simple app/window name, or None when it looks compound, risky or like a URL."""
    n = name.strip()
    for _ in range(2):
        n = _NAME_PREFIX.sub("", n)
        n = _NAME_SUFFIX.sub("", n)
    n = n.strip()
    if not n or n in _NAME_FORBIDDEN_WHOLE or len(n) > _MAX_NAME_CHARS:
        return None
    if not _NAME_RE.match(n):  # rejects "." "/" ":" "@" (URLs, paths, addresses)
        return None
    words = n.split()
    if len(words) > _MAX_NAME_WORDS:
        return None
    if n not in _NAME_ALLOW_PHRASES and any(w in _NAME_BLOCK for w in words):
        return None
    return n


def _open_intent(verb: str, name: str) -> FastIntent | None:
    app = _clean_name(name)
    if app is None or (verb == "start" and app in _ACTIVITIES):
        return None
    return FastIntent("open", target=app)


def _keys_intent(key: str) -> FastIntent:
    combo, label = _KEYS[key]
    return FastIntent("keys", actions=((("action", "key"), ("text", combo)),), label=label)


def parse(text: str) -> FastIntent | None:
    """The simple command ``text`` is in its entirety, or None (send it to Claude)."""
    if not isinstance(text, str) or not text.strip() or len(text) > 200:
        return None
    s = _normalize(text)
    if s is None:
        return None

    for pattern, key in _KEY_PATTERNS:
        if pattern.match(s):
            return _keys_intent(key)

    m = _SCROLL.match(s)
    if m:
        if m["n"]:
            amount = max(1, min(int(m["n"]), 50))
        elif m["small"]:
            amount = _SCROLL_SMALL
        elif m["big"]:
            amount = _SCROLL_BIG
        else:
            amount = _SCROLL_DEFAULT
        action = (("action", "scroll"), ("scroll_direction", m["dir"]), ("scroll_amount", amount))
        return FastIntent("keys", actions=(action,),
                          label=f"Scrolled {m['dir']}")

    for pattern, kind in ((_MIN, "minimize"), (_MAX, "maximize")):
        m = pattern.match(s)
        if m:
            raw = (m["name"] or "").strip()
            if not raw or raw in _THIS:
                return FastIntent(kind)  # type: ignore[arg-type]
            name = _clean_name(raw)
            return FastIntent(kind, target=name) if name else None  # type: ignore[arg-type]

    m = _CLOSE.match(s)
    if m:
        raw = (m["name"] or "").strip()
        if not raw or raw in _CLOSE_THIS:
            return FastIntent("close")
        if raw in _EXPLORER_NAMES or _NAME_PREFIX.sub("", raw) in _EXPLORER_NAMES:
            return FastIntent("close", target=_FOLDER_APP)
        name = _clean_name(raw)
        return FastIntent("close", target=name) if name else None

    m = _OPEN.match(s)
    if m:
        return _open_intent(m["verb"], m["name"])

    m = _SWITCH.match(s)
    if m:
        name = _clean_name(m["name"])
        return FastIntent("switch", target=name) if name else None
    return None


_LEAD_FILLER = re.compile(
    r"^\s*(?:(?:hey|hi|ok|okay|yo|claude|tandem|please|kindly|so|um|uh)\b[\s,.!:-]*"
    r"|(?:can|could|would|will)\s+you\s+(?:please\s+)?"
    r"|let(?:'s|s)\s+|go\s+ahead\s+and\s+)",
    re.IGNORECASE,
)
_OPEN_PREFIX = re.compile(
    r"^(?P<verb>open(?: up)?|launch|start|switch to|go to|bring up|focus on)\s+(?P<name>[^,;]+?)"
    r"(?:\s*,\s*(?:and\s+)?(?:then\s+)?|\s+and\s+then\s+|\s+then\s+|\s+and\s+)"
    r"(?P<rest>.+)$",
    re.IGNORECASE | re.DOTALL,
)


def split_open_prefix(text: str) -> tuple[FastIntent, str] | None:
    """Split "open X and <more>" into (open/switch X intent, "<more>"), or None.

    Only a leading simple open/switch of a clean app name qualifies; the remainder (original
    casing, at least two words) is for Claude. Callers strip the wake word first, but leading
    filler ("hey", "please") is tolerated.
    """
    if not isinstance(text, str) or not text.strip() or len(text) > 600:
        return None
    s = text.strip().replace("\u2019", "'")
    prev = None
    while prev != s:
        prev = s
        s = _LEAD_FILLER.sub("", s, count=1)
    m = _OPEN_PREFIX.match(s)
    if not m:
        return None
    verb, name = m["verb"].lower().split()[0], _plain(m["name"]).lower()
    rest = m["rest"].strip()
    if len(rest.split()) < 2 or not re.search(r"[A-Za-z0-9]", rest):
        return None
    if verb in ("open", "launch", "start"):
        intent = _open_intent(verb, name)
    else:
        target = _clean_name(name)
        intent = FastIntent("switch", target=target) if target else None
    return (intent, rest) if intent else None


# --------------------------------------------------------------------------- resolution

# spoken name -> process stem (lowercase, no .exe)
_WINDOWS_ALIASES: dict[str, str] = {
    "chrome": "chrome", "google chrome": "chrome", "edge": "msedge",
    "microsoft edge": "msedge", "firefox": "firefox", "brave": "brave",
    "vs code": "code", "vscode": "code", "visual studio code": "code", "code": "code",
    "terminal": "windowsterminal", "windows terminal": "windowsterminal",
    "powershell": "powershell", "command prompt": "cmd", "cmd": "cmd",
    "explorer": "explorer", "windows explorer": "explorer", "file explorer": "explorer",
    "files": "explorer",
    "calculator": "calculatorapp", "calc": "calculatorapp",
    "word": "winword", "microsoft word": "winword", "excel": "excel",
    "microsoft excel": "excel", "powerpoint": "powerpnt", "microsoft powerpoint": "powerpnt",
    "outlook": "outlook", "notepad": "notepad", "paint": "mspaint",
    "settings": "systemsettings", "task manager": "taskmgr",
    "teams": "ms-teams", "microsoft teams": "ms-teams", "slack": "slack",
    "spotify": "spotify", "discord": "discord", "zoom": "zoom", "claude": "claude",
    "chatgpt": "chatgpt", "obsidian": "obsidian", "notion": "notion",
}
# spoken name -> the app's file name (lowercase, no .app), where people say something else
_MAC_ALIASES: dict[str, str] = {
    "chrome": "google chrome", "edge": "microsoft edge", "brave": "brave browser",
    "vs code": "visual studio code", "vscode": "visual studio code",
    "code": "visual studio code",
    "iterm 2": "iterm", "iterm2": "iterm", "command prompt": "terminal", "shell": "terminal",
    "files": "finder", "file explorer": "finder", "explorer": "finder",
    "windows explorer": "finder",
    "calc": "calculator", "text edit": "textedit", "notepad": "textedit",
    "settings": "system settings", "preferences": "system settings",
    "system preferences": "system settings", "task manager": "activity monitor",
    "word": "microsoft word", "excel": "microsoft excel",
    "powerpoint": "microsoft powerpoint", "outlook": "microsoft outlook",
    "onenote": "microsoft onenote", "one note": "microsoft onenote", "one drive": "onedrive",
    "teams": "microsoft teams", "zoom": "zoom.us",
    "imessage": "messages", "apple mail": "mail", "ical": "calendar", "apple music": "music",
    "itunes": "music", "apple tv": "tv", "ibooks": "books", "quicktime": "quicktime player",
}
PROCESS_ALIASES = pick(_WINDOWS_ALIASES, _MAC_ALIASES)

#: Apps that exist on every Windows install but may not have a classic Start-menu shortcut.
_WINDOWS_BUILTIN: tuple[str, ...] = (
    "Calculator", "Settings", "Notepad", "Paint", "Clock", "Camera", "Photos", "Microsoft Store",
    "Mail", "Calendar", "Maps", "Windows Terminal", "Task Manager", "Snipping Tool",
    "File Explorer", "Command Prompt", "PowerShell", "Edge", "Weather", "Sticky Notes",
)
#: On a Mac: the ones people name most, first in the list that voice listens for.
_MAC_BUILTIN: tuple[str, ...] = (
    "Finder", "Safari", "Mail", "Messages", "Calendar", "Notes", "Reminders", "Photos", "Music",
    "FaceTime", "Maps", "System Settings", "App Store", "Calculator", "TextEdit", "Preview",
    "Terminal", "Activity Monitor", "Contacts", "Weather", "Clock",
)
BUILTIN_APPS = pick(_WINDOWS_BUILTIN, _MAC_BUILTIN)

#: "close this" never closes these (a shell loses its work, a chat its draft). Process
#: stems; say the app's name to close one on purpose.
_NO_BLIND_CLOSE = pick(frozenset({
    "cmd", "powershell", "pwsh", "windowsterminal", "wt", "conhost", "openconsole", "bash",
    "wsl", "mintty", "alacritty", "wezterm-gui",
    "outlook", "olk", "hxoutlook", "thunderbird", "slack", "ms-teams", "teams", "discord",
    "whatsapp", "whatsapp.root", "telegram", "signal", "messenger",
}), frozenset(map(_app, (
    *_TERMINAL_PROCESSES, *GuardianConfig().messaging_processes, *GuardianConfig().mail_processes,
))))

UNIQUE_MIN = 0.8
AMBIGUITY_MARGIN = 0.1
_SKIP_START_ENTRY = re.compile(
    r"\b(?:uninstall|readme|help|documentation|license|release notes|website|manual|setup|"
    r"update|updater|repair|support" + pick("", "|install|installer|uninstaller") + r")\b"
)


def _process(name: str) -> str:
    """A program's name as it is compared. On a Mac as the Guardian does it, for whom "Slack.app"
    and "Slack 2" are Slack too."""
    return _app(name) if MAC else name.lower()


def _tokens(s: str) -> list[str]:
    return re.findall(r"[a-z0-9+#]+", s.lower())


def name_score(query: str, candidate: str) -> float:
    """Similarity in [0, 1] between a spoken name and a candidate display name."""
    q, c = query.lower().strip(), candidate.lower().strip()
    if not q or not c:
        return 0.0
    if q == c:
        return 1.0
    qt, ct = _tokens(q), _tokens(c)
    best = 0.0
    if qt and ct:
        # every query word appears, in order and contiguous, as whole words of the candidate
        n = len(qt)
        for i in range(len(ct) - n + 1):
            if ct[i:i + n] == qt:
                best = 0.9 - 0.01 * min(len(ct) - n, 5)
                break
    if len(q) >= 4 and q in c.replace(" ", "") and best < 0.85:
        best = 0.85
    ratio = difflib.SequenceMatcher(None, q, c).ratio()
    if ratio >= 0.8:
        best = max(best, ratio * 0.95)
    return best


def _whole_words(query: str, name: str) -> bool:
    """``query`` is a run of whole words of ``name`` ("teams" in "ms-teams", not "team")."""
    q, c = _tokens(query), _tokens(name)
    return bool(q) and any(c[i:i + len(q)] == q for i in range(len(c) - len(q) + 1))


def _window_score(query: str, w: Any, *, strict: bool = False) -> float:
    """``strict`` (close / minimize / maximize): only an app alias, the exact process name,
    whole words of it, or the exact window title count; no substring or fuzzy matching."""
    q = query.lower().strip()
    stem = (w.process or "").lower()
    alias = PROCESS_ALIASES.get(q)
    best = 0.0
    if alias is not None and stem and alias == stem:
        best = 1.0
    shown = _plain(getattr(w, "app", "")).lower()  # a Mac's name for the app, in its language
    if stem and q and q in (stem, shown):
        best = 1.0
    if strict:
        names = [stem, shown] if stem != "applicationframehost" else []
        if w.aumid:
            names.append(re.split(r"[_!]", w.aumid)[0].lower().split(".")[-1])
        if any(_whole_words(q, n) for n in names):
            best = max(best, 0.97)
        if q == (w.title or "").lower().strip():
            best = max(best, 0.97)
        return best
    if stem and stem != "applicationframehost":
        best = max(best, name_score(q, stem) * 0.97, name_score(q, shown) * 0.97)
    best = max(best, name_score(q, w.title) * 0.97)
    if w.aumid:
        app_part = re.split(r"[_!]", w.aumid)[0].lower()
        words = [p for p in app_part.split(".") if p]
        if words:
            best = max(best, name_score(q, words[-1]))
    return best


def resolve_window(query: str, windows: list[Any], *, strict: bool = False) -> Any | None:
    """The one window ``query`` clearly means, or None (no match, low confidence, ambiguous).

    ``windows`` is in Z-order, topmost first. Several windows of the same app collapse to the
    topmost one; two different apps that both plausibly match is ambiguous and returns None.
    """
    scored = [(_window_score(query, w, strict=strict), i, w) for i, w in enumerate(windows)]
    scored = [t for t in scored if t[0] >= 0.6]
    if not scored:
        return None
    scored.sort(key=lambda t: (-t[0], t[1]))
    best_score, _, best = scored[0]
    if best_score < UNIQUE_MIN:
        return None

    def group(w: Any) -> str:
        return (w.process or "").lower() or f"hwnd:{w.hwnd}"
    best_group = group(best)
    for score, _, w in scored[1:]:
        if group(w) != best_group and score > best_score - AMBIGUITY_MARGIN + 1e-9:
            return None
    if best.elevated:
        return None
    return best


def resolve_start_entry(query: str, names: list[str]) -> str | None:
    """The one Start-menu / built-in app name ``query`` clearly means, or None."""
    seen: dict[str, str] = {}
    for n in names:
        if n and not _SKIP_START_ENTRY.search(n.lower()):
            seen.setdefault(n.lower(), n)
    scored = sorted(((name_score(query, k), k) for k in seen), reverse=True)
    if not scored or scored[0][0] < 0.85:
        return None
    if len(scored) > 1 and scored[1][0] > scored[0][0] - AMBIGUITY_MARGIN + 1e-9:
        return None
    return seen[scored[0][1]]


def resolve_app(query: str, apps: list[Any]) -> Any | None:
    """The one installed Mac app ``query`` clearly means, or None."""
    q = query.lower().strip()
    apps = [a for a in apps if not _SKIP_START_ENTRY.search(a.process)]
    said = PROCESS_ALIASES.get(q, q)
    for a in apps:
        if a.process == said:
            return a
    scored = sorted(((max(name_score(q, _plain(n)) for n in a.names), i)
                     for i, a in enumerate(apps)), reverse=True)
    if not scored or scored[0][0] < 0.85:
        return None
    if len(scored) > 1 and scored[1][0] > scored[0][0] - AMBIGUITY_MARGIN + 1e-9:
        return None
    return apps[scored[0][1]]


def _mac_apps() -> Any:
    from .mac import apps

    return apps


def scan_start_menu() -> list[str]:
    """Display names of Start-menu shortcuts plus the built-in apps (blocking, cached by caller).
    On a Mac: the installed apps' file names, which take no time to find."""
    names: list[str] = list(BUILTIN_APPS)
    if MAC:
        return names + _mac_apps().file_names()
    roots = [
        os.path.join(os.environ.get("PROGRAMDATA", ""), "Microsoft", "Windows", "Start Menu",
                     "Programs"),
        os.path.join(os.environ.get("APPDATA", ""), "Microsoft", "Windows", "Start Menu",
                     "Programs"),
    ]
    for root in roots:
        if not root or not os.path.isdir(root):
            continue
        for _dirpath, _dirs, files in os.walk(root):
            names.extend(f[:-4] for f in files if f.lower().endswith(".lnk"))
    return names


def _real_list_windows() -> list[Any]:
    from .host import windows

    return windows.list_windows()


def _real_activate(hwnd: int) -> bool:
    from .host import windows

    return windows.activate(hwnd)


def _real_minimize(hwnd: int) -> bool:
    from .host import windows

    return windows.minimize(hwnd)


def _real_maximize(hwnd: int) -> bool:
    from .host import windows

    return windows.maximize(hwnd)


def _real_close(hwnd: int) -> bool:
    from .host import windows

    return windows.close(hwnd)


def _real_foreground() -> int:
    from .host import windows

    return windows.foreground_hwnd()


def _display(name: str) -> str:
    return name.title() if name == name.lower() else name


RunActions = Callable[[list[ActionDict]], Awaitable[BatchOutcome]]
Aborted = Callable[[], bool]


def _never() -> bool:
    return False


class FastLane:
    """Resolve and run simple commands without a Claude turn. See the module docstring."""

    def __init__(
        self,
        driver: Any = None,
        inspector: Any = None,
        guardian: Any = None,
        *,
        run_actions: RunActions,
        list_windows: Callable[[], list[Any]] = _real_list_windows,
        activate: Callable[[int], bool] = _real_activate,
        minimize: Callable[[int], bool] = _real_minimize,
        maximize: Callable[[int], bool] = _real_maximize,
        close: Callable[[int], bool] = _real_close,
        allow_close: bool = True,
        foreground: Callable[[], int] = _real_foreground,
        start_menu_names: Callable[[], list[str]] = scan_start_menu,
        mac_apps: Callable[[], Any] = _mac_apps,
        block_processes: tuple[str, ...] = GuardianConfig().block_processes,
        start_menu_ttl_s: float = 300.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        # driver / inspector / guardian are accepted so the lane can grow checks of its own;
        # every input it produces already passes the Guardian through run_actions.
        self.driver = driver
        self.inspector = inspector
        self.guardian = guardian
        self._blocked = frozenset(_process(p).removesuffix(".exe") for p in block_processes)
        self.run_actions = run_actions
        self._list_windows = list_windows
        self._activate = activate
        self._minimize = minimize
        self._maximize = maximize
        self._close = close
        self._allow_close = allow_close
        self._foreground = foreground
        self._start_menu_names = start_menu_names
        self._ttl = start_menu_ttl_s
        self._clock = clock
        self._start_cache: tuple[float, list[str]] | None = None
        self._mac_apps = mac_apps
        self._app_cache: tuple[float, list[Any]] | None = None

    # ------------------------------------------------------------------ public

    async def try_handle(self, text: str, *, mid_task: bool = False,
                         aborted: Aborted = _never) -> FastResult | None:
        """Run ``text`` if it is one simple command, else None. ``aborted`` is asked right
        before a window is touched: finding it takes a moment, and a Stop may land meanwhile.

        Stateless, so it may be called while a Claude task is running. With ``mid_task=True``
        only switch / minimize / maximize / close of a named window are handled (pure Win32);
        anything that injects input (keys, scroll, a Start-menu launch) would race the running
        task and returns None, as does "close this" (the window in front is Claude's).
        """
        intent = parse(text)
        if intent is None or (mid_task and (
                intent.kind in ("keys", "open") or intent.target is None)):
            return None
        if intent.kind == "close" and not self._allow_close:
            return None
        return await self._run_intent(intent, text, aborted)

    async def open_then(self, text: str, *,
                        aborted: Aborted = _never) -> tuple[FastResult, str] | None:
        """Handle "open X and <more>": open/switch X now, return (result, remainder) for Claude.

        None when the text does not split or the open could not be done (nothing happened; send
        the whole text to Claude). If ``result.ok`` is False the open was tried and failed.
        The caller hands the remainder to Claude noting the app is already open and in front.
        """
        split = split_open_prefix(text)
        if split is None:
            return None
        intent, rest = split
        result = await self._run_intent(intent, text, aborted)
        return None if result is None else (result, rest)

    async def _run_intent(self, intent: FastIntent, text: str,
                          aborted: Aborted) -> FastResult | None:
        t0 = time.perf_counter()
        try:
            out = await self._handle(intent, aborted)
        except Exception:
            # what the user said stays out of the log unless they ask for it (-v)
            log.warning("fast lane %s failed; falling back to Claude", intent.kind)
            log.debug("fast lane failed on %r", text, exc_info=True)
            return None
        if out is None:
            return None
        handled, ok, summary = out
        return FastResult(handled, summary, round((time.perf_counter() - t0) * 1000), ok)

    # ----------------------------------------------------------------- internals

    async def _handle(self, intent: FastIntent,
                      aborted: Aborted) -> tuple[bool, bool, str] | None:
        if intent.kind == "keys":
            return await self._run(intent.action_dicts(), intent.label)
        if intent.kind == "switch":
            assert intent.target
            return await self._switch(intent.target, aborted)
        if intent.kind in ("minimize", "maximize"):
            return await self._resize(intent, aborted)
        if intent.kind == "close":
            return await self._close_window(intent, aborted)
        if intent.kind == "open":
            assert intent.target
            return await self._open(intent.target, aborted)
        return None

    async def _run(self, actions: list[ActionDict], ok_summary: str) -> tuple[bool, bool, str]:
        outcome = await self.run_actions(actions)
        if outcome.status == "completed":
            return True, True, ok_summary
        if outcome.status == "handoff":  # its message is written for Claude
            return True, True, "You did that one yourself"
        return True, False, outcome.message or f"Could not do that ({outcome.status})"

    def _is_blocked(self, w: Any) -> bool:
        return _process(w.process or "") in self._blocked

    async def _windows(self) -> list[Any]:
        return await asyncio.to_thread(self._list_windows)

    @staticmethod
    async def _touch(fn: Callable[[int], bool], hwnd: int, aborted: Aborted) -> bool:
        """Do something to a window, unless a Stop or takeover got there first."""
        return not aborted() and await asyncio.to_thread(fn, hwnd)

    async def _switch(self, name: str, aborted: Aborted) -> tuple[bool, bool, str] | None:
        if MAC:  # an app can run without a window there; one that doesn't run is Claude's call
            app = resolve_app(name, await self._installed())
            if app is not None and await asyncio.to_thread(self._mac_apps().running, app):
                return await self._open_app(app, aborted)
        target = resolve_window(name, await self._windows())
        if target is None or self._is_blocked(target):
            return None
        if not await self._touch(self._activate, target.hwnd, aborted):
            return None  # nothing happened; let Claude try
        return True, True, f"Switched to {_display(name)}"

    async def _resize(self, intent: FastIntent,
                      aborted: Aborted) -> tuple[bool, bool, str] | None:
        verb = "Minimized" if intent.kind == "minimize" else "Maximized"
        fn = self._minimize if intent.kind == "minimize" else self._maximize
        if intent.target is None:
            hwnd = await asyncio.to_thread(self._foreground)
            if not hwnd:
                return None
            windows = await self._windows()
            match = next((w for w in windows if w.hwnd == hwnd), None)
            if match is None or self._is_blocked(match):  # own overlay, desktop, tray...
                return None
            label = "the window"
        else:
            target = resolve_window(intent.target, await self._windows(), strict=True)
            if target is None or self._is_blocked(target):
                return None
            hwnd, label = target.hwnd, _display(intent.target)
        if not await self._touch(fn, hwnd, aborted):
            return None
        return True, True, f"{verb} {label}"

    async def _close_window(self, intent: FastIntent,
                            aborted: Aborted) -> tuple[bool, bool, str] | None:
        """Gracefully close exactly one window (WM_CLOSE); never elevated, never our own."""
        windows = await self._windows()
        if intent.target is None:
            hwnd = await asyncio.to_thread(self._foreground)
            match = next((w for w in windows if hwnd and w.hwnd == hwnd), None)
            if match is None or match.elevated:  # own overlay, desktop, tray...
                return None
            if _process(match.process or "") in _NO_BLIND_CLOSE or self._is_blocked(match):
                return None
            label = "the window"
        else:
            match = resolve_window(intent.target, windows, strict=True)
            if match is None or match.elevated or self._is_blocked(match):
                return None
            label = _display(intent.target)
        if not await self._touch(self._close, match.hwnd, aborted):
            return None
        return True, True, f"Closed {label}"

    async def _start_names(self) -> list[str]:
        now = self._clock()
        if self._start_cache is None or now - self._start_cache[0] > self._ttl:
            names = await asyncio.to_thread(self._start_menu_names)
            self._start_cache = (now, names)
        return self._start_cache[1]

    async def _installed(self) -> list[Any]:
        now = self._clock()
        if self._app_cache is None or now - self._app_cache[0] > self._ttl:
            self._app_cache = (now, await asyncio.to_thread(self._mac_apps().scan))
        return self._app_cache[1]

    async def _open_app(self, app: Any, aborted: Aborted) -> tuple[bool, bool, str] | None:
        """Bring a Mac app's window forward, or have macOS open the app (or a window of it)."""
        if self._is_blocked(app):
            return None
        window = next((w for w in await self._windows() if w.process == app.process), None)
        if window is not None and await self._touch(self._activate, window.hwnd, aborted):
            return True, True, f"Switched to {app.name}"
        if aborted() or not await asyncio.to_thread(self._mac_apps().launch, app, aborted):
            return None
        return True, True, f"Opened {app.name}"

    async def _open(self, name: str, aborted: Aborted) -> tuple[bool, bool, str] | None:
        if MAC:  # the app itself comes before a window that has its name in the title
            app = resolve_app(name, await self._installed())
            if app is not None:
                return await self._open_app(app, aborted)
        windows = await self._windows()
        existing = resolve_window(name, windows)
        if existing is not None:
            if self._is_blocked(existing):
                return None
            if await self._touch(self._activate, existing.hwnd, aborted):
                return True, True, f"Switched to {_display(name)}"
            return None
        # A near-match that is ambiguous between running apps must not fall through to a launch.
        if MAC or any(_window_score(name, w) >= UNIQUE_MIN for w in windows):
            return None
        app = resolve_start_entry(name, await self._start_names())
        if app is None:
            return None  # unknown app: typing it into Start could web-search it
        if aborted():
            return None
        actions: list[ActionDict] = [
            {"action": "key", "text": "super"},
            {"action": "wait", "duration": 0.4},
            {"action": "type", "text": app},
            {"action": "wait", "duration": 0.8},
            {"action": "key", "text": "Return"},
        ]
        return await self._run(actions, f"Opened {app}")


__all__ = [
    "FastIntent",
    "FastLane",
    "FastResult",
    "RunActions",
    "name_score",
    "parse",
    "resolve_app",
    "resolve_start_entry",
    "resolve_window",
    "split_open_prefix",
]
