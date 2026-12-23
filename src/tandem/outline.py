"""How `inspect` writes a window down for Claude: one line for each thing you can use in it."""

from __future__ import annotations

from collections.abc import Callable

from .contracts import Point, Rect

OUTLINE_MAX_DEPTH = 14
OUTLINE_BUDGET_S = 1.2
OUTLINE_NAME_MAX = 60

INTERACTIVE = frozenset(
    {
        "Button", "SplitButton", "Edit", "ComboBox", "CheckBox", "RadioButton", "Hyperlink",
        "MenuItem", "ListItem", "TabItem", "TreeItem", "Slider", "Spinner", "DataItem",
        "Document",
    }
)


def format_line(
    kind: str, name: str, bounds: Rect, to_frame: Callable[[Point], Point]
) -> str:
    """``Button "Send" @ (cx, cy) size WxH`` with centre and size in frame space."""
    x0, y0, x1, y1 = bounds
    cx, cy = to_frame(((x0 + x1) // 2, (y0 + y1) // 2))
    fx0, fy0 = to_frame((x0, y0))
    fx1, fy1 = to_frame((x1, y1))
    w, h = max(1, abs(fx1 - fx0)), max(1, abs(fy1 - fy0))
    clean = " ".join(name.replace('"', "'").split())
    if len(clean) > OUTLINE_NAME_MAX:
        clean = clean[: OUTLINE_NAME_MAX - 1] + "…"
    label = f'{kind} "{clean}"' if clean else kind
    return f"{label} @ ({cx}, {cy}) size {w}x{h}"


def format_header(title: str, process_name: str) -> str:
    clean = " ".join(title.replace('"', "'").split())
    return f'Window "{clean}" ({process_name or "unknown"})'
