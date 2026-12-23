"""Turn the action list Claude sends into validated ``Action`` objects.

The vocabulary is the computer-use toolset's (``left_click``, ``type``, ``key``, ...)
because that is what Claude is trained on; tandem just lets several of them travel in
one call, so a single look at the screen can be worth several steps.
"""

from __future__ import annotations

import math
import re
from typing import Any, cast

from .contracts import CLICK_NAMES, Action, ActionError, ActionName, Point, ScrollDirection
from .names import pick

MAX_STEPS = 25
MAX_TYPE_CHARS = 5000
MAX_WAIT_S = 30.0
_LINE_BREAK = re.compile("\r\n|[\r\x85\u2028\u2029]")
# Characters that are really keys: Ctrl+C is \x03, which a Mac app also takes for Enter, and Ctrl+O
# (\x0f) runs the line in a terminal. From U+F700 on, a Mac has the arrow and function keys.
_KEY_IN_DISGUISE = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f\uf700-\uf74f]")
MODIFIER_NAMES = frozenset(
    {"shift", "ctrl", "control", "alt", "option", "super", "win", "cmd", "meta", "command"}
)
COMMAND_NAMES = frozenset({"super", "win", "cmd", "meta", "command"})
_SAME_KEY = {"option": "alt", "command": "cmd"}  # names from a Mac that every driver knows
SAVE = pick("ctrl+s", "cmd+s")  # a shortcut to show how they are written
SCROLL_DIRECTIONS = frozenset({"up", "down", "left", "right"})

_ALLOWED_KEYS: dict[str, frozenset[str]] = {
    **{n: frozenset({"coordinate", "text"}) for n in CLICK_NAMES},
    "left_click_drag": frozenset({"start_coordinate", "coordinate", "text"}),
    "mouse_move": frozenset({"coordinate"}),
    "left_mouse_down": frozenset(),
    "left_mouse_up": frozenset(),
    "scroll": frozenset({"coordinate", "scroll_direction", "scroll_amount", "text"}),
    "type": frozenset({"text"}),
    "key": frozenset({"text", "repeat"}),
    "hold_key": frozenset({"text", "duration"}),
    "wait": frozenset({"duration"}),
}
ACTION_NAMES = frozenset(_ALLOWED_KEYS)


def _point(index: int, value: Any, field: str) -> Point:
    if (
        not isinstance(value, (list, tuple))
        or len(value) != 2
        or not all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in value)
        or not all(math.isfinite(v) for v in value)
    ):
        raise ActionError(index, f"{field} must be [x, y] numbers, got {value!r}")
    return (round(value[0]), round(value[1]))


def _modifiers(index: int, value: Any) -> str | None:
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise ActionError(index, f"modifier text must be a string, got {value!r}")
    parts = [p.strip().lower() for p in value.split("+")]
    bad = [p for p in parts if p not in MODIFIER_NAMES]
    if bad:
        raise ActionError(index, f"unknown modifier(s) {bad}; use "
                                + pick("shift, ctrl, alt or super", "shift, ctrl, option or cmd"))
    return "+".join(_SAME_KEY.get(p, p) for p in parts)


def _duration(index: int, value: Any, *, required: bool) -> float | None:
    if value is None:
        if required:
            raise ActionError(index, "duration (seconds) is required")
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ActionError(index, f"duration must be a number of seconds, got {value!r}")
    if not 0 < value <= MAX_WAIT_S:
        raise ActionError(index, f"duration must be in (0, {MAX_WAIT_S:g}] seconds")
    return float(value)


_CLICK_WORDS = {
    "click": "left_click", "left": "left_click", "double": "double_click",
    "triple": "triple_click", "right": "right_click", "middle": "middle_click",
}
_NUM = r"-?\d{1,6}(?:\.\d{1,6})?"  # capped so absurd numbers fail as ActionError
_COORD = rf"({_NUM})\s*[, ]\s*({_NUM})"


def compact_to_dict(index: int, step: str) -> dict[str, Any]:
    try:
        return _compact_to_dict(index, step)
    except ActionError:
        raise
    except (ValueError, OverflowError) as exc:
        raise ActionError(index, f"bad number in step {step!r}") from exc


