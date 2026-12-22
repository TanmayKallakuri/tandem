"""Claude's marks on the glass: parsing annotation shapes and drawing them by hand.

Pure Python, no Qt: the overlay turns these point lists into strokes.

Shapes (screen space, physical pixels; every shape may carry an optional ``"note"``):

    {"type": "circle", "center": [x, y], "radius": r}
    {"type": "arrow",  "from": [x, y], "to": [x, y]}        tip lands exactly on "to"
    {"type": "box",    "rect": [x0, y0, x1, y1]}
    {"type": "label",  "at": [x, y], "text": "..."}          tag's top-left corner at "at"

"Hand-drawn" means each stroke is a little irregular, the way a marker on glass is: a
circle that overshoots its start, a shaft with a slight bow, an arrowhead with uneven
barbs. The irregularity is seeded from the shape itself, so a mark never shimmers between
repaints and the same annotation always looks the same.
"""

from __future__ import annotations

import math
import random
import re
import zlib
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace

FPoint = tuple[float, float]
FBox = tuple[float, float, float, float]  # x0, y0, x1, y1

MAX_SHAPES = 64
MAX_TEXT = 140
MAX_NOTE = 160
MAX_ABS_COORD = 200_000.0
MAX_RADIUS = 20_000.0


class ShapeError(ValueError):
    pass


@dataclass(frozen=True)
class Circle:
    center: FPoint
    radius: float
    note: str = ""


@dataclass(frozen=True)
class Arrow:
    start: FPoint
    end: FPoint
    note: str = ""


@dataclass(frozen=True)
class Box:
    rect: FBox  # normalised: x0 <= x1, y0 <= y1
    note: str = ""


@dataclass(frozen=True)
class Label:
    at: FPoint
    text: str
    note: str = ""


Mark = Circle | Arrow | Box | Label


# --------------------------------------------------------------------------- parsing


def _num(value: object, what: str) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ShapeError(f"{what} must be a number")
    f = float(value)
    if not math.isfinite(f) or abs(f) > MAX_ABS_COORD:
        raise ShapeError(f"{what} is out of range")
    return f


def _point(value: object, what: str) -> FPoint:
    if isinstance(value, str | bytes) or not isinstance(value, list | tuple) or len(value) != 2:
        raise ShapeError(f"{what} must be [x, y]")
    return (_num(value[0], f"{what}[0]"), _num(value[1], f"{what}[1]"))


def _text(value: object, what: str, limit: int) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ShapeError(f"{what} must be text")
    text = re.sub(r"\s+", " ", value).strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "\u2026"


def parse_shape(raw: object) -> Mark:
    if not isinstance(raw, Mapping):
        raise ShapeError("shape must be an object")
    kind = raw.get("type")
    note = _text(raw.get("note"), "note", MAX_NOTE)
    if kind == "circle":
        r = _num(raw.get("radius"), "radius")
        if not 0 < r <= MAX_RADIUS:
            raise ShapeError("radius must be positive")
        return Circle(_point(raw.get("center"), "center"), r, note)
    if kind == "arrow":
        a, b = _point(raw.get("from"), "from"), _point(raw.get("to"), "to")
        if math.dist(a, b) < 1:
            raise ShapeError("arrow needs two different points")
        return Arrow(a, b, note)
    if kind == "box":
        rect = raw.get("rect")
        if isinstance(rect, str | bytes) or not isinstance(rect, list | tuple) or len(rect) != 4:
            raise ShapeError("rect must be [x0, y0, x1, y1]")
        x0, y0, x1, y1 = (_num(v, f"rect[{i}]") for i, v in enumerate(rect))
        if x0 == x1 or y0 == y1:
            raise ShapeError("rect has no area")
        return Box((min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1)), note)
    if kind == "label":
        text = _text(raw.get("text"), "text", MAX_TEXT)
        if not text:
            raise ShapeError("label needs text")
        return Label(_point(raw.get("at"), "at"), text, note)
    raise ShapeError(f"unknown shape type {kind!r}")


