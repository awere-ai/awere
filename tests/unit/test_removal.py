"""Explicit removal through the CLI, using real local stores and pool entries."""

from __future__ import annotations

import fcntl
import json
import os
import shutil
import signal
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from threading import Event
from typing import Any

import pytest

import awere.runs as runs
from awere.attempt.store import RunStore
from awere.base.canonical import canonical_bytes
from awere.cli import main
from awere.experiment import operations, removal, transaction
from awere.experiment.directory import Experiment
from awere.lock.lock import Lock
from tests.support.cli_documents import check
from tests.support.lock_fixtures import instance, run_spec
from tests.support.run_fakes import fake_lock
from tests.support.run_fixture import paged_run
from tests.unit.test_experiment_transactions import release as release  # noqa: F401
from tests.unit.test_sched_properties import FAMILIES


def _call(
    capsys: pytest.CaptureFixture[str],
    experiment: Experiment,
    *args: str,
    status: int = 0,
) -> dict[str, Any]:
    assert main([*args, "-e", str(experiment.path), "--json"]) == status
    result = json.loads(capsys.readouterr().out)
    check(result)
    return result


def _needs(result: dict[str, Any], names: list[str]) -> None:
    assert result["refusals"][0]["code"] == "remove_in_use"
    assert result["refusals"][0]["dependants"] == sorted(names)


def _record(
    experiment: Experiment, name: str, lock: Lock | None = None, **facts: Any
) -> tuple[str, Path]:
    run_id, directory = experiment.new_run_directory(name)
    if lock is None:
        lock = fake_lock(FAMILIES["graph"](2).spec)
    with RunStore(directory / "store") as store:
        store.create_run(run_id, lock.to_document(), **facts)
    return run_id, directory


def _save(
    capsys: pytest.CaptureFixture[str],
    experiment: Experiment,
    kind: str,
    name: str,
    document: dict[str, Any],
) -> None:
    authored = experiment.path / f"{name}.json"
    authored.write_bytes(canonical_bytes(document))
    _call(capsys, experiment, "add", kind, name, str(authored))


