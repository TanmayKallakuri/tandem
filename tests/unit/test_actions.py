from __future__ import annotations

import pytest

from tandem import actions
from tandem.actions import ACTION_NAMES, ACTIONS_JSON_SCHEMA, parse_action, parse_actions
from tandem.contracts import Action, ActionError


def ok(raw: dict) -> Action:
    return parse_action(0, raw)


def bad(raw, match: str | None = None) -> ActionError:
    with pytest.raises(ActionError, match=match) as ei:
        parse_action(0, raw)
    return ei.value


# ------------------------------------------------------------------ names and fields


@pytest.mark.parametrize(
    "name", ["left_click", "right_click", "middle_click", "double_click", "triple_click"]
)
def test_click_family(name):
    a = ok({"action": name, "coordinate": [10, 20]})
    assert (a.name, a.coordinate, a.text) == (name, (10, 20), None)


@pytest.mark.parametrize(
    "name", ["left_click", "right_click", "middle_click", "double_click", "triple_click"]
)
def test_click_without_coordinate_allowed(name):
    assert ok({"action": name}).coordinate is None


def test_name_key_works_like_action_key():
    assert ok({"name": "left_click", "coordinate": [1, 2]}).name == "left_click"


def test_action_key_wins_over_name():
    assert ok({"action": "wait", "name": "type"}).name == "wait"


def test_drag():
    a = ok({"action": "left_click_drag", "start_coordinate": [1, 2], "coordinate": [3, 4]})
    assert a.start_coordinate == (1, 2) and a.coordinate == (3, 4)


@pytest.mark.parametrize("missing", ["start_coordinate", "coordinate"])
def test_drag_needs_both(missing):
    raw = {"action": "left_click_drag", "start_coordinate": [1, 2], "coordinate": [3, 4]}
    del raw[missing]
    bad(raw, "left_click_drag needs")


def test_mouse_move():
    assert ok({"action": "mouse_move", "coordinate": [5, 6]}).coordinate == (5, 6)


def test_mouse_move_needs_coordinate():
    bad({"action": "mouse_move"}, "needs coordinate")


@pytest.mark.parametrize("name", ["left_mouse_down", "left_mouse_up"])
def test_mouse_buttons(name):
    assert ok({"action": name}).name == name


def test_scroll_defaults_and_fields():
    a = ok({"action": "scroll", "coordinate": [5, 5], "scroll_direction": "down"})
    assert (a.scroll_direction, a.scroll_amount, a.coordinate) == ("down", 3, (5, 5))


def test_scroll_without_coordinate():
    assert ok({"action": "scroll", "scroll_direction": "up"}).coordinate is None


@pytest.mark.parametrize("direction", ["up", "down", "left", "right"])
def test_scroll_directions(direction):
    assert ok({"action": "scroll", "scroll_direction": direction}).scroll_direction == direction


@pytest.mark.parametrize("direction", [None, "", "sideways", "UP", 1])
def test_scroll_bad_direction(direction):
    raw = {"action": "scroll"}
    if direction is not None:
        raw["scroll_direction"] = direction
    bad(raw, "scroll_direction")


@pytest.mark.parametrize("amount", [1, 50])
def test_scroll_amount_bounds_ok(amount):
    a = ok({"action": "scroll", "scroll_direction": "up", "scroll_amount": amount})
    assert a.scroll_amount == amount


@pytest.mark.parametrize("amount", [0, -1, 51, 2.5, 3.0, "3", True, None])
def test_scroll_amount_rejected(amount):
    bad({"action": "scroll", "scroll_direction": "up", "scroll_amount": amount},
        "scroll_amount")


def test_scroll_modifiers():
    a = ok({"action": "scroll", "scroll_direction": "up", "text": "Ctrl"})
    assert a.text == "ctrl"


def test_type():
    a = ok({"action": "type", "text": "héllo\nworld"})
    assert a.text == "héllo\nworld"


def test_type_preserves_whitespace():
    assert ok({"action": "type", "text": "  x  "}).text == "  x  "


