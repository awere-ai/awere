"""The view store of an attempt (spec S8).

A view is a projection for display and live progress. A component emits views during
an `advance`; the framework reads every one of them in every setting and decides after
reading. What it keeps waits in memory for the outcome of its execution. At the commit
the views of that execution are queued, with the commit's stamp, for a thread that
appends them to `views/<attempt>/<instance>.jsonl` beside the run's working store. A
failed execution's views, and those of a catch-up, are discarded: that is no loss.

Views are in no digest chain, no checkpoint and no journal record; replay, verification
and restore never read them. One byte budget bounds a view from its reception to the
moment it is written or discarded, so neither a chatty execution nor a slow disk can
exhaust the framework's memory or stop it reading. It also pays for what the store
keeps about views: the list of an execution's losses and the formats a host never
declared. The controller announces each advance (`begin`); a view of any other
execution is discarded unread of its content.

A loss is a view dropped at reception, one that fails to reach its file (a write, flush
or close that fails), and a queue lost with the framework. A stream is one instance and one format. After a loss the
store discards the stream's views until the next `sync` view that it keeps, which
carries `gap`, the number lost before it; a stream that ends in a gap ends with a gap
line. Every stream of a new attempt starts in that state. Sampling is a setting and not
a loss.
"""

from __future__ import annotations

import errno
import os
import queue
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path
from typing import IO, Literal

from awere.base.canonical import canonical_bytes
from awere.base.duration import DurationError, format_duration, parse_duration
from awere.base.viewfiles import MAX_LINE, SUFFIX

BUDGET = 256 << 20
"""Bytes that the views of one attempt may hold, from reception to disk."""
OVERHEAD = 160
"""Bytes charged for a view beyond its data: the line around it and the entry."""
SUMMARY = "summary.json"
"""Per attempt, written only when a host sent a view in a format it never declared."""
UNDECLARED_FORMATS = 64
"""Formats of one instance that the summary names; the others are counted under `OTHER`."""
OTHER = "*"
"""The summary's name for the formats beyond `UNDECLARED_FORMATS` or the budget."""
LINE_FIELDS = (
    "format",
    "version",
    "commit",
    "position",
    "sequence",
    "sync",
    "gap",
    "data",
)
"""The members of a stored line, in the order they are written."""

type Mode = Literal["all", "off", "sync"]


class ViewSettingError(ValueError):
    """`--views` names no setting."""


@dataclass(frozen=True, slots=True)
class ViewSetting:
    """`all`, `off` or `sync=K` (S8 8.2): what the framework keeps of the views it reads."""

    mode: Mode = "all"
    interval: Fraction = Fraction(0)
    """For `sync`: the logical seconds between two views kept, per instance and format."""

    @property
    def text(self) -> str:
        """The spelling that `run.attempt_started` records."""
        if self.mode == "sync":
            return f"sync={format_duration(self.interval)}"
        return self.mode


def parse_views(text: str) -> ViewSetting:
    """Read `all`, `off` or `sync=K` (K in seconds, written `n` or `n/d`)."""
    if text in ("all", "off"):
        return ViewSetting(text)
    head, equals, value = text.partition("=")
    if head == "sync" and equals:
        try:
            interval = parse_duration(value)
        except (DurationError, ValueError):
            interval = None
        if interval is not None and interval >= 0:
            return ViewSetting("sync", interval)
    raise ViewSettingError(
        f"views setting {text!r}: use all, off or sync=K, with K the least number of"
        " logical seconds between two sync views kept (n or n/d)"
    )


@dataclass(frozen=True, slots=True)
class ViewIn:
    """A `view` message of a host, as the framework read it (S5 5.7.3). `data` is
    the portable value, credentials redacted."""

    instance: str
    execution: str
    sequence: int
    format: str
    version: int
    sync: bool
    data: object
    size: int
    """The bytes of the message's frame."""
    tag: str | None = None
    """`caught_up` for a replayed call (S10 10.6 item 2)."""


type ViewSink = Callable[[ViewIn], None]


@dataclass(slots=True)
class _Kept:
    sequence: int
    format: str
    version: int
    sync: bool
    data: bytes
    charge: int


@dataclass(slots=True)
class _Lost:
    format: str
    version: int
    count: int = 1
    charge: int = OVERHEAD


@dataclass(slots=True)
class _Pending:
    entries: list[_Kept | _Lost] = field(default_factory=list)
    last: dict[str, _Kept | _Lost] = field(default_factory=dict)
    """The newest entry of each format, so that adjacent losses join."""
    unlisted: dict[tuple[str, int], int] = field(default_factory=dict)
    """Losses by format that the budget could not pay an entry for: they follow the
    entries at the commit, which only makes the stream's gap longer."""


