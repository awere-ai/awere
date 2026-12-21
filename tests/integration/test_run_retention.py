"""Object reachability and selection by role (S7 7.4.8).

Journal-owned checkpoints stay reachable. The tests drive the same retention
logic that determines which objects garbage collection can remove.
"""

from __future__ import annotations

import asyncio
import dataclasses
import shutil
from pathlib import Path
from typing import Any, cast

import pytest

from awere.attempt.checkpoints import (
    CHECKPOINT_MEDIA,
    Published,
    checkpoint_closure,
    published_record,
    read_state,
    restore_checks,
)
from awere.attempt.preparation import list_checkpoints
from awere.attempt.records import EVIDENCE, PAUSED, Record
from awere.attempt.snapshots import BinaryEntry, load_snapshot
from awere.attempt.store import STATE_MEDIA, RunStore, cited_object_doc
from awere.export.construction import create_run_export
from awere.export.run_export import RunExportError
from awere.export.verification import inspect_run_export
from awere.logical_time.position import Position
from awere.schedule.model import ObjectReference
from awere.schedule.state import InputItem, encode_input
from awere.storage import LocalStorage, record_roles
from awere.storage.closure import reachable_objects
from awere.storage.retention import collect_garbage, owned_digests
from awere.values.common import CitedObjectReference, FrozenMap
from awere.values.errors import ObjectNotFoundError, StorageConflictError
from awere.values.storage import JournalStreamId, cited_object_document
from tests.support.run_fakes import Fault
from tests.support.run_fixture import PagedPool, paged_run, paused_run
from tests.support.run_runs import durations_of, start_scenario
from tests.support.store_rows import held_objects
from tests.unit.test_sched_properties import FAMILIES

pytestmark = pytest.mark.integration

UNKNOWN = "run.record_type_from_a_newer_release"


def collect(root: Path, *, confirm: bool = False) -> dict[str, int]:
    """What a reachability collection of the store finds, and removes when confirmed."""
    with LocalStorage(root, read_only=not confirm) as storage:
        owned = owned_digests(storage)
        garbage = {
            digest: size
            for digest, size in storage.objects.stored_objects()
            if digest not in owned
        }
        found = collect_garbage(storage, owned, delete=confirm)
        assert found.objects == len(garbage)
    return garbage


def _objects(root: Path) -> set[str]:
    return set(held_objects(root))


def _hex(cited_object: CitedObjectReference) -> str:
    return (cited_object.digest or "").removeprefix("sha256:")


@pytest.fixture
def store(tmp_path: Path) -> Path:
    """A private working store of a finished run with checkpoints and binary state."""
    return paged_run(tmp_path / "source", "stored", checkpoints=3).store


def _attempt(root: Path) -> str:
    with RunStore(root, read_only=True) as opened:
        ((attempt, _),) = opened.attempts()
    return attempt


def test_a_finished_store_has_nothing_to_collect_and_collection_keeps_it_whole(
    store: Path, tmp_path: Path
) -> None:
    assert collect(store) == {}
    before = _objects(store)
    assert collect(store, confirm=True) == {}
    assert _objects(store) == before
    # Every checkpoint's closure and the archive of the store still verify.
    with RunStore(store, read_only=True) as opened:
        assert len(list_checkpoints(opened)) == 3
        for item in list_checkpoints(opened):
            checkpoint_closure(opened.storage.objects, item.published)
    inspect_run_export(
        _export(store, tmp_path / "after.awere-run"),
    )


def _export(store: Path, path: Path) -> Path:
    create_run_export(store, path)
    return path


