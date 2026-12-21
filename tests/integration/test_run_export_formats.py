"""Run archives and checkpoint files carry the closure for each role (S7 7.4).

The fixtures run SDK hosts with scheduled checkpoints, a retried failure,
objects and evidence. Archives carry their checkpoint records in the journal.
"""

from __future__ import annotations

import json
import warnings
import zipfile
from pathlib import Path
from typing import Any, cast

import pytest

from awere.attempt.checkpoints import checkpoint_closure
from awere.attempt.preparation import list_checkpoints
from awere.attempt.snapshots import BinaryEntry, load_snapshot
from awere.attempt.store import RunStore
from awere.base.canonical import canonical_bytes, require_canonical_json
from awere.base.experiment_layout import STORE
from awere.evidence import EvidenceError, EvidenceKind, open_evidence
from awere.export.checkpoint_file import (
    CHECKPOINT_FILE_FORMAT,
    create_checkpoint_file,
    open_checkpoint_file,
)
from awere.export.construction import create_run_export
from awere.export.identify import export_format
from awere.export.protection import ExportProtection
from awere.export.run_export import RUN_EXPORT_FORMAT, RunExportError
from awere.export.verification import inspect_run_export
from awere.storage import LocalStorage
from awere.values.recording import WeakerSettingWarning
from awere.values.storage import JournalStreamId
from tests.support.export_manifest import read_content
from tests.support.run_fixture import (
    MARKER,
    Fixture,
    derive_run,
    journal_documents,
    members_of,
    paged_run,
    real_run,
    rewrite_content,
    write_members,
)

pytestmark = pytest.mark.integration

ANNOTATION = "org.example-lab/condition"
ARM = "arm-b é"


@pytest.fixture(scope="module")
def base(tmp_path_factory: pytest.TempPathFactory) -> Fixture:
    root = tmp_path_factory.mktemp("base")
    return real_run(root, "source", annotations={ANNOTATION: ARM})


@pytest.fixture(scope="module")
def archive(base: Fixture) -> Path:
    path = base.root / "base.awere-run"
    create_run_export(base.store, path)
    return path


def test_quoted_references_in_evidence_stay_exact_data(
    base: Fixture, archive: Path
) -> None:
    """The closure is collected by role; quoted references never break an export.

    The noter component's evidence record quotes an external citation and the
    citation of an object that no store holds, as plain data."""
    content = read_content(archive)
    roles = {value["digest"]: value["roles"] for value in content["objects"]}
    missing = "sha256:" + "a" * 64
    assert missing not in roles
    assert set().union(*map(set, roles.values())) == {
        "checkpoint",
        "component_snapshot",
        "evidence",
        "lock",
        "message",
    }
    assert content["external_objects"] == []
    report = inspect_run_export(archive)
    assert report.counts["external_objects"] == 0
    assert "embedded-external-objects" not in cast(
        tuple[str, ...], report.completeness["absent_or_external"]
    )
    # The journal keeps every record byte-exactly as recorded.
    with LocalStorage(base.store, read_only=True) as storage:
        (stream,) = storage.journal.list_streams()
        stored = storage.journal.read(stream.stream_id)
    with open_evidence(archive) as evidence:
        archived = journal_documents(evidence)
        quoted: list[Any] = [
            evidence.read_cited_document(
                _cited_object(value["payload"]["record"]), max_bytes=1 << 20
            )
            for value in archived
            if value["record_type"] == "run.evidence"
        ]
    assert [canonical_bytes(value["payload"]) for value in archived] == [
        canonical_bytes(record.payload) for record in stored
    ]
    assert [value["payload_digest"] for value in archived] == [
        record.payload_digest.value for record in stored
    ]
    cited = [value for value in quoted if "cites" in value]
    assert cited and all(
        value["cites"]["locator"] == "https://evidence.invalid/cited"
        and value["also"][0]["locator"] == missing
        for value in cited
    )

    # An embedded object whose role field is not the one that owns it is refused.
    def other_role(value: dict[str, Any]) -> None:
        first = next(item for item in value["objects"] if item["roles"] == ["lock"])
        first["roles"] = ["evidence"]

    forged = rewrite_content(archive, base.root / "forged-role.awere-run", other_role)
    with pytest.raises(RunExportError, match="owned by role"):
        inspect_run_export(forged)


