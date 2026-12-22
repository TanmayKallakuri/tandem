"""Drawing helpers shared by the pill and the composer."""

from __future__ import annotations

import math

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QPainter, QPen

from tandem.ui import ink, theme


def soft_shadow(p: QPainter, rect: QRectF, radius: float, pal: theme.Palette) -> None:
    """A soft shadow that reads as real: a wide faint ambient layer below the card plus a
    tight contact layer, each built from stacked rounded rects whose alpha falls off
    quadratically. Cheap enough to redraw every frame while the card changes shape."""
    p.save()
    p.setPen(Qt.PenStyle.NoPen)
    for blur, dy, strength, steps in ((18.0, 7.0, 0.55, 12), (3.0, 1.0, 0.35, 3)):
        for i in range(steps):
            s = blur * (i + 1) / steps
            a = strength * (1 - i / steps) ** 2 / steps * 2.2
            p.setBrush(theme.with_alpha(pal.shadow, a))
            r = rect.adjusted(-s * 0.5, -s * 0.35 + dy, s * 0.5, s * 0.5 + dy)
            p.drawRoundedRect(r, radius + s * 0.5, radius + s * 0.5)
    p.restore()


def dot(p: QPainter, c: QPointF, r: float, color: QColor, fill: float) -> None:
    """One rider of the tandem mark: an outline, filled by ``fill`` (0..1)."""
    fill = min(max(fill, 0.0), 1.0)
    p.setBrush(Qt.BrushStyle.NoBrush)
    p.setPen(QPen(color, 1.5))
    p.drawEllipse(c, r - 0.75, r - 0.75)
    if fill > 0:
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(theme.with_alpha(color, fill))
        p.drawEllipse(c, r, r)


def tandem_mark(p: QPainter, cx: float, cy: float, *, claude: float, you: float,
                claude_color: QColor, you_color: QColor, link: QColor,
                claude_r: float = 4.6) -> None:
    """Two riders on one frame. The filled one holds the controls."""
    p.setPen(QPen(link, 1.4))
    p.drawLine(QPointF(cx - 1.5, cy), QPointF(cx + 1.5, cy))
    dot(p, QPointF(cx - 7, cy), claude_r, claude_color, claude)
    dot(p, QPointF(cx + 7, cy), 4.6, you_color, you)


def capsule_outline(rect: QRectF, fraction: float, step: float = 2.0) -> list[QPointF]:
    """Points along a capsule's outline from top-centre clockwise, keeping the last
    ``fraction`` of it, so a countdown ring empties clockwise and its remaining arc
    always ends at twelve o'clock."""
    r = rect.height() / 2
    top, bottom = rect.top(), rect.bottom()
    lcx, rcx, cy = rect.left() + r, rect.right() - r, rect.center().y()
    mid = rect.center().x()
    pts: list[tuple[float, float]] = []

    def line(x0: float, y0: float, x1: float, y1: float) -> None:
        n = max(1, int(math.hypot(x1 - x0, y1 - y0) / step))
        pts.extend((x0 + (x1 - x0) * i / n, y0 + (y1 - y0) * i / n) for i in range(n))

    def arc(cx: float, a0: float, a1: float) -> None:
        n = max(4, int(abs(a1 - a0) * r / step))
        pts.extend((cx + r * math.cos(a0 + (a1 - a0) * i / n),
                    cy + r * math.sin(a0 + (a1 - a0) * i / n)) for i in range(n))

    line(mid, top, rcx, top)
    arc(rcx, -math.pi / 2, math.pi / 2)
    line(rcx, bottom, lcx, bottom)
    arc(lcx, math.pi / 2, 3 * math.pi / 2)
    line(lcx, top, mid, top)
    pts.append((mid, top))
    if fraction <= 0:
        return []
    kept = pts if fraction >= 1 else list(reversed(ink.trim(list(reversed(pts)), fraction)))
    return [QPointF(x, y) for x, y in kept]
