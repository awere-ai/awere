"""The trajectory of a run read as a stream, in memory that does not grow with it (S4 4.19).

`run_trajectory` (`awere.attempt.history`) folds the journals and holds every record of
the trajectory, about 2.6 KB per journal record. `stream_trajectory` folds them the
same way (every checkpoint and consequence is verified) but takes the records of one
part of the trajectory out of the fold as it goes, sorts them in chunks that it
spills to temporary files and merges the chunks lazily, so that it yields exactly the
items of that part of `run_trajectory`, in the same order, while holding one chunk
and one record per chunk.
"""

from __future__ import annotations

import hashlib
import heapq
import pickle
import tempfile
from collections.abc import Callable, Generator, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import IO, Any, Literal, cast

from awere.attempt.checkpoints import Checkpoint
from awere.attempt.history import (
    HistorySource,
    Replayed,
    attempt_chain,
    join_points,
    replay_attempt,
)
from awere.attempt.records import CHECKPOINT_PUBLISHED, RecordError
from awere.base.canonical import canonical_bytes
from awere.schedule.records import (
    TRAJECTORY_FORMAT,
    TRAJECTORY_VERSION,
    BatchRecord,
    ComponentEndRecord,
    DropRecord,
    DynamicInstanceRecord,
    EndRecord,
    OutputRecord,
    drop_causes,
    trajectory_inputs,
    trajectory_output,
)
from awere.schedule.state import LastCall

type Part = Literal["batches", "outputs", "drops", "ends", "dynamic_instances", "cuts"]
PARTS: tuple[Part, ...] = (
    "batches",
    "outputs",
    "drops",
    "ends",
    "dynamic_instances",
    "cuts",
)

CHUNK_RECORDS = 4096
"""Records sorted in memory before a chunk is spilled."""
MERGE_WIDTH = 64
"""Chunks merged at once; more are merged in several rounds."""
DRAIN_EVERY = 256
"""Journal records between two takes of the fold's records."""

type _Key = tuple[Any, ...]
type _Entry = tuple[_Key, int, str, int, Any]
"""(sort key, commit counter, attempt id, journal sequence, record)."""


def _batch_key(record: BatchRecord) -> _Key:
    return (record.position, record.component)


def _drop_key(record: DropRecord) -> _Key:
    return (record.effective, record.input_id)


def _end_key(record: ComponentEndRecord) -> _Key:
    return (record.position, record.component)


def _dynamic_instance_key(record: DynamicInstanceRecord) -> _Key:
    return (record.position, record.requester, record.emission)


_KEYS: Mapping[Part, Callable[[Any], _Key]] = {
    "batches": _batch_key,
    "outputs": OutputRecord.key,
    "drops": _drop_key,
    "ends": _end_key,
    "dynamic_instances": _dynamic_instance_key,
    "cuts": lambda record: (),
}


class _Sorted:
    """Entries sorted by key then arrival, spilled to temporary files in chunks."""

    def __init__(self) -> None:
        self._buffer: list[_Entry] = []
        self._runs: list[IO[bytes]] = []
        self.count = 0

    def add(self, key: _Key, attempt: str, sequence: int, record: object) -> None:
        self._buffer.append((key, self.count, attempt, sequence, record))
        self.count += 1
        if len(self._buffer) >= CHUNK_RECORDS:
            self._spill()

    def _spill(self) -> None:
        self._buffer.sort(key=_order)
        run = tempfile.TemporaryFile()
        for entry in self._buffer:
            pickle.dump(entry, run, protocol=pickle.HIGHEST_PROTOCOL)
        run.flush()
        self._buffer = []
        self._runs.append(run)

    def merged(self) -> Iterator[_Entry]:
        """Every entry in order; the files are closed when the iterator ends."""
        try:
            self._buffer.sort(key=_order)
            sources: list[Iterator[_Entry]] = [_read(run) for run in self._runs]
            while len(sources) > MERGE_WIDTH:
                # Several rounds keep the open files and their read buffers bounded.
                group, sources = sources[:MERGE_WIDTH], sources[MERGE_WIDTH:]
                run = tempfile.TemporaryFile()
                for entry in heapq.merge(*group, key=_order):
                    pickle.dump(entry, run, protocol=pickle.HIGHEST_PROTOCOL)
                run.flush()
                self._runs.append(run)
                sources.append(_read(run))
            sources.append(iter(self._buffer))
            yield from heapq.merge(*sources, key=_order)
        finally:
            self.close()

    def close(self) -> None:
        for run in self._runs:
            run.close()
        self._runs = []
        self._buffer = []


def _order(entry: _Entry) -> tuple[_Key, int]:
    return (entry[0], entry[1])


def _read(run: IO[bytes]) -> Iterator[_Entry]:
    run.seek(0)
    while True:
        try:
            yield pickle.load(run)
        except EOFError:
            return