def _compact_to_dict(index: int, step: str) -> dict[str, Any]:
    """One compact command line -> the equivalent action object.

    click X,Y [mods] | double/triple/right/middle X,Y [mods] | move X,Y |
    drag X1,Y1 X2,Y2 [mods] | scroll up|down|left|right [N] [at X,Y] | type TEXT (literal) |
    key COMBO [xN] | hold COMBO SECONDS | wait SECONDS | down | up
    """

    s = step.strip()
    verb, _, rest = s.partition(" ")
    verb = verb.lower()
    rest = rest.strip()
    if verb == "type":
        if not rest:
            raise ActionError(index, "type needs text: 'type hello'")
        # everything after "type " is literal, trailing spaces included
        return {"action": "type", "text": step.lstrip()[5:]}
    if verb in _CLICK_WORDS:
        m = re.fullmatch(_COORD + r"(?:\s+([a-z+]+))?", rest, re.I)
        if not m:
            raise ActionError(index, f"expected '{verb} X,Y [modifiers]', got {step!r}")
        out: dict[str, Any] = {"action": _CLICK_WORDS[verb],
                               "coordinate": [float(m.group(1)), float(m.group(2))]}
        if m.group(3):
            out["text"] = m.group(3)
        return out
    if verb == "move":
        m = re.fullmatch(_COORD, rest)
        if not m:
            raise ActionError(index, f"expected 'move X,Y', got {step!r}")
        return {"action": "mouse_move", "coordinate": [float(m.group(1)), float(m.group(2))]}
    if verb == "drag":
        m = re.fullmatch(_COORD + r"\s+" + _COORD + r"(?:\s+([a-z+]+))?", rest, re.I)
        if not m:
            raise ActionError(index, f"expected 'drag X1,Y1 X2,Y2', got {step!r}")
        out = {"action": "left_click_drag",
               "start_coordinate": [float(m.group(1)), float(m.group(2))],
               "coordinate": [float(m.group(3)), float(m.group(4))]}
        if m.group(5):
            out["text"] = m.group(5)
        return out
    if verb == "scroll":
        m = re.fullmatch(r"(up|down|left|right)(?:\s+(\d{1,5}))?(?:\s+at\s+" + _COORD + r")?",
                         rest, re.I)
        if not m:
            raise ActionError(index, f"expected 'scroll down 3 at X,Y', got {step!r}")
        out = {"action": "scroll", "scroll_direction": m.group(1).lower(),
               "scroll_amount": int(m.group(2) or 3)}
        if m.group(3):
            out["coordinate"] = [float(m.group(3)), float(m.group(4))]
        return out
    if verb == "key":
        m = re.fullmatch(r"(\S+)(?:\s+x(\d{1,5}))?", rest, re.I)
        if not m:
            raise ActionError(index, f"expected 'key {SAVE} [x3]', got {step!r}")
        out = {"action": "key", "text": m.group(1)}
        if m.group(2):
            out["repeat"] = int(m.group(2))
        return out
    if verb == "hold":
        m = re.fullmatch(r"(\S+)\s+(\d{1,5}(?:\.\d{1,6})?)s?", rest, re.I)
        if not m:
            raise ActionError(index, f"expected 'hold shift 1.5', got {step!r}")
        return {"action": "hold_key", "text": m.group(1), "duration": float(m.group(2))}
    if verb == "wait":
        m = re.fullmatch(r"(\d{1,5}(?:\.\d{1,6})?)s?", rest or "1")
        if not m:
            raise ActionError(index, f"expected 'wait 0.5', got {step!r}")
        return {"action": "wait", "duration": float(m.group(1))}
    if verb in ("down", "up") and not rest:
        return {"action": "left_mouse_down" if verb == "down" else "left_mouse_up"}
    raise ActionError(index, f"unknown step {step!r}; start with click, double, right, move, "
                             "drag, scroll, type, key, hold, wait, down or up")


