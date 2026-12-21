"""Escape control characters in text shown on a terminal."""

import re

# Unicode Bidi_Control, C0, DEL and C1.
_CONTROLS = re.compile(
    r"[\x00-\x1f\x7f-\x9f\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069]"
)


def visible_controls(text: str, *, multiline: bool = False) -> str:
    """Render controls visibly and retain line breaks in formatted text."""
    return _CONTROLS.sub(
        lambda m: "\n" if multiline and m[0] == "\n" else ascii(m[0])[1:-1], text
    )
