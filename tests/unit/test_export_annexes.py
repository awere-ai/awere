"""Check S7A's fixture links and retained Entry example, and verify export bytes."""

from __future__ import annotations

import hashlib
import json
import re
import zipfile
from pathlib import Path
from typing import Any, cast

import pytest

from awere.base.canonical import canonical_bytes, parse_json_bytes
from awere.base.schema import ValidationError, validate
from awere.export.checkpoint_file import open_checkpoint_file
from awere.export.experiment_export import ExperimentExport, ExperimentExportError
from awere.export.run_export import RunExportError
from awere.export.verification import inspect_run_export
from awere.storage.repositories.history_index import chain_link, chain_start
from tests.support import export_fixtures
from tests.support.format_schemas import schema_of

SPEC = Path(__file__).resolve().parents[2] / "spec"
VECTORS = SPEC / "vectors" / "exports"
ANNEX = (SPEC / "S7A-export-formats.md").read_text(encoding="utf-8")
_FIXTURE = re.compile(
    r"<!-- fixture: (?P<kind>[a-z-]+) (?P<name>[a-z-]+) -->\n"
    r"```json\n(?P<body>.*?)\n```",
    re.S,
)
BLOCKS = {
    (m["kind"], m["name"]): json.loads(m["body"]) for m in _FIXTURE.finditer(ANNEX)
}
FILES = {
    "run": VECTORS / export_fixtures.NAMES["run"],
    "checkpoint": VECTORS / export_fixtures.NAMES["checkpoint"],
    "experiment": VECTORS / export_fixtures.NAMES["experiment"],
    "sealed": VECTORS / export_fixtures.NAMES["sealed"],
}
SCHEMAS = ("run-export", "checkpoint-file", "experiment-export", "sealed-export")


