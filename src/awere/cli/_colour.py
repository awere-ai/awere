"""Small ANSI SGR formatter for CLI text."""

from __future__ import annotations

import os
from typing import TextIO

_STATUS = {
    "succeeded": 32,
    "valid": 32,
    "supported": 32,
    "ok": 32,
    "pass": 32,
    "failed": 31,
    "failure": 31,
    "fail": 31,
    "refused": 31,
    "invalid": 31,
    "note:": 33,
    "unsupported": 33,
    "not checked": 33,
    "incomplete": 33,
    "skip": 33,
}


class Colour:
    def __init__(self, enabled: bool = False) -> None:
        self.enabled = enabled

    @classmethod
    def for_stream(cls, stream: TextIO | None, *, text: bool = True) -> Colour:
        return cls(
            text
            and not os.environ.get("NO_COLOR")
            and (
                bool(os.environ.get("FORCE_COLOR"))
                or (stream is not None and not stream.closed and stream.isatty())
            )
        )

    def style(self, text: str, sgr: int) -> str:
        # Relayed output may already carry SGR codes.
        if self.enabled and text and "\x1b[" not in text:
            return f"\x1b[{sgr}m{text}\x1b[0m"
        return text

    def status(self, text: str) -> str:
        if self.enabled and (sgr := _STATUS.get(text.lower())):
            return self.style(text, sgr)
        return text

    def dim(self, text: str) -> str:
        return self.style(text, 2)

    def digest(self, value: str | None) -> str:
        text = str(value)
        return self.dim(text) if text.startswith("sha256:") else text

    def bold(self, text: str) -> str:
        return self.style(text, 1)

    def failure(self, text: str) -> str:
        return self.style(text, 31)


PLAIN = Colour()