def test_gc_keeps_what_a_role_field_owns_and_nothing_a_value_quotes(
    tmp_path: Path,
) -> None:
    """Reachability is the role closure plus the structural closure (S7 7.4.8)."""
    owned: CitedObjectReference
    quoted: dict[str, CitedObjectReference]
    unreferenced: CitedObjectReference
    record: CitedObjectReference

    def write(opened: RunStore, attempt: str, instance: str, execution: str) -> None:
        nonlocal owned, quoted, unreferenced, record
        put = opened.storage.objects.put

        def stash(text: str) -> CitedObjectReference:
            return put(text.encode(), media_type="application/octet-stream")

        owned = stash("owned only through a declared role field")
        quoted = {
            where: stash(f"quoted in {where}")
            for where in ("an event payload", "run metadata", "evidence record")
        }
        unreferenced = stash("named by nothing")
        # An evidence record owns its attached object and quotes another inside
        # its own text; the record object itself is owned through its role field.
        record = opened.put_json(
            {
                "cites": cited_object_document(quoted["evidence record"]),
                "page": {
                    "digest": _digest(owned),
                    "media_type": "application/octet-stream",
                    "size": owned.size,
                },
            },
            "application/vnd.awere.evidence+json",
        )
        opened.append(
            attempt,
            [
                Record(
                    EVIDENCE,
                    {
                        "instance": instance,
                        "execution": execution,
                        "sequence": 1,
                        "tag": None,
                        "record": cited_object_doc(record),
                        "object_pointers": ["/page"],
                    },
                ),
                Record(
                    PAUSED,
                    {"cites": cited_object_document(quoted["an event payload"])},
                ),
            ],
        )
        opened.update_run({"cites": cited_object_document(quoted["run metadata"])})

    store = paged_run(tmp_path / "source", "stored", first_call=write).store
    before = _objects(store)
    collectable = {_hex(value) for value in (*quoted.values(), unreferenced)}

    dry = collect(store)
    assert set(dry) == collectable
    assert _objects(store) == before
    removed = collect(store, confirm=True)
    assert set(removed) == collectable
    assert before - _objects(store) == collectable
    # The role-owned object, the evidence record and every closure remain.
    assert {_hex(owned), _hex(record)} <= _objects(store)
    with RunStore(store, read_only=True) as opened:
        for item in list_checkpoints(opened):
            closure = reachable_objects(
                opened.storage.objects,
                (item.published.object,),
            )
            assert closure
            checkpoint_closure(opened.storage.objects, item.published)
        binary = {
            entry.digest.removeprefix("sha256:")
            for item in list_checkpoints(opened)
            for capture in item.published.checkpoint.components.values()
            if capture.snapshot is not None
            for entry in load_snapshot(
                opened.storage.objects, capture.snapshot
            ).values()
            if isinstance(entry, BinaryEntry)
        }
    assert binary and binary <= _objects(store)
    assert collect(store) == {}
    inspect_run_export(_export(store, tmp_path / "kept.awere-run"))


def _digest(cited_object: CitedObjectReference) -> str:
    assert cited_object.digest is not None
    return cited_object.digest


def test_gc_keeps_a_held_runs_failure_boundary_checkpoint(tmp_path: Path) -> None:
    scenario = FAMILIES["graph"](2)
    names = {d.name for d in scenario.spec.instances}
    pool = PagedPool(scenario.make, scenario.groups, durations=durations_of(scenario))
    pool.owner = "c0"

    async def main() -> None:
        controller = await start_scenario(
            tmp_path / "held", scenario, pool, snapshot=names, preset="hold"
        )
        await controller.checkpoint()
        pool.faults.append(Fault("c0", "component_error", call=None, times=10))
        assert await controller.run_until_held() is not None
        await controller.checkpoint()
        controller.store.close()

    asyncio.run(main())
    assert collect(tmp_path / "held", confirm=True) == {}
    with RunStore(tmp_path / "held", read_only=True) as opened:
        kinds = [i.published.checkpoint.kind for i in list_checkpoints(opened)]
        assert kinds == ["on_demand", "failure_boundary"]
        for item in list_checkpoints(opened):
            checkpoint_closure(opened.storage.objects, item.published)