@dataclass(slots=True)
class _Stream:
    gapped: bool = True
    lost: int = 0
    last_t: int | None = None
    version: int = 1
    stamp: tuple[int, int, int] = (0, 0, 0)
    """The newest commit that touched the stream: its journal record and position."""


@dataclass(frozen=True, slots=True)
class _Line:
    instance: str
    format: str
    sync: bool
    gap: int
    head: bytes
    """The line up to its `gap` member, then `data`, then the end."""
    data: bytes
    charge: int
    final: bool = False


class _Budget:
    def __init__(self, limit: int) -> None:
        self.limit = limit
        self.used = 0
        self._lock = threading.Lock()

    def take(self, amount: int) -> bool:
        with self._lock:
            if self.used + amount > self.limit:
                return False
            self.used += amount
            return True

    def fits(self, amount: int) -> bool:
        with self._lock:
            return self.used + amount <= self.limit

    def give(self, amount: int) -> None:
        with self._lock:
            self.used -= amount


def attempt_directory(views: Path, attempt_id: str) -> Path:
    """Where the views of an attempt are: `views/attempt-N`."""
    return views / attempt_id.rpartition(":")[2]


def _encode(value: object) -> bytes:
    """The canonical form of a portable value (S1 1.6)."""
    return canonical_bytes(value)


def _head(
    format: str,
    version: int,
    commit: int,
    position: list[int],
    sequence: int,
    sync: bool,
) -> bytes:
    return _encode(
        {
            "format": format,
            "version": version,
            "commit": commit,
            "position": position,
            "sequence": sequence,
            "sync": sync,
        }
    )


def _line_bytes(line: _Line, gap: int) -> bytes:
    # The header is already canonical. Insert the separately encoded data and gap
    # after commit, keeping the whole line sorted without decoding the view's data.
    commit, rest = line.head.split(b",", 1)
    middle = b',"gap":' + str(gap).encode() if gap else b""
    format_, tail = rest.split(b',"position":', 1)
    return (
        commit
        + b',"data":'
        + line.data
        + b","
        + format_
        + middle
        + b',"position":'
        + tail
        + b"\n"
    )


