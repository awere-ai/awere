"""Reader-local WAL notifications, with timed polling when inotify is unavailable."""

from __future__ import annotations

import ctypes
import os
import select
import struct
import sys
import time
from pathlib import Path
from types import TracebackType

_EVENT = struct.Struct("iIII")
_MODIFY = 0x00000002
_MOVED_TO = 0x00000080
_CREATE = 0x00000100
_DELETE = 0x00000200
_DELETE_SELF = 0x00000400
_MOVE_SELF = 0x00000800
_UNMOUNT = 0x00002000
_OVERFLOW = 0x00004000
_IGNORED = 0x00008000


class WalChanges:
    """Wait for changes of a WAL, including its creation or replacement.

    Watching the directory avoids losing the watch when SQLite removes its WAL.
    Notifications are hints: the caller always reads SQLite again after the timeout.
    """

    def __init__(self, wal: Path | None) -> None:
        self._fd: int | None = None
        self._name = b"" if wal is None else os.fsencode(wal.name)
        if sys.platform != "linux" or wal is None:
            return
        try:
            libc = ctypes.CDLL(None, use_errno=True)
            initialize = libc.inotify_init1
            initialize.argtypes = [ctypes.c_int]
            initialize.restype = ctypes.c_int
            watch = libc.inotify_add_watch
            watch.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32]
            watch.restype = ctypes.c_int
            fd = initialize(os.O_CLOEXEC | os.O_NONBLOCK)
            if fd < 0:
                return
            self._fd = fd
            mask = _MODIFY | _CREATE | _MOVED_TO | _DELETE | _DELETE_SELF | _MOVE_SELF
            if watch(fd, os.fsencode(wal.parent), mask) < 0:
                self.close()
        except (AttributeError, OSError):
            self.close()

    def __enter__(self) -> WalChanges:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()

    def close(self) -> None:
        """Release the reader's notification descriptor."""
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None

    def wait(self, timeout: float) -> bool:
        """Wait at most `timeout` seconds; true means a WAL notification arrived."""
        deadline = time.monotonic() + timeout
        while self._fd is not None:
            try:
                if not select.select(
                    [self._fd], [], [], max(0.0, deadline - time.monotonic())
                )[0]:
                    return False
                changed = False
                while True:
                    try:
                        events = os.read(self._fd, 65536)
                    except BlockingIOError:
                        break
                    if not events:
                        raise OSError("inotify descriptor closed")
                    offset = 0
                    while offset < len(events):
                        _, mask, _, length = _EVENT.unpack_from(events, offset)
                        start = offset + _EVENT.size
                        name = events[start : start + length].rstrip(b"\0")
                        offset = start + length
                        if mask & (_IGNORED | _UNMOUNT | _DELETE_SELF | _MOVE_SELF):
                            raise OSError("inotify watch lost")
                        changed |= name == self._name or bool(mask & _OVERFLOW)
                if changed:
                    return True
            except OSError:
                self.close()
        time.sleep(max(0.0, deadline - time.monotonic()))
        return False