def parse_shapes(raws: Iterable[object]) -> tuple[list[Mark], list[str]]:
    """Parse what we can; return (marks, one error string per rejected shape)."""
    marks: list[Mark] = []
    errors: list[str] = []
    for i, raw in enumerate(raws):
        if len(marks) >= MAX_SHAPES:
            errors.append(f"shape {i}: more than {MAX_SHAPES} shapes, ignored")
            continue
        try:
            marks.append(parse_shape(raw))
        except ShapeError as exc:
            errors.append(f"shape {i}: {exc}")
    return marks, errors


def seed_of(mark: Mark) -> int:
    return zlib.crc32(repr(mark).encode("utf-8"))


def map_mark(mark: Mark, to_local: Callable[[FPoint], FPoint], scale: float) -> Mark:
    """Re-express ``mark`` in another coordinate space (screen px -> overlay-local)."""
    if isinstance(mark, Circle):
        return replace(mark, center=to_local(mark.center), radius=mark.radius * scale)
    if isinstance(mark, Arrow):
        return replace(mark, start=to_local(mark.start), end=to_local(mark.end))
    if isinstance(mark, Box):
        x0, y0 = to_local((mark.rect[0], mark.rect[1]))
        x1, y1 = to_local((mark.rect[2], mark.rect[3]))
        return replace(mark, rect=(x0, y0, x1, y1))
    return replace(mark, at=to_local(mark.at))


def mark_bounds(mark: Mark) -> FBox:
    if isinstance(mark, Circle):
        (cx, cy), r = mark.center, mark.radius
        return (cx - r, cy - r, cx + r, cy + r)
    if isinstance(mark, Arrow):
        (ax, ay), (bx, by) = mark.start, mark.end
        return (min(ax, bx), min(ay, by), max(ax, bx), max(ay, by))
    if isinstance(mark, Box):
        return mark.rect
    return (mark.at[0], mark.at[1], mark.at[0], mark.at[1])


# --------------------------------------------------------------------------- strokes


def _quad(p0: FPoint, c: FPoint, p1: FPoint, n: int) -> list[FPoint]:
    out = []
    for i in range(n + 1):
        t = i / n
        u = 1 - t
        out.append((u * u * p0[0] + 2 * u * t * c[0] + t * t * p1[0],
                    u * u * p0[1] + 2 * u * t * c[1] + t * t * p1[1]))
    return out


def _bowed(p0: FPoint, p1: FPoint, bow: float, step: float = 5.0) -> list[FPoint]:
    """A line from p0 to p1 that sags ``bow`` px to its left."""
    dx, dy = p1[0] - p0[0], p1[1] - p0[1]
    length = math.hypot(dx, dy) or 1.0
    nx, ny = -dy / length, dx / length
    c = ((p0[0] + p1[0]) / 2 + nx * bow, (p0[1] + p1[1]) / 2 + ny * bow)
    return _quad(p0, c, p1, max(4, int(length / step)))


def circle_path(cx: float, cy: float, r: float, rng: random.Random) -> list[FPoint]:
    """One loop and a bit: starts somewhere random, wobbles gently, drifts outward a
    touch so the overshoot sits beside the start instead of on top of it."""
    start = rng.uniform(0, 2 * math.pi)
    overshoot = rng.uniform(0.30, 0.55)
    squash = rng.uniform(0.93, 1.03)
    tilt = rng.uniform(-0.45, 0.45)
    p1, p2 = rng.uniform(0, 2 * math.pi), rng.uniform(0, 2 * math.pi)
    a1, a2 = rng.uniform(0.02, 0.04), rng.uniform(0.008, 0.02)
    drift = rng.uniform(0.035, 0.07)
    sweep = 2 * math.pi + overshoot
    n = max(28, int(sweep * r / 3.5))
    cos_t, sin_t = math.cos(tilt), math.sin(tilt)
    pts = []
    for i in range(n + 1):
        u = i / n
        t = sweep * u
        rr = r * (1 + a1 * math.sin(2 * t + p1) + a2 * math.sin(3 * t + p2)) * (1 + drift * u)
        x = rr * math.cos(t + start)
        y = rr * math.sin(t + start) * squash
        pts.append((cx + x * cos_t - y * sin_t, cy + x * sin_t + y * cos_t))
    return pts


