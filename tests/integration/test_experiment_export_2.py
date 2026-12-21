"""Experiment export through the runtime reader and CLI."""

from __future__ import annotations

import asyncio
import json
import zipfile
from collections.abc import Callable, Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

import pytest

from awere import runs
from awere.attempt.lockspec import scheduler_spec
from awere.attempt.preparation import latest_lock, start_run
from awere.attempt.store import LOCK_MEDIA, RunStore, cited_object_doc
from awere.base.canonical import canonical_bytes
from awere.base.digest import sha256_text
from awere.base.filesystem import remove_tree
from awere.base.refusal import Refused
from awere.directories.verification import verification_record
from awere.experiment import exchange, operations, removal
from awere.experiment.directory import Experiment
from awere.export.experiment_export import ExperimentExport
from awere.lock.lock import Lock
from tests.integration.test_cli import call
from tests.support.cli_documents import check
from tests.support.lock_fixtures import digest_of
from tests.support.run_fakes import fake_lock, fake_policy
from tests.support.run_fixture import starting_restore
from tests.support.run_runs import pool_for
from tests.support.schema_packages import schema as schema_document
from tests.unit.test_sched_properties import FAMILIES

pytestmark = pytest.mark.integration
VECTORS = Path(__file__).resolve().parents[2] / "spec" / "vectors"
EXPORTS = VECTORS / "exports"
MANIFEST = json.loads((VECTORS / "experiment-export-1.json").read_bytes())
SOURCE_KEY = "27" * 32


def _rows(report: exchange.ExperimentExported) -> dict[str | None, dict[str, Any]]:
    return {
        row["digest"]: row
        for row in cast("list[dict[str, Any]]", report.inventory["data"])
    }


@pytest.mark.parametrize(
    ("vector", "version"),
    [
        ("experiment-export-1.awere-exp", 1),
        ("experiment-export-1-posix-tar.awere-exp", 1),
        ("experiment-export-1-run-spec.awere-exp", 1),
        ("experiment-export-1-change-set.awere-exp", 1),
    ],
)
def test_published_exports_load(vector: str, version: int, tmp_path: Path) -> None:
    path = EXPORTS / vector
    into = tmp_path / "loaded"
    with ExperimentExport(path) as archive:
        expected = archive.verified
        assert expected.version == version
        assert (
            expected.content_root
            == MANIFEST["archives"][vector]["input"]["content_root"]
        )
        loaded = exchange.load_experiment(path, into)
        assert loaded.content_root == expected.content_root
        assert set(loaded.sources) == set(expected.sources)
        assert {p.name for p in into.iterdir()} == {".awere"}
        for member in expected.documents:
            assert (into / ".awere" / member).read_bytes() == archive.structural_bytes(
                member
            )
    reexported = exchange.export_experiment(
        Experiment(into), tmp_path / "second", data=True
    )
    assert _rows(reexported) == {
        row["digest"]: row for row in expected.inventory["data"]
    }
    assert (
        reexported.inventory["packages_missing"]
        == expected.inventory["packages_missing"]
    )


@pytest.mark.parametrize(
    "case", [*MANIFEST["cases"], *MANIFEST["refusals"], *MANIFEST["member_cases"]]
)
def test_published_negative_vectors_refuse_before_publication(
    case: str, tmp_path: Path
) -> None:
    path = EXPORTS / "experiment-export-1-invalid" / f"{case}.awere-exp"
    into = tmp_path / "project"
    with pytest.raises(Refused) as refused:
        exchange.load_experiment(path, into)
    expected = (
        "version_unsupported"
        if case in {"future-version", "unsupported-version"}
        else "experiment_export_unreadable"
    )
    assert refused.value.refusal.code == expected
    assert not into.exists()
    assert not list(tmp_path.glob(".awere-load-*"))


@pytest.mark.parametrize("case", MANIFEST["writer_cases"], ids=lambda c: c["name"])
def test_writer_refusal_vectors(case: dict[str, Any], tmp_path: Path) -> None:
    recipe = case["input"]
    experiment = Experiment.create(
        tmp_path / "project", protect_data=recipe.get("protect_data", False)
    )
    row = {
        "digest": recipe.get("tree_digest", "sha256:" + "a" * 64),
        "names": [],
    }
    experiment.index_path.write_bytes(
        canonical_bytes(
            {
                "format": "awere.experiment-index",
                "version": 1,
                "components": [],
                "data": [row],
            }
        )
    )
    attachments = []
    if "attachment" in recipe:
        carrier = tmp_path / recipe["attachment"]
        carrier.write_text(recipe["attachment_text"])
        attachments.append(carrier)
    destination = tmp_path / "out.awere-exp"
    with pytest.raises(Refused) as refused:
        exchange.export_experiment(
            experiment,
            destination,
            attach=attachments,
            complete=recipe.get("complete", False),
            accept_carriers=recipe["accept_carriers"],
        )
    assert refused.value.refusal.code == case["expected"]
    assert not destination.exists()


def _tree(root: Path, name: str, contents: dict[str, str]) -> Path:
    source = root / name
    source.mkdir()
    for path, text in contents.items():
        target = source / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
    return source


