"""Test flush rules, group commits and crash recovery (S7 7.7).

The run journal records writes before a controller makes calls. A child process
with a long flush window lets the crash test check those records after it dies.
"""

from __future__ import annotations

import asyncio
import dataclasses
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from awere import runs
from awere.attempt.lockspec import scheduler_spec
from awere.attempt.preparation import start_run
from awere.attempt.records import (
    ATTEMPT_STARTED,
    CHECKPOINT_PUBLISHED,
    DURABLE_RECORD_TYPES,
    FRAMEWORK_EVENT,
    Record,
)
from awere.attempt.store import RunStore
from awere.attempt.values import AttemptEngineering
from awere.storage import LocalStorage
from awere.storage.composition.local import ALWAYS_DURABLE_RECORD_TYPES
from awere.values.common import FrozenMap
from awere.values.recording import ConsistentPrefix
from awere.values.storage import JournalStreamId
from tests.integration.test_independent_verifier import verify
from tests.support.run_fakes import fake_lock, fake_policy
from tests.support.run_runs import pool_for
from tests.unit.test_sched_properties import FAMILIES

pytestmark = pytest.mark.integration

ROOT = Path(__file__).parents[2]
STREAM = JournalStreamId("journal:R:attempt-1")


def _append(storage: LocalStorage, record_type: str = FRAMEWORK_EVENT) -> None:
    with storage._transaction() as transaction:
        transaction.journal.append(STREAM, record_type, FrozenMap({"value": 1}))


