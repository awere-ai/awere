"""The rows of run exports and checkpoint files that the writers order and the readers
check (S7A 7A.2–3), on a store written without hosts: a lock that names the schemas
`org.a` and `org.a0`, whose `id@version` order differs from their path order, and one
published checkpoint.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import zipfile
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

import awere.export.checkpoint_file as checkpoint_files
import awere.export.construction as construction
import awere.export.verification as verification
from awere.attempt.checkpoints import (
    ComponentCapture,
    make_checkpoint,
    published_record,
)
from awere.attempt.lockspec import scheduler_spec
from awere.attempt.records import ATTEMPT_STARTED, INITIALIZED, Record
from awere.attempt.specdoc import spec_document
from awere.attempt.store import RunStore, cited_object_document
from awere.base.canonical import canonical_bytes
from awere.base.digest import canonical_digest
from awere.base.experiment_layout import RUN_SCHEMAS
from awere.export.checkpoint_file import (
    create_checkpoint_file,
    create_checkpoint_file_from_export,
    open_checkpoint_file,
)
from awere.export.construction import create_run_export
from awere.export.experiment_export import (
    ExperimentExportError,
    ExportContent,
    write_experiment_export,
)
from awere.export.roles import OwnedObjects
from awere.export.run_export import RunExportError
from awere.export.verification import inspect_run_export
from awere.lock.planning import plan
from awere.lock.runspec import RunSpec
from awere.schedule.engine import Scheduler
from awere.values.common import Sha256Digest
from awere.version import __version__
from tests.support.lock_fixtures import (
    SPEC_SUPPORT,
    StubResolver,
    config_schema_document,
    instance,
    manifest,
    port,
    run_spec,
    schema_document,
)
from tests.support.run_fixture import members_of, rewrite_content, write_members

pytestmark = pytest.mark.integration

VERIFIER = Path(__file__).resolve().parents[2] / "packages" / "awere-verify"
PATHS = [
    "schemas/org.a/1.0.json",
    "schemas/org.a0/1.0.json",
    "schemas/test.config/1.0.json",
]
"""Path order; `id@version` order puts `org.a0@1.0` before `org.a@1.0`."""


@dataclass(frozen=True)
class Run:
    store: Path
    schemas: Path
    checkpoint: str


@pytest.fixture(scope="module")
def run(tmp_path_factory: pytest.TempPathFactory) -> Run:
    root = tmp_path_factory.mktemp("rows")
    documents = [config_schema_document()] + [
        schema_document(schema_id, "1.0") for schema_id in ("org.a", "org.a0")
    ]
    resolver = StubResolver()
    for document in documents:
        resolver.add_schema(document)
    resolver.add_component(
        "pkg/a",
        manifest(
            ports=[
                port("in", "in", schema="org.a", version="1.0"),
                port("out", "out", schema="org.a0", version="1.0"),
            ]
        ),
    )
    planned = plan(
        RunSpec.from_document(run_spec({"a": instance("a")})),
        resolver,
        support=SPEC_SUPPORT,
    )
    assert planned.ok and planned.lock is not None, planned.refusals
    lock = planned.lock
    lock_document = lock.to_document()
    lock_digest = canonical_digest(lock_document)
    schemas = root / RUN_SCHEMAS
    for document in documents:
        path = schemas / str(document["id"]) / f"{document['version']}.json"
        path.parent.mkdir(parents=True)
        path.write_bytes(canonical_bytes(document))
    sched = scheduler_spec(lock)
    store = root / "store"
    with RunStore(store) as runs:
        reference = runs.create_run("run-rows", lock_document)
        started = _started("run-rows:attempt-1", lock_digest)
        started.update(
            framework_digest=runs.run()[1]["framework_digest"],
            component_versions={
                "a": dict(
                    package_digest=lock.instances["a"].component.package_digest,
                    manifest=lock.instances["a"].component.manifest,
                )
            },
            durability=lock.durability,
            failure_preset=lock.failure_preset,
        )
        attempt = runs.new_attempt(
            {
                **{
                    k: started[k]
                    for k in (
                        "component_versions",
                        "engineering",
                        "sources",
                        "recording",
                        "views",
                        "durability",
                        "failure_preset",
                    )
                },
                "state": "interrupted",
                "change_set": [],
                "format": "awere.attempt",
                "version": 1,
                "attempt": "run-rows:attempt-1",
                "lock": cited_object_document(reference),
                "spec": spec_document(sched),
                "start": {"kind": "fresh"},
            }
        )
        published = make_checkpoint(
            runs.put_json,
            run_id="run-rows",
            attempt_id=attempt,
            name="cp-1-1",
            kind="on_demand",
            lock_digest=lock_digest,
            cut={
                "kind": "mixed",
                "time": None,
                "components": {
                    "a": {"status": "live", "tau": [0, 0], "busy_until": None}
                },
            },
            state=Scheduler(sched, {"a": []}).state(),
            full=True,
            components={"a": ComponentCapture("none")},
            recording={"messages": "full", "fidelity": {}},
            journal={"attempt": attempt, "sequence": 2},
        )
        runs.append(
            attempt,
            [
                Record(ATTEMPT_STARTED, started),
                Record(
                    INITIALIZED,
                    {
                        "timers": {"a": []},
                        "state_digest": published.checkpoint.state_digest,
                    },
                ),
                published_record(published),
            ],
        )
    return Run(store, schemas, "cp-1-1")


def _started(attempt: str, lock_digest: str) -> dict[str, object]:
    return {
        "run_id": "run-rows",
        "attempt": attempt,
        "lock_digest": lock_digest,
        "start": {"kind": "fresh"},
        "framework_version": __version__,
        "sources": {"a": "live"},
        "engineering": {"eager_advance": {"policy": "never"}, "workers": 1},
        "recording": {"messages": "full", "fidelity": {}},
        "containment": {
            "instances": {"a": {"level": "debug"}},
            "network": None,
            "backends": {},
            "probes": {},
            "resources": "none",
        },
        "acknowledged_effects": [],
        "substitution_checks": {},
        "views": "all",
    }


@pytest.fixture(scope="module")
def export(run: Run, tmp_path_factory: pytest.TempPathFactory) -> Path:
    path = tmp_path_factory.mktemp("export") / "run.awere-run"
    create_run_export(run.store, path, schemas=run.schemas)
    return path


@pytest.fixture(scope="module")
def checkpoint(run: Run, tmp_path_factory: pytest.TempPathFactory) -> Path:
    path = tmp_path_factory.mktemp("checkpoint") / "cp.awere-ckpt"
    create_checkpoint_file(run.store, run.checkpoint, path)
    return path


def _root(path: Path, name: str) -> dict[str, Any]:
    with zipfile.ZipFile(path) as archive:
        return json.loads(archive.read(name))


def _rewrite_checkpoint(
    source: Path, target: Path, change: Callable[[Any], None]
) -> Path:
    members = members_of(source)
    root = json.loads(members["checkpoint-file.json"])
    change(root["content"])
    root["content_root"] = Sha256Digest.from_bytes(
        canonical_bytes(root["content"])
    ).value
    members["checkpoint-file.json"] = canonical_bytes(root)
    return write_members(target, members)


def _key_order(content: dict[str, Any]) -> None:
    """Sort the schema rows by `id@version` to exercise the reader's ordering check."""
    content["schemas"].sort(
        key=lambda row: "@".join(
            row["path"].removeprefix("schemas/").removesuffix(".json").rsplit("/", 1)
        )
    )
    assert [row["path"] for row in content["schemas"]] != PATHS


