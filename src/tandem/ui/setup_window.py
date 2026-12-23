"""The setup window: what tandem does, how it reaches Claude, whether you want to talk to
it, and a first small task.

An ordinary window on purpose: logging in happens in the browser, so they need to switch
away and find this again. It opens by itself the first time, and later from
"Setup…" in tandem's menu or ``tandem setup``. A Mac has one page more, about what macOS has
to allow, and that is where it opens when something is missing.

It only draws and asks. What it learns and writes goes through ``tandem.onboarding``; what
it changes in the running app goes through ``SetupHost``.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass, field
from typing import Any, Protocol

from PySide6.QtCore import QEvent, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import (
    QCloseEvent,
    QDesktopServices,
    QFont,
    QGuiApplication,
    QHideEvent,
    QKeyEvent,
    QKeySequence,
    QPainter,
    QPaintEvent,
    QPalette,
    QShortcut,
    QShowEvent,
)
from PySide6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QSizePolicy,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from tandem import onboarding
from tandem.config import Config
from tandem.host import autostart, credentials, native
from tandem.login import BrowserLogin, LoginResult, LogoutResult, log_out, saved_login
from tandem.names import COMPUTER, KEY_STORE, MAC, SYSTEM, TRAY, pick
from tandem.onboarding import Changes, Hearing, KeyCheck, Mic, PlanState, PlanStatus
from tandem.ui import theme, wording
from tandem.ui.setup_parts import (
    AccessRow,
    Button,
    Choice,
    Glyph,
    Picker,
    Road,
    TaskRow,
    VoiceLine,
)
from tandem.voice.meter import LevelMeter

if MAC:
    from tandem.mac import front, permissions
    from tandem.mac.permissions import Permission

log = logging.getLogger(__name__)

WIDTH, HEIGHT, MARGIN = 640, 656, 48
COL = WIDTH - 2 * MARGIN
STOPS: tuple[str, ...] = ("Welcome", "Claude", "Approvals", "Voice", "Try it", "Done")
WELCOME, CLAUDE, APPROVALS, VOICE, TRY, DONE = range(6)
LET_IN = -1  # a page only a Mac has
if MAC:
    STOPS = ("Welcome", "Access", "Claude", "Approvals", "Voice", "Try it", "Done")
    WELCOME, LET_IN, CLAUDE, APPROVALS, VOICE, TRY, DONE = range(7)
ACCESS_EVERY_MS = 1000  # macOS doesn't tell when they flip a switch, so look
LOOK_AT_IT_S = 3.0  # let them see the result of the first task before we're back
CLAUDE_CODE_URL = "https://claude.com/claude-code"
CONSOLE_URL = "https://platform.claude.com/keys/api-keys"
BILLING_URL = "https://platform.claude.com/spending/billing"
PLAN_CREDITS_URL = "https://platform.claude.com/docs/en/about-claude/api-credits-for-subscribers"

TASKS = (
    f"Open {pick('Notepad', 'TextEdit')} and write a haiku about Mondays",
    "Open Calculator and work out 18% of 240",
    "Show me where to change my wallpaper",
)

KEY_PROBLEMS = {
    KeyCheck.MALFORMED: "That doesn't look like an Anthropic API key. They start with sk-ant-.",
    KeyCheck.REJECTED: "Anthropic didn't accept that key. Nothing was saved.",
    KeyCheck.OFFLINE: "Couldn't reach Anthropic to check the key. Nothing was saved. "
                      "Check your connection and try again.",
    KeyCheck.FAILED: "Something went wrong while checking the key. Nothing was saved. "
                     "Try again in a minute.",
}


LOGIN_PROBLEMS = {
    LoginResult.CANCELLED: "",
    LoginResult.TIMED_OUT: "Nobody finished logging in within five minutes. Try again when "
                           "you're ready.",
    LoginResult.OFFLINE: "Couldn't download Anthropic's login tool. Check your connection and "
                         "try again.",
    LoginResult.FAILED: "The login didn't finish. Try again, or use an API key instead.",
}
LOGIN_REFUSED = ("You logged in, but Anthropic refused tandem's test request, so tandem logged "
                 "out again. Check in the Claude Console that your account can use the API.")
LOGIN_RAN_OUT = "Your login ran out. Log in again to keep using it."
LOGGED_OUT_HERE = (f"Logged out on this {COMPUTER}. Anthropic couldn't be told, so the login may "
                   "stay valid there until it runs out.")
LOGIN_STAYS = f"The login couldn't be deleted from this {COMPUTER}. Try again in a moment."


class SetupHost(Protocol):
    @property
    def hotkey_label(self) -> str: ...

    async def apply_setup(self, changes: Changes) -> str:
        """Save and switch to the new settings. Returns what went wrong, or ""."""
        ...

    async def run_setup_task(self, task: str) -> bool:
        """Do one task the way the composer would. True if it finished."""
        ...

    def relaunch(self) -> bool:
        """A Mac only: quit and open again, with Setup. False if that can't be done now."""
        ...


def _key_stored() -> bool:
    return credentials.read_stored_key() is not None


def _logged_in() -> bool:
    return saved_login() is not None


@dataclass(frozen=True)
class SetupServices:
    """Everything the window asks of this PC, replaceable in tests."""

    plan: Callable[[], PlanStatus] = onboarding.plan_status
    check_key: Callable[[str], Awaitable[KeyCheck]] = onboarding.check_key
    key_stored: Callable[[], bool] = _key_stored
    env_key: Callable[[], bool] = onboarding.env_key
    store_key: Callable[[str], bool] = credentials.store_key
    logged_in: Callable[[], bool] = _logged_in
    login: Callable[[], BrowserLogin] = BrowserLogin
    check_login: Callable[[], Awaitable[KeyCheck]] = onboarding.check_login
    log_out: Callable[[], LogoutResult] = log_out
    mics: Callable[[], list[Mic]] = onboarding.current_mics
    hearing: Callable[[], Hearing] = onboarding.hearing
    model_ready: Callable[[Hearing], bool] = onboarding.speech_model_ready
    is_done: Callable[[], bool] = onboarding.is_done
    mark_done: Callable[[], None] = onboarding.mark_done
    can_start_at_login: Callable[[], bool] = autostart.available
    starts_at_login: Callable[[], bool] = autostart.enabled
    start_at_login: Callable[[bool], bool] = autostart.set_enabled
    meter: Callable[[], LevelMeter] = field(default=LevelMeter)


# ============================================================================ words


def plan_line(status: PlanStatus | None) -> str:
    if status is None:
        return "Checking whether Claude Code is signed in…"
    if status.state is PlanState.READY:
        plan = f"your {status.plan} plan" if status.plan else "your Claude plan"
        return (f"Claude Code is signed in with {plan}. Nothing extra to pay; "
                "each step takes about 5 to 8 seconds.")
    if status.state is PlanState.OTHER:
        return ("Claude Code is signed in, but not with a Claude plan, so its use may be "
                "billed to that account.")
    if status.state is PlanState.SIGNED_OUT:
        return f"Claude Code isn't signed in on this {COMPUTER} yet."
    if status.state is PlanState.MISSING:
        return f"This needs Claude Code, which isn't on this {COMPUTER}."
    if status.state is PlanState.NO_SDK:
        return ("This tandem was installed without Claude Code support. Use an API key, or "
                "install tandem[cli].")
    return "Claude Code didn't say whether it's signed in."


