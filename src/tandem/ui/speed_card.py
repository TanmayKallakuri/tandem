"""A small window that says how Claude picks its speed. It comes up once, after someone's first
few commands, in the corner where the tray is, and never takes the keyboard."""

from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import (
    QCloseEvent,
    QGuiApplication,
    QPainter,
    QPaintEvent,
    QPalette,
    QShowEvent,
)
from PySide6.QtWidgets import QButtonGroup, QHBoxLayout, QVBoxLayout, QWidget

from tandem.config import SPEED_NAMES
from tandem.host import native
from tandem.names import MAC, pick
from tandem.ui import theme
from tandem.ui.setup_parts import Button, Choice
from tandem.ui.setup_window import Text

WIDTH, PAD, GAP = 420, 22, 16
INNER = WIDTH - 2 * PAD
SPEEDS = {
    "auto": "Claude Haiku does the quick jobs. Harder ones go to Sonnet or Opus.",
    "fastest": "Always Claude Haiku. Good for quick, clear jobs.",
    "default": "Always Claude Sonnet. Slower, and costs more.",
    "careful": "Always Claude Opus. The slowest, and costs the most.",
}


class SpeedCard(QWidget):
    picked = Signal(str)
    closed = Signal()

    def __init__(self, speed: str) -> None:
        super().__init__(None, Qt.WindowType.Tool | Qt.WindowType.WindowStaysOnTopHint
                         | Qt.WindowType.CustomizeWindowHint | Qt.WindowType.WindowTitleHint
                         | Qt.WindowType.WindowCloseButtonHint)
        self.setWindowTitle("tandem")
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WidgetAttribute.WA_MacAlwaysShowToolWindow)
        self.setFixedWidth(WIDTH)
        col = QVBoxLayout(self)
        col.setContentsMargins(PAD, 14, PAD, 18)
        col.setSpacing(0)
        col.addWidget(Text("Claude picks its own speed", 19, bold=True, display=True, width=INNER))
        col.addSpacing(6)
        col.addWidget(Text("On Auto, tandem goes by what you ask. Harder jobs get a stronger "
                           "Claude, which takes longer and costs more.", 14, role="text_2",
                           width=INNER))
        col.addSpacing(14)
        self.group = QButtonGroup(self)
        self.choices: dict[str, Choice] = {}
        for key, name in SPEED_NAMES.items():
            choice = self.choices[key] = Choice(name, SPEEDS[key], INNER)
            choice.setChecked(key == speed)
            choice.clicked.connect(lambda _=False, key=key: self.picked.emit(key))
            self.group.addButton(choice)
            col.addWidget(choice)
            col.addSpacing(8)
        col.addSpacing(6)
        foot = QHBoxLayout()
        foot.setSpacing(12)
        icon = pick("right-click tandem’s icon by the clock",
                    "click tandem’s icon in the menu bar")
        foot.addWidget(Text(f"Change it any time: {icon}, then Speed.", 12, role="text_2",
                            width=INNER - 96))
        foot.addStretch(1)
        self.done = Button("Done", primary=True)
        self.done.clicked.connect(self.close)
        foot.addWidget(self.done)
        col.addLayout(foot)
        app = QGuiApplication.instance()
        if isinstance(app, QGuiApplication):
            app.styleHints().colorSchemeChanged.connect(self._restyle)
        self._restyle()

    def show_speed(self, speed: str) -> None:
        self.choices[speed].setChecked(True)

    def present(self) -> None:
        """Bottom right, just above the taskbar. On a Mac top right, under the menu bar."""
        self.adjustSize()
        screen = QGuiApplication.primaryScreen()
        if screen is not None:
            area, frame = screen.availableGeometry(), 32  # its title bar
            low = max(area.top(), area.bottom() - self.height() - frame - GAP)
            self.move(area.right() - self.width() - GAP, area.top() + GAP if MAC else low)
        self.show()
        native.raise_topmost(int(self.winId()))

    def _restyle(self, *_: object) -> None:
        pal = theme.palette()
        qp = self.palette()
        qp.setColor(QPalette.ColorRole.Window, pal.paper)
        self.setPalette(qp)
        for text in self.findChildren(Text):
            text.restyle()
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
        native.add_ex_style(int(self.winId()), native.WS_EX_TOOLWINDOW)
        if not native.capturable_requested():
            native.exclude_from_capture(int(self.winId()))  # Claude never sees it

    def closeEvent(self, event: QCloseEvent) -> None:
        super().closeEvent(event)
        self.closed.emit()
