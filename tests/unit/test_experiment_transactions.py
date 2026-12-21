"""Install journal vectors, release publication faults and experiment readers."""

from __future__ import annotations

import asyncio
import errno
import fcntl
import json
import os
import signal
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from threading import Barrier, Event, Lock
from typing import Any, Literal

import pytest

from awere.base.canonical import canonical_bytes
from awere.base.digest import sha256_text
from awere.base.filesystem import remove_tree
from awere.base.refusal import Refused
from awere.base.refusing import refuse
from awere.base.schema import read_schema, validate
from awere.cli import main
from awere.directories.verification import verification_record
from awere.experiment import exchange, installing, operations, removal, transaction
from awere.experiment.directory import Experiment
from awere.release.packing import pack
from awere.release.reader import Release, verify
from tests.support.cli_documents import check
from tests.support.lock_fixtures import instance, run_spec
from tests.unit.test_release import VECTORS as RELEASES
from tests.unit.test_release import _input, _layout

SPEC = Path(__file__).parents[2] / "spec"
VECTORS = json.loads((SPEC / "vectors/install-journal-1.json").read_bytes())["cases"]

INDEX_UPDATES = json.loads((SPEC / "vectors/experiment-index-1.json").read_bytes())[
    "update_refusals"
]


@pytest.fixture
def release(tmp_path: Path) -> Path:
    folder = tmp_path / "release"
    _layout(folder, _input(RELEASES["cases"][0]))
    return folder


@pytest.mark.parametrize("case", VECTORS, ids=lambda item: item["name"])
def test_journal_vector(tmp_path: Path, case: dict[str, Any]) -> None:
    experiment = Experiment.create(tmp_path / "project")
    for member, key in (
        (transaction.INDEX, "index"),
        (transaction.NEXT_INDEX, "next_index"),
    ):
        path = experiment.root / member
        if case[key] is None:
            path.unlink(missing_ok=True)
        else:
            path.write_text(case[key])
    raw = case["journal"]
    experiment.journal_path.write_bytes(canonical_bytes(raw))
    digest = "sha256:" + "a" * 64
    present = experiment.pool.directory / operations.pool_name(digest)
    if case["present"]:
        present.mkdir()
    wanted = case["expected"]
    if "code" in wanted:
        with pytest.raises(Refused) as error, experiment.lock("shared"):
            pytest.fail("invalid journal admitted")
        assert error.value.refusal.code == wanted["code"]
        return
    schema = read_schema(SPEC / "schema/awere/schemas/install-journal-1.0.json")
    assert validate(schema, raw) == raw
    with experiment.lock("shared"):
        assert (experiment.pool.path(digest) is not None) == wanted["visible"]
        expected = (
            case["next_index"]
            if raw["state"] == "committed" and case["next_index"] is not None
            else case["index"]
        )
        assert operations.held_view(experiment).index == (
            None if expected is None else expected.encode()
        )
    with experiment.lock("exclusive"):
        assert not experiment.journal_path.exists()
        assert not (experiment.root / transaction.NEXT_INDEX).exists()
        assert present.exists() == wanted["visible"]


def _fault(
    monkeypatch: pytest.MonkeyPatch, phase: str, failure: Callable[[], None]
) -> None:
    sync = transaction._sync
    marker = transaction._replace_journal
    rename = transaction.rename_new
    recover = transaction._recover
    stage_release = installing._stage_release

    def stage(*args, **kwargs):
        placed = stage_release(*args, **kwargs)
        if phase == "staged":
            failure()
        return placed

    def replace_journal(root: Path, source: Path) -> None:
        if phase == "stage" and source.name == "prepared.json":
            failure()
        if phase == "before-commit" and source.name == "committed.json":
            failure()
        marker(root, source)
        if phase == "commit" and source.name == "committed.json":
            failure()

    def rename_entry(source: Path, target: Path) -> None:
        if phase == "prepare":
            failure()
        rename(source, target)
        if phase == "place":
            failure()

    def sync_file(path: Path) -> None:
        sync(path)
        if (phase == "next-index" and path.name == transaction.NEXT_INDEX) or (
            phase == "promote" and path.name == transaction.INDEX
        ):
            failure()

    def finish(root: Path, journal: transaction.Journal, *, promote: bool) -> None:
        if phase == "finish" and journal.state == "committed":
            failure()
        recover(root, journal, promote=promote)

    monkeypatch.setattr(transaction, "_recover", finish)
    monkeypatch.setattr(transaction, "_sync", sync_file)
    monkeypatch.setattr(transaction, "_replace_journal", replace_journal)
    monkeypatch.setattr(transaction, "rename_new", rename_entry)
    monkeypatch.setattr(installing, "_stage_release", stage)


@pytest.mark.parametrize("tracked", [False, True], ids=["new-index", "same-index"])
@pytest.mark.parametrize(
    ("phase", "fault"),
    [
        (phase, fault)
        for phase in (
            "staged",
            "stage",
            "prepare",
            "place",
            "next-index",
            "before-commit",
        )
        for fault in ("io", "kill", "refusal")
    ]
    + [
        (phase, fault)
        for phase in ("commit", "finish", "promote")
        for fault in ("io", "kill")
    ],
)
def test_release_faults_at_publication_boundaries(
    tmp_path: Path,
    release: Path,
    monkeypatch: pytest.MonkeyPatch,
    tracked: bool,
    fault: str,
    phase: str,
) -> None:
    experiment = Experiment.create(tmp_path / "project")
    if tracked:
        assert experiment.install_path(release).state == "installed"
        for digest in experiment.pool.packages():
            experiment.pool.remove(digest)
        remove_tree(experiment.schema_pool.directory)
    old_index = experiment.index_path.read_bytes()
    committed = phase in ("commit", "finish", "promote")
    expected_count = len(
        {component.digest for component in verify(release).components.values()}
    )
    if fault == "kill":

        def kill() -> None:
            os.kill(os.getpid(), signal.SIGKILL)

        with monkeypatch.context() as patch:
            _fault(patch, phase, kill)
            pid = os.fork()
            if pid == 0:
                try:
                    experiment.install_path(release)
                finally:
                    os._exit(7)
            _, status = os.waitpid(pid, 0)
            assert os.WIFSIGNALED(status) and os.WTERMSIG(status) == signal.SIGKILL
    elif fault == "io":

        def io() -> None:
            raise OSError(errno.EIO, "injected disk failure")

        with monkeypatch.context() as patch:
            _fault(patch, phase, io)
            if phase in ("finish", "promote"):
                assert (
                    experiment.install_path(release).notice
                    == transaction.CLEANUP_PENDING
                )
            else:
                with pytest.raises(Refused) as error:
                    experiment.install_path(release)
                assert error.value.refusal.code == (
                    "install_outcome_unknown" if phase == "commit" else "install_failed"
                )
    else:

        def reject() -> None:
            refuse("test_refusal", "publishing release", "injected refusal", "retry")

        with monkeypatch.context() as patch:
            _fault(patch, phase, reject)
            with pytest.raises(Refused, match="test_refusal"):
                experiment.install_path(release)
        assert not experiment.journal_path.exists()
        assert not (experiment.root / transaction.NEXT_INDEX).exists()
        assert not experiment.pool.packages()
        assert not experiment.schema_pool.entries()
    with experiment.lock("shared"):
        assert len(experiment.pool.packages()) == (expected_count if committed else 0)
        assert bool(experiment.schema_pool.entries()) == committed
        assert (operations.held_view(experiment).index == old_index) == (
            tracked or not committed
        )
    result = experiment.install_path(release)
    assert result.state == (
        "unchanged" if committed else "completed" if tracked else "installed"
    )
    assert not experiment.journal_path.exists()
    assert not (experiment.root / transaction.NEXT_INDEX).exists()
    assert not list(experiment.temporary_directory.iterdir())