def test_fresh_clone_preserves_inventory_and_completes_by_digest(
    tmp_path: Path,
) -> None:
    original = Experiment.create(tmp_path / "original")
    corpus = _tree(tmp_path, "corpus", {"dir/café": "joined", "same": "joined"})
    (corpus / "same").chmod(0o755)
    (corpus / "empty").mkdir()
    row = original.install_data(corpus, name="corpus")
    original.install_data(corpus, name="sample")
    assert row.digest is not None
    archive = tmp_path / "metadata"
    exported = exchange.export_experiment(original, archive)
    assert _rows(exported)[row.digest]["reason"] == "not_requested"
    clone = tmp_path / "clone"
    exchange.load_experiment(archive, clone)
    project = Experiment(clone)
    assert operations.list_pool(project, "data") == [
        {"digest": row.digest, "names": ["corpus", "sample"], "state": "absent"}
    ]
    removal.remove(project, "data", ("sample",))
    assert operations.list_pool(project, "data") == [
        {"digest": row.digest, "names": ["corpus"], "state": "absent"}
    ]
    absent = exchange.export_experiment(project, tmp_path / "missing")
    assert _rows(absent)[row.digest]["state"] == "missing"
    with pytest.raises(Refused, match="export_incomplete"):
        exchange.export_experiment(
            project, tmp_path / "refused", complete=True, accept_carriers=True
        )
    project.install_data(corpus)
    full = tmp_path / "complete"
    result = call(
        "export", "experiment", "-e", clone, "-o", full, "--complete", "--json"
    )
    assert result.status == 0, result.err
    check(result.document)
    with ExperimentExport(full) as carried:
        assert (
            len(
                [
                    path
                    for path in carried.verified.nodes[row.digest]
                    if path["kind"] == "file"
                ]
            )
            == 2
        )
        blobs = [name for name in carried._infos if name.startswith("data/blobs/")]
        assert len(blobs) == 1
    target = tmp_path / "complete-load"
    exchange.load_experiment(full, target)
    placed = Experiment(target).data_directory / row.path.name
    assert (placed / "empty").is_dir()
    assert (placed / "same").stat().st_mode & 0o777 == 0o555
    assert (placed / "dir/café").stat().st_mode & 0o777 == 0o444


def test_complete_lists_every_blocked_tree_and_carriers_need_acceptance(
    tmp_path: Path,
) -> None:
    experiment = Experiment.create(tmp_path / "original", protect_data=True)
    private = _tree(tmp_path, "private", {"one": "overlap"})
    shared = _tree(tmp_path, "shared", {"copy": "overlap", "x": "different"})
    linked = _tree(tmp_path, "linked", {"file": "safe"})
    (linked / "link").symlink_to("file")
    (linked / "dangling").symlink_to("missing")
    a = experiment.install_data(private, name="first")
    assert a.digest is not None
    experiment.install_data(private, name="second")
    removal.remove(experiment, "data", ("first",))
    removal.remove(experiment, "data", ("second",))
    b = experiment.install_data(shared, name="shared")
    c = experiment.install_data(linked, name="linked")
    carrier = _tree(tmp_path, "attachment", {"dir/a": "xyz", "b": "!"})
    with pytest.raises(Refused, match="export_carriers_unreviewed") as refusal:
        exchange.export_experiment(
            experiment, tmp_path / "no", data=True, attach=[carrier]
        )
    assert "attachment files: 2 files, 4 bytes" in refusal.value.refusal.why
    archive = tmp_path / "out"
    report = exchange.export_experiment(
        experiment, archive, data=True, accept_carriers=True
    )
    rows = _rows(report)
    assert set(rows) == {b.digest, c.digest}
    assert rows[b.digest]["reason"] == "protected"
    assert rows[c.digest]["reason"] == "protected"
    assert experiment.install_data(linked).digest == c.digest
    with pytest.raises(Refused, match="export_incomplete") as refusal:
        exchange.export_experiment(
            experiment, tmp_path / "incomplete", complete=True, accept_carriers=True
        )
    for row in rows.values():
        assert f"{row['digest']}: {row['reason']}" in refusal.value.refusal.why
    assert a.digest not in refusal.value.refusal.why
    clone = tmp_path / "clone"
    exchange.load_experiment(archive, clone)
    recipient = Experiment(clone)
    recipient.install_data(shared)
    report = exchange.export_experiment(recipient, tmp_path / "unverifiable", data=True)
    assert recipient.protect_data
    assert a.digest not in _rows(report)
    assert _rows(report)[b.digest]["reason"] == "protected"


def test_unread_source_and_separate_source_key(tmp_path: Path) -> None:
    archived = EXPORTS / "experiment-export-1-unread-source.awere-exp"
    with pytest.raises(Refused, match="export_key_missing"):
        exchange.load_experiment(archived, tmp_path / "no-key")
    with pytest.raises(Refused, match="export_key_missing"):
        exchange.load_experiment(archived, tmp_path / "wrong-key", source_key="28" * 32)
    loaded = exchange.load_experiment(
        archived, tmp_path / "loaded", source_key=SOURCE_KEY
    )
    experiment = Experiment(loaded.path)
    experiment.install_data(
        _tree(tmp_path, "more-data", {"file": "index"}),
    )
    spare = experiment.install_data(
        _tree(tmp_path, "raw-data", {"file": "raw"}), name="raw"
    )
    with pytest.raises(Refused, match="export_carriers_unreviewed"):
        exchange.export_experiment(experiment, tmp_path / "carriers", data=True)
    for key, reason in [(None, "key_missing"), ("28" * 32, "wrong_key")]:
        result = exchange.export_experiment(
            experiment,
            tmp_path / reason,
            source_key=key,
            data=True,
            accept_carriers=True,
        )
        assert result.inventory["protect_data"] is True
        assert result.inventory["unread_sources"] == [
            {"path": f"sources/{loaded.sources[0]}", "reason": reason}
        ]
        rows = _rows(result)
        assert rows[spare.digest]["reason"] == "protected"
        assert "size" not in rows[spare.digest]
    result = exchange.export_experiment(
        experiment,
        tmp_path / "known",
        source_key=SOURCE_KEY,
        accept_carriers=True,
    )
    assert result.inventory["protect_data"] is True
    assert result.inventory["unread_sources"] == []
    with pytest.raises(Refused, match="export_incomplete") as refused:
        exchange.export_experiment(
            experiment, tmp_path / "incomplete", complete=True, accept_carriers=True
        )
    assert f"sources/{loaded.sources[0]}: key_missing" in refused.value.refusal.why


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ({"options": 5}, "document_invalid"),
        ({"version": 100}, "version_unsupported"),
        ({"components": {"c": {"path": "./component"}}}, "spec_path_reference"),
        (
            {"components": {"c": {"component": "example.model.reader"}}},
            "spec_version_missing",
        ),
    ],
)
def test_named_document_export_validates_its_body(
    tmp_path: Path, change: dict[str, Any], code: str
) -> None:
    experiment = Experiment.create(tmp_path / "original")
    experiment.specs_directory.mkdir()
    spec = {
        "format": "awere.run-spec",
        "version": 1,
        "components": {},
        "instances": {},
        "options": {"isolation": "debug"},
    } | change
    (experiment.specs_directory / "named.json").write_bytes(canonical_bytes(spec))
    with pytest.raises(Refused, match=code):
        exchange.export_experiment(experiment, tmp_path / "refused")