def test_component_and_schema_locks_and_installed_alias(
    tmp_path: Path, release: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    experiment = Experiment.create(tmp_path / "study")
    experiment.install_path(release, components=("first",))
    spec: Any = run_spec({"x": instance("c", config="example")})
    spec["components"]["c"] = {"component": "alice.echo.first"}
    spec_path = tmp_path / "spec.json"
    spec_path.write_bytes(canonical_bytes(spec))
    lock = operations.plan(spec_path, experiment=experiment).lock
    run, folder = _record(experiment, "baseline", lock)
    digest = lock.instances["x"].component.package_digest
    (schema,) = experiment.schema_pool.entries()
    component = "alice.echo.first@1.0.0-rc.1"
    _needs(
        _call(capsys, experiment, "remove", "schema", schema.key, status=2),
        [f"component {component}", f"run {run}"],
    )
    _needs(
        _call(capsys, experiment, "remove", "component", component, status=2),
        [f"run {run}"],
    )

    alternate = tmp_path / "alternate"
    shutil.copytree(release, alternate)
    path = alternate / "awere-release.json"
    manifest = json.loads(path.read_bytes())
    manifest["release_version"] = "2.0.0"
    path.write_bytes(canonical_bytes(manifest))
    experiment.install_path(alternate, components=("first",))
    _call(capsys, experiment, "remove", "component", component)
    assert experiment.pool.path(digest) is not None
    _needs(
        _call(capsys, experiment, "remove", "component", "alice.echo.first", status=2),
        [f"run {run}"],
    )

    preview = _call(capsys, experiment, "remove", "run", "baseline")
    assert not preview["deleted"] and preview["items"][0]["bytes"] > 0
    assert folder.is_dir()
    _call(capsys, experiment, "remove", "run", run, "--confirm")
    _call(capsys, experiment, "remove", "component", "alice.echo.first")
    assert experiment.pool.path(digest) is None
    _call(capsys, experiment, "remove", "schema", schema.key)
    assert not schema.path.exists()


def test_component_selection_in_saved_specs_and_changes(
    tmp_path: Path, release: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    experiment = Experiment.create(tmp_path / "study")
    experiment.install_path(release, components=("first", "second"))
    spec: Any = run_spec({})
    spec["components"]["alice.echo.first"] = "1.0.0-rc.1"
    for index in range(4):
        _save(capsys, experiment, "spec", f"setup-{index}", spec)
    listed = _call(capsys, experiment, "list", "specs")["documents"]
    assert [row["name"] for row in listed] == [f"setup-{index}" for index in range(4)]
    changes = {
        "format": "awere.change-set",
        "version": 1,
        "changes": [
            {
                "kind": "rebind",
                "instance": "x",
                "component": {
                    "component": "alice.echo.first",
                    "version": "1.0.0-rc.1",
                },
            }
        ],
    }
    _save(capsys, experiment, "change", "swap", changes)
    previous = experiment.index_path.read_bytes()
    names = [f"spec setup-{index}" for index in range(4)] + ["change swap"]
    _needs(
        _call(
            capsys,
            experiment,
            "remove",
            "component",
            "alice.echo.second",
            "alice.echo.first",
            status=2,
        ),
        names,
    )
    assert previous == experiment.index_path.read_bytes()
    assert len(experiment.pool.packages()) == 2

    assert (
        main(["remove", "component", "alice.echo.first", "-e", str(experiment.path)])
        == 2
    )
    text = capsys.readouterr().err
    assert "change swap, spec setup-0, spec setup-1 and 2 more" in text
    assert "setup-3" not in text
    _call(capsys, experiment, "remove", "spec", *(f"setup-{i}" for i in range(4)))
    _call(capsys, experiment, "remove", "change", "swap")
    _call(
        capsys,
        experiment,
        "remove",
        "component",
        "alice.echo.first",
        "alice.echo.second",
    )
    assert not experiment.pool.packages()


def test_data_names_digests_and_lock_dependencies(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    experiment = Experiment.create(tmp_path / "study")
    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / "data").write_text("example")
    installed = experiment.install_data(tree, name="corpus")
    experiment.install_data(tree, name="also-corpus")
    digest = installed.digest
    assert digest is not None
    spec: Any = run_spec(
        {"x": instance("c", data_bindings={"input": {"name": "corpus"}})}
    )
    spec["components"]["c"] = {"digest": "sha256:" + "1" * 64}
    _save(capsys, experiment, "spec", "setup", spec)
    spec["instances"]["x"]["data_bindings"]["input"] = {"digest": digest}
    _save(capsys, experiment, "spec", "pinned", spec)
    _needs(
        _call(capsys, experiment, "remove", "data", "also-corpus", status=2),
        ["spec pinned"],
    )
    _call(capsys, experiment, "remove", "spec", "pinned")
    _needs(
        _call(capsys, experiment, "remove", "data", "corpus", status=2), ["spec setup"]
    )
    lock = fake_lock(FAMILIES["graph"](2).spec)
    lock = replace(
        lock,
        instances={
            name: replace(inst, data_bindings={"input": {"digest": digest}})
            for name, inst in lock.instances.items()
        },
    )
    run, _ = _record(experiment, "data-user", lock)
    _needs(
        _call(capsys, experiment, "remove", "data", digest[:21], status=2),
        ["spec setup", f"run {run}"],
    )
    _needs(
        _call(capsys, experiment, "remove", "data", "also-corpus", status=2),
        [f"run {run}"],
    )
    _call(capsys, experiment, "remove", "run", run, "--confirm")
    _call(capsys, experiment, "remove", "data", "also-corpus")
    assert installed.path.is_dir()
    _call(capsys, experiment, "remove", "spec", "setup")
    _call(capsys, experiment, "remove", "data", digest[:21])
    assert not installed.path.exists()


def test_imported_lock_keeps_its_package_schema_and_data(
    tmp_path: Path,
    release: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    origin = Experiment.create(tmp_path / "origin")
    recipient = Experiment.create(tmp_path / "recipient")
    origin.install_path(release, components=("first",))
    recipient.install_path(release, components=("first",))
    (schema,) = origin.schema_pool.entries()
    tree = tmp_path / "inputs"
    tree.mkdir()
    (tree / "data").write_text("content")
    data = recipient.install_data(tree, name="corpus")
    spec: Any = run_spec({"x": instance("c", config="example")})
    spec["components"]["c"] = {"component": "alice.echo.first"}
    spec_path = tmp_path / "setup.json"
    spec_path.write_bytes(canonical_bytes(spec))
    lock = operations.plan(spec_path, experiment=origin).lock
    assert data.digest is not None
    lock = replace(
        lock,
        instances={
            "x": replace(
                lock.instances["x"], data_bindings={"input": {"digest": data.digest}}
            )
        },
    )
    run, folder = _record(origin, "source", lock)
    carried = folder / schema.path.relative_to(origin.root)
    carried.parent.mkdir(parents=True)
    shutil.copyfile(schema.path, carried)
    file = tmp_path / "source.awere-run"
    key = "54" * 32
    monkeypatch.setenv("SOURCE_KEY", key)
    runs.export(folder, file, key=key)
    imported = recipient.import_path(file, key=key)
    source = f"source {imported.path.name}"
    for kind, name, labels in (
        ("component", "alice.echo.first", [source]),
        ("schema", schema.key, ["component alice.echo.first@1.0.0-rc.1", source]),
        ("data", "corpus", [source]),
    ):
        _needs(
            _call(
                capsys, recipient, "remove", kind, name, "--key", "SOURCE_KEY", status=2
            ),
            labels,
        )
    _call(capsys, recipient, "remove", "source", run, "--confirm")
    _call(capsys, recipient, "remove", "component", "alice.echo.first")
    _call(capsys, recipient, "remove", "schema", schema.key)
    _call(capsys, recipient, "remove", "data", "corpus")
    assert not data.path.exists()


def test_unnamed_component_can_be_removed_by_unique_digest_prefix(
    tmp_path: Path, release: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from awere.release.reader import verify

    experiment = Experiment.create(tmp_path / "study")
    package = verify(release).components["first"]
    installed = experiment.install_path(package.path)
    result = _call(capsys, experiment, "remove", "component", package.digest[7:20])
    assert result["items"][0]["digest"] == package.digest
    assert not installed.path.exists()


def test_lineage_sources_and_runs_and_source_preview(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    experiment = Experiment.create(tmp_path / "study")
    base, directory = experiment.new_run_directory("base")
    paged_run(directory, base, checkpoints=2)
    recipient = Experiment.create(tmp_path / "recipient")
    with runs.open_run(directory) as history:
        lock = history.lock()
        checkpoints = history.checkpoints()
    sources = []
    for number, checkpoint in enumerate(checkpoints):
        exported = tmp_path / f"checkpoint-{number}.awere-ckpt"
        runs.export(directory, exported, checkpoint=checkpoint.name)
        sources.append(recipient.import_path(exported).path)
    rerun, _ = _record(
        experiment, "rerun", lock, rerun_of={"run_id": base, "lock_digest": lock.digest}
    )
    branch, _ = _record(
        experiment,
        "branch",
        lock,
        origin={
            "format": "awere.origin",
            "version": 1,
            "source_run_id": base,
            "source_checkpoint": checkpoint.content_digest,
            "source_lock_digest": lock.digest,
            "cut": {},
            "change_set": [],
            "start_checkpoint": {
                "name": checkpoint.name,
                "content_digest": checkpoint.content_digest,
            },
        },
    )
    _needs(
        _call(capsys, experiment, "remove", "run", base, "--confirm", status=2),
        [f"run {branch}", f"run {rerun}"],
    )
    imported_rerun, _ = _record(
        recipient, "rerun", lock, rerun_of={"run_id": base, "lock_digest": lock.digest}
    )
    _needs(
        _call(capsys, recipient, "remove", "source", base, status=2),
        [f"run {imported_rerun}"],
    )
    _call(capsys, recipient, "remove", "run", imported_rerun, "--confirm")
    _call(capsys, experiment, "remove", "run", branch, rerun, "--confirm")
    preview = _call(capsys, recipient, "remove", "source", "base")
    assert not preview["deleted"] and preview["items"][0]["bytes"] == sum(
        path.stat().st_size for path in sources
    )
    _call(capsys, recipient, "remove", "source", base, "--confirm")
    assert directory.exists() and not any(path.exists() for path in sources)


def test_active_run_refuses_without_removing_any_operand(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    experiment = Experiment.create(tmp_path / "study")
    idle, idle_folder = _record(experiment, "idle")
    active, active_folder = _record(experiment, "active")
    with experiment.lock("shared"), RunStore(active_folder / "store") as store:
        store.claim()
        for flags in ((), ("--confirm",)):
            result = _call(
                capsys, experiment, "remove", "run", idle, active, *flags, status=2
            )
            assert result["refusals"][0]["code"] == "attempt_running"
        result = _call(capsys, experiment, "remove", "views", active, status=2)
        assert result["refusals"][0]["code"] == "attempt_running"
    assert idle_folder.is_dir() and active_folder.is_dir()


def test_killed_after_rename_leaves_cleanup_for_next_writer(tmp_path: Path) -> None:
    experiment = Experiment.create(tmp_path / "study")
    run, directory = _record(experiment, "baseline")
    script = """
import os
import shutil
import signal
import sys
from awere.cli import main
from awere.experiment import transaction

def killed(path):
    assert path.name.startswith(".collect-") and path.parent.name == "runs"
    os.kill(os.getpid(), signal.SIGKILL)

transaction._delete = killed
sys.exit(main(sys.argv[1:]))
"""
    child = subprocess.run(
        [
            sys.executable,
            "-c",
            script,
            "remove",
            "run",
            run,
            "-e",
            str(experiment.path),
            "--confirm",
        ],
        check=False,
    )
    assert child.returncode == -signal.SIGKILL
    assert not directory.exists() and not list(experiment.entries())
    (leftover,) = experiment.runs_directory.glob(".collect-*")
    assert (leftover / "store").is_dir()
    with experiment.lock("exclusive"):
        assert not leftover.exists()


@pytest.mark.parametrize("by_path", [False, True])
def test_reader_during_removal_sees_no_partial_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    by_path: bool,
) -> None:
    experiment = Experiment.create(tmp_path / "study")
    run, directory = _record(experiment, "baseline")
    hidden, waiting, finish = Event(), Event(), Event()
    inode = experiment.root.stat().st_ino
    delete, flock = transaction._delete, fcntl.flock

    def pause(path: Path) -> None:
        assert not directory.exists()
        assert (path / "store").is_dir()
        hidden.set()
        assert finish.wait(10)
        delete(path)

    def see_reader(fd: int, flags: int) -> None:
        if hidden.is_set() and flags == fcntl.LOCK_SH and os.fstat(fd).st_ino == inode:
            with pytest.raises(BlockingIOError):
                flock(fd, flags | fcntl.LOCK_NB)
            waiting.set()
        flock(fd, flags)

    monkeypatch.setattr(transaction, "_delete", pause)
    monkeypatch.setattr(fcntl, "flock", see_reader)
    with ThreadPoolExecutor(2) as pool:
        applied = pool.submit(removal.remove, experiment, "run", [run], confirm=True)
        try:
            assert hidden.wait(10)
            target = (
                ["--path", str(directory)]
                if by_path
                else [run, "-e", str(experiment.path)]
            )
            reader = pool.submit(main, ["read", "summary", *target, "--json"])
            assert waiting.wait(10)
        finally:
            finish.set()
        applied.result(timeout=10)
        assert reader.result(timeout=10) == 2
    code = "path_not_found" if by_path else "run_unknown"
    assert json.loads(capsys.readouterr().out)["refusals"][0]["code"] == code


def test_image_removal_names_runs_that_use_it(
    tmp_path: Path,
    release: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from awere.release.reader import verify
    from tests.support.image_fixtures import build_image, file, tar_bytes, write_layout

    monkeypatch.setenv("AWERE_IMAGE_STORE", str(tmp_path / "images"))
    image = build_image([tar_bytes([file("bin/x")])])
    layout = write_layout(tmp_path / "layout", [image])
    assert main(["install", str(layout)]) == 0
    capsys.readouterr()

    experiment = Experiment.create(tmp_path / "study")
    bare = tmp_path / "bare"
    shutil.copytree(verify(release).components["first"].path, bare)
    manifest_path = bare / "manifest.json"
    manifest = json.loads(manifest_path.read_bytes())
    manifest["image"] = {"digest": image.manifest_digest}
    manifest_path.write_bytes(canonical_bytes(manifest))
    package = experiment.install_path(bare)
    lock = fake_lock(FAMILIES["graph"](2).spec)
    assert package.digest is not None
    lock = replace(
        lock,
        instances={
            name: replace(
                inst,
                component=replace(inst.component, package_digest=package.digest),
                launch=replace(inst.launch, package_digest=package.digest),
            )
            for name, inst in lock.instances.items()
        },
    )
    run, folder = _record(experiment, "image-user", lock)
    assert (
        main(["remove", "image", image.manifest_digest, "-e", str(experiment.path)])
        == 0
    )
    assert f"is used by runs {run}" in capsys.readouterr().out
    assert folder.is_dir()
