"""Objects inside message values, end to end with real hosts (S5 5.7.2, S7 7.4).

A source emits documents with two image objects inside them (and a map in a `portable`
member that only looks like a reference); a sink holds them with `wake_on` across a
checkpoint, fails once and is caught up. Every path that moves or keeps objects is
checked: the commit records and the framework state list the objects, catch-up, restore
and derive (from the store and from a checkpoint file) deliver them again, an archive
carries them and verifies, and garbage collection keeps them while deleting what nothing
owns.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Coroutine
from fractions import Fraction
from pathlib import Path
from typing import Any, cast

import pytest

from awere import runs as runs
from awere.attempt.checkpoints import Checkpoint
from awere.attempt.records import CATCH_UP, CHECKPOINT_PUBLISHED, COMMIT, EVIDENCE
from awere.attempt.store import RunStore, cited_object_from
from awere.attempt.values import AttemptEngineering
from awere.base.experiment_layout import STORE
from awere.base.refusal import Refused
from awere.evidence import open_evidence
from awere.export.checkpoint_file import CHECKPOINT_FILE_VERSION, create_checkpoint_file
from awere.export.construction import create_run_export
from awere.export.run_export import RUN_EXPORT_VERSION
from awere.localrun.component_pool import PackageResolver
from awere.localrun.run import (
    LocalRun,
    RunResult,
    derive_from_file,
    derive_local,
    restore_local,
    run_local,
)
from awere.schedule.model import object_references
from awere.storage.retention import stored_objects
from tests.support.run_summary import trajectory_summary
from tests.support.sdk_examples import resolver as sdk_resolver

pytestmark = pytest.mark.integration

FAST = AttemptEngineering(backoff_base=0.0)
TIMEOUT = 180
LOOKALIKE = "sha256:" + "9" * 64
"""The digest of the reference-shaped map in the `portable` note: never an object."""


def resolver() -> PackageResolver:
    return sdk_resolver()


def spec(*, marker: Path | None = None) -> dict[str, Any]:
    sink: dict[str, Any] = {"at": 2, "marker": str(marker)} if marker else {}
    return {
        "format": "awere.run-spec",
        "version": 1,
        "components": {
            "source": {"path": "doc_source"},
            "sink": {"path": "doc_sink"},
        },
        "instances": {
            "source": {
                "component": "source",
                "config": {},
                "launch": {"launcher": "local"},
            },
            "sink": {
                "component": "sink",
                "config": sink,
                "launch": {"launcher": "local"},
            },
        },
        "connections": [{"from": "source.doc", "to": "sink.doc"}],
        "options": {
            "isolation": "debug",
            "end": {"logical_end": "5"},
            "checkpoints": ["5/2"],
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


def journal(root: Path) -> list[Any]:
    with RunStore(root / STORE, read_only=True) as store:
        return [
            record
            for attempt_id, _ in store.attempts()
            for _, record in store.read(attempt_id)
        ]


def image_digests(result: RunResult) -> set[str]:
    """The digests of the objects the source's documents hold."""
    return {
        item.digest
        for output in result.trajectory.outputs
        if output.sender == "source"
        for item in object_references(output.value, output.object_pointers)
    }


def stored(root: Path, digests: set[str]) -> set[str]:
    """The digests of `digests` that the run's store holds."""
    with RunStore(root / STORE, read_only=True) as store:
        return digests & {f"sha256:{hex_}" for hex_, _ in stored_objects(store.storage)}


def seen(result: RunResult) -> list[object]:
    return [o.value for o in result.trajectory.outputs if o.sender == "sink"]


@pytest.fixture(scope="module")
def reference(tmp_path_factory: pytest.TempPathFactory) -> RunResult:
    return run(spec(), tmp_path_factory.mktemp("reference") / "run")


@pytest.fixture(scope="module")
def caught_up(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, RunResult]:
    base = tmp_path_factory.mktemp("caught-up")
    root = base / "run"
    return root, run(spec(marker=base / "marker"), root)


def test_outputs_list_the_objects_inside_their_values(reference: RunResult) -> None:
    sent = [o for o in reference.trajectory.outputs if o.sender == "source"]
    assert sent
    for output in sent:
        value = cast(dict[str, Any], output.value)
        assert output.object_pointers == ("/gallery/a~1b", "/image")
        assert [
            item.to_json() for item in object_references(value, output.object_pointers)
        ] == [
            value["gallery"]["a/b"],
            value["image"],
        ]
        assert value["note"]["looks"]["digest"] == LOOKALIKE
    # The sink saw the image's bytes at the listed place.
    assert seen(reference) == [
        {"turn": 3000, "action": n} for n in range(1, len(seen(reference)) + 1)
    ]


