"""`sdk.Object`s in a component's state, end to end with real hosts (S5 5.7.4, S5 5.10).

A component keeps files as `sdk.Object`s in its attributes (the migration guide's
"large state as sdk.Object"). Each object is a binary entry of its checkpoint's snapshot,
so a checkpoint takes it, an unchanged one is not stored again, and restore, derive
(from the store and from a checkpoint file), export and garbage collection keep them.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Coroutine
from pathlib import Path
from typing import Any, cast

import pytest

from awere import runs as runs
from awere.attempt.checkpoints import Checkpoint
from awere.attempt.records import CHECKPOINT_PUBLISHED
from awere.attempt.snapshots import load_snapshot
from awere.attempt.store import RunStore, cited_object_from
from awere.attempt.values import AttemptEngineering
from awere.base.experiment_layout import STORE
from awere.base.schema import schema_from_value
from awere.export.checkpoint_file import create_checkpoint_file
from awere.export.construction import create_run_export
from awere.localrun.component_pool import PackageResolver
from awere.localrun.run import (
    LocalRun,
    RunResult,
    derive_from_file,
    derive_local,
    restore_local,
    run_local,
)
from awere.storage.retention import stored_objects
from tests.support.sdk_examples import SCHEMA_POOL
from tests.support.sdk_examples import resolver as sdk_resolver
from tests.support.sdk_schemas import FILES_CONFIG

pytestmark = pytest.mark.integration

FAST = AttemptEngineering(backoff_base=0.0)
TIMEOUT = 180


SCHEMA_POOL.add([schema_from_value(FILES_CONFIG)], "the state_files schemas")


def resolver() -> PackageResolver:
    return sdk_resolver()


def spec(*checkpoints: str, end: str = "5", **config: Any) -> dict[str, Any]:
    return {
        "format": "awere.run-spec",
        "version": 1,
        "components": {"files": {"path": "state_files"}},
        "instances": {
            "files": {
                "component": "files",
                "config": config,
                "launch": {"launcher": "local"},
            }
        },
        "connections": [],
        "options": {
            "isolation": "debug",
            "end": {"logical_end": end},
            "checkpoints": list(checkpoints),
        },
    }


def run(document: dict[str, Any], root: Path) -> RunResult:
    return asyncio.run(
        asyncio.wait_for(
            run_local(document, resolver(), root, seed=7, engineering=FAST), TIMEOUT
        )
    )


def drive(start: Coroutine[Any, Any, LocalRun]) -> RunResult:
    async def main() -> RunResult:
        local = await start
        await asyncio.wait_for(local.drive(), TIMEOUT)
        return await local.finish()

    return asyncio.run(main())


def reports(result: RunResult) -> list[object]:
    return [o.value for o in result.trajectory.outputs if o.sender == "files"]


def journal(root: Path) -> list[Any]:
    with RunStore(root / STORE, read_only=True) as store:
        return [
            record
            for attempt_id, _ in store.attempts()
            for _, record in store.read(attempt_id)
        ]


def checkpoint_snapshots(root: Path) -> dict[str, dict[str, Any]]:
    """The entries of the `files` snapshot of each checkpoint, by checkpoint name."""
    found: dict[str, dict[str, Any]] = {}
    with RunStore(root / STORE) as store:
        for record in journal(root):
            if record.record_type != CHECKPOINT_PUBLISHED:
                continue
            checkpoint = Checkpoint.from_document(
                store.get_json(cited_object_from(record.payload["checkpoint"]))
            )
            manifest = checkpoint.components["files"].snapshot
            assert manifest is not None
            found[checkpoint.name] = cast(
                dict[str, Any], load_snapshot(store.storage.objects, manifest)
            )
    return found


def object_entries(entries: dict[str, Any]) -> dict[str, Any]:
    """The records of the `sdk.Object`s of the state, by JSON pointer: the entry and
    the member of it that hold the bytes."""
    records = entries["author"].value["records"]
    return {r["pointer"]: r for r in records if r["kind"] == "object"}


def stored(root: Path) -> set[str]:
    with RunStore(root / STORE, read_only=True) as store:
        return {f"sha256:{hex_}" for hex_, _ in stored_objects(store.storage)}


def expected_reports(end: int, count: int = 3) -> list[object]:
    first = sum(ord(str(i)[0]) for i in range(count))
    return [
        {"turn": count + n, "action": first + sum(range(1, n + 1))}
        for n in range(1, end)
    ]


def test_objects_in_the_state_are_captured_at_checkpoints(tmp_path: Path) -> None:
    """A capture records objects in both the file map and the nested gallery."""
    result = run(spec("0", "1/20"), tmp_path / "run")
    assert result.state == "succeeded"
    snapshots = checkpoint_snapshots(tmp_path / "run")
    assert len(snapshots) == 2
    for entries in snapshots.values():
        held = object_entries(entries)
        assert sorted(held) == [
            "/files/f0000.bin",
            "/files/f0001.bin",
            "/files/f0002.bin",
            "/gallery/0",
            "/gallery/1/0",
        ]
        assert held["/gallery/0"]["media_type"] == "image/png"
        assert entries["sdk"].value["format"] == "awere.sdk-state"
    assert len(reports(result)) == 4


@pytest.fixture
def checkpointed(tmp_path: Path) -> tuple[Path, RunResult]:
    """Three cuts in a fresh store, so restore and GC cannot change another test's inputs."""
    root = tmp_path / "run"
    result = run(spec("3/2", "5/2", "7/2", count=50, size=20_000), root)
    assert result.state == "succeeded"
    return root, result