def _chain(
    source: HistorySource,
    attempts: Sequence[tuple[str, Mapping[str, object]]],
    replayed: Mapping[str, Replayed],
    until: Checkpoint | None = None,
) -> dict[str, tuple[int | None, frozenset[str]]]:
    """The attempts whose records make the trajectory, as `run_trajectory` joins
    them: for each, the journal sequence its part ends at (None: the whole
    attempt) and the execution ids of the batches of the open calls that cut leaves out."""
    chain: dict[str, tuple[int | None, frozenset[str]]] = {}
    attempt_id = attempts[-1][0] if until is None else until.attempt_id
    final = replayed[attempt_id].fold
    # A failure-boundary end leaves out its open calls, whose batches an
    # earlier take may already have handed over.
    if until is None:
        chain[attempt_id] = (None, frozenset(final.left_out if final else ()))
    elif until.kind == "derived_start":
        return {}
    else:
        if until.name not in replayed[attempt_id].cuts:
            raise RecordError(f"checkpoint {until.name} is not in {attempt_id}")
        sequence, _, open_calls = replayed[attempt_id].cuts[until.name]
        chain[attempt_id] = (sequence, open_calls)
    while True:
        current = replayed[attempt_id]
        start: Checkpoint | None = current.start
        if (
            start is None
            or start.kind == "derived_start"
            or start.attempt_id not in replayed
            or start.attempt_id == attempt_id
        ):
            break
        previous = replayed[start.attempt_id]
        if start.name not in previous.cuts:
            raise RecordError(f"checkpoint {start.name} is not in {start.attempt_id}")
        sequence, _, open_calls = previous.cuts[start.name]
        chain[start.attempt_id] = (
            sequence,
            open_calls,
        )
        attempt_id = start.attempt_id
    return chain


@dataclass(frozen=True, slots=True)
class _Seen:
    """What counting a record of the trajectory needs of it."""

    position: Any
    execution: str | None


class _Tally:
    """Records seen, reduced to what `_kept` asks of them, in arrival order."""

    def __init__(self) -> None:
        self.entries: list[tuple[str, int, _Seen]] = []

    def add(self, key: _Key, attempt: str, sequence: int, record: Any) -> None:
        self.entries.append(
            (
                attempt,
                sequence,
                _Seen(record.position, getattr(record, "execution", None)),
            )
        )

    def close(self) -> None:
        self.entries = []


class _Parts:
    """The journals of a run folded once: the records of the named parts of its
    trajectory, spilled and sorted (or only tallied, to count them), and what
    filters them."""

    def __init__(self, *, include_deliveries: bool = True) -> None:
        self.include_deliveries = include_deliveries
        self.spills: dict[Part, Any] = {}
        self.by_receiver = _Sorted()
        self.late: dict[tuple[str, tuple[Any, ...]], list[tuple[int, str]]] = {}
        self.chain: dict[str, tuple[int | None, frozenset[str]]] = {}
        self.end: EndRecord | None = None

    def close(self) -> None:
        self.by_receiver.close()
        for spill in self.spills.values():
            spill.close()


def _fold_parts(
    source: HistorySource,
    parts: Sequence[Part],
    found: _Parts,
    *,
    tally: bool = False,
    prefixes: Sequence[tuple[HistorySource, Checkpoint]] = (),
) -> None:
    """Fold and verify the journals, keeping the records of `parts` in `found`: sorted
    in spill files, or with `tally` only what counting them needs."""
    for part in parts:
        if part not in PARTS:
            raise ValueError(f"unknown trajectory part {part!r}")
    found.spills = {part: _Tally() if tally else _Sorted() for part in parts}
    source_calls = None
    for index, (prefix, until) in enumerate(prefixes):
        source_calls = _fold_source(
            prefix, found, until=until, namespace=f"{index}:", source_calls=source_calls
        )
    _fold_source(
        source, found, namespace=f"{len(prefixes)}:", source_calls=source_calls
    )
    if "drops" in found.spills:
        _select_drops(found)


def _select_drops(found: _Parts) -> None:
    """Join drops to the selected receiver end or removal, in bounded memory.

    The cause sorts before its drops even when the input arrived much earlier.
    Keep the usual delivery order in the final spill (S4 4.19).
    """
    limit = None if found.end is None else found.end.cutoff
    late = None
    for key, _, owner, sequence, record in found.by_receiver.merged():
        cut = found.chain.get(owner)
        if cut is None or (cut[0] is not None and sequence > cut[0]):
            continue
        if key[2] == 0:
            if limit is not None and record > limit:
                late = key[:2]
        elif key[:2] != late:
            found.spills["drops"].add(_drop_key(record), owner, sequence, record)