def hearing_line(kind: Hearing | None, model_ready: bool) -> str:
    if kind is None:
        return f"Checking what this {COMPUTER} can do…"
    if kind is Hearing.GPU:
        text = ("Your graphics card will do the listening, so Claude hears you almost at "
                "once. It needs about 20 seconds to warm up after each start.")
        size = "1.6 GB"
    elif kind is Hearing.CPU:
        text = pick(
            "Your processor will do the listening: allow about two seconds a sentence.",
            "Your Mac's processor will do the listening: allow a few seconds a sentence.")
        size = "500 MB"
    else:
        text = ("Your processor will do the listening. Your NVIDIA card would be faster; the "
                "README says how to set it up.")
        size = "500 MB"
    return text if model_ready else f"{text} The first start downloads {size}."


def access_line(missing: list[str], *, again: bool) -> str:
    """``missing``: what Claude can't do yet. ``again``: they've been through setup before."""
    if not missing:
        return ("That's all tandem needs. If you want to talk to it, macOS asks about the "
                "microphone when you turn voice on.")
    text = ("You can do this later, but Claude can't work until then: it can't "
            f"{' or '.join(missing)}.")
    return f"{text} After an update, macOS wants to be told again." if again else text


def watch_line(countdown_s: float) -> str:
    if countdown_s <= 0:
        return ("Claude keeps going without asking, even when it pays, deletes for good or runs "
                "a command.")
    return ("Claude keeps going without asking. Before it pays, deletes for good or runs a "
            f"command, you see the step for {countdown_s:g} seconds; if you do nothing, it goes "
            "ahead.")


def wake_line(needs_wake_word: bool) -> str:
    if not needs_wake_word:
        return ("You've turned the wake word off, so tandem treats anything it hears as a "
                "request. “Stop” and “pause” work at any time.")
    return ("Start with “Hey Claude”, then say what you want in the same breath. Without it, "
            "tandem ignores the room. “Stop” and “pause” work at any time.")


# ============================================================================ text


class Text(QLabel):
    def __init__(self, text: str = "", px: int = 14, *, role: str = "text", bold: bool = False,
                 display: bool = False, width: int = COL) -> None:
        super().__init__(text)
        self._role = role
        self.setFont(theme.font(px, display=display, weight=QFont.Weight.DemiBold if bold
                                else QFont.Weight.Normal))
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setWordWrap(True)
        self.setFixedWidth(width)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Minimum)
        self.restyle()

    def set_role(self, role: str) -> None:
        self._role = role
        self.restyle()

    def restyle(self) -> None:
        p = self.palette()
        p.setColor(QPalette.ColorRole.WindowText, getattr(theme.palette(), self._role))
        self.setPalette(p)


def _column(*, spacing: int = 0) -> tuple[QWidget, QVBoxLayout]:
    page = QWidget()
    col = QVBoxLayout(page)
    col.setContentsMargins(MARGIN, 0, MARGIN, 0)
    col.setSpacing(spacing)
    return page, col


# ============================================================================ the window


