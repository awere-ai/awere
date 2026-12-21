"""Unpacking a component for a launch: its bundle and data parts in separate
directories with read-only files, with the digest verified on the way
(spec S5 5.2.1 item 3).

`changed_paths` compares the code directory with what was unpacked.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import stat
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path

from awere.base.digest import PREFIX, stream_digest
from awere.base.filesystem import remove_tree
from awere.package.content import FileInfo, content_digest
from awere.package.inspection import PackageError, component_content
from awere.package.layout import BUNDLE_PART


@dataclass(frozen=True, slots=True)
class CodeFile:
    """A file of an unpacked bundle as it was written."""

    executable: bool
    size: int
    sha256: str


def _walk_error(error: OSError) -> None:
    raise error


def unpack(
    root: Path, target: Path, expected: str, data: Path | None = None
) -> dict[str, CodeFile]:
    """Unpack the bundle of the component `root` (either form) into the new directory
    `target` (files 0444 or 0555, directories writable by the owner), verifying while
    it unpacks that the component has the digest `expected`. With `data`, each data
    part is unpacked into `data/<name>/` with the same permissions. Return what was
    written to `target`, by bundle path; a file added to it, or changed, is found by
    `changed_paths`. `remove_tree` removes both.

    Raises:
        PackageError: `root` is not a component, or its content does not have the
            digest `expected` (`digest_mismatch`, with the digest it has). Nothing is
            left at `target` or `data` then.
        OSError: a file cannot be read or written.
    """
    content = component_content(root, spool_directory=target.parent)
    written: dict[str, CodeFile] = {}

    def write(part: str, member: FileInfo, chunks: Iterator[bytes]) -> Iterator[bytes]:
        if part == BUNDLE_PART:
            base = target
        elif data is not None:
            base = data.joinpath(*part.split("/")[1:])
        else:
            return chunks
        return _written(part, base, member, chunks)

    def _written(
        part: str, base: Path, member: FileInfo, chunks: Iterator[bytes]
    ) -> Iterator[bytes]:
        path = base.joinpath(*member.path.split("/"))
        path.parent.mkdir(parents=True, exist_ok=True)
        hasher = hashlib.sha256()
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "wb") as stream:
            for chunk in chunks:
                stream.write(chunk)
                hasher.update(chunk)
                yield chunk
        path.chmod(0o555 if member.executable else 0o444)
        if part == BUNDLE_PART:
            written[member.path] = CodeFile(
                member.executable, member.size, hasher.hexdigest()
            )

    created: list[Path] = []
    try:
        target.mkdir()
        created.append(target)
        if data is not None:
            data.mkdir()
            created.append(data)
        actual = content_digest(content, write)
        if actual != expected:
            raise PackageError(
                "digest_mismatch",
                f"the package at {root} has the digest {actual}, not {expected}",
            )
    except BaseException:
        for directory in created:
            with contextlib.suppress(OSError):
                remove_tree(directory)
        raise
    return written


def _sha256(path: Path) -> str | None:
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW)
    except OSError:
        return None
    with os.fdopen(descriptor, "rb") as stream:
        return stream_digest(stream)[0].removeprefix(PREFIX)


def changed_paths(target: Path, written: Mapping[str, CodeFile]) -> list[str]:
    """The paths below the code directory `target` that differ from what `unpack`
    wrote: a file changed in its bytes or its executable bit, a file or directory that
    was added, removed or replaced (by a link, for example). Sorted."""
    if target.is_symlink() or not target.is_dir():
        return sorted(written) or ["."]
    directories = {
        "/".join(path.split("/")[:end])
        for path in written
        for end in range(1, path.count("/") + 1)
    }
    changed: set[str] = set()
    seen: set[str] = set()
    for directory, names, files in os.walk(
        target, followlinks=False, onerror=_walk_error
    ):
        base = Path(directory)
        relative = base.relative_to(target).as_posix()
        prefix = "" if relative == "." else relative + "/"
        kept = []
        for name in names:
            path = prefix + name
            if (base / name).is_symlink() or path not in directories:
                changed.add(path)
            else:
                kept.append(name)
        names[:] = kept
        for name in files:
            path = prefix + name
            expected = written.get(path)
            try:
                info = (base / name).lstat()
            except OSError:
                changed.add(path)
                continue
            if expected is None or not stat.S_ISREG(info.st_mode):
                changed.add(path)
                continue
            seen.add(path)
            if (
                bool(info.st_mode & stat.S_IXUSR) != expected.executable
                or info.st_size != expected.size
                or _sha256(base / name) != expected.sha256
            ):
                changed.add(path)
    changed.update(set(written) - seen)
    return sorted(changed)