@pytest.mark.parametrize("text", [None, "", 5, ["a"]])
def test_type_requires_text(text):
    raw = {"action": "type"}
    if text is not None:
        raw["text"] = text
    bad(raw, "type needs non-empty text")


def test_type_max_chars():
    assert len(ok({"action": "type", "text": "a" * 5000}).text) == 5000
    bad({"action": "type", "text": "a" * 5001}, "5000")


def test_key_basic_and_repeat_default():
    a = ok({"action": "key", "text": "  ctrl+s "})
    assert (a.text, a.repeat) == ("ctrl+s", 1)


@pytest.mark.parametrize("repeat", [1, 100])
def test_key_repeat_ok(repeat):
    assert ok({"action": "key", "text": "Tab", "repeat": repeat}).repeat == repeat


@pytest.mark.parametrize("repeat", [0, -1, 101, 1.5, "2", True, None])
def test_key_repeat_rejected(repeat):
    bad({"action": "key", "text": "Tab", "repeat": repeat}, "repeat")


@pytest.mark.parametrize("name", ["key", "hold_key"])
@pytest.mark.parametrize("text", [None, "", "   ", 3])
def test_key_text_required(name, text):
    raw: dict = {"action": name}
    if name == "hold_key":
        raw["duration"] = 1
    if text is not None:
        raw["text"] = text
    bad(raw, "needs a key")


def test_hold_key():
    a = ok({"action": "hold_key", "text": "shift", "duration": 2})
    assert (a.text, a.duration) == ("shift", 2.0)
    assert isinstance(a.duration, float)


def test_hold_key_duration_required():
    bad({"action": "hold_key", "text": "shift"}, "duration")


def test_hold_key_has_no_repeat():
    bad({"action": "hold_key", "text": "a", "duration": 1, "repeat": 2}, "does not take")


@pytest.mark.parametrize("name", ["hold_key", "wait"])
@pytest.mark.parametrize("duration", [0, -1, 30.01, 31, float("nan"), float("inf"), "2", True])
def test_duration_rejected(name, duration):
    raw = {"action": name, "duration": duration}
    if name == "hold_key":
        raw["text"] = "a"
    bad(raw, "duration")


@pytest.mark.parametrize("name", ["hold_key", "wait"])
@pytest.mark.parametrize("duration", [0.01, 30, 30.0])
def test_duration_ok(name, duration):
    raw = {"action": name, "duration": duration}
    if name == "hold_key":
        raw["text"] = "a"
    assert ok(raw).duration == duration


def test_wait_default_one_second():
    assert ok({"action": "wait"}).duration == 1.0


def test_wait_explicit_none_duration_falls_back_to_default_or_errors():
    # An explicit null is not a number; it must not silently produce a None duration.
    try:
        a = ok({"action": "wait", "duration": None})
    except ActionError:
        return
    assert a.duration is not None


# ------------------------------------------------------------------ unknown / extra


@pytest.mark.parametrize("raw", [{}, {"action": "teleport"}, {"action": None}, {"name": 5},
                                 {"action": 3.5}])
def test_unknown_action(raw):
    bad(raw, "unknown action")


@pytest.mark.parametrize("name", [["left_click"], {"a": 1}])
def test_unhashable_action_name_is_action_error(name):
    bad({"action": name}, "unknown action")


@pytest.mark.parametrize("raw", [5, None, [1], ("a",)])
def test_non_object_step(raw):
    bad(raw, "must be an object")


def test_unknown_compact_step_names_the_verbs():
    bad("left_click", "unknown step")