def test_unchanged_objects_are_the_same_entries_and_stored_once(
    checkpointed: tuple[Path, RunResult],
) -> None:
    root, _ = checkpointed
    snapshots = checkpoint_snapshots(root)
    assert len(snapshots) == 3
    names = sorted(snapshots)
    held = [object_entries(snapshots[name]) for name in names]
    for before, after in zip(held, held[1:]):
        # The fifty original files and the arrivals so far are where they were.
        for pointer, record in before.items():
            assert after[pointer] == record, pointer
        assert len(after) == len(before) + 1  # one new small file per tick
    # The store holds each object once: the files are 1 MB, not 3.
    from tests.support.soak import tree_size

    objects = next((root / STORE).rglob("objects"))
    assert tree_size(objects) < 1_300_000


def test_restore_and_derive_bring_the_objects_back(
    checkpointed: tuple[Path, RunResult], tmp_path: Path
) -> None:
    root, result = checkpointed
    cut = sorted(checkpoint_snapshots(root))[0]  # 3/2 s: after one tick
    restored = drive(restore_local(root, cut, resolver(), engineering=FAST))
    assert reports(restored) == reports(result)
    derived = drive(
        derive_local(
            root, cut, tmp_path / "derived", "derived", resolver(), engineering=FAST
        )
    )
    assert reports(derived) == reports(result)[1:]
    file = tmp_path / "cp.awere-ckpt"
    create_checkpoint_file(root / STORE, cut, file)
    from_file = drive(
        derive_from_file(
            file, tmp_path / "from-file", "from-file", resolver(), engineering=FAST
        )
    )
    assert reports(from_file) == reports(result)[1:]


def test_an_author_snapshot_with_objects_restores(tmp_path: Path) -> None:
    """The component's restore hook recovers its counter, files and gallery objects."""
    root = tmp_path / "run"
    result = run(spec("3/2", hook=True, count=4, size=300), root)
    assert result.state == "succeeded"
    (cut,) = checkpoint_snapshots(root)
    held = object_entries(checkpoint_snapshots(root)[cut])
    assert "/files/f0003.bin" in held and "/gallery/1/0" in held
    restored = drive(restore_local(root, cut, resolver(), engineering=FAST))
    assert reports(restored) == reports(result)
    assert reports(result) == expected_reports(5, count=4)


def test_restore_with_a_new_configuration_applies_it(tmp_path: Path) -> None:
    """A derive's `set_config` reaches a hooked `restore` with the objects in place."""
    root = tmp_path / "run"
    result = run(spec("3/2", hook=True, count=2, size=100), root)
    (cut,) = checkpoint_snapshots(root)
    from awere.attempt.changes import SetConfig

    derived = drive(
        derive_local(
            root,
            cut,
            tmp_path / "derived",
            "derived",
            resolver(),
            changes=[SetConfig("files", {"hook": True, "count": 9})],
            engineering=FAST,
        )
    )
    assert reports(derived) == reports(result)[1:]


def test_an_archive_carries_the_objects_and_gc_keeps_them(
    checkpointed: tuple[Path, RunResult], tmp_path: Path
) -> None:
    root, _ = checkpointed
    snapshots = checkpoint_snapshots(root)
    digests = {
        entry.digest
        for entries in snapshots.values()
        for entry in entries.values()
        if hasattr(entry, "digest")
    }
    assert len(digests) >= 3  # the group of small objects, once per cut
    archive = tmp_path / "run.awere-run"
    create_run_export(root / STORE, archive)
    from awere.evidence import open_evidence

    with open_evidence(archive) as evidence:
        assert digests <= {reference.digest for reference in evidence.objects()}
    exported = runs.export(root, tmp_path / "again.awere-run")
    assert exported is not None
    with RunStore(root / STORE) as store:
        stray = store.storage.objects.put(b"owned by nothing", media_type="image/png")
    report = runs.gc(root, confirm=True)
    assert report.deleted and report.objects >= 1
    assert digests <= stored(root)
    assert cast(str, stray.digest) not in stored(root)
    assert json.loads(json.dumps(sorted(digests)))