def test_the_dead_0_4_stream_fields_are_refused(base: Fixture, archive: Path) -> None:
    """Version 6 has no stream kind; an archive that carries one is refused."""

    def experiment(value: dict[str, Any]) -> None:
        value["run"]["journal_streams"][0]["stream_kind"] = "experiment"

    forged = rewrite_content(archive, base.root / "experiment.awere-run", experiment)
    with pytest.raises(RunExportError):
        inspect_run_export(forged)
    with pytest.raises(EvidenceError):
        with open_evidence(forged):
            pass


def _cited_object(document: Any) -> Any:
    from awere.storage.core.codec import parse_cited_object

    return parse_cited_object(dict(document.items()))


def test_every_checkpoint_closure_travels_and_selection_is_journal_owned(
    tmp_path: Path,
) -> None:
    """An archive carries every checkpoint: the journal's `run.checkpoint_published`
    records own them, so exporting more or less of them is not an option; every
    closure is carried by role."""
    mixed = real_run(tmp_path / "mixed", "mixed")
    paged = paged_run(tmp_path / "paged", "paged")
    held: dict[str, Any] = {}
    for fixture in (mixed, paged):
        path = tmp_path / f"{fixture.run_id}.awere-run"
        report = create_run_export(fixture.store, path)
        content = read_content(path)
        assert content["run"]["run_id"] == fixture.run_id and "runs" not in content
        assert set(content["run"]) == {
            "run_id",
            "lock_digest",
            "origin",
            "entries",
            "journal_streams",
            "run_locks",
        }
        assert "checkpoints" not in report.counts
        held_here = {value["digest"]: value["roles"] for value in content["objects"]}
        held.update(held_here)
        with RunStore(fixture.store, read_only=True) as store:
            listed = list_checkpoints(store)
            assert len(listed) >= 2
            for item in listed:
                closure = checkpoint_closure(store.storage.objects, item.published)
                assert {ref.digest for ref in closure} <= set(held_here)
                assert "checkpoint" in held_here[item.published.content_digest]
    snapshots = [d for d, roles in held_here.items() if "component_snapshot" in roles]
    assert snapshots
    # There is no selection of checkpoints to export.
    with pytest.raises(TypeError, match="checkpoints"):
        create_run_export(
            mixed.store,
            tmp_path / "starting.awere-run",
            checkpoints="starting",  # ty: ignore[unknown-argument]
        )

    # A checkpoint listing beside the journal (the 0.4 form) is refused, and so is
    # a closure that lacks the objects of a published checkpoint.
    def invent(value: dict[str, Any]) -> None:
        value["run"]["checkpoints"] = [
            {"checkpoint_id": "invented", "included": True, "starting": True}
        ]

    with pytest.raises(RunExportError, match="run fields"):
        inspect_run_export(
            rewrite_content(path, tmp_path / "invented.awere-run", invent)
        )

    def drop_snapshot(value: dict[str, Any]) -> None:
        value["objects"] = [
            item for item in value["objects"] if item["digest"] != snapshots[0]
        ]

    with pytest.raises(RunExportError):
        inspect_run_export(
            rewrite_content(path, tmp_path / "dropped.awere-run", drop_snapshot)
        )


