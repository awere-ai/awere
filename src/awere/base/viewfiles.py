"""The view files of a run, as they lie on disk and in a run export (spec S8 8.2, 8.5).

`views/<attempt>/<instance>.jsonl` beside the run's working store holds line documents,
and a run export holds the same bytes as members. The run directory layout and
`awere.run-export` 1 govern the stored envelope; `format` and `version` in each
line belong to the view's author. This module names the files, finds
them and checks a line; the store writes them (`awere.attempt.views`) and the readers
that follow a run's history read them (`awere.attempt.viewreader`).
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import IO, cast

from awere.base.canonical import canonical_bytes, parse_json_bytes

VIEWS_DIRECTORY = "views"
"""Beside the run's working store: `views/<attempt>/<instance>.jsonl`."""
SUFFIX = ".jsonl"
MAX_LINE = 32 << 20
"""The longest stored line: twice the largest frame a host may negotiate (16 MiB), for the
canonical form of its data and the members around it. The store keeps no longer view,
and verification reads no longer line."""


@dataclass(frozen=True, slots=True)
class ViewFile:
    """One view file: the views of one instance in one attempt."""

    attempt: str
    """The attempt's id, `RUN:attempt-N`."""
    instance: str
    open: Callable[[], IO[bytes]]


class ViewsUnreadable(ValueError):
    """A view file holds a line that is no stored view."""


_REQUIRED_MEMBERS = frozenset(
    {"format", "version", "commit", "position", "sequence", "sync", "data"}
)


def directory_files(views: Path, run_id: str) -> list[ViewFile]:
    """The files below `views/`, `views/attempt-N/<instance>.jsonl`, in order."""
    found: list[ViewFile] = []
    if not views.is_dir():
        return found
    for attempt in sorted(views.iterdir(), key=_number):
        if not attempt.is_dir() or not attempt.name.startswith("attempt-"):
            continue
        attempt_id = f"{run_id}:{attempt.name}"
        for path in sorted(attempt.glob("*" + SUFFIX)):
            found.append(
                ViewFile(
                    attempt_id,
                    path.name.removesuffix(SUFFIX),
                    (lambda path=path: path.open("rb")),
                )
            )
    return found


def _number(path: Path) -> tuple[int, str]:
    tail = path.name.rpartition("-")[2]
    return (int(tail) if tail.isdigit() else 0, path.name)


def complete_lines(handle: IO[bytes], offset: int = 0) -> Iterator[tuple[int, bytes]]:
    """The lines of `handle` from `offset` that end in a newline, each with the offset
    after it. A last line without a newline is still being written (or was torn by a
    crash): it is not a line."""
    if offset:
        handle.seek(offset)
    position = offset
    for line in handle:
        if not line.endswith(b"\n"):
            return
        position += len(line)
        yield position, line


def stored(line: bytes, where: str) -> Mapping[str, object]:
    """A stored view line, checked."""
    try:
        document = parse_json_bytes(line[:-1])
    except ValueError as error:
        raise ViewsUnreadable(f"{where}: a line is no JSON ({error})") from None
    if not isinstance(document, dict) or set(document) - {"gap"} != _REQUIRED_MEMBERS:
        raise ViewsUnreadable(f"{where}: a line is no stored view")
    if line[:-1] != canonical_bytes(document):
        raise ViewsUnreadable(f"{where}: a line is not canonical JSON")
    position = document["position"]
    if (
        not isinstance(position, list)
        or len(position) != 2
        or not all(type(item) is int and item >= 0 for item in position)
        or type(document["commit"]) is not int
        or document["commit"] < 0
        or type(document["sequence"]) is not int
        or document["sequence"] < 0
        or type(document["version"]) is not int
        or not isinstance(document["format"], str)
        or type(document["sync"]) is not bool
        or (
            "gap" in document
            and (type(document["gap"]) is not int or document["gap"] <= 0)
        )
    ):
        raise ViewsUnreadable(f"{where}: a line is no stored view")
    if not (document["commit"] and document["sequence"]) and not (
        document["sequence"] == 0
        and document.get("gap", 0) > 0
        and document["data"] is None
        and document["sync"] is False
    ):
        raise ViewsUnreadable(f"{where}: a line has an invalid commit or sequence")
    return cast(Mapping[str, object], document)
