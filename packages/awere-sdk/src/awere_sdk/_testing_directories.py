"""The Driver's in-memory cut of declared directories (S2 2.3 items 10 and 12, S7 7.11.1).

The component is idle during a Driver capture. Keep names and link text in their
filesystem spelling, including surrogate escapes. Only the captured bytes and
metadata survive the cut, so it can be restored repeatedly into fresh data.
"""

from __future__ import annotations

import os
import shutil
import stat
import warnings
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from awere_sdk._blobs import link_problem
from awere_sdk._errors import AuthorError
from awere_sdk._protocol.filestore import open_regular, signature_of


@dataclass(frozen=True)
class Node:
    mode: int
    content: bytes | str | tuple[tuple[str, Node], ...] | None
    """File bytes, link text, directory entries or None for a FIFO or socket."""


def _root(base: Path, declared: str) -> Path:
    path = base
    for part in declared.lstrip("/").split("/"):
        path /= part
        if path.is_symlink():
            raise AuthorError(f"snapshot directory {declared!r} goes through a link")
        if path.exists() and not path.is_dir():
            raise AuthorError(f"snapshot directory {declared!r} is blocked by a file")
    return path


def capture(
    roots: Mapping[str, Path], credentials: Sequence[str]
) -> dict[str, Node | None]:
    """Capture a missing directory distinctly from an empty one."""
    remaining = 16 << 30
    secrets = [text.encode() for text in credentials if text]

    def clean(data: bytes) -> None:
        if any(secret in data for secret in secrets):
            raise AuthorError("a snapshot directory holds a granted credential")

    def read(path: Path, parts: tuple[str, ...]) -> Node:
        nonlocal remaining, entries, path_bytes
        info = path.lstat()
        mode = info.st_mode
        content: bytes | str | tuple[tuple[str, Node], ...] | None
        if stat.S_ISDIR(mode):
            if len(parts) >= 200:
                raise AuthorError("snapshot directory exceeds 200 levels")
            children = []
            for name in sorted(os.listdir(path)):
                clean(os.fsencode(name))
                entries += 1
                # S7 counts the escaped UTF-8 bytes of each whole relative path.
                relative = "/".join((*parts, name))
                path_bytes += len(os.fsencode(relative)) + 2 * sum(
                    0xDC80 <= ord(char) <= 0xDCFF for char in relative
                )
                if entries > 1_000_000 or path_bytes > 256 << 20:
                    raise AuthorError("snapshot directory exceeds the tree limits")
                children.append((name, read(path / name, (*parts, name))))
            content = tuple(children)
        elif stat.S_ISREG(mode):
            remaining -= info.st_size
            if remaining < 0:
                raise AuthorError("snapshot directories exceed 16 GiB")
            descriptor, opened = open_regular(str(path))
            with os.fdopen(descriptor, "rb") as stream:
                if signature_of(opened) != signature_of(info):
                    raise AuthorError(f"{path} changed during capture")
                content = stream.read(info.st_size + 1)
            if len(content) != info.st_size:
                raise AuthorError(f"{path} changed during capture")
            clean(content)
        elif stat.S_ISLNK(mode):
            content = os.readlink(path)
            clean(os.fsencode(content))
            links["/".join(parts)] = content
        elif stat.S_ISFIFO(mode) or stat.S_ISSOCK(mode):
            content = None
        else:
            raise AuthorError("a snapshot directory contains a device")
        if signature_of(path.lstat()) != signature_of(info):
            raise AuthorError(f"{path} changed during capture")
        return Node(stat.S_IFMT(mode) | (mode & 0o777), content)

    trees: dict[str, Node | None] = {}
    for declared, base in roots.items():
        entries = path_bytes = 0
        links: dict[str, str] = {}
        try:
            path = _root(base, declared)
            if not path.exists():
                trees[declared] = None
                continue
            trees[declared] = read(path, ())
        except OSError as error:
            raise AuthorError(
                f"cannot capture snapshot directory {declared!r}: {error}"
            ) from None
        for link in links:
            if problem := link_problem(links, link):
                raise AuthorError(
                    f"link in snapshot directory {declared!r} leaves it: {problem}"
                )
    return trees


def restore(roots: Mapping[str, Path], trees: Mapping[str, Node | None]) -> None:
    """Replace fresh data under each declaration, setting directory modes last."""

    def write(path: Path, node: Node) -> None:
        content = node.content
        if isinstance(content, tuple):
            path.mkdir(parents=True)
            previous = ""
            for name, child in content:
                if (
                    name <= previous
                    or name in (".", "..")
                    or "/" in name
                    or "\0" in name
                ):
                    raise AuthorError("invalid snapshot directory entry name")
                previous = name
                write(path / name, child)
        elif isinstance(content, bytes):
            with path.open("xb") as stream:
                stream.write(content)
        elif isinstance(content, str):
            path.symlink_to(content)
            return
        elif stat.S_ISSOCK(node.mode):
            warnings.warn(f"snapshot socket {path} was not recreated", stacklevel=2)
            return
        else:
            os.mkfifo(path)
        path.chmod(node.mode & 0o777)

    if roots.keys() != trees.keys():
        raise AuthorError("snapshot directory declarations changed")
    for declared, base in roots.items():
        try:
            path = _root(base, declared)
            if path.exists():
                shutil.rmtree(path)
            tree = trees[declared]
            if tree is not None:
                write(path, tree)
        except OSError as error:
            raise AuthorError(
                f"cannot restore snapshot directory {declared!r}: {error}"
            ) from None