def test_binary_entries_travel_with_their_checkpoints(tmp_path: Path) -> None:
    """A snapshot's binary entries travel with every checkpoint: the archive holds
    each entry's object."""
    paged = paged_run(tmp_path / "paged", "paged")
    path = tmp_path / "paged.awere-run"
    create_run_export(paged.store, path)
    with open_evidence(path) as evidence:
        held = {value.digest: value for value in evidence.objects()}
        for reference in held.values():
            evidence.read_object(reference, max_bytes=1 << 20)
    with RunStore(paged.store, read_only=True) as store:
        digests = {
            ref.digest
            for item in list_checkpoints(store)
            for ref in checkpoint_closure(store.storage.objects, item.published)
        }
        weights = []
        for item in list_checkpoints(store):
            capture = item.published.checkpoint.components["c0"]
            assert capture.snapshot is not None
            entries = load_snapshot(store.storage.objects, capture.snapshot)
            assert set(entries) == {"state", "weights", "note"}, set(entries)
            weight = entries["weights"]
            assert isinstance(weight, BinaryEntry)
            weights.append(weight)
            note = entries["note"]
            assert isinstance(note, BinaryEntry)
            assert (
                store.storage.objects.get(
                    _object_ref(note.digest, note.size, note.media_type)
                )
                == b"the byte entry"
            )
    assert digests <= set(held)
    # The weights change at every capture: each one is a distinct object of the
    # archive, with the size the entry names.
    assert len({weight.digest for weight in weights}) == len(weights)
    assert all(
        weight.digest in held and held[weight.digest].size == weight.size
        for weight in weights
    )


def _object_ref(digest: str, size: int, media_type: str) -> Any:
    from awere.attempt.snapshots import entry_cited_object

    return entry_cited_object(digest, size, media_type)


def test_a_run_export_holds_one_complete_run_and_a_derived_runs_provenance(
    base: Fixture, archive: Path, tmp_path: Path
) -> None:
    first_bytes = archive.read_bytes()
    first_stamp = archive.stat().st_mtime_ns
    first_report = inspect_run_export(archive)
    # A derived run starts from a checkpoint file of the source store.
    cp_file = tmp_path / "mid.checkpoint"
    create_checkpoint_file(base.store, "cp-1-1", cp_file)
    derived = derive_run(cp_file, tmp_path / "derived", "derived")
    assert archive.read_bytes() == first_bytes
    assert archive.stat().st_mtime_ns == first_stamp

    source_path = tmp_path / "source.awere-run"
    derived_path = tmp_path / "derived.awere-run"
    source_report = create_run_export(base.store, source_path)
    report = create_run_export(derived.store, derived_path)
    assert "runs" not in report.counts and "runs" not in source_report.counts
    source_run = read_content(source_path)["run"]
    derived_run = read_content(derived_path)["run"]
    assert (source_run["run_id"], derived_run["run_id"]) == ("source", "derived")
    assert source_run["origin"] is None
    origin = derived_run["origin"]
    assert origin["format"] == "awere.origin" and origin["version"] == 1
    assert "randomness" not in origin
    assert origin["source_run_id"] == "source"
    # The derived run starts from a checkpoint of its own, named `start`.
    assert origin["start_checkpoint"]["name"] == "start"
    assert origin["source_checkpoint"] != origin["start_checkpoint"]["content_digest"]
    with RunStore(base.store, read_only=True) as store:
        start = next(
            i
            for i in list_checkpoints(store)
            if i.published.checkpoint.name == "cp-1-1"
        )
    assert origin["source_checkpoint"] == start.published.content_digest
    assert origin["source_lock_digest"] == start.published.checkpoint.lock_digest
    # The derived run's own checkpoints are its journal's, not the source's.
    with open_evidence(derived_path) as evidence:
        assert evidence.run_id == "derived"
        journal = tuple(evidence.records(kind=EvidenceKind.JOURNAL_RECORD))
        assert journal and all(
            value.reference.stream_id == "journal:derived:attempt-1"
            for value in journal
        )
        assert first_report.content_root != evidence.content_root
    # The members of the one run live under the prefix `run/`.
    names = set(members_of(derived_path))
    assert {name.split("/")[0] for name in names} == {
        "run",
        "objects",
        "manifest",
        "schemas",  # the schemas its lock names (S7A 7A.2)
        "run-export.json",
    }
    with pytest.raises(TypeError, match="pathlib.Path store"):
        create_run_export(
            (base.store, derived.store),  # ty: ignore[invalid-argument-type]
            tmp_path / "two.awere-run",
        )
    with LocalStorage(tmp_path / "bare") as storage:
        from awere.values.common import FrozenMap

        storage.journal.append(
            JournalStreamId("journal:bare"),
            "event",
            FrozenMap({"value": 1}),
        )
    with pytest.raises(RunExportError, match="exactly one run record"):
        create_run_export(tmp_path / "bare", tmp_path / "bare.awere-run")


