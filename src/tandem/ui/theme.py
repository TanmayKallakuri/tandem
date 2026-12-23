"""Colour, type and motion for every tandem surface.

The look: warm paper (or warm charcoal when apps are dark), one warm ink colour
that always means "Claude", and the user's own colour (charcoal on paper, paper on
charcoal) that always means "you". Nothing glows.

Environment overrides, for screenshots and demos:
    TANDEM_UI_THEME=light|dark      force a palette
    TANDEM_UI_REDUCE_MOTION=1       behave as if animations were off
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass
from functools import lru_cache

from PySide6.QtGui import QColor, QFont, QFontDatabase, QGuiApplication

from tandem.host import native
from tandem.names import MAC


def _c(hex_rgb: str, alpha: float = 1.0) -> QColor:
    c = QColor(hex_rgb)
    c.setAlphaF(alpha)
    return c


@dataclass(frozen=True)
class Palette:
    dark: bool
    paper: QColor  # card surface
    paper_raised: QColor  # hover / selected rows on the card
    edge: QColor  # hairline around cards
    text: QColor
    text_2: QColor
    text_3: QColor
    ink: QColor  # Claude
    ink_text: QColor  # text on an ink fill
    you: QColor  # the user
    danger: QColor
    shadow: QColor  # darkest shadow colour; alpha falls off from here
    marker_halo: QColor  # thin edge under ink strokes so they read on dark content


LIGHT = Palette(
    dark=False,
    paper=_c("#FBF8F3"),
    paper_raised=_c("#2B2520", 0.055),
    edge=_c("#3A2A1C", 0.12),
    text=_c("#2B2521"),
    text_2=_c("#6F655D"),
    text_3=_c("#9C9189"),
    ink=_c("#C9512A"),
    ink_text=_c("#FFF9F2"),
    you=_c("#2B2521"),
    danger=_c("#A8341F"),
    shadow=_c("#2A1A0C", 0.30),
    marker_halo=_c("#FFF8EE", 0.55),
)

DARK = Palette(
    dark=True,
    paper=_c("#292522"),
    paper_raised=_c("#FFF4E6", 0.07),
    edge=_c("#FFF1E0", 0.10),
    text=_c("#F2ECE5"),
    text_2=_c("#BCB1A7"),
    text_3=_c("#8C827A"),
    ink=_c("#E06C40"),
    ink_text=_c("#1F1A17"),
    you=_c("#F2ECE5"),
    danger=_c("#E57A62"),
    shadow=_c("#000000", 0.55),
    marker_halo=_c("#1B1714", 0.45),
)

# Marks drawn on the glass are the same in both themes: they sit over arbitrary content.
MARKER_INK = _c("#D4582C")
MARKER_HALO = _c("#FFF6EA", 0.62)


def system_is_dark() -> bool:
    forced = os.environ.get("TANDEM_UI_THEME", "").strip().lower()
    if forced in {"light", "dark"}:
        return forced == "dark"
    app = QGuiApplication.instance()
    if isinstance(app, QGuiApplication):
        from PySide6.QtCore import Qt

        return app.styleHints().colorScheme() == Qt.ColorScheme.Dark
    return False


def palette() -> Palette:
    return DARK if system_is_dark() else LIGHT


# --------------------------------------------------------------------------- type


@lru_cache(maxsize=1)
def _families() -> frozenset[str]:
    return frozenset(QFontDatabase.families())


def font(px: int, *, weight: QFont.Weight = QFont.Weight.Normal, display: bool = False) -> QFont:
    """Segoe UI Variable at a logical pixel size (Text cut below 20 px, Display above). On a
    Mac its system font, which picks the cut by itself."""
    if MAC:
        f = QFontDatabase.systemFont(QFontDatabase.SystemFont.GeneralFont)
    else:
        fams = _families()
        preferred = "Segoe UI Variable Display" if display else "Segoe UI Variable Text"
        family = preferred if preferred in fams else ("Segoe UI" if "Segoe UI" in fams else "")
        f = QFont(family) if family else QFont()
    f.setPixelSize(px)
    f.setWeight(weight)
    f.setHintingPreference(QFont.HintingPreference.PreferNoHinting)
    f.setStyleStrategy(QFont.StyleStrategy.PreferAntialias)
    return f


# --------------------------------------------------------------------------- motion

_motion_cache: tuple[float, bool] = (0.0, True)


def motion_enabled() -> bool:
    """False when the user asked the system for less motion. Re-read at most every 2 s."""
    global _motion_cache
    if os.environ.get("TANDEM_UI_REDUCE_MOTION", "").strip() in {"1", "true", "yes"}:
        return False
    now = time.monotonic()
    if now - _motion_cache[0] > 2.0:
        _motion_cache = (now, native.client_area_animation())
    return _motion_cache[1]


def ease_out_cubic(t: float) -> float:
    t = min(max(t, 0.0), 1.0)
    return 1 - (1 - t) ** 3


def ease_in_out(t: float) -> float:
    t = min(max(t, 0.0), 1.0)
    return 4 * t * t * t if t < 0.5 else 1 - (-2 * t + 2) ** 3 / 2


def lerp(a: float, b: float, t: float) -> float:
    return a + (b - a) * t


def mix(a: QColor, b: QColor, t: float) -> QColor:
    t = min(max(t, 0.0), 1.0)
    return QColor.fromRgbF(
        lerp(a.redF(), b.redF(), t), lerp(a.greenF(), b.greenF(), t),
        lerp(a.blueF(), b.blueF(), t), lerp(a.alphaF(), b.alphaF(), t),
    )


def with_alpha(c: QColor, alpha: float) -> QColor:
    out = QColor(c)
    out.setAlphaF(min(max(alpha, 0.0), 1.0) * c.alphaF())
    return out
