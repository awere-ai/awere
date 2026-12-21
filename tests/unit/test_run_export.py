"""Run export and reading (S7 7.4).

A run with checkpoints, a failure, and a retry is exported and verified. Folding
its journals recovers the failure-free reference trajectory. The export carries
each checkpoint's full closure, with objects selected by role.
"""

from __future__ import annotations

import asyncio
import shutil
import zipfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from threading import Barrier
from typing import cast

import pytest

from awere.attempt.checkpoints import checkpoint_closure
from awere.attempt.history import run_trajectory
from awere.attempt.preparation import list_checkpoints
from awere.attempt.store import RunStore
from awere.base.refusal import Refused
from awere.evidence import open_evidence
from awere.experiment.directory import Experiment, Imported
from awere.experiment.ids import mint_run_id
from awere.export.checkpoint_file import create_checkpoint_file, open_checkpoint_file
from awere.export.construction import create_run_export
from awere.export.protection import ExportProtection
from awere.export.verification import inspect_run_export
from awere.runs.history import _bind_export_root
from awere.runs.views import CheckpointRef, Origin
from tests.support.run_export import ExportSource
from tests.support.run_fakes import Fault
from tests.support.run_fixture import export_key
from tests.support.run_runs import pool_for, reference, start_scenario
from tests.support.run_summary import trajectory_summary
from tests.unit.test_sched_properties import FAMILIES


def test_a_source_export_root_binds_a_run_export() -> None:
    """A recorded source root must match the source export (S7 7.3.5 item 5)."""
    root = "sha256:" + "3" * 64
    other_root = "sha256:" + "4" * 64
    origin = Origin(
        source_checkpoint="sha256:" + "1" * 64,
        source_run_id="R",
        source_lock_digest="sha256:" + "2" * 64,
        cut={},
        change_set=(),
        source_export_root=root,
        start_checkpoint=CheckpointRef("sha256:" + "5" * 64, "start"),
    )
    _bind_export_root(origin, Path("source.awere-run"), root)
    _bind_export_root(
        replace(origin, source_export_root=None), Path("source.awere-run"), other_root
    )
    _bind_export_root(origin, Path("run"), None)  # a working store
    with pytest.raises(Refused) as caught:
        _bind_export_root(origin, Path("other.awere-run"), other_root)
    assert caught.value.refusal.code == "source_export_root_mismatch"


def test_export_round_trip(tmp_path: Path) -> None:
    scenario = FAMILIES["population"](4)
    names = {d.name for d in scenario.spec.instances}
    first = scenario.spec.instances[0].name
    pool = pool_for(scenario, faults=[Fault(first, "host_lost", call=3)])
    root = tmp_path / "store"

    async def main() -> None:
        controller = await start_scenario(root, scenario, pool, snapshot=names)
        task = asyncio.create_task(controller.run())
        for _ in range(5):
            await asyncio.sleep(0)
        await controller.checkpoint()
        await task
        controller.store.close()

    asyncio.run(main())
    archive = tmp_path / "run.awere-run"
    report = create_run_export(root, archive)
    assert cast(int, report.counts["journal_records"]) > 0
    inspect_run_export(archive)
    with RunStore(root, read_only=True) as store:
        listed = list_checkpoints(store)
        assert listed
        owned = {
            ref.digest
            for item in listed
            for ref in checkpoint_closure(store.storage.objects, item.published)
        }
    with open_evidence(archive) as evidence:
        digests = {reference_.digest for reference_ in evidence.objects()}
        assert owned <= digests
        source = ExportSource(evidence, "R")
        assert trajectory_summary(run_trajectory(source)) == reference(scenario)