def arrow_paths(a: FPoint, b: FPoint, rng: random.Random) -> tuple[list[FPoint], list[FPoint]]:
    """(shaft, head). The tip is exactly ``b``; the head is drawn barb-tip-barb in one
    stroke with uneven barbs, the way a hand does it."""
    length = math.dist(a, b)
    if length < 1:
        return [a, b], []
    bow = length * rng.uniform(0.03, 0.075) * rng.choice((-1.0, 1.0))
    shaft = _bowed(a, b, bow, step=4.0)
    tx, ty = b[0] - shaft[-2][0], b[1] - shaft[-2][1]
    tl = math.hypot(tx, ty) or 1.0
    bx, by = -tx / tl, -ty / tl  # pointing back along the shaft
    head = min(max(length * 0.17, 12.0), 24.0)
    ang1, ang2 = math.radians(rng.uniform(23, 29)), math.radians(rng.uniform(30, 38))
    len1, len2 = head * rng.uniform(0.95, 1.08), head * rng.uniform(0.70, 0.86)

    def barb(angle: float, size: float) -> FPoint:
        ca, sa = math.cos(angle), math.sin(angle)
        return (b[0] + (bx * ca - by * sa) * size, b[1] + (bx * sa + by * ca) * size)

    end1, end2 = barb(ang1, len1), barb(-ang2, len2)
    curl = rng.uniform(0.8, 1.8)
    left = _bowed(end1, b, curl, step=2.5)
    right = _bowed(b, end2, curl, step=2.5)
    return shaft, left + right[1:]


def box_path(x0: float, y0: float, x1: float, y1: float, rng: random.Random,
             *, pad: float = 5.0) -> list[FPoint]:
    """One continuous loop around the rect the way a quick marker goes: corners rounded
    off and not quite square, sides with a little sag, and the closing stroke running
    past the start while lifting off the line, so the overlap shows."""
    x0, y0, x1, y1 = x0 - pad, y0 - pad, x1 + pad, y1 + pad
    w, h = x1 - x0, y1 - y0
    jit = min(4.0, max(1.5, min(w, h) * 0.02))

    def j(x: float, y: float) -> FPoint:
        return (x + rng.uniform(-jit, jit), y + rng.uniform(-jit, jit))

    tl, tr, br, bl = j(x0, y0), j(x1, y0), j(x1, y1), j(x0, y1)
    corner = min(10.0, w * 0.12, h * 0.12) * rng.uniform(0.6, 1.15)
    start = (tl[0] + min(w * 0.3, rng.uniform(10, 22)), tl[1] + rng.uniform(-1.5, 1.0))
    end = (start[0] + min(w * 0.35, rng.uniform(16, 30)), start[1] - rng.uniform(2.5, 5.0))

    def toward(c: FPoint, other: FPoint, d: float) -> FPoint:
        dx, dy = other[0] - c[0], other[1] - c[1]
        n = math.hypot(dx, dy) or 1.0
        return (c[0] + dx / n * d, c[1] + dy / n * d)

    def side(p: FPoint, q: FPoint) -> list[FPoint]:
        bow = min(math.dist(p, q) * 0.01, 6.0) * rng.uniform(-1.0, 1.0)
        return _bowed(p, q, bow)

    ring = [tr, br, bl, tl]
    pts: list[FPoint] = [start]
    prev = start
    for i, c in enumerate(ring):
        before = start if i == 0 else ring[i - 1]
        after = ring[i + 1] if i + 1 < len(ring) else end
        arrive, leave = toward(c, before, corner), toward(c, after, corner)
        pts += side(prev, arrive)[1:]
        pts += _quad(arrive, c, leave, 6)[1:]
        prev = leave
    pts += side(prev, end)[1:]
    return pts


