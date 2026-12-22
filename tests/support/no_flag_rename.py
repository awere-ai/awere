"""A libc whose `renameat2` knows no flags, as on an NFS mount."""

import ctypes
import errno
from typing import Any


class _Rename:
    argtypes: Any = None
    restype: Any = None
    calls = 0

    def __call__(self, *arguments: object) -> int:
        type(self).calls += 1
        ctypes.set_errno(errno.EINVAL)
        return -1


class FlaglessLibc:
    """Stands in for `ctypes.CDLL`."""

    def __init__(self, name: object, use_errno: bool = False) -> None:
        self.renameat2 = _Rename()