def test_commits_and_the_checkpoint_state_record_the_objects(
    caught_up: tuple[Path, RunResult],
) -> None:
    root, result = caught_up
    records = journal(root)
    commits = [
        r
        for r in records
        if r.record_type == COMMIT and r.payload["instance"] == "source"
    ]
    listed = {
        item.digest
        for commit in commits
        for output in commit.payload["result"]["outputs"]
        for item in object_references(
            output["value"], output.get("object_pointers", [])
        )
    }
    assert listed == image_digests(result)
    assert stored(root, listed) == listed
    assert stored(root, {LOOKALIKE}) == set()
    # The checkpoint at 2.5 s cuts while the sink holds the document of 2.1 s.
    (published,) = [r for r in records if r.record_type == CHECKPOINT_PUBLISHED]
    with RunStore(root / STORE, read_only=True) as store:
        checkpoint = Checkpoint.from_document(
            store.get_json(cited_object_from(published.payload["checkpoint"]))
        )
        state = cast(dict[str, Any], store.get_json(checkpoint.framework_state))
    assert state["format"] == "awere.framework-state"
    held = state["components"]["sink"]["held"]
    assert [item["value"]["caption"] for item in held] == ["doc 2"]
    assert held[0]["object_pointers"] == ["/gallery/a~1b", "/image"]
    # The sink's evidence holds the image object.
    evidence = [r for r in records if r.record_type == EVIDENCE]
    assert evidence and all(
        r.payload["object_pointers"] == ["/image"] for r in evidence
    )


def test_a_catch_up_delivers_the_held_objects_again(
    caught_up: tuple[Path, RunResult], reference: RunResult
) -> None:
    root, result = caught_up
    phases = [r.payload["phase"] for r in journal(root) if r.record_type == CATCH_UP]
    assert phases == ["started", "finished"]
    assert result.state == "succeeded"
    assert seen(result) == seen(reference)
    assert trajectory_summary(result.trajectory) == trajectory_summary(
        reference.trajectory
    )


def test_restore_and_derive_deliver_the_objects_of_the_checkpoint_state(
    caught_up: tuple[Path, RunResult], reference: RunResult, tmp_path: Path
) -> None:
    root, _ = caught_up
    # After the cut at 2.5 s the sink reports the held document of 2.1 s and the
    # later ones: their images come from the store (restore, derive) or the file.
    # A restored run continues the run's trajectory; a derived run starts at the cut.
    after_cut = seen(reference)[1:]
    restored = drive(restore_local(root, "cp-1-1", resolver(), engineering=FAST))
    assert seen(restored) == seen(reference)
    derived = drive(
        derive_local(
            root,
            "cp-1-1",
            tmp_path / "derived",
            "derived",
            resolver(),
            engineering=FAST,
        )
    )
    assert seen(derived) == after_cut
    # A checkpoint file carries the objects its framework state owns: a derive in a
    # fresh directory delivers the held document with its images.
    file = tmp_path / "cp.awere-ckpt"
    create_checkpoint_file(root / STORE, "cp-1-1", file)
    from_file = drive(
        derive_from_file(
            file, tmp_path / "from-file", "from-file", resolver(), engineering=FAST
        )
    )
    assert seen(from_file) == after_cut


def test_an_archive_carries_the_objects_and_verifies(
    caught_up: tuple[Path, RunResult], tmp_path: Path
) -> None:
    root, result = caught_up
    archive = tmp_path / "run.awere-run"
    create_run_export(root / STORE, archive)
    with open_evidence(archive) as evidence:
        embedded = {reference.digest for reference in evidence.objects()}
    assert image_digests(result) <= embedded
    assert LOOKALIKE not in embedded


def test_garbage_collection_keeps_the_owned_objects(
    caught_up: tuple[Path, RunResult], tmp_path: Path
) -> None:
    root, result = caught_up
    with RunStore(root / STORE) as store:
        stray = store.storage.objects.put(b"owned by nothing", media_type="image/png")
    report = runs.gc(root, confirm=True)
    assert report.deleted and report.objects >= 1
    digests = image_digests(result)
    assert stored(root, digests) == digests
    assert stored(root, {cast(str, stray.digest)}) == set()
    assert json.loads(json.dumps(seen(result)))


# Unsupported format versions -------------------------------------------------------


@pytest.fixture(scope="module")
def unsupported_versions(
    tmp_path_factory: pytest.TempPathFactory,
) -> tuple[Path, Path, Path]:
    """Current data whose store and container headers declare another version."""
    import sqlite3
    import zipfile

    from awere.base.canonical import canonical_bytes

    base = tmp_path_factory.mktemp("unsupported-versions")
    root = base / "run"
    root.mkdir()
    with RunStore(root / STORE):
        pass
    export = base / "run.awere-run"
    file = base / "cp.awere-ckpt"
    vectors = Path(__file__).parents[2] / "spec/vectors/exports"
    for path, source, member in (
        (export, "run-export-1.awere-run", "run-export.json"),
        (file, "checkpoint-file-1.awere-ckpt", "checkpoint-file.json"),
    ):
        with zipfile.ZipFile(vectors / source) as container:
            contents = [(info, container.read(info)) for info in container.infolist()]
        with zipfile.ZipFile(path, "w") as container:
            for info, data in contents:
                if info.filename == member:
                    value = json.loads(data)
                    value["version"] += 1
                    data = canonical_bytes(value)
                container.writestr(info, data)
    with sqlite3.connect(root / STORE / "metadata.sqlite") as database:
        database.execute("UPDATE store_layout SET version = version + 1")
    return root, export, file


