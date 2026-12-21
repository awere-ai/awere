"""Reading the view files of a run (spec S8 8.2 and 8.3.1).

The files hold line documents that the view store wrote (`awere.attempt.views`). A
reader sees the views of committed executions on the run's history: a run with several
attempts shows an earlier attempt only up to the checkpoint its successor restored
from, and the chain is read from the journal.
"""

from __future__ import annotations

import heapq
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass
from typing import Protocol, cast

from awere.attempt.checkpoints import Checkpoint
from awere.attempt.store import cited_object_from
from awere.base.canonical import JsonValue
from awere.base.viewfiles import ViewFile, complete_lines, stored
from awere.values.common import CitedObjectReference


@dataclass(frozen=True, slots=True)
class ViewItem:
    """One view as stored (S8 8.2): `gap` is the number of views lost before a `sync`
    view; a line with `sync` false and a `gap` above 0 closes a stream that ends in
    a gap, and has no data."""

    attempt: str
    instance: str
    format: str
    version: int
    commit: int
    t: int
    microstep: int
    sequence: int
    sync: bool
    gap: int
    data: JsonValue

    @property
    def closes_gap(self) -> bool:
        return not self.sync and self.gap > 0


class HistoryReading(Protocol):
    def attempts(self) -> list[tuple[str, dict[str, object]]]: ...

    def get_json(self, cited_object: CitedObjectReference) -> JsonValue: ...


def item_of(attempt: str, instance: str, line: bytes) -> ViewItem:
    document = stored(line, f"the views of {instance} in {attempt}")
    position = cast(list[int], document["position"])
    return ViewItem(
        attempt,
        instance,
        cast(str, document["format"]),
        cast(int, document["version"]),
        cast(int, document["commit"]),
        position[0],
        position[1],
        cast(int, document["sequence"]),
        cast(bool, document["sync"]),
        cast(int, document.get("gap", 0)),
        cast(JsonValue, document["data"]),
    )


def chain_of(source: HistoryReading) -> dict[str, int | None]:
    """The attempts whose views make the run's history, from the journal: each with the
    journal sequence its views end at (None: the whole attempt).

    The last attempt is whole. An attempt that restored a checkpoint continues the
    attempt that took it, up to the checkpoint's cut; a derived run starts anew, and
    its source's views are not its own.
    """
    attempts = dict(source.attempts())
    if not attempts:
        return {}
    current = list(attempts)[-1]
    stop: int | None = None
    chain: dict[str, int | None] = {}
    while current not in chain:
        chain[current] = stop
        start = cast(Mapping[str, object], attempts[current].get("start") or {})
        if start.get("kind") in (None, "fresh") or "checkpoint" not in start:
            break
        checkpoint = Checkpoint.from_document(
            source.get_json(cited_object_from(start["checkpoint"]))
        )
        if checkpoint.kind == "derived_start" or checkpoint.attempt_id not in attempts:
            break
        cut = checkpoint.journal.get("sequence")
        stop = cut if type(cut) is int else None
        current = checkpoint.attempt_id
    return chain


def iter_items(
    files: Iterable[ViewFile],
    chain: Mapping[str, int | None],
    *,
    instance: str | None = None,
    format: str | None = None,
) -> Iterator[ViewItem]:
    """Read each attempt's ordinary views in commit order, then its closing gaps."""
    by_attempt: dict[str, list[ViewFile]] = {}
    for file in files:
        if file.attempt in chain and (instance is None or file.instance == instance):
            by_attempt.setdefault(file.attempt, []).append(file)
    for attempt in sorted(by_attempt, key=_attempt_number):
        stop = chain[attempt]
        yield from heapq.merge(
            *(_items(file, stop, format) for file in by_attempt[attempt]),
            key=_view_order,
        )


def _view_order(item: ViewItem) -> tuple[bool, int, int, str]:
    if item.closes_gap:
        return True, 0, 0, item.instance
    return False, item.commit, item.sequence, item.instance


def _attempt_number(attempt: str) -> int:
    tail = attempt.rpartition("-")[2]
    return int(tail) if tail.isdigit() else 0


def _items(file: ViewFile, stop: int | None, format: str | None) -> Iterator[ViewItem]:
    with file.open() as handle:
        for _, line in complete_lines(handle):
            item = item_of(file.attempt, file.instance, line)
            if (stop is None or item.commit <= stop) and (
                format is None or item.format == format
            ):
                yield item


class ViewTail:
    """Reads the views of a run in progress: only the lines that came since the last
    poll, from the files as they are (S8 8.1). A line that is not finished is left
    for the next poll."""

    def __init__(self) -> None:
        self._offsets: dict[tuple[str, str], int] = {}

    def poll(
        self,
        files: Callable[[], Iterable[ViewFile]],
        chain: Mapping[str, int | None],
        *,
        instance: str | None = None,
        format: str | None = None,
    ) -> list[ViewItem]:
        """Read new views in the same order as the finished reader."""
        found = self._next(files(), chain, instance, format)
        if any(item.closes_gap for item in found):
            # The writer queues all ordinary views before any closing gap.
            # A file read earlier in this poll may now have more ordinary views.
            found.extend(self._next(files(), chain, instance, format))
        found.sort(key=lambda item: (_attempt_number(item.attempt), _view_order(item)))
        return found

    def _next(
        self,
        files: Iterable[ViewFile],
        chain: Mapping[str, int | None],
        instance: str | None,
        format: str | None,
    ) -> list[ViewItem]:
        found: list[ViewItem] = []
        for file in files:
            if file.attempt not in chain or (
                instance is not None and file.instance != instance
            ):
                continue
            key = (file.attempt, file.instance)
            offset = self._offsets.get(key, 0)
            stop = chain[file.attempt]
            with file.open() as handle:
                for offset, line in complete_lines(handle, offset):
                    item = item_of(file.attempt, file.instance, line)
                    if (stop is None or item.commit <= stop) and (
                        format is None or item.format == format
                    ):
                        found.append(item)
            self._offsets[key] = offset
        return found