@pytest.mark.parametrize("raw,expect", [
    ("click 640,400", {"name": "left_click", "coordinate": (640, 400)}),
    ("double 10, 20 ctrl", {"name": "double_click", "coordinate": (10, 20), "text": "ctrl"}),
    ("right 5 6", {"name": "right_click", "coordinate": (5, 6)}),
    ("move 1,2", {"name": "mouse_move", "coordinate": (1, 2)}),
    ("drag 1,2 300,400", {"name": "left_click_drag", "start_coordinate": (1, 2),
                          "coordinate": (300, 400)}),
    ("scroll down 3 at 640,400", {"name": "scroll", "scroll_direction": "down",
                                  "scroll_amount": 3, "coordinate": (640, 400)}),
    ("scroll up", {"name": "scroll", "scroll_direction": "up", "scroll_amount": 3}),
    ("type Hello, world", {"name": "type", "text": "Hello, world"}),
    ("type a\\nb\\tc\\\\d", {"name": "type", "text": "a\\nb\\tc\\\\d"}),  # literal
    ("type   spaced  ", {"name": "type", "text": "  spaced  "}),
    ("key ctrl+s x3", {"name": "key", "text": "ctrl+s", "repeat": 3}),
    ("hold shift 1.5", {"name": "hold_key", "text": "shift", "duration": 1.5}),
    ("wait 0.5", {"name": "wait", "duration": 0.5}),
    ("down", {"name": "left_mouse_down"}),
    ("up", {"name": "left_mouse_up"}),
])
def test_compact_steps(raw, expect):
    a = parse_actions([raw])[0]
    for k, v in expect.items():
        assert getattr(a, k) == v, (raw, k, getattr(a, k))


@pytest.mark.parametrize("raw", ["click", "click here", "drag 1,2", "scroll sideways",
                                 "wait soon", "type", "key", "hold shift", "down 3",
                                 "scroll down 10 20", "scroll down 3 640,400",
                                 "click 99999999999999999999,5", "click 1,2e5",
                                 "scroll down 99999999999", "key a x99999999999999",
                                 "hold shift 99999999999999", "wait 1" + "0" * 400,
                                 "drag 1,2 3," + "9" * 50])
def test_bad_compact_steps(raw):
    with pytest.raises(ActionError):
        parse_actions([raw])


EXTRAS = {
    "left_click": "scroll_amount",
    "right_click": "repeat",
    "double_click": "duration",
    "left_click_drag": "scroll_direction",
    "mouse_move": "text",
    "left_mouse_down": "coordinate",
    "left_mouse_up": "text",
    "scroll": "repeat",
    "type": "coordinate",
    "key": "duration",
    "hold_key": "coordinate",
    "wait": "text",
}


@pytest.mark.parametrize(("name", "field"), list(EXTRAS.items()))
def test_unsupported_field_rejected(name, field):
    raw = {"action": name, field: [1, 2] if "coord" in field else "x"}
    # supply the required parts so only the extra field can be the problem
    raw.update({
        "left_click_drag": {"start_coordinate": [1, 1], "coordinate": [2, 2]},
        "mouse_move": {"coordinate": [1, 1]},
        "scroll": {"scroll_direction": "up"},
        "type": {"text": "a"},
        "key": {"text": "a"},
        "hold_key": {"text": "a", "duration": 1},
    }.get(name, {}) | {field: raw[field]})
    bad(raw, "does not take")


def test_unknown_field_rejected():
    bad({"action": "left_click", "coordinate": [1, 1], "bogus": 1}, "bogus")


def test_start_coordinate_rejected_on_click():
    bad({"action": "left_click", "coordinate": [1, 1], "start_coordinate": [0, 0]},
        "does not take")


def test_review_allowed_on_every_action():
    base = {
        "left_click_drag": {"start_coordinate": [0, 0], "coordinate": [1, 1]},
        "mouse_move": {"coordinate": [1, 1]},
        "scroll": {"scroll_direction": "up"},
        "type": {"text": "a"},
        "key": {"text": "a"},
        "hold_key": {"text": "a", "duration": 1},
    }
    for name in ACTION_NAMES:
        raw = {"action": name, "review": "why", **base.get(name, {})}
        assert parse_action(0, raw).review == "why"


# ------------------------------------------------------------------ coordinates


@pytest.mark.parametrize("value", [[1.4, 2.6], (3, 4), [0, 0], [-5, -7]])
def test_coordinate_accepts_and_rounds(value):
    a = ok({"action": "left_click", "coordinate": value})
    assert a.coordinate == (round(value[0]), round(value[1]))
    assert all(isinstance(v, int) for v in a.coordinate)


def test_coordinate_float_rounding():
    assert ok({"action": "mouse_move", "coordinate": [10.5, 11.5]}).coordinate == (10, 12)


