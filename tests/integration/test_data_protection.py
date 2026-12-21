"""Project data protection across live stores and portable containers."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from awere_verify.experiment import verify as verify_experiment
from awere_verify.report import verify as verify_run

from awere import runs
from awere.attempt.lockspec import scheduler_spec
from awere.attempt.preparation import list_checkpoints
from awere.attempt.store import RunStore
from awere.base.canonical import canonical_bytes
from awere.base.refusal import Refused
from awere.experiment import exchange, operations
from awere.experiment.directory import Experiment
from awere.experiment.index import parse_index
from awere.export.checkpoint_file import open_checkpoint_file
from awere.export.experiment_export import (
    ExperimentExport,
    ExperimentExportError,
    ExportContent,
    write_experiment_export,
)
from awere.export.run_export import RunExportError
from awere.export.verification import inspect_run_export
from awere.localrun.run import LocalRun, latest_lock
from awere.values.errors import StorageConflictError
from awere.values.recording import WeakerSettingWarning
from tests.support.run_fakes import fake_lock, fake_planner, fake_policy
from tests.support.run_fixture import (
    KEY,
    export_key,
    members_of,
    rewrite_content,
    write_members,
)
from tests.support.run_runs import pool_for, start_scenario
from tests.unit.test_sched_properties import FAMILIES


def _descriptor(project: Experiment, value: bool) -> None:
    document = project.descriptor()
    path = project.root / "experiment.json"
    path.write_bytes(
        canonical_bytes(
            {
                "format": "awere.experiment",
                "version": 1,
                **document,
                "protect_data": value,
            }
        )
    )


def _start(project: Experiment, *, protect_data: bool = False) -> tuple[str, Path, str]:
    scenario = FAMILIES["graph"](2)
    scenario = replace(scenario, spec=scheduler_spec(fake_lock(scenario.spec)))
    run_id, directory = project.new_run_directory("subject")

    async def record() -> str:
        names = {item.name for item in scenario.spec.instances}
        controller = await start_scenario(
            directory / "store",
            scenario,
            pool_for(scenario),
            run_id=run_id,
            snapshot=names,
            protect_data=protect_data,
        )
        with controller.store:
            task = asyncio.create_task(controller.run())
            await asyncio.sleep(0)
            await controller.checkpoint()
            await task
            return list_checkpoints(controller.store)[0].published.content_digest

    return run_id, directory, asyncio.run(record())


def test_export_uses_current_project_and_checks_its_provenance(tmp_path: Path) -> None:
    project = Experiment.create(tmp_path / "project")
    run_id, directory, checkpoint = _start(project)
    _descriptor(project, True)

    with pytest.raises(Refused, match="protection_required"):
        operations.export_run(project, run_id, tmp_path / "refused", views=True)
    with pytest.warns(WeakerSettingWarning, match="protected data, unprotected export"):
        plain = operations.export_run(
            project,
            run_id,
            tmp_path / "plain.awere-run",
            allow_unencrypted=True,
        ).path
    report = inspect_run_export(plain)
    assert report.protect_data and report.project_protect_data
    assert verify_run(str(plain))["verdict"] == "valid"
    with RunStore(directory / "store", read_only=True) as store:
        assert store.run()[1]["protect_data"] is False
        tags = store.run()[1]["tags"]
        assert isinstance(tags, list)
        assert "protected data, unprotected export" not in tags

    for field in ("protect_data", "project_protect_data", "tags"):
        broken = rewrite_content(
            plain,
            tmp_path / f"bad-{field}.awere-run",
            lambda root: root.update({field: [] if field == "tags" else False}),
        )
        with pytest.raises(RunExportError, match="protect_data|protection tags"):
            inspect_run_export(broken)
        assert verify_run(str(broken))["verdict"] == "invalid"

    sealed = operations.export_run(project, run_id, tmp_path / "sealed", key=KEY).path
    members = members_of(sealed)
    envelope = json.loads(members["envelope.json"])
    members["envelope.json"] = canonical_bytes({**envelope, "protect_data": False})
    forged = write_members(tmp_path / "forged-envelope", members)
    with pytest.raises(RunExportError, match="envelope"):
        inspect_run_export(forged, key=export_key())
    assert verify_run(str(forged), key=bytes.fromhex(KEY))["verdict"] == "invalid"

    mounted_file = operations.export_checkpoint(
        project,
        run_id,
        checkpoint,
        tmp_path / "checkpoint",
        key=KEY,
    ).path
    with open_checkpoint_file(mounted_file, export_key()) as mounted:
        assert mounted.protect_data


def test_extracted_checkpoint_keeps_the_source_exports_protection(
    tmp_path: Path,
) -> None:
    project = Experiment.create(tmp_path / "project")
    run_id, directory, checkpoint = _start(project)
    assert not runs.inspect(directory).protect_data
    _descriptor(project, True)
    source = operations.export_run(project, run_id, tmp_path / "source", key=KEY)
    assert inspect_run_export(source.path, key=export_key()).protect_data

    out = tmp_path / "checkpoint.awere-ckpt"
    with pytest.raises(Refused, match="protection_required"):
        runs.export(source.path, out, checkpoint=checkpoint, source_key=KEY)
    assert not out.exists()

    with pytest.warns(WeakerSettingWarning, match="protected data, unprotected export"):
        plain = runs.export(
            source.path,
            out,
            checkpoint=checkpoint,
            source_key=KEY,
            allow_unencrypted=True,
        )
    content = json.loads(members_of(plain.path)["checkpoint-file.json"])["content"]
    assert content["protect_data"] is True
    assert content["tags"] == ["protected data, unprotected export"]
    assert content["protection"]["public_hub_upload"] == "refused"
    with open_checkpoint_file(plain.path) as mounted:
        assert mounted.protect_data
        assert mounted.source_export_root == source.content_root

    sealed = runs.export(
        source.path,
        tmp_path / "sealed.awere-ckpt",
        checkpoint=checkpoint,
        source_key=KEY,
        key=KEY,
    )
    with open_checkpoint_file(sealed.path, export_key()) as mounted:
        assert mounted.protect_data


def test_protected_export_omits_pool_only_trees(tmp_path: Path) -> None:
    project = Experiment.create(tmp_path / "project", protect_data=True)
    tree = tmp_path / "tree"
    tree.mkdir()
    file = tree / "file"
    file.write_text("indexed bytes")
    indexed = project.install_data(tree, name="dataset").digest
    file.write_text("unreferenced bytes")
    pool_only = project.install_data(tree).digest
    assert pool_only is not None
    assert (
        pool_only not in parse_index(project.root, project.index_path.read_bytes()).data
    )

    report = exchange.export_experiment(project, tmp_path / "archive", data=True)
    assert report.inventory["data"] == [
        {"digest": indexed, "state": "referenced", "reason": "protected"}
    ]
    assert verify_experiment(report.path)["verdict"] == "valid"
    loaded = Experiment(
        exchange.load_experiment(report.path, tmp_path / "restored").path
    )
    assert (
        pool_only not in parse_index(loaded.root, loaded.index_path.read_bytes()).data
    )


def test_plaintext_source_is_reviewed_and_an_unread_source_withholds_trees(
    tmp_path: Path,
) -> None:
    author = Experiment.create(tmp_path / "author")
    _, directory, _ = _start(author)
    source = runs.export(directory, tmp_path / "plain.awere-run").path
    sealed = runs.export(directory, tmp_path / "sealed.awere-run", key=KEY).path

    recipient = Experiment.create(tmp_path / "recipient", protect_data=True)
    imported = recipient.import_path(source)
    with pytest.raises(Refused, match="export_carriers_unreviewed") as error:
        exchange.export_experiment(recipient, tmp_path / "refused")
    assert "plaintext sources: 1 files" in error.value.refusal.why
    reviewed = exchange.export_experiment(
        recipient, tmp_path / "reviewed", accept_carriers=True
    )
    assert (
        members_of(reviewed.path)[f"sources/{imported.path.name}"]
        == source.read_bytes()
    )

    unopened = Experiment.create(tmp_path / "unopened")
    unopened.import_path(sealed, key=KEY)
    data = tmp_path / "data"
    data.mkdir()
    (data / "file").write_text("held privately")
    tree = unopened.install_data(data, name="private")
    output = exchange.export_experiment(unopened, tmp_path / "unread", data=True).path
    assert (
        verify_experiment(output, source_key=bytes.fromhex(KEY))["verdict"]
        == "incomplete"
    )
    with ExperimentExport(output) as opened:
        assert opened.verified.inventory["data"] == [
            {"digest": tree.digest, "state": "referenced", "reason": "protected"}
        ]
    exchange.load_experiment(output, tmp_path / "copy", source_key=KEY)
    assert Experiment(tmp_path / "copy").protect_data


def test_readers_refuse_a_carried_blob_under_protection(tmp_path: Path) -> None:
    project = Experiment.create(tmp_path / "project")
    data = tmp_path / "tree"
    data.mkdir()
    (data / "content").write_text("tree bytes")
    digest = project.install_data(data, name="tree").digest
    assert digest is not None
    with pytest.raises(ExperimentExportError, match="protect_data"):
        write_experiment_export(
            tmp_path / "forbidden",
            ExportContent(descriptor={"protect_data": True}, trees={digest: b"[]"}),
        )
    ordinary = exchange.export_experiment(project, tmp_path / "ordinary", data=True)
    members = members_of(ordinary.path)
    name = "experiment-export.json"
    root = json.loads(members[name])
    root["content"]["protect_data"] = True
    from awere.base.digest import sha256_text

    root["content_root"] = sha256_text(canonical_bytes(root["content"]))
    members[name] = canonical_bytes(root)
    forged = write_members(tmp_path / "forged-experiment", members)
    with pytest.raises(ExperimentExportError, match="protect_data"):
        ExperimentExport(forged)
    assert verify_experiment(forged)["verdict"] == "invalid"


def test_unreadable_working_store_withholds_trees(tmp_path: Path) -> None:
    project = Experiment.create(tmp_path / "study")
    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / "data").write_text("private input")
    digest = project.install_data(tree, name="dataset").digest
    run_id, directory = project.new_run_directory("unreadable")
    store = directory / "store"
    store.mkdir()
    (store / "metadata.sqlite").write_bytes(b"damaged database")

    exported = exchange.export_experiment(project, tmp_path / "archive", data=True)
    assert exported.inventory["protect_data"] is True
    assert exported.inventory["data"] == [
        {"digest": digest, "state": "referenced", "reason": "protected"}
    ]
    assert exported.runs == ()
    assert [(notice.code, notice.subjects) for notice in exported.notices] == [
        ("store_invalid", (run_id,))
    ]
    assert verify_experiment(exported.path)["verdict"] == "valid"


def test_loaded_restore_and_standalone_derive_preserve_protection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from importlib import import_module

    author = Experiment.create(tmp_path / "author")
    run_id, _, checkpoint = _start(author)
    package = exchange.export_experiment(author, tmp_path / "study").path
    copy = Experiment(exchange.load_experiment(package, tmp_path / "copy").path)
    assert not copy.protect_data
    _descriptor(copy, True)
    protected_run = operations.export_run(
        copy, run_id, tmp_path / "protected-run", key=KEY
    )
    source = runs.export(
        protected_run.path,
        tmp_path / "checkpoint",
        checkpoint=checkpoint,
        source_key=KEY,
        key=KEY,
    )
    receiver = Experiment.create(tmp_path / "receiver")
    receiver.import_path(source.path, key=KEY)

    scenario = FAMILIES["graph"](2)
    lock = fake_lock(scenario.spec)
    scenario = replace(scenario, spec=scheduler_spec(lock))

    class Planner:
        def __init__(self, resolver, _root, options, **_kwargs):
            self.resolver = resolver
            self.options = options
            self.pool: Any = pool_for(scenario)
            self.pool.failures = {}
            self.plan = fake_planner(
                scenario.spec, fake_policy(scenario.spec), self.pool
            )

        def __call__(self, base, changes):
            return self.plan(base, changes)

        def unchecked(self):
            return None

        def fetch_images(self):
            pass

        def begin(self, _root):
            pass

        def local_run(self, controller, root):
            return LocalRun(root, latest_lock(controller.store), controller, self.pool)

    monkeypatch.setattr(import_module("awere.localrun.run"), "LocalPlanner", Planner)
    monkeypatch.setattr(operations, "verify_packages", lambda *_args, **_kwargs: None)

    async def drive() -> str:
        async with await operations.restore(
            copy, run_id, checkpoint=checkpoint
        ) as live:
            assert runs.inspect(live.root).protect_data
            await live.drive()
            await live.finish()
        _descriptor(copy, False)
        async with await operations.restore(
            copy, run_id, checkpoint=checkpoint
        ) as live:
            assert runs.inspect(live.root).protect_data
            await live.drive()
            await live.finish()
        async with await operations.derive(
            receiver, run_id, checkpoint=checkpoint, key=KEY
        ) as live:
            await live.drive()
            await live.finish()
            return live.run_id

    child = asyncio.run(drive())
    assert runs.inspect(receiver.runs_directory / child).protect_data
    with RunStore(copy.runs_directory / run_id / "store") as store:
        with pytest.raises(StorageConflictError, match="only be strengthened"):
            store.update_run({"protect_data": False})


def test_init_sets_the_switch_before_any_run(tmp_path: Path) -> None:
    from awere.cli import main
    from tests.support.lock_fixtures import run_spec

    project_dir = tmp_path / "study"
    assert main(["init", str(project_dir), "--protect-data"]) == 0
    project = Experiment(project_dir)
    assert project.protect_data
    source = tmp_path / "simple.json"
    source.write_bytes(
        canonical_bytes(run_spec({}, options={"end": {"logical_end": "1"}}))
    )

    async def drive() -> Path:
        async with await operations.start(project, source) as live:
            await live.drive()
            await live.finish()
            return live.root

    directory = asyncio.run(drive())
    assert runs.inspect(directory).protect_data
    assert "protect_data" not in runs.inspect(directory).tags


def test_packaged_copy_requires_carrier_acceptance(tmp_path: Path) -> None:
    from awere.base.tar import Entry, write_tar_file
    from tests.support.lock_fixtures import manifest

    project = Experiment.create(tmp_path / "project", protect_data=True)
    data = tmp_path / "tree"
    data.mkdir()
    secret = b"private example bytes"
    (data / "file").write_bytes(secret)
    project.install_data(data, name="dataset")

    package = tmp_path / "package"
    package.mkdir()
    declaration = manifest([])
    del declaration["config_schema"]
    (package / "manifest.json").write_bytes(canonical_bytes(declaration))
    write_tar_file(
        package / "bundle.tar",
        [Entry("awere-host", True, b"example"), Entry("copy", False, secret)],
    )
    project.install_path(package)

    with pytest.raises(Refused, match="export_carriers_unreviewed") as error:
        exchange.export_experiment(project, tmp_path / "refused", data=True)
    assert "package files" in error.value.refusal.why
    reviewed = exchange.export_experiment(
        project,
        tmp_path / "reviewed",
        data=True,
        accept_carriers=True,
    )
    files = members_of(reviewed.path)
    assert all(not name.startswith("data/") for name in files)
    assert any(
        secret in data for name, data in files.items() if name.endswith("/bundle.tar")
    )