@pytest.mark.parametrize("what", ["run_directory", "run_export", "checkpoint_file"])
def test_unsupported_versions_data_is_refused_by_version(
    unsupported_versions: tuple[Path, Path, Path], what: str
) -> None:
    root, archive, file = unsupported_versions
    path = {"run_directory": root, "run_export": archive, "checkpoint_file": file}[what]
    with pytest.raises(Refused) as refused:
        runs.inspect(path)
    (refusal,) = refused.value.refusals
    assert refusal.code == "version_unsupported"
    current = {
        "run_directory": 1,
        "run_export": RUN_EXPORT_VERSION,
        "checkpoint_file": CHECKPOINT_FILE_VERSION,
    }[what]
    assert (
        f"this release reads version {current}." in refusal.why
        and "read the data with the release that wrote it" in refusal.fix
    )


def test_unsupported_versions_stores_are_refused_by_gc_restore_and_derive(
    unsupported_versions: tuple[Path, Path, Path], tmp_path: Path
) -> None:
    root, archive, file = unsupported_versions
    pool = tmp_path / "components"
    attempts = {
        "gc": lambda: runs.gc(root, confirm=True),
        "restore": lambda: asyncio.run(
            runs.restore(root, checkpoint="cp-1-1", pool=pool)
        ),
        "derive from the store": lambda: asyncio.run(
            runs.derive(root, tmp_path / "a", checkpoint="cp-1-1", pool=pool)
        ),
        "derive from the archive": lambda: asyncio.run(
            runs.derive(archive, tmp_path / "b", checkpoint="cp-1-1", pool=pool)
        ),
        "derive from the file": lambda: asyncio.run(
            runs.derive(file, tmp_path / "c", pool=pool)
        ),
        "export": lambda: runs.export(root, tmp_path / "again.awere-run"),
    }
    for what, attempt in attempts.items():
        with pytest.raises(Refused) as refused:
            attempt()
        assert [r.code for r in refused.value.refusals] == ["version_unsupported"], what


# Change values are checked against the receiving port's schema (S10 10.8 item 5) -------------


def test_derive_change_values_are_validated_against_the_port_schema(
    caught_up: tuple[Path, RunResult], tmp_path: Path
) -> None:
    from awere.attempt.changes import Inject, ReplacePending

    root, _ = caught_up
    with RunStore(root / STORE, read_only=True) as store:
        (published,) = [
            r for r in journal(root) if r.record_type == CHECKPOINT_PUBLISHED
        ]
        checkpoint = Checkpoint.from_document(
            store.get_json(cited_object_from(published.payload["checkpoint"]))
        )
        state = cast(dict[str, Any], store.get_json(checkpoint.framework_state))
    (held,) = state["components"]["sink"]["held"]
    image = held["value"]["image"]
    cases = {
        "/caption": Inject("sink", "doc", {"caption": 5}, at=Fraction(3)),
        "/gallery/a~1b/size": ReplacePending(
            held["id"],
            value={"caption": "c", "gallery": {"a/b": {**image, "size": "3"}}},
            replace_value=True,
        ),
        # A reference where the schema declares an object: a change carries plain
        # data, so it would name no object of the run.
        "/image": ReplacePending(
            held["id"], value={"caption": "c", "image": image}, replace_value=True
        ),
    }
    for index, (pointer, change) in enumerate(cases.items()):
        with pytest.raises(Refused) as refused:
            drive(
                derive_local(
                    root,
                    "cp-1-1",
                    tmp_path / f"refused-{index}",
                    "derived",
                    resolver(),
                    changes=[change],
                    engineering=FAST,
                )
            )
        (refusal,) = refused.value.refusals
        assert refusal.code == "change_value_invalid"
        assert refusal.refusal_class.value == "validity"
        assert refusal.pointer == pointer
    # A conforming value is taken with its schema's defaults applied.
    derived = drive(
        derive_local(
            root,
            "cp-1-1",
            tmp_path / "accepted",
            "derived",
            resolver(),
            changes=[
                ReplacePending(held["id"], value={"caption": "new"}, replace_value=True)
            ],
            engineering=FAST,
        )
    )
    assert derived.state == "succeeded"
    delivered = [
        i.value
        for b in derived.trajectory.batches
        for i in b.inputs
        if i.id == held["id"]
    ]
    assert delivered == [{"caption": "new", "gallery": {}}]