class SetupWindow(QWidget):
    closed = Signal()

    def __init__(self, host: SetupHost, saved: Config,
                 services: SetupServices | None = None) -> None:
        super().__init__(None, Qt.WindowType.Window | Qt.WindowType.CustomizeWindowHint
                         | Qt.WindowType.WindowTitleHint | Qt.WindowType.WindowSystemMenuHint
                         | Qt.WindowType.WindowMinimizeButtonHint
                         | Qt.WindowType.WindowCloseButtonHint)
        self.setWindowTitle("tandem setup")
        self.setFixedSize(WIDTH, HEIGHT)
        self._host = host
        self._saved = saved
        self._do = services or SetupServices()
        self._tasks: set[asyncio.Task[None]] = set()
        self._meter = self._do.meter()
        self._plan: PlanStatus | None = None
        self._checking_plan = False
        self._checking_key = False
        self._login_problem = ""
        self._saving = False
        self._trying = False
        self._is_closed = False
        self._key_stored = False  # in Credential Manager on this PC
        self._env_key = False  # they set backend = "api" and use ANTHROPIC_API_KEY
        self._replacing = False  # entering another one; the old one stays until it's checked
        self._logged_in = False  # to a Claude Console account, in the browser
        self._login: BrowserLogin | None = None  # one that is going on
        self._logging_out = False
        self._login_changes = 0  # counts logins and logouts begun here
        self._untold = False  # a key or login changed here and the app doesn't know yet
        self._hearing: Hearing | None = None
        self._model_ready = True
        self._mics_listed = False
        self._mic_picked = False
        self._mic_shut = False  # a Mac: macOS hasn't let us use it (yet)
        self._may: dict[Permission, bool] = {}  # a Mac: what it allows
        self._asking: set[Permission] = set()
        self._again = self._do.is_done()  # they've been through setup before
        self._came_for_access = False  # from "Try it", so go back there afterwards
        self._task_ok = True
        self._look = QTimer(self)
        self._look.setInterval(ACCESS_EVERY_MS)
        self._look.timeout.connect(self._look_at_access)

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 18, 0, 22)
        root.setSpacing(0)
        self.road = Road(STOPS)
        road_row = QHBoxLayout()
        road_row.setContentsMargins(MARGIN - 12, 0, MARGIN - 12, 0)
        road_row.addWidget(self.road)
        root.addLayout(road_row)
        root.addSpacing(16)
        self.pages = QStackedWidget()
        for build in (self._welcome, *((self._let_in,) if MAC else ()), self._claude,
                      self._approvals, self._voice, self._try, self._done):
            self.pages.addWidget(build())
        root.addWidget(self.pages, 1)

        self.problem = Text(px=13, role="danger")
        self.problem.hide()
        problem_row = QHBoxLayout()
        problem_row.setContentsMargins(MARGIN, 0, MARGIN, 8)
        problem_row.addWidget(self.problem)
        root.addLayout(problem_row)
        self.back = Button("Back")
        self.back.clicked.connect(self.go_back)
        self.next = Button("Next", primary=True)
        self.next.clicked.connect(self.go_next)
        foot = QHBoxLayout()
        foot.setContentsMargins(MARGIN - 12, 0, MARGIN, 0)
        foot.addWidget(self.back)
        foot.addStretch(1)
        foot.addWidget(self.next)
        root.addLayout(foot)

        app = QGuiApplication.instance()
        if isinstance(app, QGuiApplication):
            app.styleHints().colorSchemeChanged.connect(self._restyle)
        if MAC:  # a menu bar app has no menu of its own that would do this
            QShortcut(QKeySequence(QKeySequence.StandardKey.Close), self, self.close)
            self._look_at_access()
        self._restyle()
        self._show_page(WELCOME)

    # ------------------------------------------------------------------ pages

    def _welcome(self) -> QWidget:
        page, col = _column()
        col.addWidget(Text("Claude drives. You hold the brakes.", 27, bold=True, display=True))
        col.addSpacing(8)
        col.addWidget(Text(f"Tell Claude what you want done on this {COMPUTER}, then watch it "
                           "use the mouse and keyboard. You can stop it at any moment.", 15,
                           role="text_2"))
        col.addSpacing(22)
        for kind, title, body in (
            ("move", "Move the mouse or press a key",
             "Claude stops at once and hands you control. Press Resume to carry on."),
            ("esc", "Press Esc twice", "That ends the task."),
            ("check", "You decide when it asks",
             "Approve the big steps yourself, or let Claude go ahead while you watch. You "
             "choose in a moment."),
            ("secret", "Passwords stay yours",
             "At password, PIN and card fields Claude hands over, then continues once you've "
             "typed them."),
        ):
            row = QHBoxLayout()
            row.setSpacing(18)
            row.addWidget(Glyph(kind), 0, Qt.AlignmentFlag.AlignTop)
            words = QVBoxLayout()
            words.setSpacing(2)
            words.addWidget(Text(title, 15, bold=True, width=COL - 80))
            words.addWidget(Text(body, 13, role="text_2", width=COL - 80))
            row.addLayout(words, 1)
            col.addLayout(row)
            col.addSpacing(16)
        col.addStretch(1)
        col.addWidget(Text("While it works, pictures of your screen are sent to Claude. tandem "
                           "doesn't save them.", 13, role="text_2"))
        col.addSpacing(14)
        return page

    def _let_in(self) -> QWidget:
        page, col = _column()
        col.addWidget(Text("Let tandem in", 27, bold=True, display=True))
        col.addSpacing(8)
        col.addWidget(Text("Your Mac keeps apps away from your screen, mouse and keyboard until "
                           "you allow them. tandem needs both of these, and you can take them "
                           "back in System Settings at any time.", 15, role="text_2"))
        col.addSpacing(22)
        self.access = {
            Permission.SCREEN: AccessRow(
                "See your screen", "Claude finds its way by looking at your screen, only while "
                "it works on something you asked for.", COL),
            Permission.ACCESSIBILITY: AccessRow(
                "Use the mouse and keyboard", "Claude clicks and types for you, and tandem "
                "notices when you take over.", COL),
        }
        for p, row in self.access.items():
            row.button.clicked.connect(lambda _=False, p=p: self._allow(p))
            col.addWidget(row)
            col.addSpacing(12)
        col.addSpacing(8)
        self.access_note = Text(px=13, role="text_2")
        col.addWidget(self.access_note)
        col.addSpacing(12)
        self.reopen_box = QWidget()
        line = QHBoxLayout(self.reopen_box)
        line.setContentsMargins(0, 0, 0, 0)
        line.addWidget(Text("Switched it on, but nothing changes here? macOS may want tandem to "
                            "be opened again before it can see your screen.", 13,
                            width=COL - 160))
        line.addStretch(1)
        self.reopen = Button("Reopen tandem")
        self.reopen.clicked.connect(self._reopen)
        line.addWidget(self.reopen)
        col.addWidget(self.reopen_box)
        col.addStretch(1)
        return page

    def _claude(self) -> QWidget:
        page, col = _column()
        # Their own Claude Code is only here for someone who wrote backend = "cli" themselves.
        self._offer_plan = self._saved.backend == "cli"
        col.addWidget(Text("How should tandem reach Claude?" if self._offer_plan else
                           "Connect tandem to Claude", 27, bold=True, display=True))
        col.addSpacing(8)
        self.about_paying = Text(
            "You pay Anthropic for what tandem uses, from a Claude Console account. A Claude "
            "subscription doesn't cover that by itself, but Max, Ultra and Team plans include "
            "monthly API credits you can claim for it.", 15, role="text_2", width=COL)
        self.use_plan = Choice("My Claude plan", plan_line(None), COL)
        self.use_login = Choice("Log in with your browser",
                                "Opens Anthropic's login page. There's nothing to copy.", COL)
        self.use_key = Choice("Use an API key", "Paste a key you made in the Claude Console.", COL)
        self._brains = QButtonGroup(self)
        for choice in (self.use_plan, self.use_login, self.use_key):
            self._brains.addButton(choice)
            choice.toggled.connect(self._sync_claude)

        self.sign_in = QWidget()
        inner = QVBoxLayout(self.sign_in)
        inner.setContentsMargins(46, 12, 0, 0)
        inner.setSpacing(8)
        self.sign_in_help = Text(px=13, role="text_2", width=COL - 46)
        inner.addWidget(self.sign_in_help)
        self.command = QLineEdit()
        self.command.setReadOnly(True)
        self.command.setFixedHeight(36)
        self.command.setAccessibleName("Command to sign in to Claude Code")
        self.copy = Button("Copy")
        self.copy.clicked.connect(self._copy_command)
        self.get_claude = Button("Get Claude Code")
        self.get_claude.clicked.connect(
            lambda: QDesktopServices.openUrl(QUrl(CLAUDE_CODE_URL)))
        self.check_again = Button("Check again")
        self.check_again.clicked.connect(self.check_plan)
        line = QHBoxLayout()
        line.setSpacing(4)
        line.addWidget(self.command, 1)
        line.addWidget(self.copy)
        inner.addLayout(line)
        more = QHBoxLayout()
        more.setSpacing(4)
        more.setContentsMargins(0, 0, 0, 0)
        more.addWidget(self.get_claude)
        more.addWidget(self.check_again)
        more.addStretch(1)
        inner.addLayout(more)

        self.login_box = QWidget()
        inner = QVBoxLayout(self.login_box)
        inner.setContentsMargins(46, 12, 0, 0)
        inner.setSpacing(8)
        self.login_note = Text(px=13, role="text_2", width=COL - 46)
        self.log_in = Button("Log in", primary=True)
        self.log_in.clicked.connect(self.start_login)
        self.copy_link = Button("Copy the link")
        self.copy_link.clicked.connect(self._copy_link)
        self.cancel_login = Button("Cancel")
        self.cancel_login.clicked.connect(self._cancel_login)
        self.add_credit = Button("Add credit")
        self.add_credit.clicked.connect(lambda: QDesktopServices.openUrl(QUrl(BILLING_URL)))
        self.plan_credits = Button("Credits in Claude plans")
        self.plan_credits.clicked.connect(
            lambda: QDesktopServices.openUrl(QUrl(PLAN_CREDITS_URL)))
        self.log_out = Button("Log out")
        self.log_out.clicked.connect(self.end_login)
        line = QHBoxLayout()
        line.setSpacing(4)
        for button in (self.log_in, self.copy_link, self.cancel_login, self.add_credit,
                       self.plan_credits, self.log_out):
            line.addWidget(button)
        line.addStretch(1)
        inner.addWidget(self.login_note)
        inner.addLayout(line)

        self.key_box = QWidget()
        inner = QVBoxLayout(self.key_box)
        inner.setContentsMargins(46, 12, 0, 0)
        inner.setSpacing(8)
        self.key = QLineEdit()
        self.key.setEchoMode(QLineEdit.EchoMode.Password)
        self.key.setInputMethodHints(Qt.InputMethodHint.ImhSensitiveData
                                     | Qt.InputMethodHint.ImhNoPredictiveText
                                     | Qt.InputMethodHint.ImhNoAutoUppercase)
        self.key.setMaxLength(400)
        self.key.setFixedHeight(36)
        self.key.setPlaceholderText("Paste your key (sk-ant-…)")
        self.key.setAccessibleName("Anthropic API key")
        self.key.returnPressed.connect(self.save_key)
        self.key.textChanged.connect(self._sync_claude)
        self.save_key_button = Button("Check and save")
        self.save_key_button.clicked.connect(self.save_key)
        line = QHBoxLayout()
        line.setSpacing(4)
        line.addWidget(self.key, 1)
        line.addWidget(self.save_key_button)
        inner.addLayout(line)
        self.key_note = Text(px=13, role="text_2", width=COL - 46)
        inner.addWidget(self.key_note)
        self.replace_key = Button("Use a different key")
        self.replace_key.clicked.connect(self._replace_key)
        self.get_key = Button("Open the Claude Console")
        self.get_key.clicked.connect(lambda: QDesktopServices.openUrl(QUrl(CONSOLE_URL)))
        under = QHBoxLayout()
        under.setSpacing(4)
        under.addWidget(self.replace_key)
        under.addWidget(self.get_key)
        under.addStretch(1)
        inner.addLayout(under)

        if self._offer_plan:
            self.about_paying.setParent(page)
            self.about_paying.hide()
            col.addSpacing(12)
            col.addWidget(self.use_plan)
            col.addWidget(self.sign_in)
            col.addSpacing(12)
        else:
            for w in (self.use_plan, self.sign_in):
                w.setParent(page)
                w.hide()
            col.addWidget(self.about_paying)
            col.addSpacing(20)
        col.addWidget(self.use_login)
        col.addWidget(self.login_box)
        col.addSpacing(12)
        col.addWidget(self.use_key)
        col.addWidget(self.key_box)
        col.addStretch(1)
        return page

    def _approvals(self) -> QWidget:
        page, col = _column()
        col.addWidget(Text("Should Claude ask before big steps?", 27, bold=True, display=True))
        col.addSpacing(20)
        self.ask_first = Choice(
            wording.APPROVALS["ask"],
            "Before Claude submits or deletes something or sends a chat message, you see the "
            "step for a moment and can stop it. Sending an email, paying, buying, deleting for "
            "good and running commands wait until you approve.", COL)
        self.go_ahead = Choice(wording.APPROVALS["watch"],
                               watch_line(self._saved.review_countdown_s), COL)
        self._approval_ways = QButtonGroup(self)
        for choice in (self.ask_first, self.go_ahead):
            self._approval_ways.addButton(choice)
        self.show_approvals(self._saved.approvals)
        col.addWidget(self.ask_first)
        col.addSpacing(12)
        col.addWidget(self.go_ahead)
        col.addSpacing(22)
        col.addWidget(Text("While Claude is working, move the mouse or press a key to pause it. "
                           "Esc twice, the Stop button or, with voice on, saying "
                           "\u201cstop\u201d ends the task.", 15))
        col.addSpacing(10)
        col.addWidget(Text("What it has already sent, bought or deleted may not come back, so "
                           "stay at the screen if you let it go ahead. Passwords, PINs and card "
                           "numbers are always yours to type.", 13, role="text_2"))
        col.addStretch(1)
        return page

    def show_approvals(self, approvals: str) -> None:
        """Also when it is changed from the tray meanwhile: saving must not change it back."""
        (self.go_ahead if approvals == "watch" else self.ask_first).setChecked(True)

    def _voice(self) -> QWidget:
        page, col = _column()
        col.addWidget(Text("Do you want to talk to it?", 27, bold=True, display=True))
        col.addSpacing(20)
        self.type_only = Choice("Just type",
                                f"Press {self._host.hotkey_label} and write what you want done.",
                                COL)
        self.talk = Choice("Type or talk", f"Speech becomes text on this {COMPUTER}. The sound "
                           "never leaves it.", COL)
        self._ways = QButtonGroup(self)
        for choice in (self.type_only, self.talk):
            self._ways.addButton(choice)
        (self.talk if self._saved.voice.enabled else self.type_only).setChecked(True)
        self.talk.toggled.connect(self._sync_voice)
        col.addWidget(self.type_only)
        col.addSpacing(12)
        col.addWidget(self.talk)

        self.mic_box = QWidget()
        inner = QVBoxLayout(self.mic_box)
        inner.setContentsMargins(46, 14, 0, 0)
        inner.setSpacing(0)
        self.mic = Picker(COL - 46)
        self.mic.setAccessibleName("Microphone")
        self.mic.activated.connect(self._pick_mic)
        inner.addWidget(self.mic)
        inner.addSpacing(6)
        self.line = VoiceLine(COL - 46, self._meter.take)
        self.line.on_heard = self._sync_mic_note
        inner.addWidget(self.line)
        self.mic_note = Text(px=13, role="text_2", width=COL - 46)
        inner.addWidget(self.mic_note)
        self.mic_settings = Button("Open System Settings", parent=self.mic_box)
        self.mic_settings.hide()
        self.mic_reopen = Button("Reopen tandem", parent=self.mic_box)
        self.mic_reopen.hide()
        if MAC:
            self.mic_settings.clicked.connect(
                lambda: permissions.open_settings(Permission.MICROPHONE))
            self.mic_reopen.clicked.connect(self._reopen)
            line = QHBoxLayout()
            line.setSpacing(4)
            line.addWidget(self.mic_settings)
            line.addWidget(self.mic_reopen)
            line.addStretch(1)
            inner.addLayout(line)
        inner.addSpacing(14)
        inner.addWidget(Text(wake_line(self._saved.voice.require_wake_word), 13,
                             width=COL - 46))
        inner.addSpacing(8)
        self.hearing_note = Text(px=13, role="text_2", width=COL - 46)
        inner.addWidget(self.hearing_note)
        col.addWidget(self.mic_box)
        col.addStretch(1)
        self._mic_ok: bool | None = None
        return page

    def _try(self) -> QWidget:
        page, col = _column()
        col.addWidget(Text("Give it something small", 27, bold=True, display=True))
        col.addSpacing(8)
        col.addWidget(Text("Pick one, then let go of the mouse. Claude's own cursor takes over, "
                           "and the pill at the bottom of your screen says what it's doing.",
                           15, role="text_2"))
        col.addSpacing(22)
        self.rows = [TaskRow(task, COL) for task in TASKS]
        for task, row in zip(TASKS, self.rows, strict=True):
            row.clicked.connect(lambda _=False, task=task: self.try_task(task))
            col.addWidget(row)
            col.addSpacing(10)
        col.addSpacing(10)
        self.own_task = Text(px=13, role="text_2")
        col.addWidget(self.own_task)
        self.to_access = Button("Let tandem in", primary=True, parent=page)
        self.to_access.hide()
        if MAC:
            self.to_access.clicked.connect(self._back_for_access)
            col.addSpacing(12)
            col.addWidget(self.to_access, 0, Qt.AlignmentFlag.AlignLeft)
        col.addStretch(1)
        return page

    def _done(self) -> QWidget:
        page, col = _column()
        self.done_title = Text("You're set.", 27, bold=True, display=True)
        col.addWidget(self.done_title)
        col.addSpacing(8)
        self.done_text = Text(px=15, role="text_2")
        col.addWidget(self.done_text)
        col.addSpacing(18)
        where = pick("tray, next to the clock. Right-click",
                     "menu bar at the top of your screen. Click")
        col.addWidget(Text(f"tandem waits in the {where} its icon to change the speed, when "
                           "Claude asks you, or voice, or to open this setup again.",
                           15, role="text_2"))
        col.addSpacing(22)
        self.at_login = Choice(f"Start tandem when I log in{pick(' to Windows', '')}",
                               f"It waits in the {TRAY}. If you turned voice on, it listens from "
                               "then on too.", COL)
        self.at_login.clicked.connect(self._set_at_login)
        col.addWidget(self.at_login)
        self.at_login.setVisible(self._do.can_start_at_login())
        self.at_login.setChecked(self._do.starts_at_login())
        col.addStretch(1)
        return page

    # ------------------------------------------------------------------ moving about

    @property
    def page(self) -> int:
        return self.pages.currentIndex()

    def begin(self) -> None:
        """Show the window and start finding out what this PC has."""
        if MAC:
            self._show_page(self._first_page())
        screen = QGuiApplication.primaryScreen()
        if screen is not None:
            area = screen.availableGeometry()
            self.move(area.center().x() - WIDTH // 2, area.center().y() - HEIGHT // 2 - 16)
        self.show()
        self.raise_()
        self.activateWindow()
        if MAC:
            self._come_forward()
        self._spawn(self._look_around())

    async def _look_around(self) -> None:
        self._key_stored = await asyncio.to_thread(self._do.key_stored)
        self._env_key = self._saved.backend == "api" and self._do.env_key()
        self._logged_in = await asyncio.to_thread(self._do.logged_in)
        if self._brains.checkedButton() is None:
            has_key = self._key_stored or self._env_key
            (self.use_plan if self._offer_plan else
             self.use_key if self._saved.backend == "api" or (has_key and not self._logged_in)
             else self.use_login).setChecked(True)
        self._sync_claude()
        if self._logged_in:
            self._spawn(self._try_saved_login())
        if self._offer_plan:
            self.check_plan()
        self._hearing = await asyncio.to_thread(self._do.hearing)
        self._model_ready = await asyncio.to_thread(self._do.model_ready, self._hearing)
        self._sync_voice_notes()

    async def _try_saved_login(self) -> None:
        before = self._login_changes
        if (await self._do.check_login() is KeyCheck.REJECTED
                and self._login_changes == before):  # else that was about another login
            self._logged_in, self._login_problem = False, LOGIN_RAN_OUT
            self._sync_claude()

    def go_next(self) -> None:
        if not self.next.isEnabled() or self._saving or self._trying:
            return
        if self.page == VOICE:
            self._saving = True  # now, not when it gets going: a second click is one too many
            self._sync_next()
            self._spawn(self._save())
        elif self.page == DONE:
            self.close()
        elif self.page == LET_IN and self._came_for_access:
            self._show_page(TRY)
        else:
            self._show_page(self.page + 1)

    def go_back(self) -> None:
        if self.page > WELCOME and not self._saving and not self._trying:
            self._show_page(self.page - 1)

    def _show_page(self, index: int) -> None:
        self.problem.hide()
        self.pages.setCurrentIndex(index)
        self.road.go(index)
        self.road.set_baton(*((1.0, 1.0) if index == DONE else (0.0, 1.0)))
        self.back.setVisible(index not in (WELCOME, DONE))
        self.next.setText({VOICE: "Save and continue", TRY: "Skip this",
                           DONE: "Close"}.get(index, "Next"))
        self.next.updateGeometry()
        self._sync_last_pages()
        if MAC:
            self._came_for_access = self._came_for_access and index == LET_IN
            self._sync_access()
        self._sync_claude()
        self._sync_voice()
        self._focus_next()

    def _sync_last_pages(self) -> None:
        missing = " or ".join(self._cannot())
        for row in self.rows:
            row.setEnabled(not missing)
        self.to_access.setVisible(bool(missing))
        talk = (" Or say “Hey Claude” and the request, once the pill says it's listening."
                if self.talk.isChecked() else "")
        self.own_task.setText(
            f"Claude can't start on these yet: it can't {missing} until you allow it." if missing
            else f"To ask for something else, press {self._host.hotkey_label} and type it.{talk}")
        self.done_title.setText(
            "One thing is left." if missing else "You're set." if self._task_ok else
            "tandem is ready, but that one didn't finish.")
        self.done_text.setText(
            f"Claude can't {missing} until you allow it. When you're ready, open Setup from "
            "tandem's menu." if missing else
            f"Press {self._host.hotkey_label} in any app and tell Claude what you want done.")

    def _focus_next(self) -> None:
        """What Enter does: the next thing to do."""
        rows = self.access.values() if MAC and self.page == LET_IN else ()
        button = next((row.button for row in rows if not row.allowed), self.next)
        button.setFocus(Qt.FocusReason.OtherFocusReason)

    def _sync_next(self) -> None:
        ok = not (self._saving or self._trying)
        if self.page == CLAUDE:
            ok = ok and self._claude_ready()
        self.next.setEnabled(ok)

    def _say_problem(self, text: str) -> None:
        self.problem.setText(text)
        self.problem.setVisible(bool(text))

    # ------------------------------------------------------------------ what a Mac has to allow

    def _first_page(self) -> int:
        """Where macOS left them: it may have closed tandem after they flipped a switch, and it
        can want to be told again after an update."""
        may = self._may.values()
        there = not all(may) if self._again else any(may)
        return LET_IN if there else WELCOME

    def _cannot(self) -> list[str]:
        """What Claude can't do because macOS hasn't been told to allow it."""
        if not MAC:
            return []
        verbs = {Permission.SCREEN: "see your screen",
                 Permission.ACCESSIBILITY: "use your mouse and keyboard"}
        return [verbs[p] for p, may in self._may.items() if not may]

    def _look_at_access(self) -> None:
        before, self._may = self._may, {p: permissions.granted(p) for p in permissions.NEEDED}
        if self._mic_shut and permissions.granted(Permission.MICROPHONE):
            self._mic_shut = False
            self._spawn(self._open_mic())
        self._sync_access()
        if any(may and not before.get(p, True) for p, may in self._may.items()):
            if self.page == LET_IN:
                self._focus_next()
            self._come_forward()  # it lies behind System Settings, and has no icon in the Dock

    def _sync_access(self) -> None:
        missing = self._cannot()
        for p, row in self.access.items():
            asked = permissions.asked(p)
            row.set_state(self._may[p], button="Open Settings" if asked else "Allow",
                          hint=f"In System Settings, switch on tandem under "
                               f"“{permissions.pane_name(p)}”." if asked else "")
        self.access_note.setText(access_line(missing, again=self._again))
        self.reopen_box.setVisible(any(map(permissions.needs_restart, permissions.NEEDED)))
        if self.page == LET_IN:
            self.next.setText("Do this later" if missing else "Next")
        self.next.set_primary(self.page != LET_IN or not missing)
        self._sync_last_pages()
        self._sync_mic_note()

    def _allow(self, p: Permission) -> None:
        if permissions.asked(p):
            permissions.open_settings(p)  # macOS may not ask twice
            self._sync_access()
        elif p not in self._asking:
            self._asking.add(p)
            self._spawn(self._ask_for(p))

    async def _ask_for(self, p: Permission) -> None:
        await asyncio.to_thread(permissions.ask, p)
        self._asking.discard(p)
        self._sync_access()

    def _back_for_access(self) -> None:
        self._came_for_access = True
        self._show_page(LET_IN)

    def _reopen(self) -> None:
        if self._host.relaunch():
            for button in (self.reopen, self.mic_reopen):
                button.setEnabled(False)
        else:
            self._say_problem("tandem couldn't do that by itself. Quit it from its icon in the "
                              "menu bar, then open it again.")

    def _come_forward(self) -> None:
        if self.isMinimized():
            self.showNormal()
        self.raise_()
        self.activateWindow()
        native.set_foreground(int(self.winId()))

    # ------------------------------------------------------------------ Claude

    def _claude_ready(self) -> bool:
        if self.use_login.isChecked():
            return self._logged_in and self._login is None and not self._logging_out
        if self.use_key.isChecked():
            # Something typed but not checked yet is not what "Next" would use.
            return (self._key_stored or self._env_key) and not self.key.text().strip()
        # If Claude Code didn't answer, don't stand in the way: the first task will tell.
        return self._plan is not None and (self._plan.usable
                                           or self._plan.state is PlanState.UNKNOWN)

    def check_plan(self) -> None:
        if not self._checking_plan:
            self._checking_plan = True
            self._sync_claude()
            self._spawn(self._check_plan())

    async def _check_plan(self) -> None:
        try:
            self._plan = await asyncio.to_thread(self._do.plan)
        finally:
            self._checking_plan = False
        self._sync_claude()

    def _sync_claude(self) -> None:
        status, plan = self._plan, self.use_plan.isChecked()
        self.use_plan.set_body(plan_line(status))
        state = status.state if status is not None else None
        ask = plan and state in (PlanState.SIGNED_OUT, PlanState.MISSING, PlanState.UNKNOWN)
        self.sign_in.setVisible(ask)
        if status is not None and ask:
            missing = state is PlanState.MISSING
            self.sign_in_help.setText(
                "Install it, sign in, then come back here." if missing else
                f"Paste this into your own terminal ({pick('PowerShell', 'Terminal')}) and sign "
                "in there. When you come back, tandem checks again.")
            self.command.setText(status.login_command)
            self.command.setCursorPosition(0)
            self.command.setVisible(not missing)
            self.copy.setVisible(not missing)
            self.get_claude.setVisible(missing)
        self.check_again.setText("Checking…" if self._checking_plan else "Check again")
        self.check_again.setEnabled(not self._checking_plan)

        if not self.use_login.isChecked():
            self._cancel_login()  # or it would go on unseen and could end up paying
        self._sync_login()
        self.key_box.setVisible(self.use_key.isChecked())
        entering = self._replacing or not (self._key_stored or self._env_key)
        for w in (self.key, self.save_key_button):
            w.setVisible(entering)
        self.replace_key.setVisible(not entering)
        self.get_key.setVisible(entering)
        self.key.setEnabled(not self._checking_key)
        self.save_key_button.setEnabled(bool(self.key.text().strip()) and not self._checking_key)
        self.save_key_button.setText("Checking…" if self._checking_key else "Check and save")
        if not entering:
            self._note_key((f"A key is saved in {KEY_STORE}{pick(' on this PC', '')}."
                            if self._key_stored else
                            "tandem uses the key in your ANTHROPIC_API_KEY variable.")
                           + (" When you save, tandem logs out of the account you logged in to "
                              "in the browser." if self._logged_in else ""))
        elif not self.key_note.text() or self.key.text():
            self._note_key(f"tandem checks it with a free request and keeps it in {KEY_STORE}, "
                           "never in a file.")
        self._sync_next()

    def _sync_login(self) -> None:
        going, there = self._login, self._logged_in
        self.login_box.setVisible(self.use_login.isChecked())
        self.log_in.setVisible(going is None and not there)
        self.copy_link.setVisible(going is not None)
        self.copy_link.setEnabled(going is not None and bool(going.page))
        self.cancel_login.setVisible(going is not None)
        for button in (self.add_credit, self.plan_credits, self.log_out):
            button.setVisible(going is None and there)
        self.log_out.setEnabled(not self._logging_out)
        if going is not None:
            self._note_login("Finish in your browser. tandem notices by itself. If no page "
                             "opened, copy the link into your browser." if going.page else
                             "Opening Anthropic's login page… The first time, tandem "
                             "downloads Anthropic's login tool for this (12 MB).")
        elif there and self._login_problem:
            self._note_login(self._login_problem, "danger")
        elif there:
            self._note_login(f"You're logged in on this {COMPUTER}. A new account needs credit "
                             "before Claude can start.")
        elif not self._login_problem:
            self._note_login("You log in on Anthropic's own page, so tandem never sees your "
                             f"password. It keeps the login in a file in your "
                             f"{pick('user', 'home')} folder, which other programs you run could "
                             "read.")
        else:
            self._note_login(self._login_problem, "danger")

    def _note_login(self, text: str, role: str = "text_2") -> None:
        self.login_note.setText(text)
        self.login_note.set_role(role)

    def start_login(self) -> None:
        if self._login is None and not self._logging_out:
            self._login, self._login_problem = self._do.login(), ""
            self._login_changes += 1
            self.copy_link.setText("Copy the link")
            self._sync_claude()
            self.setFocus(Qt.FocusReason.OtherFocusReason)  # as in save_key
            self._spawn(self._log_in(self._login))

    async def _log_in(self, login: BrowserLogin) -> None:
        result = LoginResult.FAILED
        problem = LOGIN_PROBLEMS[result]
        try:
            attempt = asyncio.ensure_future(asyncio.to_thread(login.run))
            while not attempt.done():
                await asyncio.wait({attempt}, timeout=0.3)
                self._sync_login()  # the link is there after a moment
            result = attempt.result()
            problem = LOGIN_PROBLEMS.get(result, "")
            if result is LoginResult.OK:
                self._untold = True
                if await self._do.check_login() is KeyCheck.REJECTED:
                    problem = LOGIN_REFUSED
                    await asyncio.to_thread(self._do.log_out)
        except Exception as exc:
            log.warning("logging in failed: %s", type(exc).__name__)
        finally:
            self._login = None
        # An old login that ran out may still be stored: that one doesn't count.
        self._logged_in = (result is LoginResult.OK and not problem
                           and await asyncio.to_thread(self._do.logged_in))
        self._login_problem = problem
        self._sync_claude()
        if MAC:
            self._come_forward()
        else:
            QApplication.alert(self)  # they are in the browser: blink in the taskbar
        if self._logged_in:
            self.next.setFocus(Qt.FocusReason.OtherFocusReason)

    def _cancel_login(self) -> bool:
        """True if it was too late for that."""
        return self._login is not None and self._login.cancel()

    def _copy_link(self) -> None:
        if self._login is not None and self._login.page:
            QGuiApplication.clipboard().setText(self._login.page)
            self.copy_link.setText("Copied")

    def end_login(self) -> None:
        if self._login is None and not self._logging_out:
            self._logging_out = True
            self._sync_claude()
            self._spawn(self._log_out())

    async def _log_out(self) -> bool:
        out, self._untold = LogoutResult.STILL_THERE, True  # at once: they may close it now
        self._login_changes += 1
        try:
            out = await asyncio.to_thread(self._do.log_out)
        finally:
            self._logging_out = False
            self._logged_in = out is LogoutResult.STILL_THERE
            self._login_problem = {LogoutResult.DONE: "", LogoutResult.ONLY_HERE: LOGGED_OUT_HERE,
                                   LogoutResult.STILL_THERE: LOGIN_STAYS}[out]
            self._sync_claude()
        return not self._logged_in

    def _note_key(self, text: str, role: str = "text_2") -> None:
        self.key_note.setText(text)
        self.key_note.set_role(role)

    def _copy_command(self) -> None:
        QGuiApplication.clipboard().setText(self.command.text())
        self.copy.setText("Copied")

    def _replace_key(self) -> None:
        self._replacing = True
        self._sync_claude()
        self.key.setFocus(Qt.FocusReason.OtherFocusReason)

    def save_key(self) -> None:
        if self.key.text().strip() and not self._checking_key:
            self._checking_key = True
            self._sync_claude()
            # That disables the field, and Qt moves the focus on to "Back", where this very
            # Enter would press it.
            self.setFocus(Qt.FocusReason.OtherFocusReason)
            self._spawn(self._save_key(self.key.text().strip()))

    async def _save_key(self, key: str) -> None:
        store = pick(KEY_STORE, "Your Mac's Keychain")
        problem = f"{store} didn't accept the key. Nothing was saved." + pick(
            "", " If macOS is asking about tandem's key, answer that first.")
        self._say_problem("")
        try:
            result = await self._do.check_key(key)
            if result is not KeyCheck.OK:
                problem = KEY_PROBLEMS[result]
            else:
                before = self._untold
                self._untold = True  # before it is written: they may close the window now
                if await asyncio.to_thread(self._do.store_key, key):
                    self._key_stored, self._replacing, problem = True, False, ""
                    if await asyncio.to_thread(self._do.logged_in):
                        await self._log_out()  # the login would come before the new key
                        self._say_problem(self._login_problem)  # its own place is hidden now
                else:
                    self._untold = before
        except Exception as exc:
            log.warning("saving the API key failed: %s", type(exc).__name__)
            problem = KEY_PROBLEMS[KeyCheck.FAILED]
        finally:
            self._checking_key = False
        self.key.clear()
        self._sync_claude()
        if not problem:
            self.next.setFocus(Qt.FocusReason.OtherFocusReason)
        else:
            self._note_key(problem, "danger")
            self.key.setFocus(Qt.FocusReason.OtherFocusReason)

    # ------------------------------------------------------------------ voice

    def _sync_voice(self) -> None:
        listening = self.page == VOICE and self.talk.isChecked() and not self._is_closed
        self.mic_box.setVisible(self.talk.isChecked())
        self._sync_voice_notes()
        if listening:
            if not self.line._frame.isActive():
                self._spawn(self._listen())
        else:
            self.line.stop()
            self._mic_shut = False
            self._meter.close()

    async def _listen(self) -> None:
        """Only once they've chosen to talk: that is when the microphone is first opened."""
        self._mic_ok = None
        self.line.start()
        self._sync_mic_note()
        if not self._mics_listed:
            self._mics_listed = True
            mics = await asyncio.wrap_future(self._meter.run(self._do.mics))
            wanted = self._saved.voice.mic_name
            chosen = next((i for i, m in enumerate(mics)
                           if wanted and wanted.lower() in m.name.lower()), 0 if mics else -1)
            if wanted and (chosen < 0 or not mics[chosen].name):
                mics.append(Mic(f"{wanted} (not connected)", wanted))
                chosen = len(mics) - 1
            for m in mics:
                self.mic.addItem(m.label, m.name)
            self.mic.setCurrentIndex(chosen)
            self.mic.setEnabled(bool(mics))
        await self._open_mic()

    async def _open_mic(self) -> None:
        if MAC and self.mic.count() and not await asyncio.to_thread(
                permissions.granted, Permission.MICROPHONE):
            if self.page != VOICE or not self.talk.isChecked() or self._is_closed:
                return
            self._mic_shut = True  # _look_at_access goes on once they've allowed it
            self._sync_mic_note()
            await asyncio.to_thread(permissions.ask, Permission.MICROPHONE)
            return
        name = str(self.mic.currentData() or "")
        ok = self.mic.count() > 0 and await asyncio.wrap_future(self._meter.open(name))
        if name != str(self.mic.currentData() or ""):
            return  # another one was picked meanwhile, and is being opened
        if self.page != VOICE or not self.talk.isChecked() or self._is_closed:
            self._meter.close()  # they moved on while it was opening
            return
        self._mic_ok = ok
        self._sync_mic_note()

    def _pick_mic(self, _index: int) -> None:
        self._mic_picked = True
        self._mic_ok = None
        self.line.start()
        self._sync_mic_note()
        self._spawn(self._open_mic())

    def _sync_mic_note(self) -> None:
        role = "text_2"
        refused = self._mic_shut and permissions.refused(Permission.MICROPHONE)
        again = refused and permissions.needs_restart(Permission.MICROPHONE)
        self.mic_settings.setVisible(refused)
        self.mic_reopen.setVisible(again)
        if refused:
            text, role = ("macOS doesn't let tandem use the microphone. Switch it on in System "
                          "Settings, " + ("or reopen tandem if it's on already." if again else
                                          "under Privacy & Security, Microphone.")), "danger"
        elif self._mic_shut:
            text = "macOS asks whether tandem may use the microphone. Choose Allow."
        elif self._mic_ok is None:
            text = "Opening the microphone…"
        elif not self.mic.count():
            text, role = f"{SYSTEM} doesn't list any microphone.", "danger"
        elif not self._mic_ok:
            text, role = "This one couldn't be opened. Pick another, or " + pick(
                "check that Windows lets desktop apps use the microphone.",
                "unplug it and plug it back in."), "danger"
        elif self.line.heard:
            text, role = "That's you. This microphone works.", "text"
        else:
            text = "Say something. The line should move with your voice."
        self.mic_note.setText(text)
        self.mic_note.set_role(role)

    def _sync_voice_notes(self) -> None:
        self.hearing_note.setText(hearing_line(self._hearing, self._model_ready))

    # ------------------------------------------------------------------ saving and trying

    def _brain_change(self) -> Changes:
        return {("", "backend"): onboarding.brain_setting(
            "key" if self.use_key.isChecked() else
            "login" if self.use_login.isChecked() else "plan", now=self._saved.backend)}

    def unsaved(self) -> Changes:
        """What the app still has to be told once the window is closed. A key or login that
        was saved here must not lie around to be billed from the next start on, unannounced."""
        if not self._untold:
            return {}
        if self.use_login.isChecked() and (self._logging_out or not self._logged_in):
            return {("", "backend"): self._saved.backend}  # logged out: nothing new to use
        return self._brain_change()

    def changes(self) -> Changes:
        talk = self.talk.isChecked()
        out: Changes = {**self._brain_change(), ("voice", "enabled"): talk,
                        ("", "approvals"): "watch" if self.go_ahead.isChecked() else "ask"}
        if talk and self._mic_picked:
            out["voice", "mic_name"] = str(self.mic.currentData() or "")
        return out

    async def _save(self) -> None:
        self._say_problem("")
        self.line.stop()
        self._meter.close()  # before voice mode opens the same microphone
        try:
            # One way to Claude at a time, so nobody has to wonder which account pays.
            ended = self.use_key.isChecked() and await asyncio.to_thread(self._do.logged_in)
            if ended and not await self._log_out():
                problem = LOGIN_STAYS
            else:
                problem = await self._host.apply_setup(self.changes())
        except Exception as exc:
            log.exception("applying the setup failed")
            problem = f"Couldn't switch to these settings ({type(exc).__name__})."
        finally:
            self._saving = False
        if problem:
            self._sync_voice()
            self._sync_next()
            self._say_problem(problem)
            return
        self._untold = False
        self._do.mark_done()
        self._show_page(TRY)
        if ended:
            self._say_problem(self._login_problem)  # if Anthropic couldn't be told

    def try_task(self, task: str) -> None:
        if not self._trying:
            self._trying = True
            self._sync_next()
            self._spawn(self._try_task(task))

    async def _try_task(self, task: str) -> None:
        self.road.set_baton(1.0, 0.0)
        self.hide()  # out of Claude's way
        if MAC:
            front.give_way()
        ok = False
        try:
            ok = await self._host.run_setup_task(task)
            await asyncio.sleep(LOOK_AT_IT_S)
        except Exception:
            log.exception("the first task failed")
        finally:
            self._trying = False
        self._task_ok = ok
        self._show_page(DONE)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.show()
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, False)
        if MAC:  # there it would open behind the app Claude has just used
            native.raise_topmost(int(self.winId()))

    def _set_at_login(self, on: bool) -> None:
        self._say_problem("")
        if not self._do.start_at_login(on):
            self.at_login.setChecked(not on)
            self._say_problem(f"{SYSTEM} didn't let tandem change that." + pick(
                "", " You can in System Settings, under General, Login Items."))

    # ------------------------------------------------------------------ plumbing

    def _spawn(self, work: Coroutine[Any, Any, object]) -> None:
        async def guarded() -> None:
            try:
                await work
            except Exception:
                log.exception("setup step failed")

        def finished(done: asyncio.Task[None]) -> None:
            self._tasks.discard(done)
            work.close()  # in case the window was closed before it even began

        task = asyncio.ensure_future(guarded())
        self._tasks.add(task)
        task.add_done_callback(finished)

    def _restyle(self, *_: object) -> None:
        pal = theme.palette()
        qp = self.palette()
        qp.setColor(QPalette.ColorRole.Window, pal.paper)
        self.setPalette(qp)
        for text in self.findChildren(Text):
            text.restyle()
        self.mic.restyle()
        field_css = (
            f"QLineEdit {{ background: {theme.mix(pal.paper, pal.text, 0.05).name()};"
            f" color: {pal.text.name()}; border: 1px solid "
            f"{theme.mix(pal.paper, pal.text, 0.16).name()}; border-radius: 8px;"
            f" padding: 0 10px; selection-background-color: "
            f"{theme.mix(pal.paper, pal.ink, 0.35).name()}; selection-color: "
            f"{pal.text.name()}; }}"
            f"QLineEdit:focus {{ border-color: {pal.text_2.name()}; }}")
        for box in (self.key, self.command):
            box.setAttribute(Qt.WidgetAttribute.WA_MacShowFocusRect, False)  # ours is enough
            box.setStyleSheet(field_css)
            box.setFont(theme.font(14))
        self._tint()
        self.update()

    def _tint(self) -> None:
        pal = theme.palette()
        c, t = pal.paper, pal.text_2
        native.tint_title_bar(int(self.winId()), (c.red(), c.green(), c.blue()),
                              (t.red(), t.green(), t.blue()), dark=pal.dark)

    def paintEvent(self, event: QPaintEvent) -> None:
        p = QPainter(self)
        p.fillRect(self.rect(), theme.palette().paper)
        p.end()

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        self._tint()
        if MAC:
            self._look_at_access()
            self._look.start()

    def hideEvent(self, event: QHideEvent) -> None:
        super().hideEvent(event)
        self._look.stop()

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            focus = self.focusWidget()
            if isinstance(focus, (Button, TaskRow)) and focus.isEnabled():
                focus.click()
            elif self.page != TRY:
                self.go_next()
            return
        super().keyPressEvent(event)

    def changeEvent(self, event: QEvent) -> None:
        super().changeEvent(event)
        if (event.type() == QEvent.Type.ActivationChange and self.isActiveWindow()
                and self.page == CLAUDE and self.use_plan.isChecked()
                and self._plan is not None and not self._plan.usable):
            self.check_plan()  # back from signing in, perhaps

    def closeEvent(self, event: QCloseEvent) -> None:
        if not self._is_closed:
            self._is_closed = True
            self._look.stop()
            self.line.stop()
            self._meter.shutdown()
            if self._cancel_login():
                self._login, self._logged_in, self._untold = None, True, True
            if self._claude_ready():
                self._do.mark_done()  # tandem can work as it is: don't ask again
            for task in list(self._tasks):
                task.cancel()
            self.key.clear()
            self.closed.emit()
            if MAC:
                QTimer.singleShot(0, front.give_way)  # once the window has gone
        super().closeEvent(event)