@pytest.mark.parametrize("sealed", [False, True])
def test_checkpoint_file_round_trip(tmp_path: Path, sealed: bool) -> None:
    """Plain and sealed checkpoints keep the content digest and closure."""
    key = export_key() if sealed else None
    scenario = FAMILIES["graph"](2)
    names = {d.name for d in scenario.spec.instances}
    root = tmp_path / "store"

    async def main() -> str:
        controller = await start_scenario(
            root, scenario, pool_for(scenario), snapshot=names
        )
        task = asyncio.create_task(controller.run())
        await asyncio.sleep(0)
        published = await controller.checkpoint()
        await task
        controller.store.close()
        return published.content_digest

    digest = asyncio.run(main())
    output = tmp_path / "cp.awere-ckpt"
    created = create_checkpoint_file(
        root, digest, output, protection=ExportProtection(key=key)
    )
    if sealed:
        with zipfile.ZipFile(output) as physical:
            assert all(
                i.compress_type == zipfile.ZIP_STORED for i in physical.infolist()
            )
    assert created.content_digest == digest
    with (
        open_checkpoint_file(output, key) as mounted,
        RunStore(root, read_only=True) as store,
    ):
        assert mounted.content_digest == digest
        listed = next(
            i for i in list_checkpoints(store) if i.published.content_digest == digest
        )
        # Every object of the closure is in the file and verifies there.
        assert {
            r.digest for r in checkpoint_closure(mounted.objects, listed.published)
        } == {
            r.digest
            for r in checkpoint_closure(store.storage.objects, listed.published)
        }
    # A tampered file is refused.

    tampered = tmp_path / "tampered.awere-ckpt"
    with zipfile.ZipFile(output) as source, zipfile.ZipFile(tampered, "w") as target:
        for info in source.infolist():
            data = source.read(info)
            if info.filename.startswith("objects/") and len(data) > 10:
                data = data[:-1] + bytes([data[-1] ^ 1])
            target.writestr(info, data)
    with pytest.raises(ValueError):
        with open_checkpoint_file(tampered, key):
            pass


@pytest.mark.parametrize("second_kind", ["different_export", "checkpoint", "identical"])
def test_concurrent_imports_respect_existing_sources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, second_kind: str
) -> None:
    scenario = FAMILIES["graph"](1)
    names = {decl.name for decl in scenario.spec.instances}
    run_id = mint_run_id()
    root = tmp_path / "store"
    first = tmp_path / "first.awere-run"
    second = tmp_path / "second"

    async def make_sources() -> None:
        controller = await start_scenario(
            root, scenario, pool_for(scenario), run_id=run_id, snapshot=names
        )
        create_run_export(root, first)
        checkpoint = await controller.checkpoint()
        await controller.run()
        controller.store.close()
        if second_kind == "different_export":
            create_run_export(root, second)
        elif second_kind == "checkpoint":
            create_checkpoint_file(root, checkpoint.content_digest, second)
        else:
            shutil.copyfile(first, second)

    asyncio.run(make_sources())
    study = Experiment.create(tmp_path / "experiment")
    copying = Barrier(2)
    copyfile = shutil.copyfile

    def copy(source: Path, target: Path) -> Path:
        if source in (first, second):
            copying.wait(10)
        copyfile(source, target)
        return target

    def bring_in(source: Path) -> Imported | Refused:
        try:
            return study.import_path(source)
        except Refused as error:
            return error

    monkeypatch.setattr(shutil, "copyfile", copy)
    with ThreadPoolExecutor(max_workers=2) as workers:
        left, right = workers.submit(bring_in, first), workers.submit(bring_in, second)
        outcomes = [left.result(), right.result()]
    (imported,) = (
        item for item in outcomes if isinstance(item, Imported) and item.added
    )
    if second_kind == "identical":
        assert sum(isinstance(item, Imported) for item in outcomes) == 2
        assert imported.path.read_bytes() == first.read_bytes()
    else:
        (refusal,) = (item for item in outcomes if isinstance(item, Refused))
        assert refusal.refusal.code == "source_conflict"
        assert imported.path.read_bytes() in (first.read_bytes(), second.read_bytes())
    assert list(study.sources_directory.iterdir()) == [imported.path]


def test_a_failed_hosts_standard_error_is_stored_with_its_failure_and_exported(
    tmp_path: Path,
) -> None:
    """The log is an object the failure record owns (role `log`): the hold
    points to it, the export carries it and `awere read summary` shows it."""
    import json

    from awere.attempt.hosts import HostLog
    from awere.attempt.records import FAILURE
    from awere.attempt.values import Hold

    scenario = FAMILIES["graph"](1)
    name = scenario.spec.instances[0].name
    pool = pool_for(
        scenario,
        faults=[Fault(name, "component_error", call=2)],
    )
    pool.logs[name] = HostLog(1, ("line one", "Traceback: boom"))
    root = tmp_path / "store"

    async def main() -> Hold | None:
        controller = await start_scenario(
            root, scenario, pool, overrides={name: {"retry": "none"}}
        )
        held = await controller.run_until_held()
        controller.stop()
        await controller.run()
        controller.store.close()
        return held

    held = asyncio.run(main())
    assert held is not None and held.log_lines == ("line one", "Traceback: boom")
    assert "stored with failure record" in held.reason.fix
    with RunStore(root, read_only=True) as store:
        failure = next(
            r.payload for _, r in store.read("R:attempt-1") if r.record_type == FAILURE
        )
        stored = json.loads(store.storage.objects.get(_cited_object(failure["log"])))
    assert stored == {"exit_status": 1, "stderr_tail": ["line one", "Traceback: boom"]}
    # A captured host log requires protection even for an ordinary run.
    # sealed, or refused unencrypted unless the weaker export is accepted.
    import pytest

    from awere.export.protection import ExportProtection
    from awere.export.run_export import RunExportError

    archive = tmp_path / "run.awere-run"
    with pytest.raises(RunExportError, match="host log"):
        create_run_export(root, archive)
    assert not archive.exists()
    with pytest.warns(Warning, match="host log, unprotected export"):
        create_run_export(
            root, archive, protection=ExportProtection(accept_unprotected=True)
        )
    inspect_run_export(archive)
    with open_evidence(archive) as evidence:
        carried = {reference_.digest for reference_ in evidence.objects()}
    assert _cited_object(failure["log"]).digest in carried


