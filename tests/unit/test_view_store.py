"""The view store of an attempt (S8 8.2): outcome, budget, gaps, sampling and the writer."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import IO, Any

import pytest

from awere.attempt.views import (
    ViewIn,
    Views,
    ViewSetting,
    ViewSettingError,
    parse_views,
)

TICK = 1_000_000_000


def view(
    sequence: int,
    *,
    sync: bool = False,
    execution: str = "e1",
    format: str = "f.x",
    data: object = None,
    size: int = 100,
    tag: str | None = None,
    version: int = 1,
) -> ViewIn:
    return ViewIn(
        "world",
        execution,
        sequence,
        format,
        version,
        sync,
        {"n": sequence} if data is None else data,
        size,
        tag,
    )


class Store(Views):
    """The store of a test: an execution is active when its first view arrives, as it
    is for the controller, which announces each advance before it calls the host."""

    def receive(self, view: ViewIn) -> None:
        if self._active.get(view.instance) != view.execution:
            self.begin(view.instance, view.execution)
        super().receive(view)


def store(tmp_path: Path, setting: str = "all", **options: Any) -> Views:
    return Store(
        tmp_path / "views" / "attempt-1", parse_views(setting), TICK, **options
    )


def lines(tmp_path: Path, instance: str = "world") -> list[dict[str, Any]]:
    path = tmp_path / "views" / "attempt-1" / f"{instance}.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines()]


def settle(views: Views, written: int) -> None:
    """Wait for the writer: its lines give their bytes back to the budget."""
    deadline = time.monotonic() + 10
    while views.written < written and time.monotonic() < deadline:
        time.sleep(0.01)
    assert views.written >= written


def shape(found: list[dict[str, Any]]) -> list[tuple[Any, ...]]:
    return [
        (line["data"] and line["data"].get("n"), line["sync"], line.get("gap", 0))
        for line in found
    ]


def test_settings_are_all_off_or_sync_k() -> None:
    assert parse_views("all") == ViewSetting("all")
    assert parse_views("off").mode == "off"
    assert parse_views("sync=3").text == "sync=3"
    assert parse_views("sync=3/2").text == "sync=3/2"
    for bad in ("", "on", "sync", "sync=", "sync=-1", "sync=x", "all=1"):
        with pytest.raises(ViewSettingError):
            parse_views(bad)


def test_a_committed_execution_is_written_with_its_stamp(tmp_path: Path) -> None:
    views = store(tmp_path)
    views.receive(view(1, sync=True))
    views.receive(view(2))
    views.commit("world", "e1", (5 * TICK, 1), 17)
    views.close()
    found = lines(tmp_path)
    assert [(row["commit"], row["position"], row["sequence"]) for row in found] == [
        (17, [5 * TICK, 1], 1),
        (17, [5 * TICK, 1], 2),
    ]
    assert shape(found) == [(1, True, 0), (2, False, 0)]
    assert views.written == 2 and views.dropped == 0


def test_a_failed_or_caught_up_execution_leaves_nothing_and_is_no_loss(
    tmp_path: Path,
) -> None:
    views = store(tmp_path, budget=1000)
    views.receive(view(1, sync=True))
    views.receive(view(1, sync=True, tag="caught_up"))
    views.discard("world")
    views.receive(view(1, sync=True, execution="e1/retry-1"))
    views.commit("world", "e1/retry-1", (TICK, 0), 3)
    views.close()
    assert shape(lines(tmp_path)) == [(1, True, 0)]
    assert views.dropped == 0
    assert views._budget.used == 0


def test_the_budget_drops_at_reception_and_the_next_sync_view_shows_the_gap(
    tmp_path: Path,
) -> None:
    views = store(tmp_path, budget=3 * (7 + 160))
    views.receive(view(1, sync=True, size=10))
    views.receive(view(2, size=10))
    views.receive(view(3, size=10))  # fills the budget
    views.receive(view(4, size=10))  # dropped at reception: a loss
    views.receive(view(5, size=10))  # dropped at reception: a loss
    views.commit("world", "e1", (TICK, 0), 1)
    settle(views, 3)
    # The patch lost state: later patches are discarded until a sync view.
    views.receive(view(1, execution="e2"))
    views.receive(view(2, execution="e2", sync=True))
    views.receive(view(3, execution="e2"))
    views.commit("world", "e2", (2 * TICK, 0), 2)
    views.close()
    assert shape(lines(tmp_path)) == [
        (1, True, 0),
        (2, False, 0),
        (3, False, 0),
        (2, True, 2 + 1),
        (3, False, 0),
    ]
    assert views.dropped == 3
    assert views._budget.used == 0


def test_every_stream_of_an_attempt_starts_in_a_gap(tmp_path: Path) -> None:
    views = store(tmp_path)
    views.receive(view(1))
    views.receive(view(2))
    views.receive(view(3, sync=True))
    views.receive(view(4, format="g.y"))  # another stream, also in a gap
    views.commit("world", "e1", (TICK, 0), 1)
    views.close()
    found = lines(tmp_path)
    assert [
        (row["data"]["n"], row["sync"], row.get("gap", 0))
        for row in found
        if row["data"]
    ] == [(3, True, 2)]
    # g.y ended in a gap: one view was lost, and its stream ends with a gap line.
    (closing,) = [row for row in found if row["data"] is None]
    assert (closing["format"], closing["sync"], closing["gap"]) == ("g.y", False, 1)


def test_a_stream_that_ends_in_a_gap_ends_with_a_gap_line(tmp_path: Path) -> None:
    views = store(tmp_path, budget=1)
    views.receive(view(1, sync=True))
    views.commit("world", "e1", (TICK, 0), 9)
    views.close()
    (closing,) = lines(tmp_path)
    assert closing["data"] is None and closing["sync"] is False
    assert closing["gap"] == 1 and closing["commit"] == 9


def test_sampling_keeps_the_first_sync_view_k_seconds_after_the_last(
    tmp_path: Path,
) -> None:
    views = store(tmp_path, "sync=2")
    for n, t in enumerate((0, 1, 2, 3, 4, 5), start=1):
        views.receive(view(1, sync=n % 2 == 1, execution=f"e{n}", data={"n": n}))
        views.commit("world", f"e{n}", (t * TICK, 0), n)
    views.close()
    # Syncs are n = 1, 3, 5 at t = 0, 2, 4: each is 2 s after the last kept.
    assert [row["data"]["n"] for row in lines(tmp_path)] == [1, 3, 5]
    assert views.dropped == 0, "sampling is a setting and no loss"
    assert [row.get("gap", 0) for row in lines(tmp_path)] == [0, 0, 0]


def test_sampling_skips_a_sync_view_that_comes_too_soon(tmp_path: Path) -> None:
    views = store(tmp_path, "sync=5")
    for n in (1, 2, 3):
        views.receive(view(1, sync=True, execution=f"e{n}", data={"n": n}))
        views.commit("world", f"e{n}", (n * TICK, 0), n)
    views.close()
    assert [row["data"]["n"] for row in lines(tmp_path)] == [1]


def test_off_reads_and_keeps_nothing(tmp_path: Path) -> None:
    views = store(tmp_path, "off")
    views.receive(view(1, sync=True))
    views.commit("world", "e1", (TICK, 0), 1)
    views.close()
    assert not (tmp_path / "views").exists() and views.written == 0


def test_a_format_the_host_never_declared_is_dropped_and_counted(
    tmp_path: Path,
) -> None:
    views = store(tmp_path)
    views.receive(view(1, sync=True, version=0, format="who.knows"))
    views.commit("world", "e1", (TICK, 0), 1)
    views.close()
    assert lines(tmp_path) == []
    assert json.loads(
        (tmp_path / "views" / "attempt-1" / "summary.json").read_text()
    ) == {"undeclared": {"world": {"who.knows": 1}}}


def test_a_write_that_fails_is_a_loss_and_patches_wait_for_a_sync_view(
    tmp_path: Path,
) -> None:
    failing = {"count": 0}

    class Flaky:
        def __init__(self, handle: IO[bytes]) -> None:
            self.handle = handle

        def write(self, data: bytes) -> int:
            failing["count"] += 1
            if failing["count"] == 2:
                raise OSError("disk full")
            return self.handle.write(data)

        def __getattr__(self, name: str) -> Any:
            return getattr(self.handle, name)

    views = store(tmp_path, open_file=lambda path: Flaky(path.open("ab")))  # type: ignore[arg-type]
    for n, sync in enumerate((True, False, False, True, False), start=1):
        views.receive(view(1, sync=sync, execution=f"e{n}", data={"n": n}))
        views.commit("world", f"e{n}", (n * TICK, 0), n)
    views.close()
    assert shape(lines(tmp_path)) == [(1, True, 0), (4, True, 2), (5, False, 0)]
    assert views.dropped == 2
    assert views._budget.used == 0


# Bookkeeping is bounded and charged ------------------------------------------------------


def plain(
    tmp_path: Path, setting: str = "all", timebase: int = TICK, **options: Any
) -> Views:
    """A store as the controller drives it: `begin` announces an execution."""
    return Views(
        tmp_path / "views" / "attempt-1", parse_views(setting), timebase, **options
    )


def test_views_of_unknown_executions_are_discarded_and_hold_nothing(
    tmp_path: Path,
) -> None:
    views = plain(tmp_path, budget=10_000)
    views.begin("world", "e1")
    for n in range(10_000):
        views.receive(view(n, execution=f"bogus-{n}"))
        views.receive(view(n, execution=f"bogus-{n}", version=0, format=f"u{n}"))
    assert views._pending == {}
    assert views._budget.used == 0
    assert views.undeclared == {}
    assert views.dropped == 0, "a view of no execution is no loss"
    views.receive(view(1, sync=True))
    views.commit("world", "e1", (TICK, 0), 1)
    views.close()
    assert shape(lines(tmp_path)) == [(1, True, 0)]


def test_a_view_after_the_outcome_of_its_execution_is_discarded(
    tmp_path: Path,
) -> None:
    views = plain(tmp_path)
    views.begin("world", "e1")
    views.receive(view(1, sync=True))
    views.commit("world", "e1", (TICK, 0), 1)
    views.receive(view(2, sync=True))  # late: e1 has its outcome
    views.begin("world", "e2")
    views.receive(view(3, sync=True))
    views.discard("world")
    views.receive(view(4, sync=True, execution="e2"))  # failed: nothing more
    views.close()
    assert shape(lines(tmp_path)) == [(1, True, 0)]
    assert views._pending == {} and views._budget.used == 0


def test_the_loss_entries_of_an_execution_are_charged_and_bounded(
    tmp_path: Path,
) -> None:
    formats = [f"f.{n}" for n in range(50)]
    # Room for the first kept view only: every other view is lost at reception.
    views = plain(tmp_path, budget=160 + 7 + 5 * 160)
    views.begin("world", "e1")
    for n in range(20_000):
        views.receive(view(n, sync=True, format=formats[n % 50], size=10))
        assert views._budget.used <= views._budget.limit
    (pending,) = views._pending.values()
    assert len(pending.entries) <= 6, "entries are bounded by what the budget pays"
    views.commit("world", "e1", (TICK, 0), 1)
    assert views._budget.used <= views._budget.limit
    views.close()
    kept = len([row for row in lines(tmp_path) if row["data"] is not None])
    assert views.dropped + kept <= 20_000
    assert views.dropped == 20_000 - kept, "every loss is counted"
    assert views._budget.used == 0


def test_the_formats_a_host_never_declared_are_bounded_and_charged(
    tmp_path: Path,
) -> None:
    views = plain(tmp_path, budget=10_000)
    views.begin("world", "e1")
    for n in range(5_000):
        views.receive(view(n, version=0, format=f"u{n}"))
    found = views.undeclared["world"]
    assert len(found) <= 65
    assert sum(found.values()) == 5_000, "every view is counted"
    assert views._budget.used <= views._budget.limit
    views.commit("world", "e1", (TICK, 0), 1)
    views.close()
    summary = json.loads(
        (tmp_path / "views" / "attempt-1" / "summary.json").read_text()
    )
    assert sum(summary["undeclared"]["world"].values()) == 5_000


# Flush and close failures are losses ---------------------------------------------------


class Failing:
    """A handle over a real file whose flush or close fails when told to."""

    def __init__(self, handle: IO[bytes], plan: dict[str, Any]) -> None:
        self.handle = handle
        self.plan = plan
        self.pending = bytearray()

    def write(self, data: bytes) -> int:
        self.pending += data  # buffered: nothing reaches the file until a flush
        return len(data)

    def flush(self) -> None:
        self.plan["flushes"] = self.plan.get("flushes", 0) + 1
        if self.plan.get("flush") == self.plan["flushes"]:
            raise OSError(28, "No space left on device")
        self.handle.write(bytes(self.pending))
        self.pending.clear()
        self.handle.flush()

    def close(self) -> None:
        self.handle.close()
        if self.plan.get("close"):
            raise OSError(5, "Input/output error")

    def __getattr__(self, name: str) -> Any:
        return getattr(self.handle, name)


def test_a_flush_that_fails_is_a_loss_and_the_file_holds_no_torn_line(
    tmp_path: Path,
) -> None:
    plan: dict[str, Any] = {"flush": 2}
    views = store(
        tmp_path,
        open_file=lambda path: Failing(path.open("ab"), plan),  # type: ignore[arg-type,return-value]
    )
    for n, sync in enumerate((True, False, False, True, False), start=1):
        views.receive(view(1, sync=sync, execution=f"e{n}", data={"n": n}))
        views.commit("world", f"e{n}", (n * TICK, 0), n)
    views.close()
    assert shape(lines(tmp_path)) == [(1, True, 0), (4, True, 2), (5, False, 0)]
    assert views.dropped == 2
    assert views._budget.used == 0


def test_a_close_that_fails_is_a_loss_the_stream_shows_as_a_gap(
    tmp_path: Path,
) -> None:
    plan: dict[str, Any] = {"close": True}
    opened: list[int] = []

    def open_file(path: Path) -> Failing:
        opened.append(1)
        if len(opened) == 2:
            plan["close"] = False  # the reopened file closes
        return Failing(path.open("ab"), plan)

    views = store(tmp_path, open_file=open_file)  # type: ignore[arg-type]
    for n in (1, 2, 3):
        views.receive(view(1, sync=True, execution=f"e{n}", data={"n": n}))
        views.commit("world", f"e{n}", (n * TICK, 0), n)
    views.close()
    found = lines(tmp_path)
    assert [row["data"] and row["data"]["n"] for row in found] == [1, 2, 3, None]
    assert found[-1]["sync"] is False and found[-1]["gap"] == 3
    assert views.dropped == 3
    assert views._budget.used == 0


def test_a_short_write_is_written_to_the_end(tmp_path: Path) -> None:
    class Short:
        def __init__(self, handle: IO[bytes]) -> None:
            self.handle = handle

        def write(self, data: bytes) -> int:
            return self.handle.write(bytes(data)[:5])

        def __getattr__(self, name: str) -> Any:
            return getattr(self.handle, name)

    views = store(tmp_path, open_file=lambda path: Short(path.open("ab")))  # type: ignore[arg-type,return-value]
    views.receive(view(1, sync=True))
    views.commit("world", "e1", (TICK, 0), 1)
    views.close()
    assert shape(lines(tmp_path)) == [(1, True, 0)]
    assert views.dropped == 0


# Sampling compares exact fractions -------------------------------------------------------


def test_sampling_never_keeps_two_views_closer_than_k(tmp_path: Path) -> None:
    views = plain(tmp_path, "sync=3/2", 1)  # one tick per second: 1.5 ticks
    for n, t in enumerate((0, 1, 2, 3), start=1):
        views.begin("world", f"e{n}")
        views.receive(view(1, sync=True, execution=f"e{n}", data={"n": n}))
        views.commit("world", f"e{n}", (t, 0), n)
    views.close()
    assert [row["data"]["n"] for row in lines(tmp_path)] == [1, 3]


def test_stored_lines_are_canonical_including_gap_and_null_data(tmp_path: Path) -> None:
    from awere.base.canonical import canonical_bytes
    from awere.base.viewfiles import stored

    views = store(tmp_path)
    format_name = 'frame, with "quotes"'
    views.receive(view(1, sync=True, format=format_name, data={"z": None, "a": 1}))
    views.receive(view(2, sync=False, format="other"))
    views.commit("world", "e1", (7, 0), 9)
    views.close()
    lines_ = (
        (tmp_path / "views/attempt-1/world.jsonl")
        .read_bytes()
        .splitlines(keepends=True)
    )
    assert len(lines_) == 2
    for line in lines_:
        document = stored(line, "test")
        assert line == canonical_bytes(document) + b"\n"
    assert json.loads(lines_[1])["data"] is None
    assert json.loads(lines_[1])["gap"] > 0


@pytest.mark.parametrize("gap", [0, -1, True, 1.5])
def test_stored_gap_is_a_positive_integer(gap: object) -> None:
    from awere.base.viewfiles import ViewsUnreadable, stored

    line = {
        "format": "f",
        "version": 1,
        "commit": 1,
        "position": [0, 0],
        "sequence": 1,
        "sync": True,
        "gap": gap,
        "data": None,
    }
    with pytest.raises(ViewsUnreadable):
        stored(json.dumps(line, separators=(",", ":")).encode() + b"\n", "test")


@pytest.mark.parametrize("with_gap", [False, True])
def test_stored_lines_require_canonical_key_order(with_gap: bool) -> None:
    from awere.base.canonical import canonical_bytes
    from awere.base.viewfiles import ViewsUnreadable, stored

    earlier: dict[str, object] = {
        "format": "f",
        "version": 1,
        "commit": 1,
        "position": [0, 0],
        "sequence": 1,
        "sync": True,
    }
    if with_gap:
        earlier["gap"] = 1
    earlier["data"] = {"a": 1, "b": 2}

    assert stored(canonical_bytes(earlier) + b"\n", "test") == earlier
    with pytest.raises(ViewsUnreadable, match="a line is not canonical JSON"):
        stored(json.dumps(earlier, separators=(",", ":")).encode() + b"\n", "test")


@pytest.mark.parametrize(
    "line",
    [
        b'{"commit":1,"data":null,"extra":99,"format":"f","position":[0,0],'
        b'"sequence":1,"sync":true,"version":1}\n',
        b'{"commit": 1,"data":null,"format":"f","position":[0,0],"sequence":1,'
        b'"sync":true,"version":1}\n',
        b'{"commit":1,"data":{"b":1,"a":2},"format":"f","position":[0,0],'
        b'"sequence":1,"sync":true,"version":1}\n',
        b'{"commit":1,"data":"\\u0061","format":"f","position":[0,0],'
        b'"sequence":1,"sync":true,"version":1}\n',
    ],
    ids=["extra member", "whitespace", "unsorted data", "escaped text"],
)
def test_a_stored_line_has_its_members_only_in_canonical_form(line: bytes) -> None:
    """The members of S8 8.2.3 item 3 and canonical JSON."""
    from awere.base.viewfiles import ViewsUnreadable, stored

    with pytest.raises(ViewsUnreadable):
        stored(line, "test")


@pytest.mark.parametrize("failures", [1, 2, 3])
def test_failed_seed_preserves_gap(tmp_path: Path, failures: int) -> None:
    attempts = 0

    def flaky(path: Path) -> IO[bytes]:
        nonlocal attempts
        attempts += 1
        if attempts <= failures:
            raise OSError("disk full")
        return path.open("ab")

    views = store(tmp_path, open_file=flaky)
    for n in range(1, 4):
        views.receive(view(n, sync=n > 1))
    views.commit("world", "e1", (0, 0), 1)
    views.close()
    assert views.dropped == 1 + min(failures, 2)
    if failures < 3:
        assert sum(line.get("gap", 0) for line in lines(tmp_path)) == views.dropped


def test_closing_gap_uses_declared_version_and_follows_ordinary_views(tmp_path):
    from dataclasses import replace

    from awere.attempt.viewreader import ViewTail, iter_items
    from awere.base.viewfiles import directory_files

    views = store(tmp_path, budget=1024)
    views.receive(view(1, format="gap", version=3, size=8192))
    views.commit("world", "e1", (2, 0), 2)
    views.receive(view(1, execution="e2", format="visible", sync=True))
    views.commit("world", "e2", (4, 0), 4)
    views.receive(replace(view(1, format="later", sync=True), instance="z"))
    views.commit("z", "e1", (6, 0), 6)
    settle(views, 2)
    files = directory_files(tmp_path / "views", "R")
    tail = ViewTail()
    chain = {"R:attempt-1": None}
    ordinary = tail.poll(lambda: files, chain)
    views.close()
    followed = ordinary + tail.poll(lambda: files, chain)
    after_close = list(iter_items(files, chain))
    assert [
        (item.format, item.version, item.commit, item.sequence) for item in after_close
    ] == [
        ("visible", 1, 4, 1),
        ("later", 1, 6, 1),
        ("gap", 3, 2, 0),
    ]
    assert after_close == followed == ViewTail().poll(lambda: files, chain)
