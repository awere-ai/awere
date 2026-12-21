"""Publication interleavings through the experiment and run stores."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from concurrent.futures import Future
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from threading import Thread

import pytest

from awere import runs
from awere.attempt.preparation import find_checkpoint
from awere.attempt.store import RunStore, cited_object_from
from awere.base.canonical import canonical_bytes
from awere.base.refusal import Refused
from awere.experiment import exchange, operations
from awere.experiment.directory import Experiment, LockMode
from awere.export.experiment_export import ExperimentExport
from awere.localrun.run import LocalRun
from awere.lock.lock import Lock
from tests.support import run_runs
from tests.support.lock_fixtures import run_spec
from tests.support.run_fixture import paged_run, starting_restore
from tests.unit.test_runs_fakes import FAMILIES, live_run, make_pool

pytestmark = pytest.mark.integration


def test_export_stages_one_committed_prefix_during_a_new_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    experiment = Experiment.create(tmp_path / "project")
    run_id, path = experiment.new_run_directory("working")
    fixture = paged_run(path, run_id, checkpoints=1)
    interleaved = False

    # The run member holds a read transaction when its exporter starts writing.
    from awere.export import construction

    write = construction._Exporter.write

    def append_attempt(exporter: construction._Exporter, target: Path):
        nonlocal interleaved
        if not interleaved:
            interleaved = True
            # Pin the SQLite view before the later metadata commit.
            exporter.stores[0].metadata.list(construction.MetadataKind.ATTEMPT)
            writer.new_attempt(starting_restore(writer))
        return write(exporter, target)

    monkeypatch.setattr(construction._Exporter, "write", append_attempt)
    with RunStore(fixture.store) as writer:
        report = exchange.export_experiment(experiment, tmp_path / "export.awere-exp")
    with ExperimentExport(report.path) as exported:
        (entry,) = exported.verified.runs
        member = tmp_path / "member.awere-run"
        exported.copy_to(entry.path, member)
    with runs.open_run(member) as history:
        assert len(history.attempts()) == 1
    with RunStore(fixture.store, read_only=True) as store:
        assert len(store.attempts()) == 2


def test_gc_waits_until_a_start_has_rooted_its_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    experiment = Experiment.create(tmp_path / "project")
    data = tmp_path / "dataset"
    data.mkdir()
    (data / "values").write_text("dataset")
    installed = experiment.install_data(data)
    assert installed.digest is not None
    digest = installed.digest
    source = tmp_path / "spec.json"
    spec = run_spec({})
    spec["components"] = {}
    source.write_bytes(canonical_bytes(spec))
    original_lock = run_runs.fake_lock

    def with_binding(*args, **kwargs) -> Lock:
        lock = original_lock(*args, **kwargs)
        return replace(
            lock,
            instances={
                key: replace(
                    value,
                    data_bindings={"input": {"digest": digest}},
                    port_kinds={},
                    deterministic=True,
                )
                for key, value in lock.instances.items()
            },
        )

    async def exercise() -> None:
        scenario = FAMILIES["graph"](1)
        entered = asyncio.Event()
        proceed = asyncio.Event()

        async def start(_spec, directory: Path, *, run_id: str, **_kwargs) -> LocalRun:
            entered.set()
            await proceed.wait()
            return (
                await live_run(directory, scenario, make_pool(scenario), run_id=run_id)
            )._local

        monkeypatch.setattr(run_runs, "fake_lock", with_binding)
        monkeypatch.setattr(operations, "begin_start", start)
        starting = asyncio.create_task(operations.start(experiment, source))
        await entered.wait()
        collected: Future[operations.GarbageReport] = Future()

        def collect() -> None:
            try:
                collected.set_result(operations.gc(experiment, confirm=True))
            except BaseException as error:
                collected.set_exception(error)

        collector = Thread(target=collect, daemon=True)
        collector.start()
        try:
            await asyncio.sleep(0.03)
            assert not collected.done()
        finally:
            proceed.set()
        try:
            async with await asyncio.wait_for(starting, 5):
                report = collected.result(timeout=5)
                assert digest not in report.data
                assert installed.path.is_dir()
        finally:
            collector.join(timeout=5)

    asyncio.run(exercise())


def test_restore_revalidates_latest_attempt_after_staging(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    experiment = Experiment.create(tmp_path / "project")
    run_id, path = experiment.new_run_directory("working")
    fixture = paged_run(path, run_id, checkpoints=1)
    with runs.open_run(path) as history:
        checkpoint = history.checkpoints()[0].name
    original = Experiment.async_lock

    @asynccontextmanager
    async def interleave(self: Experiment, mode: LockMode) -> AsyncIterator[None]:
        if mode == "exclusive":
            with RunStore(fixture.store) as writer:
                writer.new_attempt(starting_restore(writer))
        async with original(self, mode):
            yield

    from types import SimpleNamespace

    with RunStore(fixture.store, read_only=True) as store:
        expected = operations._base(store, checkpoint)
        listed = find_checkpoint(store, checkpoint)
        attempt = store.attempt(listed.attempt_id)
        lock = Lock.from_document(store.get_json(cited_object_from(attempt["lock"])))

    local = SimpleNamespace(
        planner=SimpleNamespace(resolver=None, fetch_images=lambda: None),
        prepared=SimpleNamespace(base_lock=lock, planned=SimpleNamespace(lock=lock)),
    )

    class Staged:
        def revalidate(self) -> None:
            pass

        def before_record(self) -> None:
            pytest.fail("the restore base changed before publication")

        def with_notice(self, result: runs.Run) -> runs.Run:
            return result

    monkeypatch.setattr(Experiment, "async_lock", interleave)
    monkeypatch.setattr(
        operations, "_prepare_restore", lambda *a, **k: (local, path, expected)
    )
    monkeypatch.setattr(operations, "_stage_publication", lambda *a, **k: Staged())
    with pytest.raises(Refused) as error:
        asyncio.run(
            operations.restore(
                experiment,
                run_id,
                checkpoint=checkpoint,
                changes=[runs.Rebind("c0", tmp_path / "rebind")],
            )
        )
    assert error.value.refusal.code == "experiment_changed"
    assert not experiment.journal_path.exists()


def test_abandoned_start_does_not_block_export(tmp_path: Path) -> None:
    from awere.base.experiment_layout import STORE, STORE_MARKER

    experiment = Experiment.create(tmp_path / "project")
    _, directory = experiment.new_run_directory("interrupted")
    (directory / STORE).mkdir()
    (directory / STORE / STORE_MARKER).touch()

    report = exchange.export_experiment(
        experiment, tmp_path / "complete", complete=True
    )
    assert report.runs == ()
    assert report.inventory["protect_data"] is False


@pytest.mark.parametrize("database", ["missing", "empty", "initialized"])
def test_gc_removes_abandoned_start_and_collects_pool(
    tmp_path: Path, database: str
) -> None:
    from awere.base.experiment_layout import STORE, STORE_MARKER

    experiment = Experiment.create(tmp_path / "project")
    data = tmp_path / "data"
    data.mkdir()
    (data / "file").write_text("disposable")
    installed = experiment.install_data(data)
    _, directory = experiment.new_run_directory("interrupted")
    if database == "empty":
        (directory / STORE).mkdir()
        (directory / STORE / STORE_MARKER).touch()
    elif database == "initialized":
        with RunStore(directory / STORE):
            pass

    operations.gc(experiment)
    assert directory.exists()
    assert installed.path.is_dir()
    report = operations.gc(experiment, confirm=True)
    assert report.deleted
    assert not directory.exists()
    assert not installed.path.exists()


def test_experiment_gc_recovers_a_store_before_collecting(tmp_path: Path) -> None:
    from awere.base.experiment_layout import DATABASE_FILENAME
    from tests.integration.test_store_read_only import Writer

    experiment = Experiment.create(tmp_path / "project")
    run_id, directory = experiment.new_run_directory("crashed")
    fixture = paged_run(directory, run_id, checkpoints=1)
    writer = Writer(fixture.store, tmp_path / "control")
    try:
        assert writer.pause() > 0
    finally:
        writer.kill()
    (fixture.store / (DATABASE_FILENAME + "-shm")).unlink()
    with pytest.raises(Refused, match="store_needs_recovery"):
        runs.open_run(directory)

    operations.gc(experiment, confirm=True)

    with runs.open_run(directory) as history:
        assert history.run_id == run_id


@pytest.mark.parametrize("after_wal_setup", [False, True])
def test_killing_a_starter_releases_its_directory_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, after_wal_setup: bool
) -> None:
    import fcntl
    import os
    import signal

    from awere.base.experiment_layout import STORE, STORE_MARKER
    from awere.storage.backend.sqlite import SQLiteDatabase

    experiment = Experiment.create(tmp_path / "project")
    source = tmp_path / "spec.json"
    document = run_spec({})
    document["components"] = {}
    source.write_bytes(canonical_bytes(document))

    def kill_before_layout(database: SQLiteDatabase) -> None:
        assert database.connection.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert (
            database.connection.execute("SELECT name FROM sqlite_master").fetchall()
            == []
        )
        os.kill(os.getpid(), signal.SIGKILL)

    async def kill_at_store_creation(_spec, directory: Path, **_kwargs) -> runs.Run:
        descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            with pytest.raises(BlockingIOError):
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(descriptor)
        if after_wal_setup:
            monkeypatch.setattr(SQLiteDatabase, "_create_layout", kill_before_layout)
            with RunStore(directory / STORE):
                pass
        else:
            (directory / STORE).mkdir()
            (directory / STORE / STORE_MARKER).touch()
            os.kill(os.getpid(), signal.SIGKILL)
        raise AssertionError("SIGKILL did not terminate the starter")

    monkeypatch.setattr(operations, "begin_start", kill_at_store_creation)
    pid = os.fork()
    if pid == 0:
        try:
            asyncio.run(operations.start(experiment, source))
        finally:
            os._exit(7)
    _, status = os.waitpid(pid, 0)
    assert os.WIFSIGNALED(status) and os.WTERMSIG(status) == signal.SIGKILL
    (abandoned,) = experiment.runs_directory.iterdir()

    report = exchange.export_experiment(
        experiment, tmp_path / "complete", complete=True
    )
    assert report.runs == ()
    assert report.inventory["protect_data"] is False
    operations.gc(experiment, confirm=True)
    assert not abandoned.exists()


def test_two_readers_can_probe_an_abandoned_start(tmp_path: Path) -> None:
    from awere.experiment.directory import directory_lock

    experiment = Experiment.create(tmp_path / "project")
    _, abandoned = experiment.new_run_directory("interrupted")
    with directory_lock(abandoned, "shared"):
        assert experiment.start_status(abandoned) == "abandoned"
        assert experiment.start_status(abandoned, remove=True) == "live"
        assert abandoned.is_dir()
    assert experiment.start_status(abandoned, remove=True) == "abandoned"
    assert not abandoned.exists()


def test_unrecognized_store_version_is_not_an_abandoned_start(tmp_path: Path) -> None:
    import sqlite3
    from contextlib import closing

    from awere.base.experiment_layout import STORE, STORE_MARKER

    experiment = Experiment.create(tmp_path / "project")
    _, directory = experiment.new_run_directory("unrecognized")
    store = directory / STORE
    with RunStore(store):
        pass
    with closing(sqlite3.connect(store / STORE_MARKER)) as database, database:
        database.execute("UPDATE store_layout SET version = 999")

    assert experiment.start_status(directory) is None
    report = exchange.export_experiment(experiment, tmp_path / "export")
    assert report.runs == ()
    assert report.inventory["protect_data"] is True
    assert [notice.code for notice in report.notices] == ["version_unsupported"]
    with pytest.raises(Refused, match="export_incomplete"):
        exchange.export_experiment(experiment, tmp_path / "complete", complete=True)
    operations.gc(experiment, confirm=True)
    assert directory.exists()


def test_confirmed_gc_removes_an_unreferenced_data_tree(
    tmp_path: Path,
) -> None:
    project = Experiment.create(tmp_path / "project")
    data = tmp_path / "source"
    data.mkdir()
    (data / "file").write_text("only copy")
    installed = project.install_data(data)
    assert (installed.path / "file").is_file()
    operations.gc(project, confirm=True)
    assert not installed.path.exists()