def _cited_object(document: object):  # type: ignore[no-untyped-def]
    from awere.attempt.store import cited_object_from

    return cited_object_from(document)


@pytest.mark.parametrize(
    ("change", "problem"),
    [
        ("indent", "not canonical"),
        ("no-format", "not a schema document"),
        ("other-id", "not the one its path names"),
        ("other-version", "not the one its path names"),
    ],
)
def test_a_run_export_schema_member_is_a_canonical_document_of_its_path(
    change: str, problem: str
) -> None:
    """S7A 7A.2: beyond its digest, a schema member is parsed and its id and
    version are those of its path; a failure is an ordinary export refusal."""
    import json

    from awere.base.canonical import canonical_bytes
    from awere.export.container import _check_schema_member

    document: dict[str, object] = {
        "format": "awere.schema",
        "format_version": 1,
        "id": "bob.chess.observation",
        "version": "1.0",
        "root": {"type": "any"},
        "types": {},
    }
    path = "schemas/bob.chess.observation/1.0.json"
    good = canonical_bytes(document)
    _check_schema_member(good, path, "bob.chess.observation", "1.0.json")
    if change == "indent":
        data = json.dumps(document, indent=2).encode()
    elif change == "no-format":
        data = canonical_bytes({**document, "format": "bob.table"})
    elif change == "other-id":
        data = canonical_bytes({**document, "id": "bob.chess.move"})
    else:
        data = canonical_bytes({**document, "version": "1.1"})
    with pytest.raises(ValueError, match=problem):
        _check_schema_member(data, path, "bob.chess.observation", "1.0.json")


@pytest.mark.parametrize("kind", ["run", "checkpoint"])
@pytest.mark.parametrize("defect", ["absent", "entries", "paths"])
def test_export_readers_reject_invalid_expanded_directory(
    tmp_path, monkeypatch, kind, defect
):
    from dataclasses import replace

    from awere.directories.tree import reference_document, store_directory
    from awere.export.run_export import RunExportError

    scenario = FAMILIES["graph"](1)
    name = scenario.spec.instances[0].name
    store = tmp_path / "store"

    async def write_checkpoint():
        controller = await start_scenario(
            store, scenario, pool_for(scenario), snapshot={name}
        )
        with controller.store:
            objects = controller.store.storage.objects
            tree = store_directory(objects, None if defect == "absent" else 0o700, [])
            levels = {"absent": 1, "entries": 19, "paths": 17}[defect]
            width = 255 if defect == "paths" else 1
            for _ in range(levels):
                nodes = [
                    dict(
                        name=c * width, kind="directory", tree=reference_document(tree)
                    )
                    for c in "ab"
                ]
                tree = store_directory(objects, 0o700, nodes)
            capture = controller._capture

            async def with_tree(instance):
                result = await capture(instance)
                return (
                    replace(result, directories={"state": tree})
                    if instance == name
                    else result
                )

            monkeypatch.setattr(controller, "_capture", with_tree)
            checkpoint = await controller.checkpoint()
            assert await controller.run() == "succeeded"
            return checkpoint.content_digest

    digest = asyncio.run(write_checkpoint())
    path = tmp_path / kind
    if kind == "run":
        create_run_export(store, path)
        with pytest.raises(RunExportError, match="directory tree"):
            inspect_run_export(path)
    else:
        create_checkpoint_file(store, digest, path)
        with (
            pytest.raises(RunExportError, match="directory tree"),
            open_checkpoint_file(path),
        ):
            pass
