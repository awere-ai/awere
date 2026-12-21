"""Names and filesystem operations for the experiment directory layout."""

import ctypes
import os
from pathlib import Path

INDEX_FILE = "index.json"
JOURNAL_FILE = "journal.json"
REMOVAL_PREFIX = ".collect-"


def entry_mode(path: Path) -> int | None:
    """The mode of an entry itself, including a dangling link."""
    try:
        return path.lstat().st_mode
    except FileNotFoundError:
        return None


def rename_new(source: Path, target: Path) -> None:
    """Publish by Linux's atomic, no-replace rename."""
    renameat2 = ctypes.CDLL(None, use_errno=True).renameat2
    renameat2.argtypes = (
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_uint,
    )
    renameat2.restype = ctypes.c_int
    at_fdcwd = -100
    rename_noreplace = 1
    if renameat2(
        at_fdcwd, os.fsencode(source), at_fdcwd, os.fsencode(target), rename_noreplace
    ):
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), target)
