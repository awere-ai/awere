"""Experiment export and load across project, package, and archive boundaries."""

from __future__ import annotations

import asyncio
import json
import re
import zipfile
from dataclasses import replace
from pathlib import Path

import pytest

from awere import runs
from awere.attempt.lockspec import scheduler_spec
from awere.attempt.preparation import start_run
from awere.attempt.store import RunStore
from awere.base.canonical import canonical_bytes
from awere.base.digest import sha256_text
from awere.base.refusal import Refused
from awere.base.tar import Entry, write_tar_file
from awere.experiment import exchange
from awere.experiment.directory import Experiment, checkpoint_file_name
from awere.export.experiment_export import (
    ExperimentExport,
    ExperimentExportError,
    ExportContent,
    PackageSource,
    package_member_prefix,
    write_experiment_export,
)
from awere.package.content import PackedContent, content_digest
from awere.package.layout import check_names
from tests.integration.test_experiment_export import members, reseal, rewrite
from tests.support.lock_fixtures import ZERO, run_spec
from tests.support.run_fakes import fake_lock, fake_policy
from tests.support.run_fixture import KEY, paged_run
from tests.support.run_runs import pool_for
from tests.unit.test_sched_properties import FAMILIES

pytestmark = pytest.mark.integration
ROOT = Path(__file__).resolve().parents[2]


