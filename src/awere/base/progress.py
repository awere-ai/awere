"""Transient progress on the command's diagnostic terminal."""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from threading import Lock
from time import monotonic
from typing import TextIO

from awere.base.terminal import visible_controls

_ERASE = "\r\x1b[2K"
_INTERVAL = 0.25


class _Terminal:
    def __init__(self, stream: TextIO) -> None:
        self.stream = stream
        self.lock = Lock()
        self.current: Progress | None = None
        self.next_draw = 0.0
        self.width = 80
        with suppress(OSError, ValueError):
            self.width = os.get_terminal_size(stream.fileno()).columns or self.width

    def write(self, text: str) -> None:
        # A lost terminal must not interrupt the work or replace its error.
        with suppress(OSError, ValueError):
            self.stream.write(text)
            self.stream.flush()


_terminal: ContextVar[_Terminal | None] = ContextVar("progress_terminal", default=None)


@contextmanager
def terminal_progress(stream: TextIO | None, *, text: bool) -> Iterator[None]:
    """Enable progress just for this invocation and its work."""
    enabled = (
        text
        and stream is not None
        and not stream.closed
        and stream.isatty()
        and not os.environ.get("NO_COLOR")
        and os.environ.get("TERM") != "dumb"
    )
    token = _terminal.set(_Terminal(stream) if enabled and stream is not None else None)
    try:
        yield
    finally:
        _terminal.reset(token)


@contextmanager
def progress_line(label: str = "") -> Iterator[Progress | None]:
    terminal = _terminal.get()
    line = None if terminal is None else Progress(terminal)
    try:
        if line is not None and label:
            line.show(label)
        yield line
    finally:
        if line is not None:
            line.clear()


class Progress:
    def __init__(self, terminal: _Terminal) -> None:
        self._terminal = terminal

    def show(self, text: str, *, count: str = "") -> None:
        terminal = self._terminal
        with terminal.lock:
            now = monotonic()
            if now < terminal.next_draw:
                return
            terminal.current = self
            terminal.next_draw = now + _INTERVAL
            width = max(0, terminal.width - 1)
            count = count[:width]
            terminal.write(
                _ERASE + visible_controls(text)[: width - len(count)] + count
            )

    def clear(self) -> None:
        terminal = self._terminal
        with terminal.lock:
            if terminal.current is self:
                terminal.write(_ERASE)
                terminal.current = None
                terminal.next_draw = 0.0