class Views:
    """The views of one attempt: reception, the outcome of executions, the writer.

    `receive` and `commit` are called on the event loop and never wait. The writer
    thread owns the files. `close` writes the final gap lines, drains the queue and
    ends the thread.
    """

    def __init__(
        self,
        directory: Path,
        setting: ViewSetting,
        timebase: int,
        *,
        budget: int = BUDGET,
        open_file: Callable[[Path], IO[bytes]] = lambda path: path.open(
            "ab", buffering=0
        ),
    ) -> None:
        self.directory = directory
        """`views/<attempt>`: made when the first view is written."""
        self.setting = setting
        self._interval = setting.interval * timebase
        """In ticks, exact: a view comes at least this long after the last one kept."""
        self._budget = _Budget(budget)
        self._open = open_file
        self._pending: dict[tuple[str, str], _Pending] = {}
        self._active: dict[str, str] = {}
        """The execution of each instance whose views are read: at most one."""
        self._streams: dict[tuple[str, str], _Stream] = {}
        self._queue: queue.SimpleQueue[_Line | None] = queue.SimpleQueue()
        self._thread: threading.Thread | None = None
        self._closed = False
        self.undeclared: dict[str, dict[str, int]] = {}
        """Views in a format the host never declared, by instance and format: dropped."""
        self.written = 0
        """Lines the writer wrote."""
        self._lost = 0
        self._writer = _Writer(self)

    @property
    def dropped(self) -> int:
        """Views lost: dropped at reception, discarded in a gap, or not written."""
        return self._lost + self._writer.dropped

    # Reception -------------------------------------------------------------------

    @property
    def active(self) -> bool:
        return self.setting.mode != "off" and not self._closed

    def begin(self, instance: str, execution: str) -> None:
        """An advance of `instance` is sent: its views are read until the outcome."""
        self.discard(instance)
        if self.active:
            self._active[instance] = execution

    def receive(self, view: ViewIn) -> None:
        """A view of a running execution. Keeps it, or drops it and says so in the
        execution's pending list when that is a loss. A view of an execution that was
        not announced, or has its outcome, is discarded: it is no loss."""
        if not self.active or view.tag is not None:
            return
        if self._active.get(view.instance) != view.execution:
            return
        if view.version == 0:
            self.not_declared(view.instance, view.format)
            return
        pending = self._pending.setdefault((view.instance, view.execution), _Pending())
        if not self._budget.fits(view.size):
            # Dropped at reception: the frame was read and nothing of it is kept.
            self._lose(pending, view.format, view.version)
            return
        try:
            data = _encode(view.data)
        except (TypeError, ValueError):
            self._lose(pending, view.format, view.version)
            return
        charge = len(data) + OVERHEAD
        if charge > MAX_LINE or not self._budget.take(charge):
            self._lose(pending, view.format, view.version)
            return
        kept = _Kept(view.sequence, view.format, view.version, view.sync, data, charge)
        pending.entries.append(kept)
        pending.last[view.format] = kept

    def not_declared(self, instance: str, format: str) -> None:
        """A host sent a view in a format its manifest does not declare (dropped). The
        formats named are bounded and paid from the budget; the rest count as `OTHER`."""
        found = self.undeclared.setdefault(instance, {})
        if format not in found and (
            len(found) >= UNDECLARED_FORMATS
            or not self._budget.take(len(format.encode()) + OVERHEAD)
        ):
            format = OTHER
        found[format] = found.get(format, 0) + 1

    def _lose(self, pending: _Pending, format: str, version: int) -> None:
        last = pending.last.get(format)
        if isinstance(last, _Lost):
            last.count += 1
        elif self._budget.take(OVERHEAD):
            lost = _Lost(format, version)
            pending.entries.append(lost)
            pending.last[format] = lost
        else:
            key = format, version
            pending.unlisted[key] = pending.unlisted.get(key, 0) + 1

    # Outcome -----------------------------------------------------------------------

    def discard(self, instance: str) -> None:
        """The execution of `instance` failed, or was a catch-up: its views go."""
        self._active.pop(instance, None)
        for key in [key for key in self._pending if key[0] == instance]:
            self._release(self._pending.pop(key))

    def _release(self, pending: _Pending) -> None:
        for entry in pending.entries:
            self._budget.give(entry.charge)

    def commit(
        self, instance: str, execution: str, position: tuple[int, int], commit: int
    ) -> None:
        """The execution committed at `position`, the journal record `commit`: queue its views."""
        pending = self._pending.pop((instance, execution), None)
        self.discard(instance)
        if pending is None:
            return
        entries = [
            *pending.entries,
            *(
                _Lost(format, version, count, 0)
                for (format, version), count in sorted(pending.unlisted.items())
            ),
        ]
        for entry in entries:
            stream = self._streams.setdefault((instance, entry.format), _Stream())
            stream.stamp = (commit, position[0], position[1])
            stream.version = entry.version
            if isinstance(entry, _Lost):
                stream.gapped = True
                stream.lost += entry.count
                self._lost += entry.count
                self._budget.give(entry.charge)
                continue
            if not self._keep(entry, stream, position[0]):
                self._budget.give(entry.charge)
                continue
            gap = stream.lost if entry.sync else 0
            if entry.sync:
                stream.gapped = False
                stream.lost = 0
            stream.last_t = position[0]
            self._enqueue(
                _Line(
                    instance,
                    entry.format,
                    entry.sync,
                    gap,
                    _head(
                        entry.format,
                        entry.version,
                        commit,
                        [position[0], position[1]],
                        entry.sequence,
                        entry.sync,
                    ),
                    entry.data,
                    entry.charge,
                )
            )

    def _keep(self, entry: _Kept, stream: _Stream, t: int) -> bool:
        if self.setting.mode == "sync":
            # Sampling is a setting and no loss: only the first sync view at least K
            # logical seconds after the last one kept.
            return entry.sync and (
                stream.last_t is None or t - stream.last_t >= self._interval
            )
        if stream.gapped and not entry.sync:
            stream.lost += 1
            self._lost += 1
            return False
        return True

    # Writer --------------------------------------------------------------------------

    def _enqueue(self, line: _Line) -> None:
        if self._thread is None:
            self._thread = threading.Thread(
                target=self._writer.run, name="awere-views", daemon=True
            )
            self._thread.start()
        self._queue.put(line)

    def close(self) -> None:
        """Discard what waits for an outcome, write the final gap lines, drain the queue
        and end the writer. Blocking: call it from a thread when the loop is running."""
        if self._closed:
            return
        for pending in self._pending.values():
            self._release(pending)
        self._pending.clear()
        self._active.clear()
        for (instance, format), stream in sorted(self._streams.items()):
            # Every stream gets a closing entry: the writer adds what it failed to
            # write, and a stream that ends in a gap ends with a gap line.
            commit, t, microstep = stream.stamp
            self._enqueue(
                _Line(
                    instance,
                    format,
                    False,
                    stream.lost if stream.gapped else 0,
                    _head(format, stream.version, commit, [t, microstep], 0, False),
                    b"null",
                    0,
                    True,
                )
            )
        self._closed = True
        if self._thread is not None:
            self._queue.put(None)
            self._thread.join()
            # A file that failed to close may have lost what it held: its streams
            # end with a gap line of that many views, in a file opened again.
            for (instance, format), count in sorted(self._writer.unclosed.items()):
                commit, t, microstep = self._streams[(instance, format)].stamp
                self._writer.append_final(
                    _Line(
                        instance,
                        format,
                        False,
                        count,
                        _head(
                            format,
                            self._streams[(instance, format)].version,
                            commit,
                            [t, microstep],
                            0,
                            False,
                        ),
                        b"null",
                        0,
                        True,
                    )
                )
        if self.undeclared:
            self._write_summary()

    def _write_summary(self) -> None:
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            (self.directory / SUMMARY).write_bytes(
                _encode({"undeclared": self.undeclared})
            )
        except OSError:
            pass


