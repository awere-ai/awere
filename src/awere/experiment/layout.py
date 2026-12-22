"""Names and filesystem operations for the experiment directory layout."""

import ctypes
import errno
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
        if error in (errno.EINVAL, errno.ENOSYS):
            _rename_new_plain(source, target)
            return
        raise OSError(error, os.strerror(error), target)


def _rename_new_plain(source: Path, target: Path) -> None:
    """The same for a filesystem without the no-replace flag, such as NFS.

    The experiment lock keeps other writers out between the check and the rename. A new
    `.awere` has no lock yet, but a rename never replaces a directory that holds anything.
    """
    if entry_mode(target) is not None:
        raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), target)
    try:
        source.rename(target)
    except OSError as error:
        if error.errno in (errno.ENOTEMPTY, errno.ENOTDIR, errno.EISDIR):
            raise FileExistsError(
                errno.EEXIST, os.strerror(errno.EEXIST), target
            ) from None
        raise