def _fold_source(
    source: HistorySource,
    found: _Parts,
    *,
    until: Checkpoint | None = None,
    namespace: str,
    source_calls: Mapping[str, LastCall | None] | None,
) -> Mapping[str, LastCall | None] | None:
    """Append one source's selected attempt chain to the shared sorted parts."""
    attempts = attempt_chain(source, until)
    cuts = join_points(source, attempts)
    if until is not None:
        cuts.add((until.attempt_id, until.name))
    replayed: dict[str, Replayed] = {}
    for attempt_id, attempt in attempts:

        def take(fold: Any, owner: str, sequence: int) -> None:
            journal, deliveries = fold.drain_kept()
            for part, spill in found.spills.items():
                if part == "drops":
                    for receiver, reason, position in drop_causes(journal):
                        found.by_receiver.add(
                            (receiver, reason, 0), namespace + owner, sequence, position
                        )
                    for drop in journal.drops:
                        found.by_receiver.add(
                            (drop.receiver, drop.reason, 1),
                            namespace + owner,
                            sequence,
                            drop,
                        )
                    continue
                key = _KEYS[part]
                for record in getattr(journal, part):
                    spill.add(key(record), namespace + owner, sequence, record)
            if found.include_deliveries and "outputs" in found.spills:
                for output_key, identifier in deliveries:
                    found.late.setdefault((namespace + owner, output_key), []).append(
                        (sequence, identifier)
                    )

        def visit(
            sequence: int, record: Any, fold: Any, owner: str = attempt_id
        ) -> None:
            # Every cut is a take, so a record's tag is exact where it matters.
            if (
                sequence % DRAIN_EVERY == 0
                or record.record_type == CHECKPOINT_PUBLISHED
            ):
                take(fold, owner, sequence)

        result = replay_attempt(
            source,
            attempt_id,
            attempt,
            visit=visit,
            keep_journals=False,
            call_history=replayed,
            call_cuts={name for owner, name in cuts if owner == attempt_id},
            source_calls=source_calls,
        )
        replayed[attempt_id] = result
        if result.fold is not None:
            take(result.fold, attempt_id, 1 << 62)
    final = replayed[attempts[-1][0]].trajectory_fold()
    found.end = None if final is None else final.scheduler.end
    found.chain.update(
        (namespace + owner, cut)
        for owner, cut in _chain(source, attempts, replayed, until).items()
    )
    if until is None:
        return None
    if until.kind == "derived_start":
        return source_calls
    selected = replayed[until.attempt_id].checkpoint_calls.get(until.name)
    return None if selected is None else selected[1]


def _kept(
    part: Part,
    record: Any,
    stop: int | None,
    sequence: int,
    open_calls: frozenset[str],
    limit: Any,
) -> bool:
    """Whether the record of `part` is in the trajectory."""
    if stop is not None and sequence > stop:
        return False
    if part == "batches":
        if open_calls and record.execution in open_calls:
            return False
        return limit is None or record.position < limit
    if part == "outputs":
        return limit is None or record.position <= limit
    if part == "drops":
        if limit is not None and record.effective > limit:
            return False
        return record.reason != "before_activation"
    if part in ("ends", "dynamic_instances"):
        return limit is None or record.position <= limit
    return True


def _items(part: Part, found: _Parts) -> Iterator[Any]:
    """The items of `part` in the order of `Trajectory`, from the folded journals."""
    limit = None if found.end is None else found.end.cutoff
    for _, _, attempt_id, sequence, record in found.spills[part].merged():
        cut = found.chain.get(attempt_id)
        if cut is None:
            continue
        stop, open_calls = cut
        if not _kept(part, record, stop, sequence, open_calls, limit):
            continue
        if part == "outputs":
            more = found.late.get((attempt_id, record.key()))
            if more:
                record = replace(
                    record,
                    deliveries=(
                        *record.deliveries,
                        *(i for s, i in more if stop is None or s <= stop),
                    ),
                )
        yield record


def _counted(part: Part, found: _Parts) -> int:
    """How many items `_items` would yield, from the tallies of `_fold_parts`."""
    limit = None if found.end is None else found.end.cutoff
    total = 0
    for attempt_id, sequence, seen in found.spills[part].entries:
        cut = found.chain.get(attempt_id)
        if cut is not None:
            stop, open_calls = cut
            total += _kept(part, seen, stop, sequence, open_calls, limit)
    return total


