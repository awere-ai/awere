"""Discovery and project ownership."""

from __future__ import annotations

import asyncio
import errno
import json
import os
import re
import shutil
import subprocess
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import pytest

from awere import runs
from awere.experiment import operations
from awere.experiment.directory import GITIGNORE, POOL_DIRECTORIES, Experiment
from awere.localrun.run import LocalRun
from awere.lock.lock import Lock
from awere.release.packing import pack as pack_release
from tests.integration.test_cli import call, refusal_code
from tests.support import run_runs
from tests.support.lock_fixtures import instance, manifest, run_spec
from tests.support.packing import write_package
from tests.support.releases import write_release
from tests.support.schema_packages import schema
from tests.unit.test_runs_fakes import FAMILIES, live_run, make_pool

pytestmark = pytest.mark.integration
EXTERNAL_DATA = "data-that-is-not-present"


async def _start_fake(
    _spec: object, directory: Path, *, run_id: str, **_options: object
) -> runs.Run:
    scenario = FAMILIES["graph"](1)
    return await live_run(directory, scenario, make_pool(scenario), run_id=run_id)


async def begin_start_fake(
    _planned: object,
    directory: Path,
    *,
    run_id: str,
    before_record: Callable[[], None] | None = None,
    **_options: object,
) -> LocalRun:
    """A path-based start plans with staged packages, then publishes them."""
    if before_record is not None:
        before_record()
    return (await _start_fake(_planned, directory, run_id=run_id))._local


@pytest.fixture(scope="module")
def authored_spec(tmp_path_factory: pytest.TempPathFactory) -> Path:
    project = tmp_path_factory.mktemp("p0-example")
    component = project / "pkg" / "c"
    component.mkdir(parents=True)
    (component / "host.py").write_text(
        "# The layout test supplies an in-process host.\n"
    )
    write_package(component, manifest(ports=[]))
    write_release(project / "schema-source", "test", [schema("test.config")])
    pack_release(project / "schema-source", project / "schemas")
    spec = project / "run-spec.json"
    spec.write_text(json.dumps(run_spec({"worker": instance()})))
    return spec


@pytest.fixture(scope="module")
def recorded(
    tmp_path_factory: pytest.TempPathFactory, authored_spec: Path
) -> tuple[Experiment, str]:
    project = Experiment.create(tmp_path_factory.mktemp("p0-recorded"))
    spec = authored_spec
    project.install_path(spec.parent / "schemas")
    project.install_path(spec.parent / "pkg" / "c")
    run_id, directory = project.new_run_directory("recorded")

    async def record() -> None:
        live = await _start_fake(None, directory, run_id=run_id)
        async with live:
            await live.drive()
            assert (await live.finish()).state == "succeeded"

    original = run_runs.fake_lock

    def with_external_data(*args, **kwargs) -> Lock:
        lock = original(*args, **kwargs)
        return replace(
            lock,
            instances={
                name: replace(
                    instance,
                    data_bindings={"corpus": {"path": EXTERNAL_DATA}},
                )
                for name, instance in lock.instances.items()
            },
        )

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(run_runs, "fake_lock", with_external_data)
        asyncio.run(record())
    return project, run_id


def _files(root: Path) -> dict[str, bytes]:
    return {
        str(path.relative_to(root)): path.read_bytes()
        for path in root.rglob("*")
        if path.is_file() and not path.is_symlink()
    }


