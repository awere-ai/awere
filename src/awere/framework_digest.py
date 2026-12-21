"""The digest of the AWERE code a process runs (spec S7 7.3.2).

A run record and each `run.attempt_started` record carry `framework_digest` beside the
version, to identify the framework code that ran. The digest frames the files of
the installed package `awere` as the package digest frames a bundle's files
(`awere.base.tar`): the SHA-256 over its regular files, sorted by path (`awere/...`),
each framed with its path, its executable bit and its bytes. Byte-code caches
(`__pycache__`, `.pyc`, `.pyo`) are left out, since running the package writes them.

The digest covers the framework package and excludes the interpreter and
dependencies. The reference caches it once per process (notes/ARCHITECTURE.md §9).
"""

from __future__ import annotations

import hashlib
import os
import stat
from functools import cache
from pathlib import Path

IGNORED_DIRECTORIES = frozenset({"__pycache__"})
IGNORED_SUFFIXES = (".pyc", ".pyo")
"""What the framework digest leaves out. A component package digest leaves out
nothing (`awere.base.tar`): this is AWERE's own Python implementation."""


def package_roots() -> tuple[Path]:
    """The directory of the installed `awere` package."""
    return (Path(__file__).resolve().parent,)


def digest_of(*roots: Path) -> str:
    """`sha256:` and the hex digest of the package files below `roots`.

    Each file is named by its path relative to the parent of its root (so a root
    `.../awere` contributes `awere/...`). Unlike a component package, an installed
    package may hold links (some distributions link files into place), so links to regular
    files and directories are followed; anything else that is not a regular file is
    skipped.

    Raises:
        LinkCycle: A directory link leads back to a directory that holds it.
    """
    files: list[tuple[str, Path]] = []
    for root in roots:
        _walk(root, root.parent, set(), files)
    digest = hashlib.sha256()
    for relative, path in sorted(files):
        name = relative.encode("utf-8")
        data = path.read_bytes()
        digest.update(len(name).to_bytes(8, "big"))
        digest.update(name)
        digest.update(b"\x01" if path.stat().st_mode & stat.S_IXUSR else b"\x00")
        digest.update(len(data).to_bytes(8, "big"))
        digest.update(data)
    return f"sha256:{digest.hexdigest()}"


class LinkCycle(ValueError):
    """A directory link inside a package leads back to a directory that holds it."""


def _walk(
    directory: Path, base: Path, holding: set[str], files: list[tuple[str, Path]]
) -> None:
    """Collect the regular files below `directory`, following links. `holding` is the
    real paths of the directories on the way here: a link back to one of them is a
    cycle, which is refused instead of walked without end."""
    real = os.path.realpath(directory)
    if real in holding:
        raise LinkCycle(
            f"{directory} links back to {real}, a directory that holds it; the framework "
            "digest cannot cover a package with a link cycle (reinstall the package)"
        )
    holding.add(real)
    try:
        with os.scandir(directory) as scanning:
            children = sorted(scanning, key=lambda child: child.name)
        for child in children:
            path = Path(child.path)
            if child.is_dir():  # follows a link
                if child.name not in IGNORED_DIRECTORIES:
                    _walk(path, base, holding, files)
            # Follows a link too; a link to nothing is no regular file.
            elif not child.name.endswith(IGNORED_SUFFIXES) and child.is_file():
                files.append((path.relative_to(base).as_posix(), path))
    finally:
        holding.discard(real)


@cache
def framework_digest() -> str:
    """The digest of this process's `awere` package files (computed once)."""
    return digest_of(*package_roots())
