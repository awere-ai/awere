"""The view inventory of a run export (spec S8 8.2, S7A).

The inventory is optional and outside the causal closure: no record names a view, and
an export with `views: null` holds a complete run. A view file is a member, listed by
a segmented manifest of rows `{path, attempt, instance, formats, digest, size, lines}`;
the root content covers the manifest and the manifest covers each member, so a damaged,
missing or extra view file fails the container like any other member. This proves that
the bytes are the exporter's and nothing about the run.
"""

from __future__ import annotations

import hashlib
import zipfile
from collections.abc import Iterator, Mapping
from typing import IO, cast

from awere.base.viewfiles import MAX_LINE, SUFFIX, ViewFile, ViewsUnreadable, stored
from awere.export.container import (
    VIEW_PREFIX,
    VIEW_SEGMENTS,
    read_segments,
    require_integer,
    require_sequence,
    require_text,
    write_segments,
    zip_info,
)
from awere.export.run_export import RunExportError
from awere.export.sealing import Members

_ROW = {"path", "attempt", "instance", "formats", "digest", "size", "lines"}
_COPY = 1 << 20


def member_path(attempt: str, instance: str) -> str:
    """`views/attempt-N/<instance>.jsonl` for an attempt id `RUN:attempt-N`."""
    return f"{VIEW_PREFIX}{attempt.rpartition(':')[2]}/{instance}{SUFFIX}"


def write_views(archive: Members, files: list[ViewFile]) -> dict[str, object] | None:
    """Write the view files as members and their manifest; return the root's
    `views` value, or None when there is no file."""
    rows: list[dict[str, object]] = []
    for file in sorted(files, key=lambda item: (item.attempt, item.instance)):
        path = member_path(file.attempt, file.instance)
        hasher = hashlib.sha256()
        formats: set[str] = set()
        size = lines = 0
        with file.open() as source:
            with archive.open(
                zip_info(RunExportError, path), "w", force_zip64=True
            ) as target:
                # Only complete lines are exported: a run in progress or a crash may
                # leave a last line unfinished.
                for line in source:
                    if not line.endswith(b"\n"):
                        break
                    if len(line) > MAX_LINE:
                        raise RunExportError(f"{path}: a view line is oversized")
                    try:
                        document = stored(line, path)
                    except ViewsUnreadable as error:
                        raise RunExportError(str(error)) from None
                    formats.add(cast(str, document["format"]))
                    target.write(line)
                    hasher.update(line)
                    size += len(line)
                    lines += 1
        rows.append(
            {
                "path": path,
                "attempt": file.attempt,
                "instance": file.instance,
                "formats": sorted(formats),
                "digest": f"sha256:{hasher.hexdigest()}",
                "size": size,
                "lines": lines,
            }
        )
    if not rows:
        return None
    return write_segments(archive, VIEW_SEGMENTS, rows)


def view_rows(
    archive: Members,
    infos: Mapping[str, zipfile.ZipInfo],
    descriptor: object,
    members: set[str] | None = None,
) -> Iterator[dict[str, object]]:
    """The rows of the inventory, each checked against its member's bytes."""
    previous: tuple[str, str] | None = None
    for raw in read_segments(
        archive, infos, descriptor, VIEW_SEGMENTS, "views", members
    ):
        if set(raw) != _ROW:
            raise RunExportError("view row members differ")
        attempt = require_text(raw["attempt"], "view attempt")
        instance = require_text(raw["instance"], "view instance")
        path = require_text(raw["path"], "view path")
        if path != member_path(attempt, instance):
            raise RunExportError("view member path differs from its row")
        key = (attempt, instance)
        if previous is not None and key <= previous:
            raise RunExportError("view rows are not in order")
        previous = key
        formats = require_sequence(raw["formats"], "view formats")
        if formats != sorted(set(cast(list[str], formats))) or not all(
            isinstance(item, str) and item for item in formats
        ):
            raise RunExportError("view formats are not canonical")
        info = infos.get(path)
        if info is None or info.file_size != require_integer(raw["size"], "view size"):
            raise RunExportError("view member is absent or its size differs")
        if members is not None:
            members.add(path)
        yield raw


def _read_line(stream: IO[bytes]) -> bytes:
    """The next line, whole: it is read in chunks up to the newline, within `MAX_LINE`."""
    line = bytearray()
    while True:
        chunk = stream.readline(_COPY)
        line += chunk
        if not chunk or chunk.endswith(b"\n"):
            break
        if len(line) > MAX_LINE:
            raise RunExportError("a view line is oversized")
    if line and not line.endswith(b"\n"):
        raise RunExportError("a view line is truncated")
    if len(line) > MAX_LINE:
        raise RunExportError("a view line is oversized")
    return bytes(line)


def check_view_member(
    archive: Members, info: zipfile.ZipInfo, row: Mapping[str, object]
) -> None:
    """The member's digest, line count and formats agree with its row."""
    hasher = hashlib.sha256()
    lines = 0
    formats: set[str] = set()
    with archive.open(info, "r") as stream:
        while True:
            line = _read_line(stream)
            if not line:
                break
            try:
                document = stored(line, cast(str, row["path"]))
            except ViewsUnreadable as error:
                raise RunExportError(str(error)) from None
            formats.add(cast(str, document["format"]))
            hasher.update(line)
            lines += 1
    if f"sha256:{hasher.hexdigest()}" != row["digest"]:
        raise RunExportError("view member digest differs")
    if lines != require_integer(row["lines"], "view lines"):
        raise RunExportError("view member line count differs")
    if sorted(formats) != row["formats"]:
        raise RunExportError("view member formats differ")


def view_files_of(
    archive: Members, infos: Mapping[str, zipfile.ZipInfo], descriptor: object
) -> list[ViewFile]:
    """The view files a verified export lists, to read."""
    if descriptor is None:
        return []
    return [
        ViewFile(
            cast(str, row["attempt"]),
            cast(str, row["instance"]),
            (lambda info=infos[cast(str, row["path"])]: archive.open(info, "r")),
        )
        for row in view_rows(archive, infos, descriptor)
    ]


__all__ = [
    "check_view_member",
    "member_path",
    "view_files_of",
    "view_rows",
    "write_views",
]