def test_files_directorys_and_exact_types_survive_restore_and_derive(
    tmp_path: Path,
) -> None:
    """`sdk.FileState`, `sdk.DirectoryState`, tuples, sets and bytearrays in the state: a
    restore (in a new attempt with an empty scratch directory) and a derive continue
    exactly like the run that was not interrupted."""
    root = tmp_path / "run"
    result = run(spec("3/2", count=2, size=100, tree=True, model_size=3 << 20), root)
    assert result.state == "succeeded"
    (cut,) = checkpoint_snapshots(root)
    entries = checkpoint_snapshots(root)[cut]
    kinds = {r["kind"] for r in entries["author"].value["records"]}
    assert {"file", "directory", "tuple", "set", "bytearray"} <= kinds
    (model,) = [
        r for r in entries["author"].value["records"] if r["pointer"] == "/model"
    ]
    assert model["member"] is None and model["size"] > 3 << 20  # an entry of its own
    restored = drive(restore_local(root, cut, resolver(), engineering=FAST))
    assert reports(restored) == reports(result)
    derived = drive(
        derive_local(
            root, cut, tmp_path / "derived", "derived", resolver(), engineering=FAST
        )
    )
    assert reports(derived) == reports(result)[1:]


@pytest.mark.slow
def test_a_file_above_one_gib_restores_and_derives_from_the_store_and_a_file(
    tmp_path: Path,
) -> None:
    """Restore and derive recover a sparse binary entry larger than 1 GiB.

    The store reuses equal pages and the host restores the holes.
    """
    big = (1 << 30) + (1 << 20)
    root = tmp_path / "run"
    result = run(spec("3/2", end="3", count=1, size=10, big=big), root)
    assert result.state == "succeeded"
    (cut,) = checkpoint_snapshots(root)
    (record,) = [
        r
        for r in checkpoint_snapshots(root)[cut]["author"].value["records"]
        if r["pointer"] == "/big"
    ]
    assert record["size"] == big and record["member"] is None
    restored = drive(restore_local(root, cut, resolver(), engineering=FAST))
    assert restored.state == "succeeded"
    assert reports(restored) == reports(result)
    derived = drive(
        derive_local(
            root, cut, tmp_path / "derived", "derived", resolver(), engineering=FAST
        )
    )
    assert reports(derived) == reports(result)[1:]
    file = tmp_path / "cp.awere-ckpt"
    create_checkpoint_file(root / STORE, cut, file)
    from_file = drive(
        derive_from_file(
            file, tmp_path / "from-file", "from-file", resolver(), engineering=FAST
        )
    )
    assert reports(from_file) == reports(result)[1:]


def test_a_damaged_checkpoint_closure_refuses_the_derive(tmp_path: Path) -> None:
    """An object of the source checkpoint that fails verification is a
    `checkpoint_integrity_invalid` refusal, not an internal error, and nothing is written."""
    from awere.attempt.values import RunControlRefused

    root = tmp_path / "run"
    result = run(spec("3/2", count=2, size=100, tree=True, model_size=3 << 20), root)
    assert result.state == "succeeded"
    (cut,) = checkpoint_snapshots(root)
    (model,) = [
        r
        for r in checkpoint_snapshots(root)[cut]["author"].value["records"]
        if r["pointer"] == "/model"
    ]
    entry = checkpoint_snapshots(root)[cut][model["entry"]]
    page = next((root / STORE).rglob(entry.digest.replace("sha256:", "sha256-")))
    page.chmod(0o600)
    with open(page, "r+b") as damaged:
        damaged.write(b"X")
    with pytest.raises(RunControlRefused) as refused:
        drive(
            derive_local(
                root, cut, tmp_path / "derived", "derived", resolver(), engineering=FAST
            )
        )
    assert refused.value.refusals[0].code == "checkpoint_integrity_invalid"
    assert not (tmp_path / "derived" / STORE).exists()


def test_unchanged_json_entries_are_recognized_by_the_snapshot_memo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An entry the host sends as `unchanged` reaches run control as the
    entry it stored last time, so it is neither encoded, hashed nor stored again; and
    the map's key order survives restore and derive (M6, asserted by the component)."""
    from awere.attempt.snapshots import JsonEntry, SnapshotMemo

    hits: list[dict[str, bool]] = []
    store = SnapshotMemo.store

    def recording(self: SnapshotMemo, objects: Any, entries: Any) -> Any:
        hits.append(
            {
                key: (held := self._held.get(key)) is not None and held.entry is entry
                for key, entry in entries.items()
                if isinstance(entry, JsonEntry)
            }
        )
        return store(self, objects, entries)

    monkeypatch.setattr(SnapshotMemo, "store", recording)
    root = tmp_path / "run"
    result = run(spec("3/2", "5/2", "7/2", count=1, size=10, table=2048), root)
    assert result.state == "succeeded"
    assert len(hits) == 3
    buckets = sorted(key for key in hits[0] if key.startswith("author/"))
    assert len(buckets) == 2  # the map of 2,048 keys, two JSON entries
    assert not any(hits[0].values())
    for later in hits[1:]:
        assert all(later[key] for key in buckets), later
        assert not later["author"]  # changed at every tick
    (cut, *_) = sorted(checkpoint_snapshots(root))
    restored = drive(restore_local(root, cut, resolver(), engineering=FAST))
    assert reports(restored) == reports(result)
    derived = drive(
        derive_local(
            root, cut, tmp_path / "derived", "derived", resolver(), engineering=FAST
        )
    )
    assert reports(derived) == reports(result)[1:]
