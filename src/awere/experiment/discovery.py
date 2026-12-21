"""Read the markers shared by experiment discovery and shell completion."""

from __future__ import annotations

import os
import stat
from pathlib import Path
from typing import cast

from awere.base.canonical import JsonValue, parse_json_bytes
from awere.base.experiment_layout import AWERE_DIRECTORY
from awere.experiment.layout import entry_mode

EXPERIMENT_FILE = "experiment.json"
EXPERIMENT_FORMAT = "awere.experiment"


def read_descriptor(path: Path, *, follow_link: bool = False) -> object:
    if not stat.S_ISREG(path.stat(follow_symlinks=follow_link).st_mode):
        raise ValueError("the descriptor must be a regular file")
    flags = os.O_RDONLY | os.O_NONBLOCK
    if not follow_link:
        flags |= os.O_NOFOLLOW
    descriptor = os.open(path, flags)
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise ValueError("the descriptor must be a regular file")
        with os.fdopen(descriptor, "rb", closefd=False) as stream:
            return parse_json_bytes(stream.read())
    finally:
        os.close(descriptor)


def root_descriptor(path: Path) -> dict[str, JsonValue] | None:
    """Recognize an AWERE descriptor at an unsupported location for a refusal."""
    if path.name == AWERE_DIRECTORY:
        return None
    try:
        document = read_descriptor(path / EXPERIMENT_FILE, follow_link=True)
    except (OSError, ValueError):
        return None
    if isinstance(document, dict) and document.get("format") == EXPERIMENT_FORMAT:
        return cast(dict[str, JsonValue], document)
    return None


def marker(directory: Path) -> tuple[int | None, dict[str, JsonValue] | None]:
    """The local .awere entry, or a recognized descriptor at the project root."""
    mode = entry_mode(directory / AWERE_DIRECTORY)
    return mode, root_descriptor(directory) if mode is None else None
