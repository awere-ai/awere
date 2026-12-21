"""Release schema paths and detection of schema documents in component trees."""

from __future__ import annotations

import os
from collections.abc import Iterable
from pathlib import Path

from awere.base.canonical import parse_json_bytes
from awere.base.limits import EXPORT_STRUCTURAL_LIMIT
from awere.base.tar import TreeFile, source_entries

SCHEMAS_DIRECTORY = "schemas"
VECTORS_DIRECTORY = "vectors"
VECTORS_FORMAT = "awere.schema-vectors"
VECTORS_VERSION = 1

_MARKER = b"awere.schema"
_KEEP = len(_MARKER) - 1


def is_schema_document(data: bytes) -> bool:
    """Whether the document declares the format `awere.schema`."""
    if len(data) > EXPORT_STRUCTURAL_LIMIT:
        return False
    try:
        document = parse_json_bytes(data)
    except ValueError:
        return False
    found = document.get("format") if isinstance(document, dict) else None
    return found == "awere.schema"


def may_be_schema_document(chunks: Iterable[bytes]) -> bool:
    """Whether a file whose bytes come in `chunks` may be a schema document: its first
    non-whitespace byte is `{` and it holds the format marker (also across two
    chunks). It stops reading as soon as it knows, so a large file that is not JSON
    costs one chunk; only a file that passes is worth reading whole."""
    started = False
    tail = b""
    for chunk in chunks:
        if not started:
            stripped = chunk.lstrip()
            if not stripped:
                continue
            if stripped[:1] != b"{":
                return False
            started = True
        window = tail + chunk
        if _MARKER in window:
            return True
        tail = window[-_KEEP:]
    return False


def carried_schema(directory: Path) -> str | None:
    """What makes the component's directory `directory` (a development directory's
    `bundle/`) carry a schema: its `schemas/` directory, or the first file that is a
    schema document, found by its content whatever its name or suffix. Entries whose
    names start with `.` are never packed and not looked at. None when it carries none.

    Component packages hold no schemas (spec S6 6.2 item 7); `awere component pack`,
    `awere install`, planning and `awere component check` refuse one that does. Files
    are streamed: only a file that may be a schema document is read whole.

    Raises:
        BundleError: `source_link_present` for a link or a special file below
            `directory` (the bundle's own walk, which never follows a link).
    """
    if (directory / SCHEMAS_DIRECTORY).exists():
        return f"{SCHEMAS_DIRECTORY}/"
    # The walk of the bundle itself (`source_entries`): through no link, every
    # directory and file opened by descriptor; a link or a special file is refused.
    for entry in sorted(
        source_entries(
            directory,
            lambda path, _: not any(part.startswith(".") for part in path.split("/")),
        ),
        key=lambda item: item.path,
    ):
        source = entry.source
        assert isinstance(source, TreeFile)
        try:
            with source.open() as stream:
                if os.fstat(stream.fileno()).st_size > EXPORT_STRUCTURAL_LIMIT:
                    continue
                if may_be_schema_document(iter(lambda: stream.read(1 << 20), b"")):
                    stream.seek(0)
                    if is_schema_document(stream.read(EXPORT_STRUCTURAL_LIMIT + 1)):
                        return entry.path
        except OSError:
            continue
    return None