def path_length(pts: list[FPoint]) -> float:
    return sum(math.dist(pts[i], pts[i + 1]) for i in range(len(pts) - 1))


def trim(pts: list[FPoint], fraction: float) -> list[FPoint]:
    """The first ``fraction`` of the polyline, by length (for drawing a stroke on)."""
    if fraction >= 1 or len(pts) < 2:
        return list(pts)
    if fraction <= 0:
        return pts[:1]
    target = path_length(pts) * fraction
    out = [pts[0]]
    walked = 0.0
    for i in range(len(pts) - 1):
        seg = math.dist(pts[i], pts[i + 1])
        if walked + seg >= target:
            t = (target - walked) / seg if seg else 0.0
            out.append((pts[i][0] + (pts[i + 1][0] - pts[i][0]) * t,
                        pts[i][1] + (pts[i + 1][1] - pts[i][1]) * t))
            return out
        walked += seg
        out.append(pts[i + 1])
    return out


def strokes_for(mark: Mark) -> list[list[FPoint]]:
    """The strokes of ``mark`` (already in drawing coordinates), in drawing order."""
    rng = random.Random(seed_of(mark))
    if isinstance(mark, Circle):
        return [circle_path(mark.center[0], mark.center[1], mark.radius, rng)]
    if isinstance(mark, Arrow):
        shaft, head = arrow_paths(mark.start, mark.end, rng)
        return [shaft, head] if head else [shaft]
    if isinstance(mark, Box):
        return [box_path(*mark.rect, rng)]
    return []


def tilt_of(mark: Mark) -> float:
    """A tag's slight rotation in degrees, stable per mark."""
    return random.Random(seed_of(mark) ^ 0x5EED).uniform(-1.4, 1.4)


# --------------------------------------------------------------------------- tags


def clamp_box(origin: FPoint, size: FPoint, bounds: FBox, margin: float = 8.0) -> FPoint:
    x = min(max(origin[0], bounds[0] + margin), bounds[2] - margin - size[0])
    y = min(max(origin[1], bounds[1] + margin), bounds[3] - margin - size[1])
    return (max(x, bounds[0]), max(y, bounds[1]))


def tag_origin(mark: Mark, size: FPoint, bounds: FBox, gap: float = 10.0) -> FPoint:
    """Top-left of the paper tag carrying a mark's note (or a label's text), placed
    beside the mark and kept on screen. ``mark``, ``size`` and ``bounds`` share one
    coordinate space."""
    w, h = size
    if isinstance(mark, Label):
        return clamp_box(mark.at, size, bounds)
    if isinstance(mark, Circle):
        (cx, cy), r = mark.center, mark.radius
        k = r * 0.72
        origin = (cx + k + gap * 0.6, cy + k + gap * 0.3)
        if origin[0] + w > bounds[2] - 8:  # no room on the right: go lower-left
            origin = (cx - k - gap * 0.6 - w, origin[1])
        if origin[1] + h > bounds[3] - 8:  # no room below: go above
            origin = (origin[0], cy - k - gap * 0.3 - h)
        return clamp_box(origin, size, bounds)
    if isinstance(mark, Arrow):
        (ax, ay), (bx, by) = mark.start, mark.end
        d = math.hypot(bx - ax, by - ay) or 1.0
        ux, uy = (bx - ax) / d, (by - ay) / d
        reach = gap + abs(ux) * w / 2 + abs(uy) * h / 2
        cx, cy = ax - ux * reach, ay - uy * reach
        return clamp_box((cx - w / 2, cy - h / 2), size, bounds)
    x0, y0, _x1, y1 = mark.rect
    above = y0 - gap - h
    origin = (x0, above) if above >= bounds[1] + 8 else (x0, y1 + gap)
    return clamp_box(origin, size, bounds)