@pytest.mark.parametrize("fault", ["io", "kill"])
def test_interrupted_rollback_is_repeated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    experiment = Experiment.create(tmp_path / "project")
    entries = tuple(
        transaction.Entry("components", f"sha256-{char * 64}") for char in "ab"
    )
    index = sha256_text(experiment.index_path.read_bytes())
    experiment.journal_path.write_bytes(
        transaction.Journal("prepared", index, index, entries).to_bytes()
    )
    for entry in entries:
        entry.target(experiment.root).mkdir()
    original = transaction.remove_tree

    def interrupt(path: Path) -> None:
        original(path)
        if fault == "kill":
            os.kill(os.getpid(), signal.SIGKILL)
        raise OSError(errno.EIO, "interrupted rollback")

    with monkeypatch.context() as patch:
        patch.setattr(transaction, "remove_tree", interrupt)
        if fault == "kill":
            pid = os.fork()
            if pid == 0:
                try:
                    with experiment.lock("exclusive"):
                        pass
                finally:
                    os._exit(7)
            _, status = os.waitpid(pid, 0)
            assert os.WIFSIGNALED(status) and os.WTERMSIG(status) == signal.SIGKILL
        else:
            with (
                pytest.raises(OSError, match="interrupted rollback"),
                experiment.lock("exclusive"),
            ):
                pytest.fail("rollback interruption was ignored")
    assert experiment.journal_path.exists()
    assert not entries[0].present(experiment.root) and entries[1].present(
        experiment.root
    )
    with experiment.lock("exclusive"):
        assert not any(entry.present(experiment.root) for entry in entries)
        assert not experiment.journal_path.exists()