def test_gc_keeps_the_starting_checkpoint_of_an_attempt_that_never_journaled_its_start(
    store: Path,
) -> None:
    """A crash between the attempt record and `run.attempt_started` keeps the start.

    The attempt record is written first and owns `start.checkpoint`; no journal
    record names it yet, so only the metadata role keeps it from collection.
    """
    with RunStore(store) as opened:
        (published,) = list_checkpoints(opened)[:1]
        document = cast(dict[str, object], opened.get_json(published.published.object))
        document["name"] = "derived-start"
        start = opened.put_json(document, CHECKPOINT_MEDIA)
        opened.new_attempt(
            {
                "start": {
                    "kind": "derived",
                    "checkpoint": cited_object_doc(start),
                    "name": "derived-start",
                    "content_digest": _digest(start),
                }
            }
        )
        fresh = opened.put_json({"unrelated": True}, CHECKPOINT_MEDIA)
    assert _hex(start) in _objects(store)
    assert set(collect(store)) == {_hex(fresh)}
    collect(store, confirm=True)
    assert _hex(start) in _objects(store)
    assert _hex(fresh) not in _objects(store)
    with RunStore(store, read_only=True) as opened:
        reachable_objects(opened.storage.objects, (start,))


def test_unknown_record_types_are_refused_by_every_role_reader(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = paused_run(tmp_path / "source").store
    attempt = _attempt(store)
    with LocalStorage(store) as storage:
        storage.journal.append(
            JournalStreamId(f"journal:{attempt}"),
            UNKNOWN,
            _frozen({"anything": 1}),
        )
    match = f"{UNKNOWN!r} is not one this release of AWERE writes"
    with pytest.raises(RunExportError, match=match):
        create_run_export(store, tmp_path / "refused.awere-run")
    with pytest.raises(StorageConflictError, match=match):
        collect(store)
    # The run reader (restore, derive, history) refuses it in its own words.
    with pytest.raises(ValueError, match="is not a contract 1.0 record type"):
        with RunStore(store, read_only=True) as opened:
            opened.read(attempt)

    # An archive written while the type was declared does not verify without it.
    archive = tmp_path / "declared.awere-run"
    with monkeypatch.context() as scoped:
        scoped.setitem(record_roles.JOURNAL_RECORDS, UNKNOWN, record_roles.Owns())
        create_run_export(store, archive)
        inspect_run_export(archive)
        assert collect(store) == {}
    with pytest.raises(RunExportError, match=match):
        inspect_run_export(archive)


def _frozen(value: dict[str, object]) -> FrozenMap:
    return FrozenMap(value)


def test_a_framework_state_that_cites_a_missing_pending_payload_has_no_closure(
    store: Path,
) -> None:
    """A checkpoint whose pending payload object is missing is never trusted."""
    missing = "sha256:" + "b" * 64
    shutil.copytree(store, store.parent / "forged")
    with RunStore(store.parent / "forged") as opened:
        first = list_checkpoints(opened)[0].published
        state = read_state(opened, first.checkpoint)
        item = InputItem(
            id="forged:1",
            receiver="c0",
            port="in",
            sender="c1",
            emission=(0, 0),
            origin=Position(1, 0),
            stamp=1,
            effective=Position(1, 0),
            value=ObjectReference(missing, 5, "application/octet-stream").to_json(),
            reply_to=None,
            request_id=None,
            object_pointers=("",),
        )
        components = {
            name: dict(value)
            for name, value in cast(dict[str, Any], state["components"]).items()
        }
        components["c0"]["pending"] = [encode_input(item)]
        forged_state = opened.put_json({**state, "components": components}, STATE_MEDIA)
        forged = dataclasses.replace(first.checkpoint, framework_state=forged_state)
        cited_object = opened.put_json(forged.document(), CHECKPOINT_MEDIA)
        candidate = Published(forged, cited_object)
        # The checkpoint document is well formed and its own objects exist; the
        # pending payload it owns by role does not.
        with pytest.raises(ObjectNotFoundError):
            checkpoint_closure(opened.storage.objects, candidate)
        refusals = restore_checks(
            opened,
            candidate,
            components={},
            code_matches=lambda name, identity: True,
        )
        assert [r.code for r in refusals] == ["checkpoint_integrity_invalid"]
        # Publishing it as a journal record would be a record no reader could use:
        # an export of the store refuses it.
        attempt = _attempt_of(opened)
        opened.append(attempt, [published_record(candidate)])
    with pytest.raises(Exception):
        create_run_export(store.parent / "forged", store.parent / "forged.awere-run")
    assert not (store.parent / "forged.awere-run").exists()


def _attempt_of(opened: RunStore) -> str:
    ((attempt, _),) = opened.attempts()
    return attempt


def test_gc_refuses_an_unreadable_owned_document(store: Path) -> None:
    attempt = _attempt(store)
    with RunStore(store) as opened:
        bundle = opened.storage.objects.put(
            b'{"format": "awere.checkpoint", ',
            media_type=CHECKPOINT_MEDIA,
        )
        opened.append(
            attempt,
            [
                Record(
                    "run.checkpoint_published",
                    {
                        "name": "invalid",
                        "kind": "on_demand",
                        "checkpoint": cited_object_doc(bundle),
                        "content_digest": bundle.digest,
                        "state_digest": "sha256:" + "0" * 64,
                        "cut": {},
                        "excluded": [],
                    },
                )
            ],
        )
    with pytest.raises(StorageConflictError, match="missing or invalid"):
        collect(store)
    with pytest.raises(StorageConflictError):
        collect(store, confirm=True)
    with LocalStorage(store, read_only=True) as storage:
        storage.objects.verify(bundle)


def _publish(root: Path, attempt: str, checkpoint: CitedObjectReference) -> None:
    with RunStore(root) as opened:
        opened.append(
            attempt,
            [
                Record(
                    "run.checkpoint_published",
                    {
                        "name": "forged",
                        "kind": "on_demand",
                        "checkpoint": cited_object_doc(checkpoint),
                        "content_digest": checkpoint.digest,
                        "state_digest": "sha256:" + "0" * 64,
                        "cut": {},
                        "excluded": [],
                    },
                )
            ],
        )


def test_store_collection_validates_checkpoint_documents_before_their_roles(
    store: Path,
) -> None:
    """The store's own collection, not only `runs.gc`, refuses a checkpoint document
    or framework state without its form instead of reading it as owning nothing."""
    attempt = _attempt(store)
    with RunStore(store) as opened:
        first = list_checkpoints(opened)[0].published
        lacking = first.checkpoint.document()
        del lacking["framework_state"]
        foreign = opened.put_json({"format": "awere.framework-state@0"}, STATE_MEDIA)
        cases = {
            "lacking": (
                opened.put_json(lacking, CHECKPOINT_MEDIA),
                "fields are not exact",
            ),
            "foreign": (
                opened.put_json(
                    dataclasses.replace(
                        first.checkpoint, framework_state=foreign
                    ).document(),
                    CHECKPOINT_MEDIA,
                ),
                "not an awere.framework-state document",
            ),
            "untyped": (
                opened.put_json(first.checkpoint.document(), "application/json"),
                "has media type 'application/json'",
            ),
        }
    for name, (cited_object, message) in cases.items():
        copy = store.parent / name
        shutil.copytree(store, copy)
        _publish(copy, attempt, cited_object)
        with pytest.raises(StorageConflictError) as raised:
            collect(copy, confirm=True)
        assert message in f"{raised.value} {raised.value.__cause__}", name
        assert _objects(copy) == _objects(store), name


def test_store_collection_refuses_a_store_with_an_undeclared_table(
    store: Path,
) -> None:
    with LocalStorage(store) as storage:
        storage.sqlite_connection.execute(
            "CREATE TABLE evaluation_working (value BLOB)"
        )
    with pytest.raises(StorageConflictError, match="declare no object roles") as raised:
        collect(store)
    assert raised.value.details["tables"] == ("evaluation_working",)