def test_live_protected_starter_withholds_an_unindexed_tree(
    tmp_path: Path,
) -> None:
    project = Experiment.create(tmp_path / "project")
    data = tmp_path / "source"
    data.mkdir()
    (data / "file").write_text("protected bytes")
    digest = project.install_data(data).digest
    assert digest is not None
    scenario = FAMILIES["graph"](2)
    lock = fake_lock(scenario.spec)
    lock = replace(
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
    scenario = replace(scenario, spec=scheduler_spec(lock))
    run_id, directory = project.new_run_directory("complete")

    async def record() -> None:
        controller = await start_run(
            directory / "store",
            run_id,
            lock,
            scenario.spec,
            fake_policy(scenario.spec),
            pool_for(scenario),
        )
        try:
            assert await controller.run() == "succeeded"
        finally:
            controller.store.close()

    asyncio.run(record())
    archive = tmp_path / "study"
    with project.starting_run("starting") as (starting_id, starting_dir):
        with RunStore(starting_dir / "store") as store:
            store.create_run(starting_id, lock.to_document(), protect_data=True)
        report = exchange.export_experiment(project, archive, data=True)
    rows = report.inventory["data"]
    assert isinstance(rows, list)
    (row,) = rows
    assert row["reason"] == "protected"
    assert not any(path.startswith("data/blobs/") for path in members(archive))


def _unknown_manifest(tmp_path: Path) -> PackageSource:
    package = tmp_path / "package"
    package.mkdir()
    (package / "manifest.json").write_bytes(
        canonical_bytes({"format": "awere.manifest", "version": 99})
    )
    write_tar_file(package / "bundle.tar", [Entry("host", True, b"example")])
    names = ("bundle.tar", "manifest.json")
    digest = content_digest(
        PackedContent(
            check_names("package", names), lambda name: (package / name).open("rb")
        )
    )
    return PackageSource(digest, package, names)


def test_bare_install_refuses_unsupported_manifest(tmp_path: Path) -> None:
    project = Experiment.create(tmp_path / "project")
    with pytest.raises(Refused, match="version_unsupported"):
        project.install_path(_unknown_manifest(tmp_path).directory)
    assert project.pool.packages() == []


def test_load_refuses_unsupported_carried_manifest(tmp_path: Path) -> None:
    archive = tmp_path / "export"
    package = _unknown_manifest(tmp_path)
    with pytest.raises(ExperimentExportError, match="version 99"):
        write_experiment_export(archive, ExportContent({}, packages=[package]))
    assert not archive.exists()

    # Supply the reader with an independently assembled, correctly hashed package.
    write_experiment_export(archive, ExportContent({}))
    raw = members(archive)
    files = []
    for name in package.files:
        data = (package.directory / name).read_bytes()
        raw[package_member_prefix(package.package_digest) + name] = data
        files.append({"path": name, "digest": sha256_text(data), "size": len(data)})
    row = {"package_digest": package.package_digest, "files": files}
    reseal(raw, lambda body: body["components"].append(row))
    rewrite(archive, raw)
    target = tmp_path / "target"
    with pytest.raises(Refused, match="version 99"):
        exchange.load_experiment(archive, target)
    assert not target.exists()


def _write_named(project: Experiment, document: dict) -> None:
    project.specs_directory.mkdir()
    (project.specs_directory / "test.json").write_bytes(canonical_bytes(document))


@pytest.mark.parametrize(
    "change,pointer,code",
    [
        (
            {"network": {"packages": {"gateway": {"package": 42}}}},
            "/network/packages/gateway/package",
            "document_invalid",
        ),
        (
            {"components": {"awere.demo.reader": "1.0.0"}},
            "/components/awere.demo.reader",
            "component_name_reserved",
        ),
    ],
)
def test_export_refuses_invalid_named_spec(
    tmp_path: Path, change: dict, pointer: str, code: str
) -> None:
    project = Experiment.create(tmp_path / "project")
    from tests.support import format_schemas

    _write_named(project, {**run_spec({}, version=1), "components": {}, **change})
    try:
        with pytest.raises(Refused) as refused:
            exchange.export_experiment(project, tmp_path / "export")
        assert refused.value.refusal.pointer == pointer
        assert refused.value.refusal.code == code
    finally:
        # Keep the deliberately invalid reader input from duplicating the failure.
        format_schemas.VIOLATIONS[:] = [
            report for report in format_schemas.VIOLATIONS if pointer not in report
        ]


def test_noncanonical_pooled_schema_exports_canonical_bytes(tmp_path: Path) -> None:
    project = Experiment.create(tmp_path / "project")
    source = (
        ROOT
        / "tests/support/conformance_components/schemas/schemas/conf.number/1.0.json"
    )
    target = project.schema_pool.file("conf.number", "1.0")
    target.parent.mkdir()
    target.write_bytes(source.read_bytes())
    canonical = canonical_bytes(json.loads(source.read_bytes()))
    assert target.read_bytes() != canonical

    archive = tmp_path / "export"
    exchange.export_experiment(project, archive)
    assert members(archive)["schemas/conf.number/1.0.json"] == canonical
    exchange.load_experiment(archive, tmp_path / "loaded")


@pytest.fixture
def conflicting_source_archive(tmp_path: Path) -> Path:
    project = Experiment.create(tmp_path / "project")
    run_id, directory = project.new_run_directory("source")
    paged_run(directory, run_id, checkpoints=1)
    with runs.open_run(directory) as history:
        checkpoint = history.checkpoints()[0]
    full = tmp_path / "full.awere-run"
    partial = tmp_path / "partial"
    runs.export(directory, full)
    other = tmp_path / "other"
    paged_run(other, run_id, checkpoints=1, vary=False)
    with runs.open_run(other) as history:
        different = history.checkpoints()[0]
    assert different.content_digest != checkpoint.content_digest
    runs.export(other, partial, checkpoint=different.name)
    source = Experiment.create(tmp_path / "sources")
    source.import_path(full)
    with pytest.raises(Refused):
        source.import_path(partial)
    archive = tmp_path / "archive"
    exchange.export_experiment(source, archive)
    raw = members(archive)
    root = json.loads(raw["experiment-export.json"])
    path = "sources/" + checkpoint_file_name(run_id, different.content_digest)
    data = partial.read_bytes()
    raw[path] = data
    root["content"]["sources"].append(
        {"path": path, "digest": sha256_text(data), "size": len(data)}
    )
    root["content"]["sources"].sort(key=lambda row: row["path"])
    root["content_root"] = sha256_text(canonical_bytes(root["content"]))
    raw["experiment-export.json"] = canonical_bytes(root)
    return rewrite(tmp_path / "conflicting", raw)


def test_load_refuses_a_full_source_and_checkpoint_for_same_run(
    tmp_path: Path, conflicting_source_archive: Path
) -> None:
    target = tmp_path / "clone"
    with pytest.raises(Refused, match="conflicting sources"):
        exchange.load_experiment(conflicting_source_archive, target)
    assert not target.exists()


def test_resealed_reexport_changes_run_root_and_preserves_trajectory(
    tmp_path: Path,
) -> None:
    project = Experiment.create(tmp_path / "project")
    run_id, directory = project.new_run_directory("sealed")
    paged_run(directory, run_id, checkpoints=1)
    first, second = tmp_path / "first", tmp_path / "second"
    exchange.export_experiment(project, first, key=KEY)
    clone = tmp_path / "clone"
    exchange.load_experiment(first, clone, key=KEY)
    exchange.export_experiment(Experiment(clone), second, key=KEY)

    roots, trajectories = [], []
    for i, archive in enumerate((first, second)):
        with ExperimentExport(archive) as opened:
            (entry,) = opened.verified.runs
            roots.append(entry.content_root)
            file = tmp_path / f"export-{i}.awere-run"
            opened.copy_to(entry.path, file)
        with runs.open_run(file, key=KEY) as history:
            trajectories.append(history.trajectory_digest())
    assert roots[0] != roots[1]
    assert trajectories[0] == trajectories[1]


def test_load_refuses_extra_field_in_local_zip_header(tmp_path: Path) -> None:
    project = Experiment.create(tmp_path / "project")
    exchange.export_experiment(project, tmp_path / "valid")
    archive = tmp_path / "local-extra"
    with zipfile.ZipFile(archive, "w") as out:
        for path, data in members(tmp_path / "valid").items():
            info = zipfile.ZipInfo(path)
            info.create_system = 3
            info.external_attr = 0o100600 << 16
            info.extra = b"\x55\x54\x00\x00"
            out.writestr(info, data)
            info.extra = b""
    with zipfile.ZipFile(archive) as opened:
        assert all(not info.extra for info in opened.infolist())
    with pytest.raises(Refused, match="extra field other than ZIP64"):
        exchange.load_experiment(archive, tmp_path / "clone")


def test_portability_includes_unavailable_network_package(tmp_path: Path) -> None:
    project = Experiment.create(tmp_path / "project")
    document = run_spec({}, version=1)
    document.update(components={}, network={"packages": {"gateway": {"package": ZERO}}})
    _write_named(project, document)
    report = exchange.export_experiment(project, tmp_path / "export")
    assert report.portability == [
        {
            "path": "specs/test.json",
            "references": [
                {
                    "pointer": "/network/packages/gateway/package",
                    "reference": ZERO,
                    "portable": False,
                }
            ],
        }
    ]


def test_experiment_export_version_refusal_names_current_version(
    tmp_path: Path,
) -> None:
    path = tmp_path / "export"
    write_experiment_export(path, ExportContent({}))
    raw = members(path)
    root = json.loads(raw["experiment-export.json"])
    root["version"] = 3
    raw["experiment-export.json"] = canonical_bytes(root)
    with pytest.raises(ExperimentExportError) as refused:
        ExperimentExport(rewrite(tmp_path / "unsupported", raw))
    assert getattr(refused.value, "code", None) == "version_unsupported"
    assert re.search(r"\bversion 1\b", str(refused.value))