def digest(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def member(kind: str, name: str) -> bytes:
    with zipfile.ZipFile(FILES[kind]) as archive:
        return archive.read(name)


def document(kind: str, name: str) -> Any:
    return parse_json_bytes(member(kind, name))


def lines(kind: str, name: str) -> list[Any]:
    return [parse_json_bytes(line) for line in member(kind, name).splitlines()]


def test_the_annex_has_its_fixtures_and_the_vector_files_exist() -> None:
    links = set(re.findall(r"\]\((vectors/exports/[^)]+)\)", ANNEX))
    expected = {
        *FILES.values(),
        VECTORS / export_fixtures.NAMES["experiment_load"],
        VECTORS / "experiment-export-1.awere-exp",
    }
    assert expected <= {SPEC / link for link in links}
    for link in links:
        assert (SPEC / link).is_file(), link
    for name in SCHEMAS:
        path = f"schema/awere/schemas/{name}-1.0.json"
        assert f"]({path})" in ANNEX
        assert (SPEC / path).is_file()


def test_the_blocks_are_the_members_of_the_vector_files() -> None:
    entry = BLOCKS["export-row", "entry"]
    assert entry["path"] == "run/journals/000001.jsonl"
    assert entry in lines("run", "run/manifest/entries/000001.jsonl")


def test_every_member_json_is_in_the_canonical_encoding() -> None:
    for kind, names in (
        ("run", ["run-export.json"]),
        ("checkpoint", ["checkpoint-file.json"]),
        ("experiment", ["experiment-export.json"]),
        ("sealed", ["envelope.json"]),
    ):
        for name in names:
            data = member(kind, name)
            assert canonical_bytes(parse_json_bytes(data)) == data, name
    for name in ("run/metadata.jsonl", "run/journals/000001.jsonl"):
        for line in member("run", name).splitlines():
            assert canonical_bytes(parse_json_bytes(line)) == line
        assert member("run", name).endswith(b"\n")


def test_the_run_export_is_read_and_its_digests_recompute() -> None:
    report = inspect_run_export(FILES["run"])
    root = document("run", "run-export.json")
    assert report.content_root == root["content_root"]
    assert digest(canonical_bytes(root["content"])) == root["content_root"]
    content = root["content"]
    run = content["run"]
    validate(schema_of("run-export"), root)
    manifests = {
        "objects": (content["objects"], "EmbeddedObject"),
        "entries": (run["entries"], "Entry"),
        "journal_streams": (run["journal_streams"], "JournalStream"),
        "run_locks": (run["run_locks"], "RunLock"),
    }
    rows: dict[str, list[Any]] = {}
    for name, (manifest, row_type) in manifests.items():
        assert manifest["count"] == sum(s["count"] for s in manifest["segments"])
        rows[name] = []
        for segment in manifest["segments"]:
            data = member("run", segment["path"])
            assert digest(data) == segment["digest"] and len(data) == segment["size"]
            found = [parse_json_bytes(line) for line in data.splitlines()]
            assert len(found) == segment["count"]
            for row in found:
                validate(schema_of("run-export"), cast(Any, row), row_type)
            rows[name] += found
    # Entries: the digest and size of the stored bytes; in path order.
    paths = [row["path"] for row in rows["entries"]]
    assert paths == sorted(paths)
    for row in rows["entries"]:
        data = member("run", row["path"])
        assert (digest(data), len(data)) == (row["digest"], row["size"])
        assert len(data.splitlines()) == row["record_count"]
    # Objects: the bytes of each member, in digest order.
    assert [r["digest"] for r in rows["objects"]] == sorted(
        r["digest"] for r in rows["objects"]
    )
    for row in rows["objects"]:
        data = member("run", row["path"])
        assert digest(data) == row["digest"] and len(data) == row["size"]
        assert row["path"] == "objects/sha256-" + row["digest"].removeprefix("sha256:")
    assert content["counts"]["embedded_objects"] == len(rows["objects"])
    # The lock of the run is the object of the only run lock row.
    (lock,) = rows["run_locks"]
    assert lock["content_digest"] == run["lock_digest"] == lock["object"]["digest"]
    # Records: the payload digest, and the chain head of the stream.
    (stream,) = rows["journal_streams"]
    head = chain_start(stream["stream_id"]).value
    journal = lines("run", stream["path"])
    assert len(journal) == stream["record_count"]
    for expected, record in enumerate(journal, start=1):
        validate(schema_of("run-export"), record, "JournalLine")
        assert record["sequence"] == expected
        assert digest(canonical_bytes(record["payload"])) == record["payload_digest"]
        head = chain_link(
            head,
            record["stream_id"],
            record["sequence"],
            record["record_type"],
            record["record_version"],
            record["payload_digest"],
        ).value
    assert head == stream["journal_digest"]
    for record in lines("run", "run/metadata.jsonl"):
        validate(schema_of("run-export"), record, "MetadataLine")
        assert digest(canonical_bytes(record["payload"])) == record["payload_digest"]
    assert content["completeness"]["classification"] == "terminal_evidence"


def test_the_checkpoint_file_is_read_and_its_digests_recompute() -> None:
    root = document("checkpoint", "checkpoint-file.json")
    validate(schema_of("checkpoint-file"), root)
    assert digest(canonical_bytes(root["content"])) == root["content_root"]
    with open_checkpoint_file(FILES["checkpoint"]) as mounted:
        assert mounted.content_digest == root["content"]["checkpoint"]["content_digest"]
        assert mounted.name == root["content"]["checkpoint"]["name"]
    for row in root["content"]["objects"]:
        data = member("checkpoint", row["path"])
        assert (digest(data), len(data)) == (row["digest"], row["size"])
    # The closure of a checkpoint is a subset of the run export's objects.
    run_objects = {r["digest"] for r in lines("run", "manifest/objects/000001.jsonl")}
    assert {r["digest"] for r in root["content"]["objects"]} <= run_objects


def test_the_experiment_export_is_read_and_its_digests_recompute() -> None:
    root = document("experiment", "experiment-export.json")
    validate(schema_of("experiment-export", root["version"]), root)
    assert digest(canonical_bytes(root["content"])) == root["content_root"]
    with ExperimentExport(FILES["experiment"]) as opened:
        assert opened.verified.content_root == root["content_root"]
    content = root["content"]
    (run,) = content["runs"]
    data = member("experiment", run["path"])
    assert (digest(data), len(data)) == (run["digest"], run["size"])
    # The run member is a run export with the content root the entry names.
    inner = zipfile.ZipFile(FILES["experiment"]).open(run["path"])
    with inner, zipfile.ZipFile(inner) as archive:
        inner_root = cast(
            dict[str, Any], parse_json_bytes(archive.read("run-export.json"))
        )
        assert inner_root["content_root"] == run["content_root"]
    for key in ("schemas", "sources", "attachments"):
        for row in content[key]:
            data = member("experiment", row["path"])
            assert (digest(data), len(data)) == (row["digest"], row["size"])
    listed = {
        row["path"]
        for key in ("runs", "schemas", "sources", "attachments")
        for row in content[key]
    }
    with zipfile.ZipFile(FILES["experiment"]) as archive:
        assert set(archive.namelist()) == listed | {"experiment-export.json"}
        assert {i.compress_type for i in archive.infolist()} == {zipfile.ZIP_STORED}


@pytest.mark.parametrize(
    ("member_name", "change"),
    [
        ("producer", "other"),
        ("producer", ""),
        ("producer_version", ""),
        ("producer_version", 5),
    ],
)
def test_the_experiment_export_reader_refuses_what_the_schema_refuses_in_creation(
    tmp_path: Path, member_name: str, change: Any
) -> None:
    root = document("experiment", "experiment-export.json")
    root["creation"][member_name] = change
    with pytest.raises(ValidationError):
        validate(schema_of("experiment-export", root["version"]), root)
    broken = tmp_path / "broken.awere-exp"
    with (
        zipfile.ZipFile(FILES["experiment"]) as source,
        zipfile.ZipFile(broken, "w", zipfile.ZIP_STORED) as target,
    ):
        for info in source.infolist():
            data = source.read(info)
            if info.filename == "experiment-export.json":
                data = canonical_bytes(root)
            # Writing with the member's own ZipInfo keeps its regular-file attributes.
            target.writestr(info, data)
    with pytest.raises(ExperimentExportError, match=f"/creation/{member_name}"):
        ExperimentExport(broken).__enter__()


@pytest.mark.parametrize(
    ("member_name", "change"),
    [
        ("producer", "other"),
        ("producer", ""),
        ("producer_version", ""),
        ("producer_version", 5),
    ],
)
def test_the_checkpoint_file_reader_refuses_what_the_schema_refuses_in_creation(
    tmp_path: Path, member_name: str, change: Any
) -> None:
    root = document("checkpoint", "checkpoint-file.json")
    root["creation"][member_name] = change
    with pytest.raises(ValidationError):
        validate(schema_of("checkpoint-file"), root)
    broken = tmp_path / "broken.awere-ckpt"
    with (
        zipfile.ZipFile(FILES["checkpoint"]) as source,
        zipfile.ZipFile(broken, "w", zipfile.ZIP_STORED) as target,
    ):
        for info in source.infolist():
            data = source.read(info)
            if info.filename == "checkpoint-file.json":
                data = canonical_bytes(root)
            # Writing with the member's own ZipInfo keeps its regular-file attributes.
            target.writestr(info, data)
    with (
        pytest.raises(RunExportError, match="creation"),
        open_checkpoint_file(broken),
    ):
        pass


def test_the_sealed_export_needs_its_key_and_the_envelope_matches_the_root() -> None:
    envelope = document("sealed", "envelope.json")
    validate(schema_of("sealed-export"), envelope)
    with pytest.raises(RunExportError):
        inspect_run_export(FILES["sealed"])
    report = inspect_run_export(FILES["sealed"], key=export_fixtures.export_key())
    plain = document("run", "run-export.json")
    # The sealed root covers its protection document, so its content root differs.
    assert report.content_root != plain["content_root"]
    assert envelope["container"] == {"format": "awere.run-export", "version": 1}
    assert envelope["protection"]["encryption"]["suite"] == "aes-256-gcm+hkdf-sha256"
    with zipfile.ZipFile(FILES["sealed"]) as archive:
        names = archive.namelist()
    assert "envelope.json" in names and not any(
        name.startswith("objects/sha256-") for name in names
    )
    assert any(name.startswith("objects/hmac-sha256/") for name in names)


@pytest.mark.parametrize(
    ("schema", "kind", "name", "path", "change"),
    [
        ("run-export", "run", "run-export.json", ["version"], 4),
        ("run-export", "run", "run-export.json", ["content", "surprise"], 1),
        ("run-export", "run", "run-export.json", ["content", "tags"], ["x"]),
        ("run-export", "run", "run-export.json", ["creation", "producer"], "other"),
        (
            "checkpoint-file",
            "checkpoint",
            "checkpoint-file.json",
            ["content", "protection", "public_hub_upload"],
            "maybe",
        ),
        (
            "experiment-export",
            "experiment",
            "experiment-export.json",
            ["content", "runs", 0, "path"],
            "elsewhere/R.awere-run",
        ),
        ("sealed-export", "sealed", "envelope.json", ["format"], "awere.run-export"),
    ],
)
def test_the_schemas_refuse_what_the_readers_refuse(
    schema: str, kind: str, name: str, path: list[Any], change: Any
) -> None:
    broken = document(kind, name)
    target = broken
    for step in path[:-1]:
        target = target[step]
    target[path[-1]] = change
    with pytest.raises(ValidationError):
        validate(schema_of(schema), broken)


CORPUS_RUNS = {
    *export_fixtures.TURN_BASED.values(),
    "run-export-dynamic-digest.awere-run",
    "run-export-finalized-retry.awere-run",
    "run-export-interrupted-retry.awere-run",
}
"""Published run controls from the verifier corpus and run round trip."""


def test_the_fixtures_can_be_written_again_and_are_accepted(tmp_path: Path) -> None:
    out = tmp_path / "out"
    out.mkdir()
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    export_fixtures.write(out, scratch)
    assert sorted(
        p.name for p in out.iterdir() if not p.name.startswith(".")
    ) == sorted(
        p.name
        for p in VECTORS.iterdir()
        if p.is_file()
        and p.name not in CORPUS_RUNS
        and not p.name.startswith("experiment-export-1")
    )
    inspect_run_export(out / export_fixtures.NAMES["run"])
    with zipfile.ZipFile(out / export_fixtures.NAMES["run"]) as again:
        root = cast(dict[str, Any], parse_json_bytes(again.read("run-export.json")))
    assert root["format"] == "awere.run-export"
    snapshotless = export_fixtures.NAMES["snapshotless"]
    inspect_run_export(out / snapshotless)
    assert (out / snapshotless).read_bytes() == (VECTORS / snapshotless).read_bytes()


@pytest.mark.parametrize("name", sorted(CORPUS_RUNS))
def test_corpus_exports_have_scheduling_specs_from_their_locks(
    name: str,
) -> None:
    """The published run controls (S7A 7A.2, S7B 7B.8.1, 7B.9)."""
    from awere.attempt.specdoc import spec_document
    from awere.localrun.plan import scheduler_spec
    from awere.lock.lock import Lock

    path = VECTORS / name
    inspect_run_export(path)
    with zipfile.ZipFile(path) as archive:
        lines = [
            cast(dict[str, Any], parse_json_bytes(line))
            for line in archive.read("run/metadata.jsonl").splitlines()
        ]
        # Ordered by kind, then identity as text: the attempts, then the run.
        keys = [(line["kind"], line["identity"]) for line in lines]
        assert keys == sorted(keys) and keys[-1][0] == "run"
        run = next(line["payload"] for line in lines if line["kind"] == "run")
        assert "run_id" not in run  # the identity of the line is the run id
        for line in lines:
            if line["kind"] != "attempt":
                continue
            attempt = line["payload"]
            lock_object = "objects/" + attempt["lock"]["digest"].replace(":", "-")
            lock = Lock.from_document(
                cast(Any, parse_json_bytes(archive.read(lock_object)))
            )
            assert lock.version == 1
            assert spec_document(scheduler_spec(lock)) == attempt["spec"]
