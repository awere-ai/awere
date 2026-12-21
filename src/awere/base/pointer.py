"""JSON pointers (RFC 6901): the framework's reading and writing of reference tokens.

A pointer is empty (the whole value) or a `/` and then tokens separated by `/`; in a token
`~0` stands for `~` and `~1` for `/`. Two strictness levels:

- `tokens` reads a pointer from input: it refuses one that is neither empty nor begins
  with `/`, and a `~` that is not followed by `0` or `1` (`PointerError`);
- `split` reads a pointer that its writer or an earlier check made, and checks nothing:
  the first character is taken to be the `/`.

Readers that resolve a pointer keep their own walk, because what a missing member means
(an error, `None`, nothing) is theirs. `awere.base.schema`, a deliberate copy, has its
own.
"""

from __future__ import annotations

import re
from typing import Literal

_ESCAPED = re.compile(r"(?:[^~]|~[01])*")
"""A token in which every `~` is followed by `0` or `1` (left to right, so `~~01` is not)."""


class PointerError(ValueError):
    """A pointer that `tokens` refuses: `problem` is `start` (neither empty nor beginning
    with `/`) or `escape` (a `~` not followed by `0` or `1`)."""

    def __init__(self, pointer: str, problem: Literal["start", "escape"]) -> None:
        super().__init__(f"{pointer!r} is not a JSON pointer ({problem})")
        self.problem: Literal["start", "escape"] = problem


def escape(token: str) -> str:
    """The token as it is written in a pointer: `~` is `~0` and `/` is `~1`."""
    return token.replace("~", "~0").replace("/", "~1")


def unescape(raw: str) -> str:
    """A written token as the member name it stands for."""
    return raw.replace("~1", "/").replace("~0", "~")


def well_escaped(raw: str) -> bool:
    """Whether every `~` of a written token is followed by `0` or `1`."""
    return _ESCAPED.fullmatch(raw) is not None


def tokens(pointer: str) -> list[str]:
    """The member names of a pointer from input, checked.

    Raises:
        PointerError: The pointer is neither empty nor begins with `/`, or a token has
            a `~` that is not followed by `0` or `1`.
    """
    if pointer == "":
        return []
    if not pointer.startswith("/"):
        raise PointerError(pointer, "start")
    written = pointer[1:].split("/")
    if not all(map(well_escaped, written)):
        raise PointerError(pointer, "escape")
    return [unescape(raw) for raw in written]


def split(pointer: str) -> list[str]:
    """The member names of a pointer that is known to be well formed; nothing is checked."""
    if pointer == "":
        return []
    return [unescape(raw) for raw in pointer[1:].split("/")]


__all__ = ["PointerError", "escape", "split", "tokens", "unescape", "well_escaped"]