@pytest.fixture
def opened(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[OwnedObjects]]:
    """Every `OwnedObjects` the export modules make; each must be closed at the end."""
    made: list[OwnedObjects] = []

    class Tracked(OwnedObjects):
        def __init__(self, *arguments: Any, **options: Any) -> None:
            super().__init__(*arguments, **options)
            made.append(self)

    for module in (checkpoint_files, construction, verification):
        monkeypatch.setattr(module, "OwnedObjects", Tracked)
    yield made
    assert made
    for owned in made:
        with pytest.raises(Exception, match="closed"):
            len(owned)


def test_schemas_are_written_in_path_order_and_the_verifier_reads_them(
    export: Path, checkpoint: Path
) -> None:
    """`org.a0` precedes `org.a` by `id@version`, and follows it by path."""
    assert [
        r["path"] for r in _root(export, "run-export.json")["content"]["schemas"]
    ] == PATHS
    inspect_run_export(export)
    found = subprocess.run(
        [sys.executable, "-m", "awere_verify", str(export), "--json"],
        capture_output=True,
        text=True,
        env={**os.environ, "PYTHONPATH": str(VERIFIER / "src")},
        timeout=120,
    )
    # The run is written without hosts, so only the container is the verifier's to
    # accept: the check of S7A, which held the schema rows.
    assert found.returncode in (0, 1), found.stderr
    checks = {c["id"]: c for c in json.loads(found.stdout)["checks"]}
    assert checks["container"]["status"] == "pass", checks["container"]
    content = _root(checkpoint, "checkpoint-file.json")["content"]
    assert [row["path"] for row in content["schemas"]] == PATHS
    with open_checkpoint_file(checkpoint) as mounted:
        assert mounted.protect_data is False