@pytest.mark.parametrize(
    "value",
    [
        None, "1,2", [1], [1, 2, 3], [], [True, False], [1, True], ["1", "2"], [1, None],
        [float("nan"), 1], [1, float("inf")], [float("-inf"), 1], {"x": 1, "y": 2}, 5,
        [[1], [2]],
    ],
)
def test_coordinate_rejected(value):
    bad({"action": "left_click", "coordinate": value}, "coordinate must be")


def test_start_coordinate_validated():
    bad({"action": "left_click_drag", "start_coordinate": [1, "a"], "coordinate": [1, 1]},
        "start_coordinate")


# ------------------------------------------------------------------ modifiers


@pytest.mark.parametrize("text", ["shift", "ctrl", "alt", "super"])
def test_modifier_single(text):
    assert ok({"action": "left_click", "text": text}).text == text


def test_modifier_normalized():
    assert ok({"action": "left_click", "text": "Ctrl+SHIFT"}).text == "ctrl+shift"
    assert ok({"action": "left_click", "text": " ctrl + alt "}).text == "ctrl+alt"


@pytest.mark.parametrize("text", [None, ""])
def test_modifier_empty_is_none(text):
    assert ok({"action": "double_click", "text": text}).text is None


@pytest.mark.parametrize("text", ["hyper", "ctrl+x", "ctrl+", "+", "shift,ctrl", " ", "ctrl++alt"])
def test_modifier_invalid(text):
    bad({"action": "left_click", "text": text}, "modifier")


@pytest.mark.parametrize("text", [5, ["ctrl"], True])
def test_modifier_non_string(text):
    bad({"action": "left_click", "text": text}, "string")


def test_modifier_on_drag():
    a = ok({"action": "left_click_drag", "start_coordinate": [1, 1], "coordinate": [2, 2],
            "text": "Shift"})
    assert a.text == "shift"


def test_modifier_synonyms_accepted_and_lowercased():
    # control/win/cmd/meta/command are in MODIFIER_NAMES
    assert ok({"action": "left_click", "text": "Control+Win"}).text == "control+win"


# ------------------------------------------------------------------ review


def test_review_trimmed_and_capped():
    assert ok({"action": "wait", "review": "  hi  "}).review == "hi"
    assert len(ok({"action": "wait", "review": "x" * 500}).review) == 200


def test_review_default_none():
    assert ok({"action": "wait"}).review is None


@pytest.mark.parametrize("review", ["", "   ", 5, ["a"], True])
def test_review_invalid(review):
    bad({"action": "wait", "review": review}, "review must be")


def test_review_cap_applies_after_strip():
    r = ok({"action": "wait", "review": "   " + "y" * 250}).review
    assert r == "y" * 200


# ------------------------------------------------------------------ lists


def test_parse_actions_ok():
    out = parse_actions([{"action": "wait"}, {"action": "type", "text": "x"}])
    assert [a.name for a in out] == ["wait", "type"]


@pytest.mark.parametrize("raw", [None, [], {}, "x", ({"action": "wait"},)])
def test_parse_actions_needs_nonempty_list(raw):
    with pytest.raises(ActionError, match="non-empty list"):
        parse_actions(raw)


def test_parse_actions_max_steps():
    assert len(parse_actions([{"action": "wait"}] * 25)) == 25
    with pytest.raises(ActionError, match="at most 25"):
        parse_actions([{"action": "wait"}] * 26)


def test_error_index_points_at_offending_step():
    raw = [{"action": "wait"}, {"action": "wait"}, {"action": "nope"}, {"action": "wait"}]
    with pytest.raises(ActionError) as ei:
        parse_actions(raw)
    assert ei.value.index == 2
    assert str(ei.value).startswith("step 2:")


def test_error_index_first_error_wins():
    raw = [{"action": "wait"}, {"action": "type"}, {"action": "nope"}]
    with pytest.raises(ActionError) as ei:
        parse_actions(raw)
    assert ei.value.index == 1


def test_parse_action_uses_given_index():
    with pytest.raises(ActionError) as ei:
        parse_action(7, {"action": "nope"})
    assert ei.value.index == 7