class _Writer:
    """The thread that appends lines. A line is written to the end and flushed before it
    counts as written. A write or flush that fails is a loss: the file is dropped,
    truncated to the last line that reached it when it is opened again, and the stream's
    patches wait for the next sync line it can write, as the store does."""

    def __init__(self, views: Views) -> None:
        self.views = views
        self.files: dict[str, IO[bytes]] = {}
        self.good: dict[str, int] = {}
        """The bytes of each file that hold whole lines, flushed."""
        self.counts: dict[tuple[str, str], int] = {}
        """The lines each stream wrote to its file, until it is closed."""
        self.unclosed: dict[tuple[str, str], int] = {}
        """The lines of the streams whose file failed to flush or close."""
        self.broken: dict[tuple[str, str], int] = {}
        self.dropped = 0

    def run(self) -> None:
        views = self.views
        while True:
            line = views._queue.get()
            try:
                if line is None:
                    return
                self._write(line)
            finally:
                if line is None:
                    self._finish()

    def append_final(self, line: _Line) -> None:
        """After the thread: a closing line for a file that failed to close."""
        self._write(line)
        self._finish()

    def _write(self, line: _Line) -> None:
        views = self.views
        key = (line.instance, line.format)
        lost = self.broken.get(key, 0)
        if lost and not line.sync and not line.final:
            self.broken[key] = lost + 1
            self.dropped += 1
            views._budget.give(line.charge)
            return
        gap = line.gap + lost
        if line.final and not gap:
            return
        data = _line_bytes(line, gap)
        try:
            handle = self._file(line.instance)
            _write_all(handle, data)
            handle.flush()
        except OSError:
            self._abandon(line.instance)
            self.broken[key] = gap + int(not line.final)
            if not line.final:
                self.dropped += 1
            views._budget.give(line.charge)
            return
        self.good[line.instance] += len(data)
        self.broken.pop(key, None)
        if not line.final:
            self.counts[key] = self.counts.get(key, 0) + 1
        views.written += 1
        views._budget.give(line.charge)

    def _file(self, instance: str) -> IO[bytes]:
        handle = self.files.get(instance)
        if handle is None:
            path = self.views.directory / (instance + SUFFIX)
            self.views.directory.mkdir(parents=True, exist_ok=True)
            if instance in self.good:
                # A file that failed: what it holds beyond its whole lines goes.
                os.truncate(path, self.good[instance])
            handle = self.views._open(path)
            self.files[instance] = handle
            self.good.setdefault(instance, handle.tell())
        return handle

    def _abandon(self, instance: str) -> None:
        """The file of `instance` failed: let go of it. Its lines that were written
        stay; the lines of its streams are no longer to be lost with a close."""
        handle = self.files.pop(instance, None)
        if handle is not None:
            try:
                handle.close()
            except OSError:
                pass

    def _finish(self) -> None:
        for instance, handle in list(self.files.items()):
            failed = False
            for step in (handle.flush, handle.close):
                try:
                    step()
                except OSError:
                    failed = True
            if failed:
                for key, count in sorted(self.counts.items()):
                    if key[0] == instance:
                        self.unclosed[key] = self.unclosed.get(key, 0) + count
                        self.dropped += count
            self.counts = {
                key: count for key, count in self.counts.items() if key[0] != instance
            }
        self.files.clear()


def _write_all(handle: IO[bytes], data: bytes) -> None:
    """Write `data` to the end, whatever a write takes of it."""
    rest = memoryview(data)
    while rest:
        written = handle.write(rest)
        if not written:
            raise OSError(errno.ENOSPC, "a write took no bytes")
        rest = rest[written:]
