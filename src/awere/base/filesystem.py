"""Remove trees that may contain read-only directories."""

import contextlib
import os
import shutil
import stat
from pathlib import Path


def make_writable(root: Path) -> None:
    """Give the owner full permission on `root` and on every directory below it, each
    before it is listed, so that a read-only tree (an unreadable directory included)
    can be removed. A directory whose permission cannot be changed is left as it is."""
    if root.is_symlink() or not root.is_dir():
        return
    with contextlib.suppress(OSError):
        root.chmod(root.stat().st_mode | stat.S_IRWXU)
    for directory, names, _ in os.walk(root):
        base = Path(directory)
        kept = []
        for name in names:
            child = base / name
            if child.is_symlink():
                continue
            with contextlib.suppress(OSError):
                child.chmod(child.lstat().st_mode | stat.S_IRWXU)
            kept.append(name)
        names[:] = kept


def remove_tree(root: Path) -> None:
    """Remove a directory tree, also a read-only one or one with unreadable
    directories.

    Raises:
        OSError: something below `root` cannot be removed even with the owner's full
            permission.
    """
    if root.is_symlink():
        root.unlink()
        return
    if not root.exists():
        return
    make_writable(root)

    def retry(function: object, path: str, error: BaseException) -> None:
        parent = Path(path).parent
        with contextlib.suppress(OSError):
            parent.chmod(parent.stat().st_mode | stat.S_IRWXU)
        target = Path(path)
        if target.is_dir() and not target.is_symlink():
            make_writable(target)
            shutil.rmtree(target)
        else:
            target.unlink(missing_ok=True)

    shutil.rmtree(root, onexc=retry)