def test_checkpoint_file_is_a_distinct_format_with_the_same_digest(
    base: Fixture, tmp_path: Path
) -> None:
    from_store = tmp_path / "mid.checkpoint"
    archive_path = tmp_path / "all.awere-run"
    create_run_export(base.store, archive_path)
    mounted = create_checkpoint_file(base.store, "cp-1-1", from_store)
    assert export_format(from_store) == CHECKPOINT_FILE_FORMAT
    assert export_format(archive_path) == RUN_EXPORT_FORMAT
    with pytest.raises(RunExportError, match="format is unsupported"):
        inspect_run_export(from_store)
    with RunStore(base.store, read_only=True) as store:
        listed = {i.published.checkpoint.name: i for i in list_checkpoints(store)}
    published = listed["cp-1-1"].published
    # It keeps the content digest, the lock and the origin of the run.
    with open_checkpoint_file(from_store) as opened:
        assert opened.content_digest == mounted.content_digest
        assert opened.content_digest == published.content_digest
        assert opened.name == "cp-1-1"
        assert opened.lock_digest == published.checkpoint.lock_digest
        assert opened.origin is None and opened.source_export_root is None
        with RunStore(base.store, read_only=True) as store:
            assert {
                r.digest for r in checkpoint_closure(opened.objects, published)
            } == {
                r.digest for r in checkpoint_closure(store.storage.objects, published)
            }
    # It claims no history: one checkpoint, its lock, its objects and the schemas its
    # lock names (S7 7.4.5 item 4) only.
    with zipfile.ZipFile(from_store) as opened_zip:
        names = opened_zip.namelist()
    assert names[0] == "checkpoint-file.json"
    root = json.loads(members_of(from_store)["checkpoint-file.json"])
    schemas = {entry["path"] for entry in root["content"]["schemas"]}
    assert all(
        name.startswith("objects/sha256-") or name in schemas for name in names[1:]
    )
    assert schemas <= set(names) and all(n.startswith("schemas/") for n in schemas)
    assert root["format"] == "awere.checkpoint-file"
    assert set(root["content"]) == {
        "checkpoint",
        "lock",
        "origin",
        "source_export_root",
        "protect_data",
        "protection",
        "tags",
        "objects",
        "external_objects",
        "schemas",
        "substitution_checks",
    }
    # The same checkpoint selected by its content digest is the same file.
    by_digest = create_checkpoint_file(
        base.store, published.content_digest, tmp_path / "digest.checkpoint"
    )
    assert by_digest.content_root == mounted.content_root
    with pytest.raises(RunExportError, match="no 1.0 checkpoint"):
        create_checkpoint_file(base.store, "absent", tmp_path / "absent.checkpoint")
    with pytest.raises(RunExportError, match="already exists"):
        create_checkpoint_file(base.store, "cp-1-1", from_store)

    # A checkpoint taken in a derived run records the run's origin.
    derived = derive_run(from_store, tmp_path / "derived", "derived")
    with RunStore(derived.store, read_only=True) as store:
        own = [
            i
            for i in list_checkpoints(store)
            if i.published.checkpoint.kind == "scheduled"
        ]
    assert own
    taken = create_checkpoint_file(
        derived.store, own[0].published.checkpoint.name, tmp_path / "own.checkpoint"
    )
    assert taken.origin is not None
    assert taken.origin["source_checkpoint"] == published.content_digest

    # Tampering with an object or adding a member is refused.
    members = members_of(from_store)
    victim = next(name for name in members if name.startswith("objects/"))
    members[victim] = members[victim] + b"x"
    tampered = write_members(tmp_path / "tampered.checkpoint", members)
    with pytest.raises(RunExportError):
        with open_checkpoint_file(tampered):
            pass
    members = members_of(from_store)
    members["journal.jsonl"] = b"{}\n"
    extra = write_members(tmp_path / "extra.checkpoint", members)
    with pytest.raises(RunExportError, match="membership|member"):
        with open_checkpoint_file(extra):
            pass