def test_schemas_in_id_order_are_refused(
    export: Path, checkpoint: Path, tmp_path: Path, opened: list[OwnedObjects]
) -> None:
    """The readers close their scratch database on failure."""
    archive = rewrite_content(export, tmp_path / "keys.awere-run", _key_order)
    with pytest.raises(RunExportError, match="not in order"):
        inspect_run_export(archive)
    file = _rewrite_checkpoint(checkpoint, tmp_path / "keys.checkpoint", _key_order)
    with (
        pytest.raises(RunExportError, match="not in order"),
        open_checkpoint_file(file),
    ):
        pass


def test_checkpoint_file_objects_must_be_in_digest_order(
    checkpoint: Path, tmp_path: Path
) -> None:
    """A checkpoint file refuses reversed and duplicate object rows."""
    assert len(_root(checkpoint, "checkpoint-file.json")["content"]["objects"]) > 1

    def reverse(content: dict[str, Any]) -> None:
        content["objects"].reverse()

    file = _rewrite_checkpoint(checkpoint, tmp_path / "reversed.checkpoint", reverse)
    with (
        pytest.raises(RunExportError, match="digest order"),
        open_checkpoint_file(file),
    ):
        pass

    def repeat(content: dict[str, Any]) -> None:
        content["objects"].insert(0, content["objects"][0])

    file = _rewrite_checkpoint(checkpoint, tmp_path / "repeated.checkpoint", repeat)
    with pytest.raises(RunExportError, match="duplicated"), open_checkpoint_file(file):
        pass


def test_a_written_checkpoint_file_returns_its_protection(
    run: Run, checkpoint: Path, tmp_path: Path
) -> None:
    """Check the rows returned by `open_checkpoint_file`."""
    mounted = create_checkpoint_file(
        run.store, run.checkpoint, tmp_path / "a.checkpoint"
    )
    assert mounted.protect_data is False
    with open_checkpoint_file(checkpoint) as source:
        again = create_checkpoint_file_from_export(
            source.objects,
            source.checkpoint,
            source.lock,
            source.origin,
            source.protect_data,
            None,
            tmp_path / "b.checkpoint",
            schemas={
                path.removeprefix("schemas/"): data
                for path, data in members_of(checkpoint).items()
                if path.startswith("schemas/")
            },
        )
    assert again.protect_data is False


def test_writers_close_their_scratch_database_on_failure(
    run: Run, checkpoint: Path, tmp_path: Path, opened: list[OwnedObjects]
) -> None:
    """A schema that the run directory lacks fails both writers."""
    empty = tmp_path / "no-schemas"
    empty.mkdir()
    with pytest.raises(RunExportError, match="org.a"):
        create_run_export(run.store, tmp_path / "x.awere-run", schemas=empty)
    with open_checkpoint_file(checkpoint) as source:
        with pytest.raises(RunExportError, match="org.a"):
            create_checkpoint_file_from_export(
                source.objects,
                source.checkpoint,
                source.lock,
                source.origin,
                source.protect_data,
                None,
                tmp_path / "d.checkpoint",
                schemas={},
            )


def test_an_output_directory_that_does_not_exist_is_the_export_s_error(
    run: Run, export: Path, checkpoint: Path, tmp_path: Path
) -> None:
    """The typed error of each writer, not `FileNotFoundError`."""
    missing = tmp_path / "missing"
    with pytest.raises(RunExportError, match="output directory"):
        create_run_export(run.store, missing / "x.awere-run", schemas=run.schemas)
    with pytest.raises(RunExportError, match="output directory"):
        create_checkpoint_file(run.store, run.checkpoint, missing / "x.checkpoint")
    with open_checkpoint_file(checkpoint) as source:
        with pytest.raises(RunExportError, match="output directory"):
            create_checkpoint_file_from_export(
                source.objects,
                source.checkpoint,
                source.lock,
                source.origin,
                source.protect_data,
                None,
                missing / "y.checkpoint",
                schemas={},
            )
    with pytest.raises(ExperimentExportError, match="output directory"):
        write_experiment_export(
            missing / "x.awere-exp",
            ExportContent(descriptor={"name": "x"}, runs=[], schemas=[]),
        )