def test_named_document_portability_reports_each_carried_reference(
    tmp_path: Path,
) -> None:
    experiment = Experiment.create(tmp_path / "original")
    result = experiment.install_data(
        _tree(tmp_path, "dataset", {"file": "sample"}), name="corpus"
    )
    experiment.specs_directory.mkdir()
    spec = {
        "format": "awere.run-spec",
        "version": 1,
        "components": {},
        "instances": {},
        "options": {"isolation": "debug"},
        "network": {
            "routes": {
                "example.test": {
                    "target": {
                        "recording": {"run": "20261023T220658-k3v9q2m7-baseline"}
                    },
                    "duration_source": {"kind": "declared", "duration": "1"},
                }
            }
        },
    }
    (experiment.specs_directory / "recording.json").write_bytes(canonical_bytes(spec))
    for requested in (False, True):
        report = exchange.export_experiment(
            experiment, tmp_path / str(requested), data=requested
        )
        assert _rows(report)[result.digest]["state"] == (
            "carried" if requested else "referenced"
        )
        assert report.portability == [
            {"path": "specs/recording.json", "references": []}
        ]


def test_loaded_run_continues_from_carried_study(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dataclasses import replace
    from importlib import import_module

    from awere import runs
    from awere.attempt.lockspec import scheduler_spec
    from awere.attempt.preparation import latest_lock, start_run
    from awere.attempt.store import RunStore
    from awere.localrun.run import LocalPlanner, LocalRun
    from tests.support.run_fakes import fake_lock, fake_planner, fake_policy
    from tests.support.run_runs import pool_for
    from tests.unit.test_sched_properties import FAMILIES

    experiment = Experiment.create(tmp_path / "study")
    data = _tree(tmp_path, "data", {"file": "public"})
    digest = experiment.install_data(data, name="dataset").digest
    assert digest is not None
    run_id, directory = experiment.new_run_directory("debug")
    scenario = FAMILIES["graph"](2)
    lock = fake_lock(scenario.spec)
    locked = replace(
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

    scenario = replace(scenario, spec=scheduler_spec(locked))
    names = {instance.name for instance in scenario.spec.instances}

    async def record() -> None:
        controller = await start_run(
            directory / "store",
            run_id,
            locked,
            scenario.spec,
            fake_policy(scenario.spec, snapshot=names),
            pool_for(scenario),
        )
        try:
            driving = asyncio.create_task(controller.run())
            await asyncio.sleep(0)
            await controller.checkpoint()
            assert await driving == "succeeded"
        finally:
            controller.store.close()

    asyncio.run(record())
    archive = tmp_path / "study.awere-exp"
    exchange.export_experiment(experiment, archive, data=True)
    loaded = tmp_path / "new-account"
    exchange.load_experiment(archive, loaded)
    run_export = tmp_path / "loaded.awere-run"
    assert call("export", "run", run_id, "-e", loaded, "-o", run_export).status == 0
    with ExperimentExport(archive) as source, runs.open_run(run_export) as history:
        assert history.content_root == source.verified.runs[0].content_root
        checkpoint = history.checkpoints()[0].name

    recipient = Experiment(loaded)
    recipient.install_data(data)

    descriptor = recipient.root / "experiment.json"
    project = json.loads(descriptor.read_bytes())
    descriptor.write_bytes(canonical_bytes({**project, "protect_data": True}))

    class Planner(LocalPlanner):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            pool: Any = pool_for(scenario)
            pool.failures = {}
            self.pool = pool
            self.plan = fake_planner(
                scenario.spec, fake_policy(scenario.spec, snapshot=names), self.pool
            )

        def __call__(self, base, changes):
            return self.plan(base, changes)

        def fetch_images(self) -> None:
            pass

        def begin(self, root: Path) -> None:
            pass

        def local_run(self, controller, root):
            return LocalRun(root, latest_lock(controller.store), controller, self.pool)

    monkeypatch.setattr(import_module("awere.localrun.run"), "LocalPlanner", Planner)
    # The run must record protection before the continuation is visible.
    create = RunStore.new_attempt

    def check_protection(store, *args, **kwargs):
        before_record = kwargs.get("before_record")

        def verify():
            if before_record is not None:
                before_record()
            assert store.run()[1]["protect_data"] is True

        kwargs["before_record"] = verify
        return create(store, *args, **kwargs)

    monkeypatch.setattr(RunStore, "new_attempt", check_protection)

    async def continue_run() -> None:
        async with await operations.restore(
            recipient, run_id, checkpoint=checkpoint
        ) as live:
            await live.drive()
            assert (await live.finish()).state == "succeeded"
        async with await operations.derive(
            recipient, run_id, checkpoint=checkpoint
        ) as live:
            await live.drive()
            assert (await live.finish()).state == "succeeded"

    asyncio.run(continue_run())
    with runs.open_run(recipient.runs_directory / run_id) as history:
        assert history.protect_data is True
        assert len(history.attempt_locks()) == 2


def test_remove_data_with_export_listed_rows_and_gc(tmp_path: Path) -> None:
    original = Experiment.create(tmp_path / "original")
    plain = original.install_data(
        _tree(tmp_path, "plain", {"f": "one"}), name="plain-data"
    )
    unnamed = original.install_data(
        _tree(tmp_path, "secret", {"f": "two"}),
        name=None,
    )
    assert plain.digest and unnamed.digest
    index = json.loads(original.index_path.read_bytes())
    index["data"].append({"digest": unnamed.digest, "names": []})
    index["data"].sort(key=lambda row: row["digest"])
    original.index_path.write_bytes(canonical_bytes(index))
    meta = tmp_path / "meta.awere-exp"
    exchange.export_experiment(original, meta, accept_carriers=True)

    clone = tmp_path / "clone"
    exchange.load_experiment(meta, clone)
    loaded = Experiment(clone)
    # Removing the named row leaves the separately indexed unnamed tree.
    removal.remove(loaded, "data", ("plain-data",))
    assert operations.list_pool(loaded, "data") == [
        {"digest": unnamed.digest, "names": [], "state": "absent"},
    ]
    loaded_rows = {
        row["digest"]: row
        for row in json.loads((loaded.root / "index.json").read_text())["data"]
    }
    assert loaded_rows[unnamed.digest]["names"] == []

    # Explicit removal also deletes data written with older directory modes.
    local = Experiment.create(tmp_path / "local")
    legacy = local.install_data(
        _tree(tmp_path, "drop-me", {"f": "temp"}), name="drop-me"
    )
    legacy.path.chmod(0o555)
    removal.remove(local, "data", ("drop-me",))
    garbage = operations.gc(local, confirm=True)
    assert not garbage.deleted and garbage.data == ()
    assert (
        exchange.export_experiment(
            local, tmp_path / "clean.awere-exp", complete=True
        ).inventory["data"]
        == []
    )
    # An unreferenced absent identity prevents a complete export until GC prunes it.
    unreferenced = Experiment.create(tmp_path / "unreferenced")
    index_path = unreferenced.root / "index.json"
    index_doc = json.loads(index_path.read_text())
    index_doc["data"].append({"digest": plain.digest, "names": []})
    index_path.write_text(json.dumps(index_doc))
    with pytest.raises(Refused, match="export_incomplete"):
        exchange.export_experiment(
            unreferenced,
            tmp_path / "unreferenced-blocked",
            complete=True,
            accept_carriers=True,
        )
    assert operations.gc(unreferenced, confirm=True).deleted is True
    assert json.loads(index_path.read_text())["data"] == []
    assert (
        exchange.export_experiment(
            unreferenced,
            tmp_path / "unreferenced-pruned",
            complete=True,
            accept_carriers=True,
        ).inventory["data"]
        == []
    )


def test_removed_pool_tree_is_neither_inventoried_nor_carried(
    tmp_path: Path,
) -> None:
    original = Experiment.create(tmp_path / "original")
    tree = _tree(tmp_path, "removed", {"file": "data"})
    installed = original.install_data(tree, name="temp")
    assert installed.digest is not None
    record = verification_record(installed.path)
    record.write_text("obsolete verification")
    removal.remove(original, "data", ("temp",))
    assert not installed.path.exists()
    assert not record.exists()
    exported = tmp_path / "exported.awere-exp"
    result = exchange.export_experiment(original, exported, data=True)
    assert result.inventory["data"] == []
    clone = tmp_path / "clone"
    exchange.load_experiment(exported, clone)
    assert (
        exchange.export_experiment(
            Experiment(clone), tmp_path / "clone-complete", complete=True
        ).inventory["data"]
        == []
    )


def test_mismatched_source_refuses_instead_of_unread(tmp_path: Path) -> None:
    from awere.cli import main

    original = Experiment.create(tmp_path / "original")
    # Copy a checkpoint source under a run-export filename so kind/name disagree.
    with ExperimentExport(EXPORTS / "experiment-export-1.awere-exp") as src:
        source_name = src.verified.sources[0]
        raw = src.structural_bytes(f"sources/{source_name}")
    run_id = source_name.partition(".sha256-")[0]
    bad = original.sources_directory / f"{run_id}.awere-run"
    bad.write_bytes(raw)
    with pytest.raises(Refused) as refused:
        exchange.export_experiment(original, tmp_path / "bad.awere-exp")
    assert refused.value.refusal.code == "source_identity_mismatch"
    assert bad.name in refused.value.refusal.why
    assert f"awere remove source {run_id}" in refused.value.refusal.fix
    assert "`--confirm`" in refused.value.refusal.fix
    remove = ["remove", "source", run_id, "-e", str(original.path)]
    assert main(remove) == 0 and bad.is_file()
    assert main([*remove, "--confirm"]) == 0 and not bad.exists()


def test_complete_does_not_stage_protected_run_unsealed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    experiment = Experiment.create(tmp_path / "project")
    _record_with_lock(
        experiment, "protected", lock_change=lambda lock: lock, protect_data=True
    )
    calls: list[tuple[bool, str | None]] = []
    real_export = runs.export

    def spy_export(source: Path, out: Path, *, key=None, allow_unencrypted=False, **kw):
        calls.append((allow_unencrypted, key))
        return real_export(
            source, out, key=key, allow_unencrypted=allow_unencrypted, **kw
        )

    monkeypatch.setattr(runs, "export", spy_export)
    with pytest.raises(Refused, match="protection_required"):
        exchange.export_experiment(
            experiment, tmp_path / "blocked.awere-exp", complete=True
        )
    assert all(not allow for allow, _ in calls)
    assert calls == []


def test_starting_runs_affect_coverage_and_carrier_gate(tmp_path: Path) -> None:
    from dataclasses import replace

    from awere.attempt.store import RunStore
    from awere.base.experiment_layout import STORE, STORE_MARKER
    from tests.support.run_fakes import fake_lock
    from tests.unit.test_sched_properties import FAMILIES

    # A live starter with unreadable metadata makes the export protective.
    zero = Experiment.create(tmp_path / "zero")
    carrier = _tree(tmp_path, "attach", {"note.txt": "hi"})
    with zero.starting_run("opening") as (_, opening):
        (opening / STORE).mkdir()
        (opening / STORE / STORE_MARKER).touch()
        with pytest.raises(Refused, match="export_carriers_unreviewed"):
            exchange.export_experiment(zero, tmp_path / "z1", attach=[carrier])
        report_zero = exchange.export_experiment(
            zero, tmp_path / "z2", attach=[carrier], accept_carriers=True
        )
    assert report_zero.runs == ()
    assert report_zero.inventory["protect_data"] is True

    # A readable live starter can already record protection before its first attempt.
    starting = Experiment.create(tmp_path / "starting")
    tree = _tree(tmp_path, "bound", {"data": "secret"})
    data_digest = starting.install_data(tree, name="bound").digest
    assert data_digest is not None
    base_lock = fake_lock(FAMILIES["graph"](2).spec)
    first = next(iter(base_lock.instances))
    bound_lock = replace(
        base_lock,
        instances={
            name: replace(
                inst,
                port_kinds={},
                deterministic=True,
                data_bindings={"in": {"digest": data_digest}} if name == first else {},
            )
            for name, inst in base_lock.instances.items()
        },
    )
    with starting.starting_run("starting") as (run_id, run_dir):
        with RunStore(run_dir / STORE) as store:
            store.create_run(run_id, bound_lock.to_document(), protect_data=True)
        with pytest.raises(Refused, match="export_carriers_unreviewed"):
            exchange.export_experiment(starting, tmp_path / "s1", attach=[carrier])
        report_start = exchange.export_experiment(
            starting, tmp_path / "s2", data=True, attach=[carrier], accept_carriers=True
        )
    assert report_start.runs == ()
    assert report_start.inventory["protect_data"] is True
    assert _rows(report_start)[data_digest]["reason"] == "protected"
    abandoned = exchange.export_experiment(starting, tmp_path / "s3", data=True)
    assert abandoned.inventory["protect_data"] is False
    assert _rows(abandoned)[data_digest]["state"] == "carried"


@pytest.mark.parametrize("kind", ["file", "link", "directory"])
def test_init_preserves_existing_awere_entry(tmp_path: Path, kind: str) -> None:
    project = tmp_path / "study"
    project.mkdir()
    marker = project / ".awere"
    unrelated = _tree(tmp_path, "target", {"note": "keep"})
    if kind == "file":
        marker.write_text("keep")
    elif kind == "link":
        marker.symlink_to(unrelated, target_is_directory=True)
    else:
        marker.mkdir()
        (marker / "experiment.json").write_text(
            '{"format":"awere.experiment","version":1}'
        )
        (marker / "note").write_text("keep")
    before = marker.lstat()
    refusal = call("init", project, "--json")
    assert refusal.status == 2
    assert refusal.document["refusals"][0]["code"] == "experiment_exists"
    assert marker.lstat() == before
    assert (unrelated / "note").read_text() == "keep"


def test_killed_load_leaves_no_awere_at_destination(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import os
    import signal

    from awere.experiment import directory

    target = tmp_path / "recipient"
    target.mkdir()
    rename = directory.rename_new

    def kill_before_publish(source: Path, destination: Path) -> None:
        if destination == target / ".awere":
            assert (source / "experiment.json").is_file()
            os.kill(os.getpid(), signal.SIGKILL)
        rename(source, destination)

    with monkeypatch.context() as patch:
        patch.setattr(directory, "rename_new", kill_before_publish)
        pid = os.fork()
        if pid == 0:
            try:
                call(
                    "init",
                    target,
                    "--from",
                    EXPORTS / "experiment-export-1.awere-exp",
                )
            finally:
                os._exit(7)
        _, status = os.waitpid(pid, 0)
    assert os.WIFSIGNALED(status) and os.WTERMSIG(status) == signal.SIGKILL
    assert list(target.iterdir()) == []
    assert len(list(tmp_path.glob(".awere-load-*"))) == 1
    assert (
        call("init", target, "--from", EXPORTS / "experiment-export-1.awere-exp").status
        == 0
    )
    assert list(tmp_path.glob(".awere-load-*")) == []


def test_load_preserves_contents_of_nonempty_destination(tmp_path: Path) -> None:
    target = _tree(tmp_path, "recipient", {"notes/keep.txt": "user content"})
    archive = EXPORTS / "experiment-export-1.awere-exp"
    result = call("init", target, "--from", archive, "--json")
    assert result.status == 2
    assert result.document["refusals"][0]["code"] == "experiment_exists"
    assert {path.relative_to(target).as_posix() for path in target.rglob("*")} == {
        "notes",
        "notes/keep.txt",
    }
    assert (target / "notes" / "keep.txt").read_text() == "user content"
    assert not list(tmp_path.glob(".awere-load-*"))


@pytest.mark.parametrize(
    ("change", "filename", "code"),
    [
        ({"changes": [42]}, "named.json", "document_invalid"),
        ({"version": 100}, "named.json", "version_unsupported"),
        (
            {
                "changes": [
                    {"kind": "rebind", "instance": "reader", "component": "./reader"}
                ]
            },
            "named.json",
            "spec_path_reference",
        ),
        (
            {
                "changes": [
                    {
                        "kind": "rebind",
                        "instance": "reader",
                        "component": {"component": "example.study.reader"},
                    }
                ]
            },
            "named.json",
            "document_invalid",
        ),
        ({}, "Outside.json", "spec_name_invalid"),
    ],
)
def test_invalid_named_change_refuses_experiment_export(
    tmp_path: Path, change: dict[str, Any], filename: str, code: str
) -> None:
    experiment = Experiment.create(tmp_path / "original")
    experiment.changes_directory.mkdir()
    (experiment.changes_directory / filename).write_bytes(
        canonical_bytes(
            {
                "format": "awere.change-set",
                "version": 1,
                "changes": [],
            }
            | change
        )
    )
    output = tmp_path / "refused"
    result = call("export", "experiment", "-e", experiment.path, "-o", output, "--json")
    assert result.status == 2, result.err or result.out
    (refusal,) = result.document["refusals"]
    assert refusal["code"] == code, refusal
    assert not output.exists()


def _record_with_lock(
    experiment: Experiment,
    name: str,
    *,
    lock_change: Callable[[Lock], Lock],
    family: str = "graph",
    protect_data: bool = False,
    schemas: Mapping[str, bytes] | None = None,
    checkpoint: bool = False,
) -> tuple[str, Path]:
    """Drive a fixture run with a real store and explicit locked dependencies."""
    run_id, directory = experiment.new_run_directory(name)
    scenario = FAMILIES[family](4)
    lock = fake_lock(scenario.spec)
    lock = replace(
        lock,
        instances={
            name: replace(
                inst,
                port_kinds={port: kind.value for port, kind in decl.ports.items()},
                deterministic=True,
            )
            for name, inst in lock.instances.items()
            for decl in scenario.spec.instances
            if decl.name == name
        },
        dynamic_instances=tuple(
            replace(
                group,
                port_kinds={},
                deterministic=True,
                lookahead=next(iter(lock.instances.values())).lookahead,
                duration_source="declared",
            )
            for group in lock.dynamic_instances
        ),
    )

    lock = lock_change(lock)
    scenario = replace(scenario, spec=scheduler_spec(lock))
    for relative, content in (schemas or {}).items():
        path = directory / "schemas" / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)

    async def record() -> None:
        controller = await start_run(
            directory / "store",
            run_id,
            lock,
            scenario.spec,
            fake_policy(scenario.spec),
            pool_for(scenario),
            protect_data=protect_data,
        )
        try:
            if checkpoint:
                await controller.checkpoint()
            assert await controller.run() == "succeeded"
        finally:
            controller.store.close()

    asyncio.run(record())
    return run_id, directory


def _bind_tree(lock: Lock, source: dict[str, Any]) -> Lock:
    name = next(iter(lock.instances))
    bound = replace(lock.instances[name], data_bindings={"input": source})
    return replace(lock, instances={**lock.instances, name: bound})


@pytest.mark.parametrize(
    "witness", ["alias-removed", "later-attempt", "group", "source"]
)
def test_archive_inherits_protection_from_recorded_dependencies(
    tmp_path: Path,
    witness: str,
) -> None:
    experiment = Experiment.create(tmp_path / "project")
    tree = _tree(tmp_path, "input", {"file": "protected by the run"})
    installed = experiment.install_data(
        tree, name="original" if witness == "alias-removed" else None
    )
    digest = installed.digest
    assert digest is not None
    if witness == "alias-removed":
        experiment.install_data(tree, name="second")
        assert operations.list_pool(experiment, "data")[0]["names"] == [
            "original",
            "second",
        ]

    def lock_change(lock: Lock) -> Lock:
        if witness == "group":
            first, *rest = lock.dynamic_instances
            return replace(
                lock,
                dynamic_instances=(
                    replace(first, data_bindings={"input": {"digest": digest}}),
                    *rest,
                ),
            )
        if witness == "later-attempt":
            return lock
        return _bind_tree(lock, {"digest": digest})

    if witness == "source":
        author = Experiment.create(tmp_path / "author")
        _, directory = _record_with_lock(
            author, "source", lock_change=lock_change, protect_data=True
        )
        source = tmp_path / "source.awere-run"
        runs.export(directory, source, key=SOURCE_KEY)
        experiment.import_path(source, key=SOURCE_KEY)
        assert not list(experiment.runs_directory.iterdir())
    else:
        if witness == "alias-removed":
            removal.remove(experiment, "data", ("original",))
            assert operations.list_pool(experiment, "data")[0]["names"] == ["second"]
        _, directory = _record_with_lock(
            experiment,
            "baseline",
            lock_change=lock_change,
            protect_data=witness != "later-attempt",
            checkpoint=witness == "later-attempt",
            family="population" if witness == "group" else "graph",
        )
        if witness == "later-attempt":
            with RunStore(directory / "store") as store:
                lock = latest_lock(store)
                assert all(
                    not instance.data_bindings for instance in lock.instances.values()
                )
                later = _bind_tree(lock, {"digest": digest})
                ref = store.put_json(later.to_document(), LOCK_MEDIA)
                store.new_attempt(
                    {**starting_restore(store), "lock": cited_object_doc(ref)},
                    before_record=lambda: store.update_run({"protect_data": True}),
                )

    output = tmp_path / "study.awere-exp"
    report = exchange.export_experiment(
        experiment, output, data=True, accept_carriers=True, key=SOURCE_KEY
    )
    assert _rows(report)[digest] == {
        "digest": digest,
        "state": "referenced",
        "reason": "protected",
    }
    with zipfile.ZipFile(output) as archive:
        assert not any(name.startswith("data/blobs/") for name in archive.namelist())
    loaded = Experiment(
        exchange.load_experiment(output, tmp_path / "loaded", key=SOURCE_KEY).path
    )
    again = exchange.export_experiment(
        loaded, tmp_path / "second", data=True, accept_carriers=True, key=SOURCE_KEY
    )
    assert _rows(again)[digest] == {
        "digest": digest,
        "state": "missing",
    }


def test_experiment_preserves_missing_locked_inventory_on_round_trip(
    tmp_path: Path,
) -> None:
    experiment = Experiment.create(tmp_path / "project")
    data = digest_of("absent tree")
    document = canonical_bytes(schema_document("test.foreign"))
    schema = sha256_text(document)
    run_id, directory = _record_with_lock(
        experiment,
        "baseline",
        lock_change=lambda lock: replace(
            _bind_tree(lock, {"digest": data}), schemas={"test.foreign@1.0": schema}
        ),
        schemas={"test.foreign/1.0.json": document},
    )
    with RunStore(directory / "store", read_only=True) as store:
        packages = sorted(
            {
                inst.component.package_digest
                for inst in latest_lock(store).instances.values()
            }
        )
    archives = []
    for number in range(2):
        output = tmp_path / f"study-{number}.awere-exp"
        report = exchange.export_experiment(experiment, output, data=True)
        assert report.inventory["packages_missing"] == [
            {"package_digest": digest} for digest in packages
        ]
        assert report.inventory["schemas_missing"] == [
            {"id": "test.foreign", "version": "1.0", "digest": schema}
        ]
        assert _rows(report)[data] == {
            "digest": data,
            "state": "missing",
            "names": [],
        }
        with ExperimentExport(output) as archive:
            (member,) = archive.verified.runs
            assert member.run_id == run_id
            archives.append(member.content_root)
        if number == 0:
            experiment = Experiment(
                exchange.load_experiment(
                    output, tmp_path / "loaded", key=SOURCE_KEY
                ).path
            )
    assert archives[0] == archives[1]


def _install_complete_fixture_component(
    experiment: Experiment,
    base: Path,
    image: str | None = None,
) -> tuple[str, str]:
    from tests.support.packing import pack_sdk

    code = _tree(
        base,
        "code",
        {
            "reader.py": (
                "import awere_sdk as sdk\n"
                "@sdk.schema(id='example.config', version='1.0')\n"
                "class Config(sdk.Struct):\n    name: str = 'agent'\n"
                "class Reader(sdk.Component[Config, int]):\n"
                + (f"    image = sdk.Image({image!r})\n" if image else "    pass\n")
            )
        },
    )
    package = pack_sdk(code, base / "package")
    digest = experiment.install_path(package).digest
    assert digest is not None
    manifest = sha256_text(
        canonical_bytes(json.loads((package / "manifest.json").read_bytes()))
    )
    return digest, manifest


def _complete_blocker(experiment: Experiment, base: Path, blocker: str) -> set[str]:
    if blocker == "tree":
        tree = experiment.install_data(
            _tree(base, "input", {"file": "absent"}), name="absent"
        )
        remove_tree(tree.path)
        return {f"tree {tree.digest}: missing"}
    if blocker == "image":
        image = digest_of("image without a pull reference")
        _install_complete_fixture_component(experiment, base, image)
        return {f"image {image} has no pull reference"}
    if blocker == "source":
        source = EXPORTS / "experiment-export-1-unread-source.awere-exp"
        loaded = exchange.load_experiment(
            source, base / "import", source_key=SOURCE_KEY
        )
        (member,) = loaded.sources
        experiment.import_path(
            loaded.path / ".awere" / "sources" / member, key=SOURCE_KEY
        )
        return {f"sources/{member}: key_missing"}

    component = (
        None
        if blocker == "package"
        else _install_complete_fixture_component(experiment, base)
    )
    document = canonical_bytes(schema_document("test.foreign"))
    schema = sha256_text(document)

    def change(lock: Lock) -> Lock:
        if component is not None:
            package, manifest = component
            lock = replace(
                lock,
                instances={
                    name: replace(
                        inst,
                        component=replace(
                            inst.component, package_digest=package, manifest=manifest
                        ),
                        launch=replace(inst.launch, package_digest=package),
                    )
                    for name, inst in lock.instances.items()
                },
            )
        if blocker == "path":
            return _bind_tree(lock, {"path": "/external/input"})
        if blocker == "schema":
            return replace(lock, schemas={"test.foreign@1.0": schema})
        return lock

    run_id, directory = _record_with_lock(
        experiment,
        "baseline",
        lock_change=change,
        schemas={"test.foreign/1.0.json": document} if blocker == "schema" else None,
    )
    with RunStore(directory / "store", read_only=True) as store:
        lock = latest_lock(store)
    if blocker == "package":
        return {
            f"missing package {inst.component.package_digest}"
            for inst in lock.instances.values()
        }
    if blocker == "schema":
        return {f"missing schema test.foreign@1.0 ({schema})"}
    subject = next(iter(lock.instances))
    return {f"path source {run_id}/{subject}/input"}


@pytest.mark.parametrize(
    "blocker", ["package", "schema", "tree", "path", "image", "source"]
)
def test_complete_reports_every_dependency_blocker(
    tmp_path: Path, blocker: str
) -> None:
    experiment = Experiment.create(tmp_path / "project")
    expected = _complete_blocker(experiment, tmp_path, blocker)
    output = tmp_path / "refused"
    for accept_carriers in (False, True):
        with pytest.raises(Refused, match="export_incomplete") as error:
            exchange.export_experiment(
                experiment,
                output,
                complete=True,
                accept_carriers=accept_carriers,
            )
        assert set(error.value.refusal.why.splitlines()) == expected
        assert not output.exists()


def test_hostile_archive_refuses_versionless_named_change(tmp_path: Path) -> None:
    from awere_verify.experiment import verify

    from tests.support.run_fixture import members_of, write_members

    members = members_of(EXPORTS / "experiment-export-1-change-set.awere-exp")
    manifest = json.loads(members["experiment-export.json"])
    (row,) = manifest["content"]["changes"]
    change_set = json.loads(members[row["path"]])
    del change_set["changes"][0]["component"]["version"]
    payload = canonical_bytes(change_set)
    members[row["path"]] = payload
    row.update(digest=sha256_text(payload), size=len(payload))
    manifest["content_root"] = sha256_text(canonical_bytes(manifest["content"]))
    members["experiment-export.json"] = canonical_bytes(manifest)
    source = write_members(tmp_path / "hostile.awere-exp", members)

    into = tmp_path / "loaded"
    with pytest.raises(Refused, match="experiment_export_unreadable") as error:
        exchange.load_experiment(source, into)
    assert row["path"] in error.value.refusal.stopped
    assert "missing required member" in error.value.refusal.why
    assert not into.exists()
    checks = {item["id"]: item for item in verify(source)["checks"]}
    assert checks["container"]["status"] == "pass"
    assert checks["documents"]["status"] == "fail"
    assert "/changes/0/component/version" in checks["documents"]["detail"]


def test_repeated_blob_budget_precedes_materialization(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from awere_verify.cli import main as verify

    from awere.base.limits import DEFAULT_MAX_BYTES
    from awere.export.experiment_export import (
        ExportContent,
        tree_member,
        write_experiment_export,
    )

    size = 1 << 20
    files = DEFAULT_MAX_BYTES // size + 1
    blob = tmp_path / "blob"
    blob.write_bytes(bytes(size))
    digest = sha256_text(blob.read_bytes())
    nodes = canonical_bytes(
        [
            dict(
                path=f"{index:05}",
                kind="file",
                digest=digest,
                size=size,
                executable=False,
            )
            for index in range(files)
        ]
    )
    tree = sha256_text(nodes)
    archive = tmp_path / "archive"
    write_experiment_export(
        archive,
        ExportContent(
            {},
            trees={tree: nodes},
            blobs={digest: blob},
            inventory={
                "data": [
                    {
                        "digest": tree,
                        "state": "carried",
                        "names": [],
                        "size": size * files,
                        "files": files,
                        "member": {
                            "path": tree_member(tree),
                            "size": len(nodes),
                            "digest": tree,
                        },
                    }
                ]
            },
        ),
    )
    monkeypatch.setattr(
        exchange,
        "_materialize_trees",
        lambda *_: pytest.fail("materialization started"),
    )
    with pytest.raises(Refused, match="materialized tree bytes") as error:
        exchange.load_experiment(archive, tmp_path / "copy")
    assert error.value.refusal.code == "export_too_large"
    assert "--max-size BYTES" in error.value.refusal.fix
    assert verify([str(archive), "--tmp", str(tmp_path)]) == 2
    assert "materialized tree bytes" in capsys.readouterr().err


def test_package_image_validation_at_install_and_load(tmp_path: Path) -> None:
    from awere.export.experiment_export import (
        ExperimentExportError,
        ExportContent,
        PackageSource,
        package_member_prefix,
        write_experiment_export,
    )
    from tests.integration.test_experiment_export import (
        _forged_package,
        members,
        reseal,
        rewrite,
    )

    content = members(EXPORTS / "experiment-export-1.awere-exp")
    first = json.loads(content["experiment-export.json"])["content"]["components"][0]
    prefix = package_member_prefix(first["package_digest"])
    package = tmp_path / "package"
    for item in first["files"]:
        path = package / item["path"]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content[prefix + item["path"]])
    manifest = json.loads((package / "manifest.json").read_bytes())
    manifest["image"] = None
    (package / "manifest.json").write_bytes(canonical_bytes(manifest))
    experiment = Experiment.create(tmp_path / "original")
    with pytest.raises(Refused, match="image"):
        experiment.install_path(package)
    output = tmp_path / "export"
    source = PackageSource(
        first["package_digest"], package, tuple(item["path"] for item in first["files"])
    )
    with pytest.raises(ExperimentExportError, match="image"):
        write_experiment_export(output, ExportContent({}, packages=[source]))
    assert not output.exists()
    reseal(content, lambda body: _forged_package(content, body, manifest, {}))
    archive = rewrite(tmp_path / "null.awere-exp", content)
    with pytest.raises(Refused, match="image"):
        exchange.load_experiment(archive, tmp_path / "copy")
    assert not (tmp_path / "copy").exists()


def test_nested_package_budget_is_engineering_refusal() -> None:
    from awere.base.tar import TarBudget
    from awere.export.experiment_export import ExperimentExportTooLarge

    with pytest.raises(ExperimentExportTooLarge, match="entries"):
        ExperimentExport(
            EXPORTS / "experiment-export-1.awere-exp",
            budget=TarBudget(max_entries=0),
        )