def test_run_and_checkpoint_require_protection(
    tmp_path: Path,
) -> None:
    sensitive = real_run(
        tmp_path / "sensitive",
        "sensitive",
        protect_data=True,
    )
    plain = real_run(
        tmp_path / "plain",
        "plain",
    )
    with RunStore(sensitive.store, read_only=True) as store:
        assert store.run()[1]["protect_data"] is True
    unprotected_plain = tmp_path / "plain.awere-run"
    with warnings.catch_warnings():
        warnings.simplefilter("error", WeakerSettingWarning)
        create_run_export(plain.store, unprotected_plain)
    content = read_content(unprotected_plain)
    assert content["protect_data"] is False
    assert content["protection"] == {
        "encryption": None,
        "redaction": None,
        "public_hub_upload": "permitted",
    }
    assert content["tags"] == []

    # Data protection requires a key unless plaintext is explicitly accepted.
    with pytest.raises(RunExportError, match="requires an encrypted run export"):
        create_run_export(sensitive.store, tmp_path / "refused.awere-run")
    with pytest.raises(RunExportError, match="requires an encrypted checkpoint"):
        create_checkpoint_file(
            sensitive.store, "cp-1-1", tmp_path / "refused.checkpoint"
        )
    assert not (tmp_path / "refused.awere-run").exists()
    assert not (tmp_path / "refused.checkpoint").exists()
    unprotected = tmp_path / "unprotected.awere-run"
    with pytest.warns(WeakerSettingWarning, match="unprotected export"):
        create_run_export(
            sensitive.store,
            unprotected,
            protection=ExportProtection(accept_unprotected=True),
        )
    content = read_content(unprotected)
    assert content["protect_data"] is True
    assert content["tags"] == ["protected data, unprotected export"]
    assert content["protection"]["public_hub_upload"] == "refused"
    inspect_run_export(unprotected)
    public = tmp_path / "public.awere-run"
    with pytest.warns(WeakerSettingWarning, match="public-hub upload permitted"):
        create_run_export(
            sensitive.store,
            public,
            protection=ExportProtection(
                accept_unprotected=True, permit_public_hub=True
            ),
        )
    assert read_content(public)["protection"]["public_hub_upload"] == "permitted"
    unprotected_file = tmp_path / "sensitive.checkpoint"
    with pytest.warns(WeakerSettingWarning):
        create_checkpoint_file(
            sensitive.store,
            "cp-1-1",
            unprotected_file,
            protection=ExportProtection(accept_unprotected=True),
        )
    with open_checkpoint_file(unprotected_file) as opened:
        assert opened.protect_data is True
    root = json.loads(members_of(unprotected_file)["checkpoint-file.json"])["content"]
    assert root["tags"] == ["protected data, unprotected export"]
    # A derived run handles the same data and declares the same classes.
    derived = derive_run(unprotected_file, tmp_path / "derived", "derived")
    with RunStore(derived.store, read_only=True) as store:
        assert store.run()[1]["protect_data"] is True

    # Forged protection claims are refused.
    for name, change in (
        ("encrypted", lambda value: value["protection"].update(encryption={})),
        ("unlabelled", lambda value: value.update(tags=[])),
        (
            "public",
            lambda value: value["protection"].update(public_hub_upload="permitted"),
        ),
        ("forged-policy", lambda value: value.update(protect_data=False)),
    ):
        forged = rewrite_content(
            unprotected, tmp_path / f"forged-{name}.awere-run", change
        )
        with pytest.raises(RunExportError):
            inspect_run_export(forged)