def stream_trajectory(
    source: HistorySource, part: Part
) -> tuple[Iterator[object], Callable[[], EndRecord | None]]:
    """One part of the trajectory of the run, item by item, in the order of
    `Trajectory`; and a function that returns the run's end once the items were read.

    The journals are folded (and verified) when the first item is asked for.

    Raises:
        RecordError: a record does not match the fold.
    """
    if part not in PARTS:
        raise ValueError(f"unknown trajectory part {part!r}")
    ends: list[EndRecord | None] = []

    def items() -> Iterator[object]:
        found = _Parts()
        try:
            _fold_parts(source, (part,), found)
            ends.append(found.end)
            yield from _items(part, found)
        finally:
            found.close()

    def end() -> EndRecord | None:
        if not ends:
            raise RecordError("the trajectory was not read to its end")
        return ends[0]

    return items(), end


def stream_trajectory_parts(
    source: HistorySource,
    parts: Sequence[Part],
    *,
    prefixes: Sequence[tuple[HistorySource, Checkpoint]] = (),
    include_deliveries: bool = True,
) -> tuple[Iterator[tuple[Part, object]], Callable[[], EndRecord | None]]:
    """`stream_trajectory` of several parts from one fold of the journals: the items
    of each part in turn, each with its part, in the order of `Trajectory`; and a
    function that returns the run's end once the items were read.

    `include_deliveries=False` omits late fan-out ids, which the canonical
    document does not use; no in-memory index of those ids is then kept.

    Raises:
        RecordError: a record does not match the fold.
    """
    for part in parts:
        if part not in PARTS:
            raise ValueError(f"unknown trajectory part {part!r}")
    ends: list[EndRecord | None] = []

    def items() -> Iterator[tuple[Part, object]]:
        found = _Parts(include_deliveries=include_deliveries)
        try:
            _fold_parts(source, tuple(dict.fromkeys(parts)), found, prefixes=prefixes)
            ends.append(found.end)
            for part in parts:
                for item in _items(part, found):
                    yield part, item
        finally:
            found.close()

    def end() -> EndRecord | None:
        if not ends:
            raise RecordError("the trajectory was not read to its end")
        return ends[0]

    return items(), end


def count_trajectory(
    source: HistorySource, parts: Sequence[Literal["batches", "outputs"]]
) -> tuple[dict[Part, int], EndRecord | None]:
    """How many batches and outputs the trajectory has, and the run's end.

    The journals are folded and verified once, like `stream_trajectory` does, but
    only a position and an execution id are kept of each record, so that the counts
    are `len(run_trajectory(source).<part>)` at a small part of its memory.

    Raises:
        RecordError: a record does not match the fold.
    """
    found = _Parts()
    try:
        _fold_parts(source, parts, found, tally=True)
        counts: dict[Part, int] = {part: _counted(part, found) for part in parts}
        return counts, found.end
    finally:
        found.close()


__all__ = ["PARTS", "Part", "count_trajectory", "stream_trajectory"]


def trajectory_digest(
    source: HistorySource,
    *,
    prefixes: Sequence[tuple[HistorySource, Checkpoint]] = (),
) -> tuple[str, bool]:
    """Replay once and hash the canonical document incrementally (S4 4.19).

    Parts are spilled and sorted, including lineage prefixes when supplied. The
    hash receives exactly `canonical_bytes(Trajectory.document())`, without holding
    the document. The boolean says whether the selected run has ended.
    """
    parts: tuple[Part, ...] = (
        "ends",
        "drops",
        "dynamic_instances",
        "batches",
        "outputs",
    )
    records, end = stream_trajectory_parts(
        source, parts, prefixes=prefixes, include_deliveries=False
    )
    digest = hashlib.sha256()
    digest.update(b'{"component_ends":[')
    current: Part = "ends"
    names = {"ends": "component_ends", "batches": "inputs"}
    remaining = iter(parts[1:])
    first = True

    def next_part(part: Part) -> None:
        digest.update(b"],")
        if part == "batches":
            digest.update(b'"format":')
            digest.update(canonical_bytes(TRAJECTORY_FORMAT))
            digest.update(b",")
        digest.update(canonical_bytes(names.get(part, part)))
        digest.update(b":[")

    try:
        for part, record in records:
            while current != part:
                current = next(remaining)
                next_part(current)
                first = True
            if part == "batches":
                items = trajectory_inputs(cast(BatchRecord, record))
            elif part == "outputs":
                items = [trajectory_output(cast(OutputRecord, record))]
            else:
                items = [cast(Any, record).to_json()]
            for item in items:
                if not first:
                    digest.update(b",")
                digest.update(canonical_bytes(item))
                first = False
        for part in remaining:
            next_part(part)
        ended = end()
        digest.update(b'],"run_end":')
        digest.update(
            canonical_bytes(None if ended is None else ended.to_json(invariant=True))
        )
        digest.update(b',"version":')
        digest.update(canonical_bytes(TRAJECTORY_VERSION))
        digest.update(b"}")
        return "sha256:" + digest.hexdigest(), ended is not None
    finally:
        cast(Generator[tuple[Part, object], None, None], records).close()