@pytest.fixture
def fsyncs(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Count the write-ahead-log flushes of this process."""
    calls: list[int] = []
    real = os.fsync

    def counting(descriptor: int) -> None:
        calls.append(descriptor)
        real(descriptor)

    monkeypatch.setattr(os, "fsync", counting)
    return calls


def _flusher_alive(storage: LocalStorage) -> bool:
    # Only this storage's flusher: another test that leaked a store must not fail this one.
    flusher = storage._flusher
    return flusher is not None and flusher.is_alive()


def test_the_record_types_the_run_store_flushes_at_once_are_the_storage_rule() -> None:
    assert {r for r in ALWAYS_DURABLE_RECORD_TYPES if r.startswith("run.")} == set(
        DURABLE_RECORD_TYPES
    )
    assert CHECKPOINT_PUBLISHED in DURABLE_RECORD_TYPES
    assert FRAMEWORK_EVENT not in DURABLE_RECORD_TYPES


def test_strict_durability_flushes_every_commit(
    tmp_path: Path, fsyncs: list[int]
) -> None:
    with LocalStorage(tmp_path / "store") as storage:
        storage.configure_durability("strict")
        # SQLite only writes; AWERE flushes the write-ahead log explicitly.
        assert (
            storage.sqlite_connection.execute("PRAGMA synchronous").fetchone()[0] == 1
        )
        for count in range(1, 4):
            _append(storage)
            assert storage.unsynced_commits == 0
            assert len(fsyncs) == count
        # Every transaction counts under strict, journal records or not.
        storage.execute_write(lambda: None)
        assert len(fsyncs) == 4
        assert not _flusher_alive(storage)


def test_strict_group_commit_shares_one_flush(
    tmp_path: Path, fsyncs: list[int]
) -> None:
    with LocalStorage(tmp_path / "store") as storage:
        storage.configure_durability("strict")
        with storage.group_commit():
            for count in range(1, 6):
                _append(storage)
                assert storage.unsynced_commits == count
            with storage.group_commit():
                _append(storage)
            # Only the outermost group flushes.
            assert storage.unsynced_commits == 6
            assert fsyncs == []
        assert storage.unsynced_commits == 0
        assert len(fsyncs) == 1
        # A mandatory record inside a group is flushed at once, with the
        # commits before it.
        with storage.group_commit():
            _append(storage)
            _append(storage, "run.failed")
            assert storage.unsynced_commits == 0
            assert len(fsyncs) == 2
        assert len(fsyncs) == 2
        # A failing group still flushes what it committed.
        with pytest.raises(RuntimeError), storage.group_commit():
            _append(storage)
            raise RuntimeError("step failed")
        assert storage.unsynced_commits == 0
    with LocalStorage(tmp_path / "store") as storage:
        assert len(storage.journal.read(STREAM)) == 9


def test_group_commit_does_not_flush_under_consistent_prefix(
    tmp_path: Path, fsyncs: list[int]
) -> None:
    with LocalStorage(tmp_path / "store") as storage:
        storage.configure_durability(ConsistentPrefix(100, 3600.0))
        with storage.group_commit():
            _append(storage)
        assert storage.unsynced_commits == 1
        assert fsyncs == []


def test_consistent_prefix_bounds_unflushed_commits(
    tmp_path: Path, fsyncs: list[int]
) -> None:
    with LocalStorage(tmp_path / "store") as storage:
        storage.configure_durability(ConsistentPrefix(3, 3600.0))
        assert (
            storage.sqlite_connection.execute("PRAGMA synchronous").fetchone()[0] == 1
        )
        assert _flusher_alive(storage)
        observed = []
        for _ in range(7):
            _append(storage)
            observed.append(storage.unsynced_commits)
        # Flushed once three journal commits are pending: never more.
        assert observed == [1, 2, 0, 1, 2, 0, 1]
        assert len(fsyncs) == 2
        # A transaction without journal records counts as well.
        storage.execute_write(lambda: None)
        assert storage.unsynced_commits == 2
    assert not _flusher_alive(storage)


def test_consistent_prefix_flushes_after_max_delay_without_further_commits(
    tmp_path: Path, fsyncs: list[int]
) -> None:
    with LocalStorage(tmp_path / "store") as storage:
        storage.configure_durability(ConsistentPrefix(1000, 0.05))
        started = time.monotonic()
        _append(storage)
        _append(storage)
        deadline = started + 10
        while storage.unsynced_commits and time.monotonic() < deadline:
            time.sleep(0.005)
        # The background flusher ran; nothing else touched the store.
        assert storage.unsynced_commits == 0
        assert time.monotonic() - started >= 0.05
        assert len(fsyncs) == 1
        # A commit that finds the oldest unflushed commit too old flushes inline.
        storage.configure_durability(ConsistentPrefix(1000, 3600.0))
        storage._stop_flusher()  # isolate the inline check from the flusher
        _append(storage)
        storage._oldest_unflushed_ns = time.monotonic_ns() - 3601 * 10**9
        _append(storage)
        assert storage.unsynced_commits == 0
        assert len(fsyncs) == 2


def test_switching_durability_flushes_and_stops_the_flusher(
    tmp_path: Path, fsyncs: list[int]
) -> None:
    with LocalStorage(tmp_path / "store") as storage:
        storage.configure_durability(ConsistentPrefix(100, 3600.0))
        _append(storage)
        assert storage.unsynced_commits == 1
        storage.configure_durability("strict")
        assert storage.unsynced_commits == 0
        assert len(fsyncs) == 1
        assert not _flusher_alive(storage)


@pytest.mark.parametrize("record_type", sorted(ALWAYS_DURABLE_RECORD_TYPES))
def test_consistent_prefix_flushes_mandatory_records_at_once(
    tmp_path: Path, record_type: str
) -> None:
    with LocalStorage(tmp_path / "store") as storage:
        storage.configure_durability(ConsistentPrefix(100, 3600.0))
        _append(storage)
        assert storage.unsynced_commits == 1
        _append(storage, record_type)
        assert storage.unsynced_commits == 0


def test_explicit_durable_request_and_close_sync(tmp_path: Path) -> None:
    with LocalStorage(tmp_path / "store") as storage:
        storage.configure_durability(ConsistentPrefix(100, 3600.0))
        _append(storage)
        # Checkpoint publication and external-operation transitions request this.
        with storage._transaction() as transaction:
            transaction.require_durable()
        assert storage.unsynced_commits == 0
        _append(storage)
        storage.sync()
        assert storage.unsynced_commits == 0
        _append(storage)
    # Reopened, every committed record is present (gap-free prefix).
    with LocalStorage(tmp_path / "store") as storage:
        assert [r.sequence for r in storage.journal.read(STREAM)] == [1, 2, 3]


def test_a_run_store_applies_the_mode_it_is_configured_with(
    tmp_path: Path, fsyncs: list[int]
) -> None:
    with RunStore(tmp_path / "strict") as store:
        store.configure_durability("strict")
        before = len(fsyncs)
        for _ in range(3):
            store.append("R:attempt-1", [Record(FRAMEWORK_EVENT, {"value": 1})])
        assert len(fsyncs) - before == 3
        store.append("R:attempt-1", [Record(CHECKPOINT_PUBLISHED, {})])
    with RunStore(tmp_path / "prefix") as store:
        store.configure_durability("consistent_prefix", max_commits=5, max_delay=3600.0)
        before = len(fsyncs)
        for _ in range(4):
            store.append("R:attempt-1", [Record(FRAMEWORK_EVENT, {"value": 1})])
        assert len(fsyncs) == before
        assert store.storage.unsynced_commits == 4
        # An operation that writes several records is one transaction: one flush.
        store.append(
            "R:attempt-1", [Record(FRAMEWORK_EVENT, {}), Record(FRAMEWORK_EVENT, {})]
        )
        assert store.storage.unsynced_commits == 0 or len(fsyncs) == before + 1


def _controller_durability(
    root: Path, durability: str, monkeypatch: pytest.MonkeyPatch
) -> tuple[int, int, str]:
    """Run a harness scenario under a durability mode; return (flushes, records, journaled mode)."""
    scenario = FAMILIES["graph"](2)
    names = {d.name for d in scenario.spec.instances}
    policy = dataclasses.replace(
        fake_policy(scenario.spec, snapshot=names), durability=durability
    )
    lock = dataclasses.replace(fake_lock(scenario.spec), durability=durability)
    flushes: list[int] = []
    real = os.fsync

    def counting(descriptor: int) -> None:
        flushes.append(descriptor)
        real(descriptor)

    async def no_sleep(seconds: float) -> None:
        del seconds

    async def main() -> None:
        controller = await start_run(
            root,
            "R",
            lock,
            scheduler_spec(lock),
            policy,
            pool_for(scenario),
            engineering=AttemptEngineering(backoff_base=0.0),
            sleep=no_sleep,
        )
        await controller.run()
        controller.store.close()

    with monkeypatch.context() as scoped:
        scoped.setattr(os, "fsync", counting)
        asyncio.run(main())
    with RunStore(root, read_only=True) as store:
        ((attempt, _),) = store.attempts()
        records = store.read(attempt)
    started = next(r for _, r in records if r.record_type == ATTEMPT_STARTED)
    return len(flushes), len(records), str(started.payload["durability"])


def test_a_controller_flushes_per_commit_under_strict_and_less_under_the_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    strict_flushes, strict_records, strict_mode = _controller_durability(
        tmp_path / "strict", "strict", monkeypatch
    )
    default_flushes, default_records, default_mode = _controller_durability(
        tmp_path / "default", "consistent_prefix", monkeypatch
    )
    assert (strict_mode, default_mode) == ("strict", "consistent_prefix")
    assert strict_records == default_records
    # Strict flushes at least once per operation that wrote records; the default
    # window flushes the mandatory records and the closing sync only.
    assert strict_flushes > default_flushes > 0
    assert strict_flushes >= strict_records // 4


_CHILD = """
import asyncio, dataclasses, sys
from pathlib import Path
from awere.attempt.controller import AttemptEngineering
from awere.attempt.lockspec import scheduler_spec
from awere.attempt.preparation import start_run
from awere.attempt.store import RunStore
from tests.support.run_fakes import FakePool, fake_lock, fake_policy
from tests.support.run_runs import durations_of
from tests.unit.test_sched_properties import FAMILIES

# A window so large that nothing is flushed during the run.
configure = RunStore.configure_durability
RunStore.configure_durability = lambda self, mode, **_: configure(
    self, mode, max_commits=1_000_000, max_delay=3600.0
)


class Printing(FakePool):
    async def _call(self, host, request, *, tag):
        print(request.execution, flush=True)
        return await super()._call(host, request, tag=tag)


async def no_sleep(seconds):
    pass


async def main():
    scenario = FAMILIES["graph"](int(sys.argv[2]))
    names = {d.name for d in scenario.spec.instances}
    pool = Printing(scenario.make, scenario.groups, durations=durations_of(scenario))
    lock = fake_lock(scenario.spec)
    controller = await start_run(
        Path(sys.argv[1]), "R", lock, scheduler_spec(lock),
        fake_policy(scenario.spec, snapshot=names), pool,
        engineering=AttemptEngineering(backoff_base=0.0), sleep=no_sleep,
    )
    await controller.run()
    print("finished", flush=True)
    await asyncio.Event().wait()


asyncio.run(main())
"""


def test_a_killed_controller_leaves_the_write_ahead_record_of_every_call_it_made(
    tmp_path: Path,
) -> None:
    """SIGKILL the controller while it still has unflushed commits; reopen; nothing lost.

    Nothing is flushed during the run (the window is raised so far), so a
    call's record survives only because each commit is handed to the operating
    system before the call is made."""
    environment = dict(os.environ)
    environment["PYTHONPATH"] = os.pathsep.join(
        [str(ROOT), str(ROOT / "src"), environment.get("PYTHONPATH", "")]
    )
    store = tmp_path / "store"
    process = subprocess.Popen(
        [sys.executable, "-c", _CHILD, str(store), "3"],
        stdout=subprocess.PIPE,
        text=True,
        cwd=ROOT,
        env=environment,
        start_new_session=True,
    )
    made: list[str] = []
    try:
        assert process.stdout is not None
        for line in process.stdout:
            text = line.strip()
            if text == "finished":
                break
            made.append(text)
        os.kill(process.pid, signal.SIGKILL)
        assert process.wait(10) == -signal.SIGKILL
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
    assert len(made) >= 5
    with RunStore(store, read_only=True) as opened:
        ((attempt, _),) = opened.attempts()
        records = opened.read(attempt)
        journaled = {
            str(r.payload["execution"])
            for _, r in records
            if r.record_type == "run.called"
        }
    assert set(made) <= journaled
    sequences = [sequence for sequence, _ in records]
    assert sequences == list(range(1, len(records) + 1))
    archive = tmp_path / "killed.awere-run"
    runs.export(store, archive)
    status, report = verify(archive)
    assert status == 0, report
    with runs.open_run(archive) as history:
        assert history.trajectory_digest() == report["trajectory_digest"]
