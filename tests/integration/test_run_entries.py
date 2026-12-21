"""Test sharing, binary state, derivation, export and bounds for snapshot entries.

The harness supplies binary state because the SDK captures JSON entries in this
scenario. Its first instance offers weights and a note at each capture. Store
paging is internal to the store, so the entries remain whole to callers.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import subprocess
import sys
import tracemalloc
import zipfile
from pathlib import Path
from typing import Any, cast

import pytest

from awere.attempt.checkpoints import checkpoint_closure, read_checkpoint
from awere.attempt.preparation import derive_run, list_checkpoints
from awere.attempt.snapshots import (
    BinaryEntry,
    JsonEntry,
    SnapshotMemo,
    entry_cited_object,
    load_snapshot,
    snapshot_entry_ids,
    store_snapshot,
)
from awere.attempt.store import RunStore, cited_object_from
from awere.attempt.values import RunControlRefused
from awere.base.experiment_layout import STORE
from awere.export.checkpoint_file import create_checkpoint_file, open_checkpoint_file
from awere.export.construction import create_run_export
from awere.export.verification import inspect_run_export
from awere.localrun.run import derive_local
from awere.storage import LocalStorage
from awere.storage.closure import reachable_objects
from awere.storage.objects.store import PAGE_BYTES, LocalObjectStore
from awere.values.common import CitedObjectReference
from tests.support.export_manifest import read_content
from tests.support.run_fakes import Fault, fake_planner, fake_policy
from tests.support.run_fixture import (
    PAGE,
    Fixture,
    PagedPool,
    paged_run,
    real_run,
)
from tests.support.run_runs import durations_of, start_scenario
from tests.support.sdk_examples import resolver as sdk_resolver
from tests.support.store_rows import held_objects
from tests.unit.test_sched_properties import FAMILIES

pytestmark = pytest.mark.integration

OWNER = "c0"


async def _no_sleep(seconds: float) -> None:
    del seconds


def _entries(store: RunStore, name: str) -> dict[str, Any]:
    for item in list_checkpoints(store):
        if item.published.checkpoint.name == name:
            capture = item.published.checkpoint.components[OWNER]
            assert capture.snapshot is not None
            return dict(load_snapshot(store.storage.objects, capture.snapshot))
    raise AssertionError(name)


def _snapshot(store: RunStore, name: str) -> CitedObjectReference:
    """The owner's snapshot document in the checkpoint of that name."""
    for item in list_checkpoints(store):
        if item.published.checkpoint.name == name:
            snapshot = item.published.checkpoint.components[OWNER].snapshot
            assert snapshot is not None
            return snapshot
    raise AssertionError(name)


def _binary(store: RunStore, name: str) -> set[str]:
    """Digests of the binary entries' objects in a checkpoint, all in its closure."""
    digests = {
        entry.digest
        for entry in _entries(store, name).values()
        if isinstance(entry, BinaryEntry)
    }
    for item in list_checkpoints(store):
        if item.published.checkpoint.name == name:
            closure = {
                ref.digest
                for ref in checkpoint_closure(store.storage.objects, item.published)
            }
            assert digests <= closure
            return digests
    raise AssertionError(name)