def test_invalid_journal_refuses_locking_commands(
    tmp_path: Path, release: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from tests.support.run_fixture import paged_run

    experiment = Experiment.create(tmp_path / "project")
    run_id, path = experiment.new_run_directory("baseline")
    paged_run(path, run_id, checkpoints=1)
    bad = b"invalid journal"
    experiment.journal_path.write_bytes(bad)
    spec = tmp_path / "spec.json"
    spec.write_bytes(canonical_bytes(run_spec({"worker": instance()})))
    commands = [
        ["init", str(experiment.path)],
        ["install", str(release)],
        ["install", "--data", str(tmp_path)],
        ["remove", "component", "example.study@1.0.0"],
        ["remove", "data", "corpus"],
        ["import", str(tmp_path / "unknown")],
        ["run", "--plan", str(spec)],
        ["run", str(spec)],
        ["rerun", run_id],
        ["restore", run_id, "cp-1-1"],
        ["derive", run_id, "cp-1-1"],
        ["list", "schemas"],
        ["list", "components"],
        ["list", "data"],
        ["gc"],
        ["gc", "--confirm"],
        ["remove", "views", run_id],
        ["export", "experiment", "-o", str(tmp_path / "out.awere-exp")],
        ["gc", "--reconcile-journal"],
    ]
    for kind in ("spec", "change"):
        source = spec if kind == "spec" else tmp_path / "changes.json"
        if kind == "change":
            source.write_bytes(
                canonical_bytes(
                    {"format": "awere.change-set", "version": 1, "changes": []}
                )
            )
        commands += [
            ["add", kind, "baseline", str(source)],
            ["list", kind + "s"],
            ["show", kind, "baseline"],
            ["remove", kind, "baseline"],
        ]
    for args in commands:
        options = [] if args[0] == "init" else ["-e", str(experiment.path)]
        assert main([*args, *options, "--json"]) == 2, args
        result = json.loads(capsys.readouterr().out)
        assert result["refusals"][0]["code"] == "experiment_journal_invalid", args
        assert "--reconcile-journal" not in result["refusals"][0]["fix"]
        assert experiment.journal_path.read_bytes() == bad
    assert main(["list", "runs", "-e", str(experiment.path), "--json"]) == 0


def test_reconcile_keeps_index(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    experiment = Experiment.create(tmp_path / "project")
    entry = transaction.Entry("data", "sha256-" + "a" * 64)
    entry.target(experiment.root).mkdir()
    index = experiment.index_path.read_bytes()
    journal = transaction.Journal("prepared", None, sha256_text(index), (entry,))
    experiment.journal_path.write_bytes(journal.to_bytes())
    command = ["gc", "--reconcile-journal", "-e", str(experiment.path), "--json"]
    assert main(command) == 0
    report = json.loads(capsys.readouterr().out)
    check(report)
    assert report["reconciled"]
    assert report["recovery"] == {
        "journal": "prepared",
        "rolled_back_entries": 1,
        "next_index": "unchanged",
        "abandoned_entries": 0,
    }
    assert experiment.index_path.read_bytes() == index
    assert not experiment.journal_path.exists()
    assert not entry.present(experiment.root)
    experiment.journal_path.write_bytes(
        replace(journal, state="committed", entries=()).to_bytes()
    )
    (experiment.root / transaction.NEXT_INDEX).write_bytes(b"damaged")
    assert main(command) == 0
    assert json.loads(capsys.readouterr().out)["recovery"] == {
        "journal": "committed",
        "rolled_back_entries": 0,
        "next_index": "removed",
        "abandoned_entries": 0,
    }
    assert experiment.index_path.read_bytes() == index
    assert not (experiment.root / transaction.NEXT_INDEX).exists()

    for json_output in (False, True):
        stage = experiment.root / "tmp" / "stage-abandoned"
        stage.mkdir(parents=True)
        assert main(command if json_output else command[:-1]) == 0
        output = capsys.readouterr().out
        if json_output:
            report = json.loads(output)
            assert not report["reconciled"]
            assert report["recovery"]["abandoned_entries"] == 1
        else:
            assert "removed 1 abandoned staging entries" in output
        assert not stage.exists()


@pytest.mark.parametrize("promote", [False, True])
def test_reconcile_committed_index_with_an_absent_entry(
    tmp_path: Path, promote: bool
) -> None:
    experiment = Experiment.create(tmp_path / "project")
    old = experiment.index_path.read_bytes()
    new = canonical_bytes(
        json.loads(old)
        | {"data": [{"digest": "sha256:" + "a" * 64, "names": ["dataset"]}]}
    )
    entry = transaction.Entry("data", "sha256-" + "a" * 64)
    journal = transaction.Journal(
        "committed", sha256_text(old), sha256_text(new), (entry,)
    )
    experiment.journal_path.write_bytes(journal.to_bytes())
    path = (
        experiment.root / transaction.NEXT_INDEX if promote else experiment.index_path
    )
    path.write_bytes(new)
    with pytest.raises(Refused, match="a committed pool entry is missing"):
        with experiment.lock("exclusive"):
            pytest.fail("normal recovery admitted a missing entry")
    assert operations.reconcile_journal(experiment)
    assert not experiment.journal_path.exists()
    assert not (experiment.root / transaction.NEXT_INDEX).exists()
    assert experiment.index_path.read_bytes() == new
    [dataset] = operations.list_pool(experiment, "data")
    assert dataset["state"] == "absent"


def test_no_writer_promotes_over_an_unrelated_index(tmp_path: Path) -> None:
    experiment = Experiment.create(tmp_path / "project")
    old = experiment.index_path.read_bytes()
    new = b"a new index"
    journal = transaction.Journal("committed", sha256_text(old), sha256_text(new), ())
    experiment.journal_path.write_bytes(journal.to_bytes())
    next_index = experiment.root / transaction.NEXT_INDEX
    next_index.write_bytes(new)
    experiment.index_path.write_bytes(b"an unrelated index")
    with pytest.raises(Refused) as writer, experiment.lock("exclusive"):
        pytest.fail("normal recovery admitted an unrelated index")
    with pytest.raises(Refused) as reconcile:
        operations.reconcile_journal(experiment)
    for error in (writer, reconcile):
        assert error.value.refusal.code == "experiment_journal_invalid"
        assert "restore index.json" in error.value.refusal.fix
        assert "--reconcile-journal" not in error.value.refusal.fix
    assert experiment.index_path.read_bytes() == b"an unrelated index"
    assert next_index.read_bytes() == new
    assert experiment.journal_path.read_bytes() == journal.to_bytes()


def test_writer_recovers_despite_inherited_reader_view(tmp_path: Path) -> None:
    experiment = Experiment.create(tmp_path / "project")
    with transaction.hold_view(experiment.root) as inherited:
        journal = transaction.Journal(
            "prepared",
            sha256_text(experiment.index_path.read_bytes()),
            sha256_text(transaction.EMPTY_INDEX),
            (),
        )
        experiment.journal_path.write_bytes(journal.to_bytes())
        abandoned = experiment.root / "tmp" / "stage-abandoned"
        abandoned.mkdir(parents=True)
        with experiment.lock("shared"):
            assert operations.held_view(experiment) is inherited
        assert experiment.journal_path.exists()
        with experiment.lock("exclusive"):
            assert operations.held_view(experiment) is not inherited
            assert not experiment.journal_path.exists()
            assert not abandoned.exists()


def test_staging_cleanup_does_not_wait_for_live_lock(tmp_path: Path) -> None:
    experiment = Experiment.create(tmp_path / "project")
    abandoned = experiment.temporary_directory / "stage-abandoned"
    abandoned.mkdir(parents=True)
    (abandoned / "live").touch()
    with transaction.staging(experiment.root) as live, experiment.lock("exclusive"):
        assert live.exists()
        assert not abandoned.exists()
    assert not live.exists()


@pytest.mark.parametrize("conflict", [False, True])
def test_concurrent_installs_revalidate(
    tmp_path: Path, release: Path, monkeypatch: pytest.MonkeyPatch, conflict: bool
) -> None:
    experiment = Experiment.create(tmp_path / "project")
    other = release
    if conflict:
        other = tmp_path / "other"
        contents = deepcopy(_input(RELEASES["cases"][0]))
        _pack_changed(other, contents, "first")
    barrier = Barrier(2)
    guard = Lock()
    remaining = 2

    def together(path: Path, *, spool_directory: Path) -> Release:
        nonlocal remaining
        found = verify(path, spool_directory=spool_directory)
        with guard:
            remaining -= 1
            wait = remaining >= 0
        if wait:
            barrier.wait(timeout=15)
        return found

    monkeypatch.setattr(installing, "verify_release", together)

    def install(path: Path) -> str | None:
        try:
            return experiment.install_path(path).state
        except Refused as refused:
            return refused.refusal.code

    with ThreadPoolExecutor(2) as executor:
        initial, competing = (
            executor.submit(install, release),
            executor.submit(install, other),
        )
        assert {initial.result(), competing.result()} == {
            "installed",
            "component_version_conflict" if conflict else "unchanged",
        }
    assert not experiment.journal_path.exists()


def test_install_revalidates_after_concurrent_removal(
    tmp_path: Path, release: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    experiment = Experiment.create(tmp_path / "project")
    experiment.install_path(release, components=("first",))
    verified = verify(release)
    at_phase_two = Event()
    continue_install = Event()
    original = Experiment.lock
    verifications = []

    def record_verification(path: Path, *, spool_directory: Path) -> Release:
        result = verify(path, spool_directory=spool_directory)
        verifications.append(result.digest)
        return result

    @contextmanager
    def pause_installer(self, mode):
        if mode == "exclusive" and not at_phase_two.is_set():
            at_phase_two.set()
            assert continue_install.wait(timeout=10)
        with original(self, mode):
            yield

    monkeypatch.setattr(Experiment, "lock", pause_installer)
    monkeypatch.setattr(installing, "verify_release", record_verification)
    project = verified.manifest["name"]
    version = verified.manifest["release_version"]
    selector = f"{project}.first@{version}"
    with ThreadPoolExecutor(1) as worker:
        install = worker.submit(
            experiment.install_path, release, components=("second",)
        )
        try:
            assert at_phase_two.wait(timeout=10)
            assert (
                removal.remove(experiment, "component", (selector,))[0][0].digest
                == verified.components["first"].digest
            )
        finally:
            continue_install.set()
        assert install.result(timeout=10).state == "installed"
    assert verifications == [verified.digest, verified.digest]
    rows = operations.list_pool(experiment, "components")
    assert [(row["name"], row["version"]) for row in rows if "name" in row] == [
        (f"{project}.second", version)
    ]
    assert not experiment.journal_path.exists()


def test_gc_leaves_staging_of_installer_waiting_for_exclusive_lock(
    tmp_path: Path, release: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    experiment = Experiment.create(tmp_path / "project")
    root_inode = experiment.root.stat().st_ino
    at_phase_two = Event()
    holder_acquired = Event()
    installer_blocked = Event()
    original = Experiment.lock
    flock = fcntl.flock

    @contextmanager
    def pause_installer(self, mode):
        if mode == "exclusive" and not at_phase_two.is_set():
            at_phase_two.set()
            assert holder_acquired.wait(timeout=10)
        with original(self, mode):
            yield

    def observe_flock(fd: int, operation: int) -> None:
        if (
            operation == fcntl.LOCK_EX
            and holder_acquired.is_set()
            and os.fstat(fd).st_ino == root_inode
        ):
            with pytest.raises(BlockingIOError):
                flock(fd, operation | fcntl.LOCK_NB)
            installer_blocked.set()
        flock(fd, operation)

    monkeypatch.setattr(Experiment, "lock", pause_installer)
    monkeypatch.setattr(fcntl, "flock", observe_flock)
    with ThreadPoolExecutor(1) as worker:
        install = worker.submit(experiment.install_path, release)
        try:
            assert at_phase_two.wait(timeout=10)
            with original(experiment, "exclusive"):
                holder_acquired.set()
                assert installer_blocked.wait(timeout=10)
                [workspace] = experiment.temporary_directory.iterdir()
                transaction.clean_staging(experiment.root)
                assert (workspace / "live").is_file()
                assert not install.done()
        finally:
            holder_acquired.set()
        assert install.result(timeout=10).state == "installed"
    assert not list(experiment.temporary_directory.iterdir())


def test_release_install_selects_components_and_completes(
    tmp_path: Path, release: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    experiment = Experiment.create(tmp_path / "project")
    command = ["install", str(release), "-e", str(experiment.path), "--json"]
    for extra, state, names in [
        (["--component", "first"], "installed", ["first"]),
        ([], "completed", ["first", "second"]),
        ([], "unchanged", ["first", "second"]),
    ]:
        assert main([*command, *extra]) == 0
        report = json.loads(capsys.readouterr().out)
        check(report)
        assert report["state"] == state
        assert [row["name"] for row in report["components"]] == names
    assert not any(row["added"] for row in report["components"] + report["schemas"])

    contents = deepcopy(_input(RELEASES["cases"][0]))
    contents["manifest"]["metadata"] = {"description": "Revised release notes"}
    repacked = tmp_path / "repacked"
    _layout(repacked, contents)
    assert verify(repacked).digest != verify(release).digest
    assert experiment.install_path(repacked).state == "unchanged"


def test_readers_use_prepared_and_committed_views(
    tmp_path: Path,
    release: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    for tracked in (False, True):
        base = tmp_path / ("tracked" if tracked else "new")
        base.mkdir()
        _check_reader_views(base, release, capsys, tracked=tracked)


def _check_reader_views(
    tmp_path: Path,
    release: Path,
    capsys: pytest.CaptureFixture[str],
    *,
    tracked: bool,
) -> None:
    experiment = Experiment.create(tmp_path / "project")
    original = experiment.index_path.read_bytes()
    experiment.install_path(release)
    packages = experiment.pool.packages()
    schemas = experiment.schema_pool.entries()
    data = tmp_path / "data"
    data.mkdir()
    (data / "file").write_text("unrooted data")
    unrooted = experiment.install_data(data)
    assert unrooted.digest is not None
    (data / "file").write_text("indexed data")
    indexed = experiment.install_data(data, name="dataset")
    assert indexed.digest is not None
    new = experiment.index_path.read_bytes()
    if tracked:
        original = new
    experiment.index_path.write_bytes(original)
    (experiment.root / transaction.NEXT_INDEX).write_bytes(new)
    entries = tuple(
        [
            transaction.Entry("components", operations.pool_name(digest))
            for digest in packages
        ]
        + [transaction.Entry("data", item.path.name) for item in (unrooted, indexed)]
        + [
            transaction.Entry("schemas", f"{item.id}/{item.version}.json")
            for item in schemas
        ]
    )
    spec = _plan_spec(tmp_path, release, by_digest=True)
    for state in ("prepared", "committed"):
        journal = transaction.Journal(
            state, sha256_text(original), sha256_text(new), entries
        )
        experiment.journal_path.write_bytes(journal.to_bytes())
        assert main(["list", "schemas", "-e", str(experiment.path), "--json"]) == 0
        assert bool(json.loads(capsys.readouterr().out)["schemas"]) == (
            state == "committed"
        )
        assert main(["list", "data", "-e", str(experiment.path), "--json"]) == 0
        data_rows = {
            row["digest"]: (row["state"], row["names"])
            for row in json.loads(capsys.readouterr().out)["entries"]
        }
        if state == "committed":
            assert data_rows == {
                indexed.digest: ("present", ["dataset"]),
                unrooted.digest: ("present", []),
            }
        else:
            assert data_rows == (
                {indexed.digest: ("absent", ["dataset"])} if tracked else {}
            )
        garbage = operations.gc(experiment)
        assert not garbage.packages
        assert garbage.data == ((unrooted.digest,) if state == "committed" else ())
        components = operations.list_pool(experiment, "components")
        if state == "committed":
            assert {row["digest"] for row in components} == set(packages)
            assert {row["state"] for row in components} == {"present"}
        elif tracked:
            assert {row["digest"] for row in components} == set(packages)
            assert {row["state"] for row in components} == {"absent"}
        else:
            assert components == []
        if state == "prepared":
            with pytest.raises(Refused) as error:
                operations.plan(spec, experiment=experiment)
            assert error.value.refusal.code == "component_not_found"
        else:
            assert len(operations.plan(spec, experiment=experiment).lock.instances) == 2
        exported = exchange.export_experiment(
            experiment, tmp_path / f"{state}.awere-exp", data=True
        )
        assert set(exported.packages) == (
            set(packages) if state == "committed" else set()
        )
        assert {item.digest for item in exported.schemas} == (
            {item.digest for item in schemas} if state == "committed" else set()
        )
        rows = exported.inventory["data"]
        assert isinstance(rows, list)
        assert [(row["digest"], row["state"]) for row in rows] == (
            [(indexed.digest, "carried")]
            if state == "committed"
            else [(indexed.digest, "missing")]
            if tracked
            else []
        )


def test_gc_roots_index_and_keeps_all_on_invalid_index(
    tmp_path: Path, release: Path
) -> None:
    experiment = Experiment.create(tmp_path / "project")
    experiment.install_path(release)
    source = tmp_path / "data"
    source.mkdir()
    (source / "file").write_text("data")
    (source / "directory").mkdir()
    (source / "link").symlink_to("directory")
    (source / "dangling").symlink_to("absent")
    item = experiment.install_data(source)
    record = verification_record(item.path)
    record.write_text("obsolete verification")
    (item.path / "directory").chmod(0o555)
    item.path.chmod(0o555)
    assert experiment.install_data(source).digest == item.digest
    assert item.path.stat().st_mode & 0o777 == 0o555
    assert operations.gc(experiment).data == (item.digest,)
    from awere.experiment.ids import mint_run_id

    unreadable = experiment.sources_directory / f"{mint_run_id()}.awere-run"
    unreadable.write_bytes(b"not a run export")
    report = operations.gc(experiment, confirm=True)
    assert any(unreadable.name in entry for entry in report.kept)
    assert item.path.is_dir()
    unreadable.unlink()
    original = experiment.index_path.read_bytes()
    experiment.index_path.write_bytes(b"not an index")
    kept = operations.gc(experiment, confirm=True)
    assert kept.kept and item.path.exists() and experiment.pool.packages()
    indexed = json.loads(original)
    indexed["data"] = [{"digest": item.digest, "names": ["dataset"]}]
    experiment.index_path.write_bytes(canonical_bytes(indexed))
    assert not operations.gc(experiment, confirm=True).data
    assert item.path.is_dir()
    assert record.is_file()
    experiment.index_path.write_bytes(original)
    assert operations.gc(experiment, confirm=True).deleted
    assert not item.path.exists()
    assert not record.exists()
    assert experiment.pool.packages() and experiment.schema_pool.entries()


@pytest.mark.parametrize("pool", ["components", "data"])
def test_interrupted_gc_hides_digest_before_recursive_delete(
    tmp_path: Path,
    release: Path,
    monkeypatch: pytest.MonkeyPatch,
    pool: Literal["components", "data"],
) -> None:
    experiment = Experiment.create(tmp_path / "project")
    if pool == "components":
        installed = experiment.install_path(
            next(iter(verify(release).components.values())).path
        )
    else:
        source = tmp_path / "data"
        source.mkdir()
        (source / "file").write_text("data")
        installed = experiment.install_data(source)
    with monkeypatch.context() as patch:

        def interrupted(path: Path) -> None:
            assert path.parent == installed.path.parent
            assert path.name.startswith(".collect-")
            assert not installed.path.exists()
            raise OSError("interrupted before recursive deletion")

        patch.setattr(transaction, "remove_tree", interrupted)
        with pytest.raises(OSError, match="interrupted"):
            operations.gc(experiment, confirm=True)
    [hidden] = installed.path.parent.iterdir()
    assert operations.list_pool(experiment, pool) == []
    assert hidden.exists()
    with experiment.lock("exclusive"):
        assert not hidden.exists()


def _plan_spec(tmp_path: Path, release: Path, *, by_digest: bool) -> Path:
    components = verify(release).components
    spec = tmp_path / "spec.json"
    body = run_spec(
        {name: instance(name, config="example") for name in components},
        components={
            name: str(component.path) for name, component in components.items()
        },
    )
    if by_digest:
        body["components"] = {
            name: {"digest": component.digest} for name, component in components.items()
        }
    spec.write_bytes(canonical_bytes(body))
    return spec


def test_refused_multi_path_plan_leaves_pool_empty(
    tmp_path: Path, release: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    experiment = Experiment.create(tmp_path / "project")
    experiment.install_path(release)
    for digest in experiment.pool.packages():
        experiment.pool.remove(digest)
    spec = _plan_spec(tmp_path, release, by_digest=False)
    place = operations.ComponentPool.place
    copied = []

    def fail_second(pool: operations.ComponentPool, source: Path):
        copied.append(source)
        if len(copied) == 2:
            raise OSError(errno.EIO, "second copy failed")
        return place(pool, source)

    with monkeypatch.context() as patch:
        patch.setattr(operations.ComponentPool, "place", fail_second)
        with pytest.raises(Refused) as refused:
            operations.plan(spec, experiment=experiment)
        assert refused.value.refusal.code == "pool_write_failed"
    assert len(copied) == 2
    assert not experiment.pool.packages()
    original = experiment.index_path.read_bytes()
    assert len(operations.plan(spec, experiment=experiment).lock.instances) == 2
    assert experiment.index_path.read_bytes() == original
    assert len(experiment.pool.packages()) == 2


@pytest.mark.parametrize("other", ["install", "remove"])
def test_path_plan_revalidates_after_an_intervening_writer(
    tmp_path: Path,
    release: Path,
    monkeypatch: pytest.MonkeyPatch,
    other: str,
) -> None:
    from contextlib import contextmanager

    experiment = Experiment.create(tmp_path / "project")
    experiment.install_path(release)
    contents = verify(release)
    digest = next(iter(contents.components.values())).digest
    if other == "install":
        experiment.pool.remove(digest)
    spec = _plan_spec(tmp_path, release, by_digest=False)
    lock = Experiment.lock

    @contextmanager
    def intervene(self, mode):
        if mode == "exclusive":
            with lock(self, "exclusive"):
                if other == "install":
                    self.pool.place(next(iter(contents.components.values())).path)
                else:
                    self.index_path.write_bytes(transaction.EMPTY_INDEX)
        with lock(self, mode):
            yield

    with monkeypatch.context() as patch:
        patch.setattr(Experiment, "lock", intervene)
        with pytest.raises(Refused) as refused:
            operations.plan(spec, experiment=experiment)
        assert refused.value.refusal.code == "experiment_changed"
    assert not experiment.journal_path.exists()


def test_fresh_clone_readers_create_no_project_files(
    tmp_path: Path, release: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    original = Experiment.create(tmp_path / "original")
    original.install_path(release)
    project = tmp_path / "clone"
    root = project / ".awere"
    root.mkdir(parents=True)
    for filename in ("experiment.json", "index.json", ".gitignore"):
        (root / filename).write_bytes((original.root / filename).read_bytes())
    before = set(root.iterdir())
    for view in ("data", "components"):
        assert main(["list", view, "-e", str(project), "--json"]) == 0
        report = json.loads(capsys.readouterr().out)
        check(report)
        if view == "components":
            assert report["entries"] and all(
                row["state"] == "absent" for row in report["entries"]
            )
        else:
            assert not report["entries"]
    exchange.export_experiment(Experiment(project), tmp_path / "clone.awere-exp")
    assert before == set(root.iterdir())


def test_publication_syncs_both_markers_and_the_promoted_index(
    tmp_path: Path, release: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    experiment = Experiment.create(tmp_path / "project")
    events = []
    original_sync = transaction._sync
    original_replace = transaction._replace_journal
    original_rename = transaction.rename_new

    def sync(path: Path) -> None:
        original_sync(path)
        events.append(("sync", path))

    def marker(root: Path, path: Path) -> None:
        original_replace(root, path)
        events.append((path.stem, root))

    def rename(source: Path, target: Path) -> None:
        original_rename(source, target)
        events.append(("place", target))

    monkeypatch.setattr(transaction, "_sync", sync)
    monkeypatch.setattr(transaction, "_replace_journal", marker)
    monkeypatch.setattr(transaction, "rename_new", rename)
    experiment.install_path(release)
    root = experiment.root
    prepared = events.index(("prepared", root))
    committed = events.index(("committed", root))
    places = [
        (i, path)
        for i, (event, path) in enumerate(events)
        if event == "place" and not path.is_relative_to(root / "tmp")
    ]
    assert places
    assert events[prepared + 1 : prepared + 3] == [
        ("sync", root / "journal.json"),
        ("sync", root),
    ]
    for position, path in places:
        assert prepared + 2 < position < committed
        assert ("sync", path) in events[position + 1 : committed]
        assert ("sync", path.parent) in events[position + 1 : committed]
    assert ("sync", root / "index.next.json") in events[places[-1][0] + 1 : committed]
    assert events[committed + 1 :] == [
        ("sync", root / "journal.json"),
        ("sync", root),
        ("sync", root / "index.json"),
        ("sync", root),
        ("sync", root),
    ]


def test_export_omits_a_run_published_after_membership_is_captured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from awere import runs
    from awere.attempt.store import RunStore
    from awere.base.experiment_layout import STORE, STORE_MARKER
    from tests.support.run_fixture import paged_run

    experiment = Experiment.create(tmp_path / "project")
    first, first_path = experiment.new_run_directory("first")
    paged_run(first_path, first, checkpoints=1)
    later, later_path = experiment.new_run_directory("later")
    with RunStore(later_path / STORE):
        pass
    _, opening = experiment.new_run_directory("opening")
    (opening / STORE).mkdir()
    (opening / STORE / STORE_MARKER).touch()
    original = runs.export

    def export(path: Path, out: Path, **options):
        if path == first_path:
            paged_run(later_path, later, checkpoints=1)
        return original(path, out, **options)

    monkeypatch.setattr(runs, "export", export)
    report = exchange.export_experiment(experiment, tmp_path / "one.awere-exp")
    assert report.runs == (first,)
    assert later in {entry.run_id for entry in experiment.entries()}


def test_dependency_walk_roots_groups_and_network_packages() -> None:
    from awere.experiment.walk import dependencies
    from tests.support.run_fakes import fake_lock
    from tests.unit.test_runs_fakes import FAMILIES

    base = fake_lock(FAMILIES["population"](4).spec)
    group, *other_groups = base.dynamic_instances
    group_digest = sha256_text(b"dynamic package")
    data_digest = sha256_text(b"bound data")
    network_digest = sha256_text(b"network package")
    bound = replace(
        group,
        component=replace(group.component, package_digest=group_digest),
        data_bindings={"data": {"digest": data_digest}},
    )
    lock = replace(
        base,
        dynamic_instances=(bound, *other_groups),
        network={
            "packages": {"host": {"package": network_digest}},
        },
    )
    found = dependencies([lock])
    assert {group_digest, network_digest} <= found.packages
    assert {
        instance.component.package_digest for instance in base.instances.values()
    } <= found.packages
    assert found.data == {data_digest}
    assert found.schemas == set(lock.schemas.items())


def _pack_changed(destination: Path, contents: dict[str, Any], component: str) -> None:
    contents = deepcopy(contents)
    del contents["manifest"]["components"]
    del contents["manifest"]["schemas"]
    contents["components"][component]["metadata"] = {"description": "Changed package"}
    source = destination.with_suffix(".source")
    _layout(source, contents, develop=True)
    pack(source, destination)


def test_component_name_resolution_lists_and_remove(
    tmp_path: Path, release: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    experiment = Experiment.create(tmp_path / "project")
    first = verify(release)
    new_release = tmp_path / "release2"
    contents = deepcopy(_input(RELEASES["cases"][0]))
    contents["manifest"]["release_version"] = "2.0.0"
    _layout(new_release, contents)
    experiment.install_path(release, components=("first",))
    experiment.install_path(new_release, components=("second",))
    spec = tmp_path / "named.json"
    body: Any = run_spec({"x": instance("c", config="example")}, version=1)
    ref = {"component": "alice.echo.first"}

    def write(reference: dict[str, str]) -> None:
        body["components"]["c"] = reference
        spec.write_bytes(canonical_bytes(body))

    def refused(reference: dict[str, str], code: str) -> Refused:
        write(reference)
        with pytest.raises(Refused) as error:
            operations.plan(spec, experiment=experiment)
        assert error.value.refusal.code == code
        return error.value

    unknown = refused({"component": "elsewhere.first"}, "component_unknown")
    assert unknown.refusal.pointer == "/components/c"
    refused({**ref, "version": "3.0.0"}, "component_unknown")
    refused({**ref, "version": "2.0.0"}, "component_unknown")
    refused({"component": "alice.echo.third"}, "component_unknown")
    write(ref)
    command = ["run", "--plan", str(spec), "-e", str(experiment.path), "--seed", "23"]
    assert main([*command, "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    check(report)
    digest = first.components["first"].digest
    assert report["references"] == [
        {
            "pointer": "/components/c",
            "reference": ref,
            "resolved": "alice.echo.first@1.0.0-rc.1",
            "digest": digest,
        }
    ]
    assert "component_version_implied" in {
        notice["code"] for notice in report["notices"]
    }
    assert main(command) == 0
    assert "alice.echo.first@1.0.0-rc.1" in capsys.readouterr().out
    named = operations.plan(spec, experiment=experiment, seed=23).lock
    for reference in (
        {"digest": digest},
        {"path": str(first.components["first"].path)},
    ):
        write(reference)
        assert (
            operations.plan(spec, experiment=experiment, seed=23).lock.canonical_bytes()
            == named.canonical_bytes()
        )
    experiment.install_path(new_release, components=("first",))
    refusal = refused(ref, "component_version_ambiguous").refusal
    assert "1.0.0-rc.1, 2.0.0" in refusal.why
    write({**ref, "version": "2.0.0"})
    assert (
        operations.plan(spec, experiment=experiment, seed=23).lock.digest
        == named.digest
    )

    experiment.pool.remove(digest)
    refused({**ref, "version": "2.0.0"}, "component_not_found")
    entries = [
        item
        for item in operations.list_pool(experiment, "components")
        if item["digest"] == digest
    ]
    assert [(row["name"], row["version"], row["state"]) for row in entries] == [
        ("alice.echo.first", "1.0.0-rc.1", "absent"),
        ("alice.echo.first", "2.0.0", "absent"),
    ]
    changed_release = tmp_path / "changed"
    (conflict,) = INDEX_UPDATES["install_release"]
    _pack_changed(changed_release, contents, "second")
    tracked_digest, changed_digest = (
        verify(new_release).components["second"].digest,
        verify(changed_release).components["second"].digest,
    )
    tracked = experiment.index_path.read_bytes()
    packages = set(experiment.pool.packages())
    with pytest.raises(Refused) as error:
        experiment.install_path(changed_release)
    assert error.value.refusal.code == conflict["expected"]
    assert f"{conflict['name']}@{conflict['version']}" in error.value.refusal.why
    assert tracked_digest in error.value.refusal.why
    assert changed_digest in error.value.refusal.why
    assert experiment.index_path.read_bytes() == tracked
    assert set(experiment.pool.packages()) == packages
    assert not experiment.journal_path.exists()
    # A tracked clone can complete successfully without normalizing the index.
    unusual = canonical_bytes(json.loads(tracked))
    experiment.index_path.write_bytes(unusual)
    assert (
        experiment.install_path(new_release, components=("first",)).state == "completed"
    )
    assert experiment.index_path.read_bytes() == unusual

    for case in INDEX_UPDATES["remove_component"]:
        with pytest.raises(Refused) as error:
            removal.remove(experiment, "component", (case["selector"],))
        assert error.value.refusal.code == case["expected"]
    assert (
        main(
            [
                "remove",
                "component",
                "alice.echo.first@2.0.0",
                "-e",
                str(experiment.path),
                "--json",
            ]
        )
        == 0
    )
    removed = json.loads(capsys.readouterr().out)
    check(removed)
    assert removed["kind"] == "component"
    assert experiment.pool.path(digest) is not None
    refused({**ref, "version": "2.0.0"}, "component_unknown")


def test_component_names_round_trip_through_export_and_init(
    tmp_path: Path, release: Path
) -> None:
    from awere_verify.experiment import verify as verify_experiment

    experiment = Experiment.create(tmp_path / "project")
    experiment.install_path(release, components=("first",))
    contents = deepcopy(_input(RELEASES["cases"][0]))
    contents["manifest"]["release_version"] = "2.0.0"
    newer = tmp_path / "newer"
    _layout(newer, contents)
    experiment.install_path(newer, components=("first",))

    index = json.loads(experiment.index_path.read_bytes())
    digest = verify(release).components["first"].digest
    assert index["components"] == [
        {"name": "alice.echo.first", "version": version, "digest": digest}
        for version in ("1.0.0-rc.1", "2.0.0")
    ]
    archive = tmp_path / "project.awere-exp"
    spec = run_spec({"x": instance("alice.echo.first", config="example")})
    spec["components"] = {"alice.echo.first": "2.0.0"}
    experiment.specs_directory.mkdir()
    (experiment.specs_directory / "baseline.json").write_bytes(canonical_bytes(spec))
    exported = exchange.export_experiment(experiment, archive)
    assert exported.portability == [
        {
            "path": "specs/baseline.json",
            "references": [
                {
                    "pointer": "/components/alice.echo.first",
                    "reference": "2.0.0",
                    "portable": True,
                }
            ],
        }
    ]
    report = verify_experiment(archive)
    assert report["verdict"] == "valid", report
    assert report["dependencies"]["component_names"] == index["components"]
    assert len(report["dependencies"]["components"]) == 1

    target = tmp_path / "loaded"
    assert main(["init", str(target), "--from", str(archive)]) == 0
    loaded = Experiment(target)
    assert loaded.index_path.read_bytes() == experiment.index_path.read_bytes()
    assert operations.list_pool(loaded, "components") == operations.list_pool(
        experiment, "components"
    )
    assert (loaded.specs_directory / "baseline.json").read_bytes() == canonical_bytes(
        spec
    )


def test_named_data_publish_conflict_reinstall_and_remove(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from awere.experiment.index import parse_index

    experiment = Experiment.create(tmp_path / "project")
    tree, other = tmp_path / "tree", tmp_path / "other"
    for directory in (tree, other):
        directory.mkdir()
        (directory / "file").write_text(directory.name)
    # PT keeps links in the tree digest, including dangling links.
    (tree / "dangling").symlink_to("missing")
    (tree / "nested").mkdir()
    (tree / "directory-link").symlink_to("nested")
    command = ["install", "--data", str(tree), "-e", str(experiment.path), "--json"]
    assert main([*command, "--name", "sample"]) == 0
    report = json.loads(capsys.readouterr().out)
    check(report)
    digest = report["digest"]
    assert report["name"] == "sample"
    assert operations.list_pool(experiment, "data") == [
        {"digest": digest, "names": ["sample"], "state": "present"}
    ]
    updated = experiment.install_data(tree, name="alias")
    assert updated.digest == digest
    assert (updated.path / "dangling").readlink() == Path("missing")
    assert (updated.path / "directory-link").is_symlink()
    old = experiment.index_path.read_bytes()
    for case in INDEX_UPDATES["install_data"]:
        with pytest.raises(Refused) as error:
            experiment.install_data(other, name=case["name"])
        assert error.value.refusal.code == case["expected"]
        assert experiment.index_path.read_bytes() == old
        assert len(operations.list_pool(experiment, "data")) == 1
    assert not experiment.install_data(tree, name="sample").added
    assert experiment.index_path.read_bytes() == old
    remove_tree(updated.path)
    assert operations.list_pool(experiment, "data") == [
        {"digest": digest, "names": ["alias", "sample"], "state": "absent"}
    ]
    assert experiment.install_data(tree).digest == digest
    assert experiment.index_path.read_bytes() == old
    for selector in ("sample", "alias"):
        assert removal.remove(experiment, "data", (selector,))[0][0].digest == digest
    assert (
        digest
        not in parse_index(experiment.root, experiment.index_path.read_bytes()).data
    )
    assert not updated.path.exists()
    for case in INDEX_UPDATES["remove_data"]:
        with pytest.raises(Refused) as error:
            removal.remove(experiment, "data", (case["selector"],))
        assert error.value.refusal.code == case["expected"]
        assert (
            error.value.refusal.fix
            == "choose a name or digest shown by `awere list data`"
        )

    moved = experiment.install_data(other, name="sample")
    assert moved.digest != digest
    removal.remove(experiment, "data", ("sample",))
    assert (
        set(parse_index(experiment.root, experiment.index_path.read_bytes()).data)
        == set()
    )
    assert not moved.path.exists()
    assert experiment.install_data(other).name is None


def test_rebind_records_identically_by_name_and_digest(
    tmp_path: Path, release: Path
) -> None:
    from awere import runs
    from awere.attempt.changes import change_document
    from awere.experiment.index import read_index
    from awere.localrun.component_pool import PackageResolver
    from awere.runs.changes import engine_changes, resolve_rebinds

    experiment = Experiment.create(tmp_path / "project")
    experiment.install_path(release)
    spec = _plan_spec(tmp_path, release, by_digest=True)
    lock = operations.plan(spec, experiment=experiment).lock
    package = verify(release).components["first"].digest
    changes = runs.read_changes(
        {
            "format": "awere.change-set",
            "version": 1,
            "changes": [
                {
                    "kind": "rebind",
                    "instance": "first",
                    "component": {
                        "component": "alice.echo.first",
                        "version": "1.0.0-rc.1",
                    },
                }
            ],
        }
    )
    with experiment.lock("shared"):
        resolved = resolve_rebinds(
            changes,
            lambda: read_index(experiment.root, operations.held_view(experiment)),
        )
        by_name = engine_changes(resolved, PackageResolver(experiment.pool), lock)
        by_digest = engine_changes(
            [runs.Rebind("first", package)],
            PackageResolver(experiment.pool),
            lock,
        )
    assert canonical_bytes(change_document(by_name)) == canonical_bytes(
        change_document(by_digest)
    )
    assert change_document(by_name)[0]["component"] == {
        "package_digest": package,
        "manifest": lock.instances["first"].component.manifest,
    }


def test_invalid_index_refuses_pool_dependencies(tmp_path: Path) -> None:
    experiment = Experiment.create(tmp_path / "project")
    tree = tmp_path / "corpus"
    tree.mkdir()
    (tree / "value").write_text("data")
    experiment.install_data(tree, name="sample")
    spec = tmp_path / "spec.json"
    experiment.index_path.write_text("invalid")

    for do in (
        lambda: exchange.export_experiment(experiment, tmp_path / "export.awere-exp"),
        lambda: experiment.install_data(tree, name="sample"),
        lambda: removal.remove(experiment, "data", ("sample",)),
    ):
        with pytest.raises(Refused) as error:
            do()
        assert error.value.refusal.code == "experiment_index_invalid"
    spec.write_bytes(canonical_bytes(run_spec({}, version=1)))
    assert operations.plan(spec, experiment=experiment).lock.instances == {}


def test_tracked_data_completion_binds_identical_index_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    experiment = Experiment.create(tmp_path / "project")
    source = tmp_path / "data"
    source.mkdir()
    (source / "data.txt").write_text("sample")
    installed = experiment.install_data(source, name="named-data")
    unusual = canonical_bytes(json.loads(experiment.index_path.read_bytes()))
    experiment.index_path.write_bytes(unusual)
    remove_tree(installed.path)
    notices: list[transaction.Journal] = []
    replace_marker = transaction._replace_journal

    def capture(root: Path, marker: Path) -> None:
        notices.append(transaction.Journal.read(marker.read_bytes()))
        replace_marker(root, marker)

    monkeypatch.setattr(transaction, "_replace_journal", capture)
    assert experiment.install_data(source).added
    assert [journal.state for journal in notices] == ["prepared", "committed"]
    assert all(
        journal.old_index == journal.new_index == sha256_text(unusual)
        for journal in notices
    )
    assert experiment.index_path.read_bytes() == unusual


def test_plan_and_run_refuse_missing_pooled_data(tmp_path: Path) -> None:
    from awere import runs
    from awere.base.tar import Entry, write_tar_file
    from tests.support.lock_fixtures import config_schema_document, manifest
    from tests.support.schema_packages import pool_of

    experiment = Experiment.create(tmp_path / "project")
    data = tmp_path / "dataset"
    data.mkdir()
    (data / "values").write_text("values")
    installed = experiment.install_data(data)
    assert installed.digest is not None
    remove_tree(installed.path)
    pool_of(experiment.schema_pool.directory, [config_schema_document()])
    package = tmp_path / "worker"
    package.mkdir()
    write_tar_file(
        package / "bundle.tar", [Entry("host", True, b"#!/bin/sh\nexit 0\n")]
    )
    (package / "manifest.json").write_bytes(
        canonical_bytes(
            manifest(
                ports=[],
                version=1,
                host={"command": ["host"]},
                data={"corpus": {"mount": "/data/corpus", "mode": "ro", "bound": True}},
            )
        )
    )
    body = run_spec(
        {"worker": instance(data_bindings={"corpus": {"digest": installed.digest}})},
        version=1,
        components={"c": str(package)},
    )
    spec = tmp_path / "spec.json"
    spec.write_bytes(canonical_bytes(body))
    public_run = tmp_path / "direct"
    for attempt in (
        lambda: operations.plan(spec, experiment=experiment),
        lambda: asyncio.run(operations.start(experiment, spec)),
        lambda: runs.plan(spec, experiment.pool),
        lambda: asyncio.run(runs.start(spec, public_run, pool=experiment.pool)),
    ):
        with pytest.raises(Refused) as error:
            attempt()
        assert error.value.refusal.code == "data_unavailable"
        assert installed.digest in error.value.refusal.why
    assert not experiment.pool.packages()
    assert not list(experiment.entries())
    assert not public_run.exists()

    experiment.install_data(data)
    planned = runs.plan(spec, experiment.pool)
    remove_tree(installed.path)
    with pytest.raises(Refused) as error:
        asyncio.run(runs.start(planned, public_run))
    assert error.value.refusal.code == "data_unavailable"
    assert not public_run.exists()


def test_reconcile_only_cleans_current_data_scratch(tmp_path):
    experiment = Experiment.create(tmp_path / "experiment")
    data = experiment.data_directory
    for name in (".publish-example", ".collect-example", ".verify-stage-example"):
        (data / name).touch()
    recovery = transaction.reconcile(experiment.root)
    assert sorted(p.name for p in data.iterdir()) == [".publish-example"]
    assert recovery.abandoned_entries == 2