def test_fresh_clone_and_project_root_files_are_independent(
    recorded: tuple[Experiment, str],
    authored_spec: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(operations, "begin_start", begin_start_fake)
    example, _ = recorded
    spec = authored_spec
    project = tmp_path / "clone"
    root = project / ".awere"
    root.mkdir(parents=True)
    for name in (".gitignore", "experiment.json", "index.json"):
        shutil.copyfile(example.root / name, root / name)
    (project / "experiment.json").write_text(
        '{"format":"awere.experiment","version":0}'
    )
    for name in POOL_DIRECTORIES:
        (project / name).mkdir()
        (project / name / "user.txt").write_text(name)
    monkeypatch.chdir(project / "data")
    before = _files(project)
    assert call("list", "runs", "--json").document["runs"] == []
    assert call("list", "schemas", "--json").document["schemas"] == []
    assert call("gc", "--json").document["deleted"] is False
    assert _files(project) == before
    assert {path.name for path in root.iterdir()} == {
        ".gitignore",
        "experiment.json",
        "index.json",
    }

    assert call("install", spec.parent / "schemas").status == 0
    assert call("run", "--plan", spec, "--json").status == 0
    commands = tmp_path / "commands.txt"
    commands.touch()
    result = call("run", spec, "--name", "clone", "--commands", commands, "--json")
    assert result.status == 0, result.err
    assert call("read", "summary", "clone", "--json").status == 0
    assert {
        k: v for k, v in _files(project).items() if not k.startswith(".awere/")
    } == {k: v for k, v in before.items() if not k.startswith(".awere/")}
    (root / "specs").mkdir()
    (root / "specs" / "test.json").write_text(
        json.dumps(
            {
                "format": "awere.run-spec",
                "version": 1,
                "components": {},
                "instances": {},
                "options": {"isolation": "debug"},
            }
        )
    )
    scratch_name = project / ".awere-scratch"
    scratch_name.mkdir()
    (scratch_name / "user.txt").write_text("project files")
    before_export = set(project.iterdir())
    output = project / "evidence.awere-exp"
    assert call("export", "experiment", "-o", output, "--json").status == 0
    assert set(project.iterdir()) == before_export | {output}
    assert _files(scratch_name) == {"user.txt": b"project files"}

    git = ["git", "-C", str(project)]
    subprocess.run([*git, "init", "-q"], check=True)
    status = subprocess.check_output(
        [*git, "status", "--porcelain", "-uall"], text=True
    )
    assert {
        line[3:] for line in status.splitlines() if line[3:].startswith(".awere/")
    } == {
        ".awere/.gitignore",
        ".awere/experiment.json",
        ".awere/index.json",
        ".awere/specs/test.json",
    }


def test_init_defaults_to_current_project_with_user_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "notes.md").write_text("notes")
    initialized = call("init", "--json", "--name", "study")
    assert initialized.status == 0, initialized.err
    assert initialized.document["version"] == 1
    assert initialized.document["kind"] == "created"
    assert call("list", "--json").document["runs"] == []
    assert (tmp_path / "notes.md").read_text() == "notes"


@pytest.mark.parametrize("inside", [".awere", ".awere/runs"])
def test_cli_discovers_project_from_inside_awere(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, inside: str
) -> None:
    experiment = Experiment.create(tmp_path / "project")
    monkeypatch.chdir(experiment.path / inside)
    listed = call("list", "--json")
    assert listed.status == 0, listed.err
    assert listed.document["runs"] == []


@pytest.mark.parametrize("json_output", [False, True])
def test_cli_reports_repair_and_adds_missing_metadata(
    tmp_path: Path, json_output: bool
) -> None:
    project = tmp_path / "project"
    root = project / ".awere"
    root.mkdir(parents=True)
    result = call("init", project, *(["--json"] if json_output else []))
    assert result.status == 0, result.err
    if json_output:
        assert result.document["kind"] == "repaired"
    else:
        assert result.out == f"repaired the experiment directory {project}\n"
    assert (root / ".gitignore").read_text() == GITIGNORE
    assert json.loads((root / "index.json").read_bytes()) == {
        "format": "awere.experiment-index",
        "version": 1,
        "components": [],
        "data": [],
    }


def _old(project: Experiment, tmp_path: Path) -> Path:
    old = tmp_path / "old"
    old.mkdir()
    (old / "experiment.json").write_text(
        '{"format":"awere.experiment","version":0,"name":"legacy","description":"original"}'
    )
    (old / "authored.json").write_text("author's file")
    for pool in POOL_DIRECTORIES:
        shutil.copytree(project.root / pool, old / pool)
    return old


def test_discovery_refuses_an_unsupported_descriptor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = _old(Experiment.create(tmp_path / "project"), tmp_path)
    nested = old / "nested"
    nested.mkdir()
    monkeypatch.chdir(nested)
    result = call("list", "--json")
    assert result.status == 2
    [refusal] = result.document["refusals"]
    assert refusal["code"] == "version_unsupported"
    assert "version 0 of awere.experiment" in refusal["why"]
    assert re.search(r"\bawere\.experiment version 1\b", refusal["fix"])
    assert re.search(r"\bS7 7\.4\.1\b", refusal["fix"])