def _instrument(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """Record the objects the owner reads or hashes while it stores a snapshot.

    The harness host puts its objects itself, as a real host's transfer would;
    only what the owner does inside `store_snapshot` is counted."""
    touched: list[tuple[str, str]] = []
    inside = False
    for name in ("verify", "get"):
        original = getattr(LocalObjectStore, name)

        def counted(
            self: Any, cited_object: Any, _original: Any = original, _name=name
        ) -> Any:
            if inside:
                touched.append((_name, str(cited_object.digest)))
            return _original(self, cited_object)

        monkeypatch.setattr(LocalObjectStore, name, counted)
    stored = SnapshotMemo.store

    def store_snapshot(self: SnapshotMemo, *args: Any, **kwargs: Any) -> Any:
        nonlocal inside
        inside = True
        try:
            return stored(self, *args, **kwargs)
        finally:
            inside = False

    monkeypatch.setattr(SnapshotMemo, "store", store_snapshot)
    return touched


def test_binary_checkpoints_share_objects_and_unchanged_state_adds_none(
    tmp_path: Path,
) -> None:
    changing = paged_run(tmp_path / "changing", "changing", checkpoints=3)
    with RunStore(changing.store, read_only=True) as store:
        sets = [_binary(store, f"cp-1-{n}") for n in (1, 2, 3)]
        weights = [_entries(store, f"cp-1-{n}")["weights"] for n in (1, 2, 3)]
    assert all(isinstance(weight, BinaryEntry) for weight in weights)
    # Two binary entries each; `note` never changes, `weights` is new at every capture.
    assert [len(objects) for objects in sets] == [2, 2, 2]
    assert len(sets[0] & sets[1]) == len(sets[1] & sets[2]) == 1
    assert len(sets[0] | sets[1] | sets[2]) == 4
    assert all(weight.size == 3 * PAGE for weight in weights)
    assert weights[0] != weights[1] != weights[2]

    still = paged_run(tmp_path / "still", "still", checkpoints=3, vary=False)
    with RunStore(still.store, read_only=True) as store:
        sets = [_binary(store, f"cp-1-{n}") for n in (1, 2, 3)]
        ids = [
            snapshot_entry_ids(
                cast(Any, load_snapshot(store.storage.objects, _snapshot(store, name)))
            )
            for name in ("cp-1-1", "cp-1-2", "cp-1-3")
        ]
    # Unchanged state: the same objects, and an unchanged entry has one id in every
    # snapshot that lists it.
    assert sets[0] == sets[1] == sets[2] and len(sets[0]) == 2
    for key in ("weights", "note"):
        assert len({entry[key] for entry in ids}) == 1
    assert len({entry["state"] for entry in ids}) == 3


def test_a_recapture_of_unchanged_state_reads_and_hashes_no_object(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scenario = FAMILIES["graph"](2)
    names = {d.name for d in scenario.spec.instances}
    pool = PagedPool(scenario.make, scenario.groups, durations=durations_of(scenario))
    pool.owner, pool.vary = OWNER, False

    async def main() -> list[list[tuple[str, str]]]:
        controller = await start_scenario(tmp_path, scenario, pool, snapshot=names)
        task = asyncio.create_task(controller.run())
        await asyncio.sleep(0)
        await controller.checkpoint()
        touched = _instrument(monkeypatch)
        before = len(touched)
        await controller.checkpoint()
        again = list(touched[before:])
        await task
        controller.store.close()
        return [again]

    (again,) = asyncio.run(main())
    with RunStore(tmp_path, read_only=True) as store:
        held = _binary(store, "cp-1-1")
    assert held
    assert not {digest for _, digest in again} & held


def test_derivation_archive_and_checkpoint_file_carry_every_object(
    tmp_path: Path,
) -> None:
    scenario = FAMILIES["graph"](2)
    names = {d.name for d in scenario.spec.instances}
    fixture = paged_run(tmp_path / "source", "source", checkpoints=2)
    with RunStore(fixture.store, read_only=True) as store:
        objects = _binary(store, "cp-1-2")
        bank = _entries(store, "cp-1-2")["weights"]
    assert len(objects) == 2

    async def derive() -> None:
        pool = PagedPool(
            scenario.make, scenario.groups, durations=durations_of(scenario)
        )
        pool.owner = OWNER
        controller = await derive_run(
            fixture.store,
            "cp-1-2",
            tmp_path / "derived",
            "derived",
            fake_planner(
                scenario.spec, fake_policy(scenario.spec, snapshot=names), pool
            ),
            sleep=_no_sleep,
        )
        await controller.run()
        controller.store.close()

    asyncio.run(derive())
    archive = tmp_path / "source.awere-run"
    create_run_export(fixture.store, archive)
    cp_file = tmp_path / "cut.checkpoint"
    create_checkpoint_file(fixture.store, "cp-1-2", cp_file)
    # No copy depends on the source store.
    fixture.store.rename(tmp_path / "unavailable")
    with RunStore(tmp_path / "derived", read_only=True) as store:
        ((_, attempt),) = store.attempts()
        started = cast(dict[str, Any], attempt["start"])
        start = read_checkpoint(store, cited_object_from(started["checkpoint"]))
        closure = {
            ref.digest for ref in checkpoint_closure(store.storage.objects, start)
        }
        assert objects <= closure
        capture = start.checkpoint.components[OWNER].snapshot
        assert capture is not None
        derived_bank = load_snapshot(store.storage.objects, capture)["weights"]
        assert derived_bank == bank
    assert "runs" not in inspect_run_export(archive).counts
    # Objects are owned through the checkpoint\'s snapshot document, by its role.
    content = read_content(archive)
    roles = {item["digest"]: set(item["roles"]) for item in content["objects"]}
    assert objects <= set(roles)
    assert all("component_snapshot" in roles[digest] for digest in objects)
    with open_checkpoint_file(cp_file) as mounted:
        carried = {
            ref.digest
            for ref in checkpoint_closure(mounted.objects, _published_of(mounted))
        }
    assert objects <= carried
    with zipfile.ZipFile(cp_file) as opened:
        members = {
            name.rsplit("/", 1)[-1].removeprefix("sha256-")
            for name in opened.namelist()
        }
    assert {digest.removeprefix("sha256:") for digest in objects} <= members


def _published_of(mounted: Any) -> Any:
    from awere.attempt.checkpoints import Checkpoint, Published

    checkpoint = Checkpoint.from_document(
        json.loads(mounted.objects.get(mounted.checkpoint))
    )
    return Published(checkpoint, mounted.checkpoint)


def test_a_failure_boundary_checkpoint_keeps_the_objects_of_the_last_clean_state(
    tmp_path: Path,
) -> None:
    scenario = FAMILIES["graph"](2)
    names = {d.name for d in scenario.spec.instances}
    pool = PagedPool(
        scenario.make,
        scenario.groups,
        durations=durations_of(scenario),
    )
    pool.owner = OWNER

    async def main() -> str:
        controller = await start_scenario(
            tmp_path / "held", scenario, pool, snapshot=names, preset="hold"
        )
        await controller.checkpoint()
        # From now on every call of the owner fails: retries run out and the run holds.
        pool.faults.append(Fault(OWNER, "component_error", call=None, times=10))
        hold = await controller.run_until_held()
        assert hold is not None
        published = await controller.checkpoint()
        controller.store.close()
        return published.checkpoint.kind

    kind = asyncio.run(main())
    assert kind == "failure_boundary"
    with RunStore(tmp_path / "held", read_only=True) as store:
        listed = list_checkpoints(store)
        clean, boundary = listed[0], listed[-1]
        assert boundary.published.checkpoint.kind == "failure_boundary"
        clean_objects = _binary(store, clean.published.checkpoint.name)
        boundary_objects = _binary(store, boundary.published.checkpoint.name)
    assert len(clean_objects) == 2
    assert clean_objects <= boundary_objects
    archive = tmp_path / "held.awere-run"
    create_run_export(tmp_path / "held", archive)
    roles = {
        item["digest"]: set(item["roles"]) for item in read_content(archive)["objects"]
    }
    assert boundary_objects <= set(roles)


def test_a_failed_capture_holds_the_first_component_in_plan_order(
    tmp_path: Path,
) -> None:
    """Captures run in plan order; the first failure is the hold, no checkpoint is published."""
    scenario = FAMILIES["graph"](2)
    names = {d.name for d in scenario.spec.instances}
    pool = PagedPool(
        scenario.make,
        scenario.groups,
        durations=durations_of(scenario),
        faults=[
            Fault("c1", "component_error", operation="capture", call=None),
            Fault("c0", "component_error", operation="capture", call=None),
        ],
    )
    pool.owner = OWNER

    async def main() -> tuple[str, str | None]:
        controller = await start_scenario(tmp_path, scenario, pool, snapshot=names)
        task = asyncio.create_task(controller.run())
        await asyncio.sleep(0)
        with pytest.raises(RunControlRefused) as raised:
            await controller.checkpoint()
        hold = controller.hold
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        controller.store.close()
        return raised.value.refusal.stopped, None if hold is None else hold.instance

    stopped, instance = asyncio.run(main())
    assert "checkpoint" in stopped, stopped
    assert instance == "c0"
    with RunStore(tmp_path, read_only=True) as store:
        assert list_checkpoints(store) == []


def test_a_large_binary_entry_captures_with_bounded_memory(tmp_path: Path) -> None:
    """A binary entry of several store pages: bounded memory, an unchanged recapture
    stores nothing new, one changed page stores one page."""
    count = 9  # pages of 8 MiB, 72 MiB

    def data(index: int, revision: int = 0) -> bytes:
        seed = hashlib.sha256(f"{index}:{revision}".encode()).digest()
        return seed * (PAGE_BYTES // len(seed))

    def object_of(storage: LocalStorage, revision: int = 0) -> CitedObjectReference:
        """Stream the object into the store, as a host's transfer does."""
        with storage.objects.writer(media_type="application/octet-stream") as writer:
            for index in range(count):
                page = data(index, revision if index == 7 else 0)
                for start in range(0, len(page), 1 << 20):
                    writer.write(page[start : start + (1 << 20)])
            return writer.commit()

    def entries(ref: CitedObjectReference) -> Any:
        return {
            "bank": BinaryEntry(str(ref.digest), cast(int, ref.size)),
            "small": JsonEntry("header"),
        }

    def files(name: str) -> int:
        root = tmp_path / "store" / "objects"
        return (
            len(list(root.glob("sha256-*")))
            if name == "sha256"
            else len(list((root / name).iterdir()))
        )

    with LocalStorage(tmp_path / "store") as storage:
        tracemalloc.start()
        bank = object_of(storage)
        peak = tracemalloc.get_traced_memory()[1]
        tracemalloc.stop()
        assert peak < 4 * PAGE_BYTES  # never the whole value
        assert bank.size == count * PAGE_BYTES
        first = store_snapshot(storage.objects, entries(bank))
        reachable_objects(storage.objects, (bank, first), reuse_verified=True)

        touched: list[str] = []
        objects = storage.objects
        for name in ("verify", "get"):
            original = getattr(objects, name)

            def counted(cited_object: Any, _original: Any = original) -> Any:
                touched.append(cited_object.digest)
                return _original(cited_object)

            setattr(objects, name, counted)
        before = (files("sha256"), files("nodes"), files("index"))
        second = store_snapshot(objects, entries(bank))
        reachable_objects(objects, (bank, second), reuse_verified=True)
        # An unchanged recapture stores nothing and never touches the bank.
        assert second == first
        assert (files("sha256"), files("nodes"), files("index")) == before
        assert bank.digest not in touched

        changed = object_of(storage, revision=1)
        third = store_snapshot(objects, entries(changed))
        after = (files("sha256"), files("nodes"), files("index"))
        # One page (the snapshot document is a row); one node and one index.
        assert after == (before[0] + 1, before[1] + 1, before[2] + 1)
        restored = load_snapshot(objects, third)["bank"]
        assert restored == BinaryEntry(str(changed.digest), count * PAGE_BYTES)
        with objects.open(
            entry_cited_object(restored.digest, restored.size, restored.media_type)
        ) as reader:
            assert reader.read(7 * PAGE_BYTES, 64) == data(7, 1)[:64]


def _object_hashes(root: Path) -> dict[str, str]:
    return held_objects(root)


def test_a_real_host_child_is_self_contained_and_leaves_its_source_untouched(
    tmp_path: Path,
) -> None:
    source = real_run(tmp_path / "parent", "parent", fail_at=99)
    original = _object_hashes(source.store)
    resolver = sdk_resolver()

    async def child() -> Fixture:
        run = await derive_local(
            tmp_path / "parent", "cp-1-1", tmp_path / "child", "child", resolver
        )
        with RunStore(tmp_path / "child" / STORE, read_only=True) as store:
            # Before it runs, the origin owns the whole source checkpoint closure,
            # including the source document beside the child's own `start`.
            held = set(_object_hashes(tmp_path / "child" / STORE))
        with RunStore(source.store, read_only=True) as store:
            published = next(
                i.published
                for i in list_checkpoints(store)
                if i.published.checkpoint.name == "cp-1-1"
            )
            closure = {
                str(ref.digest).removeprefix("sha256:")
                for ref in checkpoint_closure(store.storage.objects, published)
            }
            document = str(published.object.digest).removeprefix("sha256:")
        assert document in held
        assert closure <= held
        assert len(held) < len(original)
        await asyncio.wait_for(run.drive(), 120)
        await run.finish()
        return Fixture(tmp_path / "child", "child")

    asyncio.run(child())
    assert _object_hashes(source.store) == original

    # A checkpoint file is self-contained too: a fresh process derives from it
    # after the source stores are gone.
    cp_file = tmp_path / "cut.checkpoint"
    create_checkpoint_file(source.store, "cp-1-1", cp_file)
    for name in ("parent", "child"):
        (tmp_path / name).rename(tmp_path / f"{name}-retained")
    script = tmp_path / "fresh.py"
    script.write_text(
        "import asyncio, sys\n"
        "from pathlib import Path\n"
        "from awere.localrun.run import derive_from_file\n"
        "from tests.support.sdk_examples import resolver as sdk_resolver\n"
        "async def main():\n"
        "    run = await derive_from_file(Path(sys.argv[1]), Path(sys.argv[2]), 'fresh',"
        " sdk_resolver())\n"
        "    await run.drive()\n"
        "    result = await run.finish()\n"
        "    print(result.state)\n"
        "asyncio.run(main())\n"
    )
    result = subprocess.run(
        [sys.executable, str(script), str(cp_file), str(tmp_path / "fresh")],
        env=dict(os.environ, PYTHONPATH=os.pathsep.join(sys.path)),
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == "succeeded"