def test_annotations_are_carried_byte_exactly_through_export_andderive_run(
    base: Fixture, archive: Path, tmp_path: Path
) -> None:
    assert base.result is not None
    lock_bytes = canonical_bytes(base.result.lock.to_document())
    assert ANNOTATION.encode() in lock_bytes and ARM.encode() in lock_bytes
    with open_evidence(archive) as evidence:
        locks = [
            reference
            for reference in evidence.objects()
            if "application/vnd.awere.lock+json" in reference.media_types
        ]
        assert locks
        assert {
            canonical_bytes(
                require_canonical_json(
                    evidence.read_object(value, max_bytes=16 * 1024 * 1024)
                )
            )
            for value in locks
        } == {lock_bytes}
    cp_file = tmp_path / "mid.checkpoint"
    create_checkpoint_file(base.store, "cp-1-1", cp_file)
    with open_checkpoint_file(cp_file) as mounted:
        assert mounted.objects.get(mounted.lock) == lock_bytes
    derived = derive_run(cp_file, tmp_path / "derived", "derived")
    assert derived.store == tmp_path / "derived" / STORE
    with RunStore(derived.store, read_only=True) as store:
        (_, attempt) = store.attempts()[0]
        from awere.attempt.store import cited_object_from

        assert (
            store.get_json(cited_object_from(attempt["lock"]))
            == base.result.lock.to_document()
        )
        assert (
            canonical_bytes(store.get_json(cited_object_from(attempt["lock"])))
            == lock_bytes
        )


def test_protected_evidence_reaches_the_archive_as_the_record_the_component_wrote(
    tmp_path: Path,
) -> None:
    """Protected evidence reaches the archive as the exact record the component wrote."""
    sensitive = real_run(tmp_path / "run", "private", protect_data=True)
    plain = tmp_path / "plain.awere-run"
    with pytest.warns(WeakerSettingWarning):
        create_run_export(
            sensitive.store, plain, protection=ExportProtection(accept_unprotected=True)
        )
    with open_evidence(plain) as evidence:
        observed = [
            value
            for value in journal_documents(evidence)
            if value["record_type"] == "run.evidence"
        ]
        assert observed and all(value["record_version"] == 1 for value in observed)
        assert all(
            set(value["payload"])
            == {"instance", "execution", "sequence", "tag", "record", "object_pointers"}
            for value in observed
        )
    assert any(MARKER.encode() in value for value in members_of(plain).values())


@pytest.mark.parametrize("kind", ["metadata", "journal_record", "payload"])
def test_run_export_refuses_nonconforming_evidence(tmp_path, kind):
    from awere.storage.repositories.history_index import chain_link, chain_start
    from awere.values.common import Sha256Digest
    from tests.support.export_manifest import load_root, store_root

    source = (
        Path(__file__).parents[2]
        / "spec/vectors/exports/run-export-turn-based-fresh.awere-run"
    )
    members = members_of(source)
    root = load_root(members)
    content = root["content"]["run"]
    entries = content["entries"]
    stream = content["journal_streams"][0]
    entry = next(
        row
        for row in entries
        if row["kind"] == ("journal_record" if kind == "payload" else kind)
    )
    if kind == "payload":
        journal = [json.loads(line) for line in members[entry["path"]].splitlines()]
        called = next(row for row in journal if row["record_type"] == "run.called")
        called["payload"]["extra"] = True
        called["payload_digest"] = Sha256Digest.from_bytes(
            canonical_bytes(called["payload"])
        ).value
        head = chain_start(stream["stream_id"]).value
        for row in journal:
            head = chain_link(
                head,
                row["stream_id"],
                row["sequence"],
                row["record_type"],
                row["record_version"],
                row["payload_digest"],
            ).value
        stream["journal_digest"] = head
        data = b"".join(canonical_bytes(row) + b"\n" for row in journal)
        members[entry["path"]] = data
        entry["digest"] = Sha256Digest.from_bytes(data).value
        entry["size"] = len(data)
    else:
        original = entry["path"]
        entry["path"] = "run/journals/000099.jsonl"
        members[entry["path"]] = members.pop(original)
        if kind == "journal_record":
            stream["path"] = entry["path"]
        entries.sort(key=lambda row: row["path"])
    store_root(members, root)
    archive = write_members(tmp_path / "invalid.awere-run", members)
    with pytest.raises(RunExportError, match="extra|path"):
        inspect_run_export(archive)