@pytest.mark.parametrize("race", [False, True])
def test_init_from_publishes_only_awere_into_existing_empty_project(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    race: bool,
    recorded: tuple[Experiment, str],
) -> None:
    from awere.experiment import exchange

    original, _ = recorded
    export = tmp_path / "from.awere-exp"
    exported = call("export", "experiment", "-e", original.path, "-o", export)
    assert exported.status == 0, exported.err
    project = tmp_path / "project"
    project.mkdir()
    sibling = tmp_path / ".awere-load-existing"
    sibling.mkdir()
    (sibling / "notes.txt").write_text("user files")
    inode = project.stat().st_ino
    publish = exchange.publish_awere

    def publish_from_sibling(
        source: Path, target: Path, *, require_empty: bool = False
    ) -> None:
        assert require_empty and not list(target.iterdir())
        staging = source.parent.parent
        assert staging.parent == target.resolve().parent
        assert staging.name.startswith(".awere-load-")
        if race:
            (target / "user.txt").write_text("mine")
        publish(source, target, require_empty=require_empty)

    monkeypatch.setattr(exchange, "publish_awere", publish_from_sibling)
    monkeypatch.chdir(tmp_path)
    result = call("init", project.name, "--from", export, "--json")
    assert project.stat().st_ino == inode
    if race:
        assert refusal_code(result) == "experiment_exists"
        assert _files(project) == {"user.txt": b"mine"}
    else:
        assert result.status == 0, result.err or result.out
        assert {path.name for path in project.iterdir()} == {".awere"}
        assert (project / ".awere" / "experiment.json").is_file()
    assert list(tmp_path.glob(".awere-load-*")) == [sibling]
    assert (sibling / "notes.txt").read_text() == "user files"


@pytest.mark.parametrize("exists", [False, True])
def test_init_from_refuses_publication_os_error_and_cleans_staging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, exists: bool
) -> None:
    from awere.experiment import directory

    original = Experiment.create(tmp_path / "original")
    export = tmp_path / "from.awere-exp"
    exported = call("export", "experiment", "-e", original.path, "-o", export)
    assert exported.status == 0, exported.err
    project = tmp_path / "project"
    if exists:
        project.mkdir()
    rename = directory.rename_new

    def refuse_rename(source: Path, target: Path) -> None:
        if target == project / ".awere":
            raise OSError(errno.EXDEV, os.strerror(errno.EXDEV), target)
        rename(source, target)

    monkeypatch.setattr(directory, "rename_new", refuse_rename)
    result = call("init", project, "--from", export, "--json")
    assert refusal_code(result) == "output_invalid"
    assert result.document["refusals"][0]["class"] == "engineering"
    assert project.exists() == exists
    if exists:
        assert list(project.iterdir()) == []


@pytest.mark.parametrize("operation", ["init", "load"])
def test_project_publication_syncs_contents_then_destination_parent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    from awere.experiment import directory, exchange

    original = Experiment.create(tmp_path / "original")
    archive = tmp_path / "archive"
    exchange.export_experiment(original, archive)
    target = tmp_path / "target"
    publication = target / ".awere"
    events: list[tuple[str, object]] = []
    fsync = os.fsync
    rename_new = directory.rename_new

    def track_sync(fd: int) -> None:
        events.append(("sync", Path(os.readlink(f"/proc/self/fd/{fd}"))))
        fsync(fd)

    def track_rename(source: Path, destination: Path) -> None:
        if destination == publication:
            events.append(("publish", source))
        rename_new(source, destination)

    monkeypatch.setattr(os, "fsync", track_sync)
    monkeypatch.setattr(directory, "rename_new", track_rename)
    if operation == "init":
        Experiment.create(target)
    else:
        exchange.load_experiment(archive, target)

    ((number, stage),) = [
        (i, path) for i, (kind, path) in enumerate(events) if kind == "publish"
    ]
    assert isinstance(stage, Path)
    metadata = stage
    prior_syncs = [path for kind, path in events[:number] if kind == "sync"]
    assert metadata / "experiment.json" in prior_syncs
    assert metadata / "index.json" in prior_syncs
    assert stage in prior_syncs
    assert ("sync", publication.parent) in events[number + 1 :]


def test_install_refuses_data_source_containing_staging(tmp_path: Path) -> None:
    project = Experiment.create(tmp_path / "project")
    (project.path / "notes").write_text("notes")

    result = call("install", "--data", project.path, "-e", project.path, "--json")

    assert refusal_code(result) == "data_source_overlap"
    assert not project.temporary_directory.exists()