def parse_action(index: int, raw: Any) -> Action:
    if isinstance(raw, str):
        raw = compact_to_dict(index, raw)
    if not isinstance(raw, dict):
        raise ActionError(index, f"each step must be an object, got {type(raw).__name__}")
    name = raw.get("action", raw.get("name"))
    if not isinstance(name, str) or name not in ACTION_NAMES:
        raise ActionError(index, f"unknown action {name!r}; expected one of {sorted(ACTION_NAMES)}")
    extra = set(raw) - _ALLOWED_KEYS[name] - {"action", "name", "review"}
    if extra:
        raise ActionError(index, f"{name} does not take {sorted(extra)}")

    review = raw.get("review")
    if review is not None and (not isinstance(review, str) or not review.strip()):
        raise ActionError(index, "review must be a short non-empty reason")
    review = review.strip()[:200] if isinstance(review, str) else None

    kw: dict[str, Any] = {"name": cast(ActionName, name), "review": review}
    if "coordinate" in raw:
        kw["coordinate"] = _point(index, raw["coordinate"], "coordinate")

    if name in CLICK_NAMES:
        kw["text"] = _modifiers(index, raw.get("text"))
    elif name == "left_click_drag":
        if "start_coordinate" not in raw or "coordinate" not in raw:
            raise ActionError(index, "left_click_drag needs start_coordinate and coordinate")
        kw["start_coordinate"] = _point(index, raw["start_coordinate"], "start_coordinate")
        kw["text"] = _modifiers(index, raw.get("text"))
    elif name == "mouse_move":
        if "coordinate" not in raw:
            raise ActionError(index, "mouse_move needs coordinate")
    elif name == "scroll":
        direction = raw.get("scroll_direction")
        if direction not in SCROLL_DIRECTIONS:
            raise ActionError(index, "scroll_direction must be up, down, left or right")
        amount = raw.get("scroll_amount", 3)
        if isinstance(amount, bool) or not isinstance(amount, int) or not 1 <= amount <= 50:
            raise ActionError(index, "scroll_amount must be a whole number from 1 to 50")
        kw["scroll_direction"] = cast(ScrollDirection, direction)
        kw["scroll_amount"] = amount
        kw["text"] = _modifiers(index, raw.get("text"))
    elif name == "type":
        text = raw.get("text")
        if not isinstance(text, str) or text == "":
            raise ActionError(index, "type needs non-empty text")
        if len(text) > MAX_TYPE_CHARS:
            raise ActionError(index, f"type text is limited to {MAX_TYPE_CHARS} characters")
        # One spelling of a line break: a pasted lone CR is an Enter to a terminal, and the
        # Guardian must see it as one.
        text = _LINE_BREAK.sub("\n", text)
        if _KEY_IN_DISGUISE.search(text):
            raise ActionError(index, "type is for text; press keys with a key step")
        kw["text"] = text
    elif name in ("key", "hold_key"):
        text = raw.get("text")
        if not isinstance(text, str) or not text.strip():
            raise ActionError(index, f"{name} needs a key like 'Return' or '{SAVE}' in text")
        if not text.strip().isprintable():  # chr(22) would press Ctrl+V under another name
            raise ActionError(index, f"{name}: write keys by name, like "
                                     + pick("'ctrl+v'", "'cmd+v'"))
        kw["text"] = text.strip()
        if name == "key":
            repeat = raw.get("repeat", 1)
            if isinstance(repeat, bool) or not isinstance(repeat, int) or not 1 <= repeat <= 100:
                raise ActionError(index, "repeat must be a whole number from 1 to 100")
            kw["repeat"] = repeat
        else:
            kw["duration"] = _duration(index, raw.get("duration"), required=True)
    elif name == "wait":
        kw["duration"] = _duration(index, raw.get("duration", 1.0), required=True)
    return Action(**kw)


def parse_actions(raw: Any) -> list[Action]:
    if not isinstance(raw, list) or not raw:
        raise ActionError(0, "actions must be a non-empty list")
    if len(raw) > MAX_STEPS:
        raise ActionError(MAX_STEPS, f"at most {MAX_STEPS} steps per call; split the batch")
    return [parse_action(i, item) for i, item in enumerate(raw)]


def pointer_target(action: Action) -> Point | None:
    """The frame-space point an action lands on, if it has one (for a drag, the drop)."""
    return action.coordinate


def uses_keyboard_focus(action: Action) -> bool:
    return action.name in ("type", "key", "hold_key")


ACTIONS_JSON_SCHEMA: dict[str, Any] = {
    "type": "array",
    "minItems": 1,
    "maxItems": MAX_STEPS,
    "items": {"anyOf": [
        {"type": "string", "description": "compact step, e.g. 'click 640,400' or 'type hi'"},
        {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": sorted(ACTION_NAMES)},
            "coordinate": {"type": "array", "items": {"type": "number"}, "minItems": 2,
                           "maxItems": 2},
            "start_coordinate": {"type": "array", "items": {"type": "number"}, "minItems": 2,
                                 "maxItems": 2},
            "text": {"type": "string"},
            "scroll_direction": {"type": "string", "enum": sorted(SCROLL_DIRECTIONS)},
            "scroll_amount": {"type": "integer", "minimum": 1, "maximum": 50},
            "repeat": {"type": "integer", "minimum": 1, "maximum": 100},
            "duration": {"type": "number", "exclusiveMinimum": 0, "maximum": MAX_WAIT_S},
            "review": {"type": "string"},
        },
        "required": ["action"],
        "additionalProperties": False,
        },
    ]},
}
