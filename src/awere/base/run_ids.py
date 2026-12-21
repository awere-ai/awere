"""The syntax of minted run ids (S7 7.3.2)."""

import re
from datetime import datetime

RUN_ID_PATTERN = re.compile(
    r"(?P<time>[0-9]{8}T[0-9]{6})-(?P<random>[0-9a-hjkmnp-tv-z]{8})"
    r"(?:-(?P<name>[a-z0-9][a-z0-9._-]{0,63}))?"
)


def is_run_id(text: str) -> bool:
    """Whether `text` has the form of a minted run id."""
    match = RUN_ID_PATTERN.fullmatch(text)
    if match is None:
        return False
    try:
        datetime.strptime(match["time"], "%Y%m%dT%H%M%S")
    except ValueError:
        return False
    return True