def test_action_error_is_value_error():
    assert issubclass(ActionError, ValueError)


# ------------------------------------------------------------------ helpers / schema


def test_pointer_target_and_keyboard_focus():
    drag = ok({"action": "left_click_drag", "start_coordinate": [1, 1], "coordinate": [9, 9]})
    assert actions.pointer_target(drag) == (9, 9)
    assert actions.pointer_target(ok({"action": "wait"})) is None
    assert actions.uses_keyboard_focus(ok({"action": "type", "text": "a"}))
    assert actions.uses_keyboard_focus(ok({"action": "key", "text": "a"}))
    assert actions.uses_keyboard_focus(ok({"action": "hold_key", "text": "a", "duration": 1}))
    assert not actions.uses_keyboard_focus(ok({"action": "left_click"}))


def test_schema_enum_matches_action_names():
    enum = ACTIONS_JSON_SCHEMA["items"]["anyOf"][1]["properties"]["action"]["enum"]
    assert set(enum) == set(ACTION_NAMES)
    assert len(enum) == len(set(enum))


def test_action_names_are_the_contract_literals():
    from typing import get_args

    from tandem.contracts import ActionName

    assert set(get_args(ActionName)) == set(ACTION_NAMES)


def test_schema_bounds_match_parser():
    s = ACTIONS_JSON_SCHEMA
    assert s["maxItems"] == actions.MAX_STEPS == 25
    props = s["items"]["anyOf"][1]["properties"]
    assert props["scroll_amount"]["maximum"] == 50
    assert props["repeat"]["maximum"] == 100
    assert props["duration"]["maximum"] == 30.0
    assert s["items"]["anyOf"][1]["additionalProperties"] is False


def test_schema_properties_cover_every_allowed_key():
    props = set(ACTIONS_JSON_SCHEMA["items"]["anyOf"][1]["properties"])
    allowed = set().union(*actions._ALLOWED_KEYS.values()) | {"action", "review"}
    assert allowed <= props


def test_compact_type_is_fully_literal_and_object_form_has_newlines():
    assert parse_actions(["type a\\nb"])[0].text == "a\\nb"  # backslash-n stays two chars
    assert parse_actions([{"action": "type", "text": "l1\nl2"}])[0].text == "l1\nl2"


def test_compact_scroll_needs_at_for_coordinates():
    a = parse_actions(["scroll down 3 at 640,400"])[0]
    assert (a.scroll_amount, a.coordinate) == (3, (640, 400))
    a = parse_actions(["scroll up at 5,6"])[0]
    assert (a.scroll_amount, a.coordinate) == (3, (5, 6))
    with pytest.raises(ActionError):
        parse_actions(["scroll down 10 20"])


@pytest.mark.parametrize("raw", ["a\rb", "a\r\nb", "a\nb"])
def test_every_line_break_in_typed_text_is_one_newline(raw):
    """A pasted lone CR is an Enter to a terminal: nothing downstream may overlook it."""
    assert parse_actions([{"action": "type", "text": raw}])[0].text == "a\nb"


def test_a_control_character_is_not_a_key_name():
    """chr(22) presses Ctrl+V, but no rule would recognise it."""
    with pytest.raises(ActionError, match="by name"):
        parse_actions([{"action": "key", "text": "\x16"}])


@pytest.mark.parametrize("disguised", ["\x03", "ls\x0f", "a\x1b", "\x08", "\x7f", "\x0b", "\uf700"])
def test_text_with_a_key_hidden_in_it_is_refused(disguised):
    """A Mac app takes \x03 for Enter, a terminal runs the line at \x0f."""
    with pytest.raises(ActionError, match="press keys with a key step"):
        parse_action(0, {"action": "type", "text": disguised})


@pytest.mark.parametrize("end", ["\n", "\r", "\r\n", "\x85", "\u2028", "\u2029"])
def test_every_line_break_is_the_one_the_guardian_knows(end):
    assert parse_action(0, {"action": "type", "text": f"a{end}b\tc"}).text == "a\nb\tc"
