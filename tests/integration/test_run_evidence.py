"""The evidence reader over run exports: references and bounds.

The runs are real (SDK hosts); the reader sees `run.*` records and the evidence
objects they own.
"""

from __future__ import annotations

import os
import shutil
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

import pytest

import awere.evidence as evidence
from awere.attempt.records import EVIDENCE
from awere.attempt.store import cited_object_from
from awere.base.canonical import canonical_bytes
from awere.evidence import (
    EvidenceError,
    EvidenceKind,
    EvidenceObjectReference,
    EvidenceReader,
    EvidenceRecord,
    EvidenceReference,
    open_evidence,
)
from awere.export.construction import create_run_export
from awere.storage import LocalStorage
from awere.values.common import CitedObjectReference
from awere.values.storage import JournalStreamId
from tests.support.run_fixture import (
    Fixture,
    journal_documents,
    paged_run,
    real_run,
)

pytestmark = pytest.mark.integration

CEILING = 1 << 20


@pytest.fixture(scope="module")
def real(tmp_path_factory: pytest.TempPathFactory) -> Fixture:
    return real_run(tmp_path_factory.mktemp("evidence"), "run")


@pytest.fixture(scope="module")
def archive(real: Fixture) -> Path:
    path = real.root / "run.awere-run"
    create_run_export(real.store, path)
    return path


def _stream(fixture: Fixture) -> str:
    with LocalStorage(fixture.store, read_only=True) as storage:
        (summary,) = storage.journal.list_streams()
    return summary.stream_id.value


def _hydrated(fixture: Fixture, stream: str) -> Any:
    with LocalStorage(fixture.store, read_only=True) as storage:
        return storage.journal.read(JournalStreamId(stream))


def _cited(fixture: Fixture) -> list[CitedObjectReference]:
    """The evidence record objects that the run's journal cites."""
    with LocalStorage(fixture.store, read_only=True) as storage:
        return [
            cited_object_from(cast(Any, record.payload)["record"])
            for stream in storage.journal.list_streams()
            for record in storage.journal.read(stream.stream_id)
            if record.record_type == EVIDENCE
        ]


def _size(reference: CitedObjectReference) -> int:
    assert reference.size is not None
    return reference.size


# The facade --------------------------------------------------------------------------


def test_stable_evidence_surface_is_deliberately_small() -> None:
    assert evidence.__all__ == [
        "CitedObjectReference",
        "EvidenceError",
        "EvidenceKind",
        "EvidenceObjectReference",
        "EvidenceReader",
        "EvidenceRecord",
        "EvidenceReference",
        "JsonValue",
        "ObjectReader",
        "open_evidence",
    ]
    assert not hasattr(evidence, "ZipFile")
    assert not hasattr(evidence, "LocalStorage")
    with pytest.raises(EvidenceError, match="verified run export"):
        EvidenceRecord()


def test_verified_record_and_object_references_round_trip_and_resolve(
    real: Fixture, archive: Path
) -> None:
    report = create_run_export(real.store, archive.parent / "again.awere-run")
    with open_evidence(archive, expected_content_root=report.content_root) as owner:
        assert owner.content_root == report.content_root
        assert owner.run_id == "run"
        journal = tuple(owner.records(kind=EvidenceKind.JOURNAL_RECORD))
        assert len(journal) == cast(int, owner.counts["journal_records"]) > 10
        assert all(value.reference.stream_id == _stream(real) for value in journal)
        assert [value.reference.ordinal for value in journal] == list(
            range(1, len(journal) + 1)
        )
        types = {cast_document(value)["record_type"] for value in journal}
        assert {
            "run.attempt_started",
            "run.evidence",
            "run.checkpoint_published",
        } <= (types)
        reference = EvidenceReference.from_json_bytes(
            journal[1].reference.canonical_bytes()
        )
        assert owner.resolve(reference) == journal[1]
        with pytest.raises(EvidenceError, match="differs"):
            owner.resolve(replace(reference, record_digest="sha256:" + "0" * 64))
        metadata = tuple(owner.records(kind=EvidenceKind.METADATA))
        assert {cast_document(value)["kind"] for value in metadata} == {
            "run",
            "attempt",
        }

        objects = tuple(owner.objects())
        assert objects
        object_reference = EvidenceObjectReference.from_json_bytes(
            objects[0].canonical_bytes()
        )
        data = owner.read_object(object_reference, max_bytes=object_reference.size)
        assert len(data) == object_reference.size
        jsons = [v for v in objects if any(m.endswith("+json") for m in v.media_types)]
        assert jsons
        assert owner.read_object(jsons[0], max_bytes=jsons[0].size)


def cast_document(record: Any) -> Any:
    return record.document


def test_unpinned_wrong_pin_wrong_root_and_missing_evidence_fail_exactly(
    real: Fixture, archive: Path, tmp_path: Path
) -> None:
    other = paged_run(tmp_path / "other", "other")
    second = tmp_path / "other.awere-run"
    second_report = create_run_export(other.store, second)
    first_report = create_run_export(real.store, tmp_path / "first.awere-run")
    with EvidenceReader(archive) as first, EvidenceReader(second) as second_owner:
        record = next(first.records(kind=EvidenceKind.JOURNAL_RECORD))
        object_reference = next(first.objects())
        with pytest.raises(EvidenceError, match="another content root"):
            second_owner.resolve(record.reference)
        with pytest.raises(EvidenceError, match="another content root"):
            second_owner.read_object(object_reference, max_bytes=object_reference.size)
        with pytest.raises(EvidenceError, match="absent"):
            first.resolve(replace(record.reference, ordinal=99_999))
        with pytest.raises(EvidenceError, match="absent"):
            first.read_object(
                replace(object_reference, digest="sha256:" + "0" * 64),
                max_bytes=object_reference.size,
            )
    with pytest.raises(EvidenceError, match="expected root"):
        open_evidence(archive, expected_content_root=second_report.content_root)
    with EvidenceReader(
        archive, expected_content_root=first_report.content_root
    ) as pinned:
        assert pinned.content_root == first_report.content_root


def test_open_owner_survives_path_replacement_and_close_is_idempotent(
    real: Fixture, tmp_path: Path
) -> None:
    other = paged_run(tmp_path / "other", "other")
    path = tmp_path / "evidence.awere-run"
    replacement_path = tmp_path / "replacement.awere-run"
    original = create_run_export(real.store, path)
    replacement_report = create_run_export(other.store, replacement_path)
    owner = open_evidence(path, expected_content_root=original.content_root)

    os.replace(replacement_path, path)
    records = tuple(owner.records(kind=EvidenceKind.JOURNAL_RECORD))
    assert records
    assert owner.content_root == original.content_root
    assert all(b"journal:run:" in canonical_bytes(v.document) for v in records)
    owner.close()
    owner.close()
    with pytest.raises(EvidenceError, match="closed"):
        tuple(owner.records())
    with open_evidence(path) as replacement_owner:
        assert replacement_owner.content_root == replacement_report.content_root


def test_large_journal_streams_and_object_reads_have_explicit_bounds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixture = paged_run(tmp_path / "large", "large", records=1_205)
    archive = tmp_path / "large.awere-run"
    created = create_run_export(fixture.store, archive)
    with open_evidence(archive) as owner:
        count = sum(1 for _ in owner.records(kind=EvidenceKind.JOURNAL_RECORD))
        assert count == cast(int, created.counts["journal_records"]) > 1_205
        reference = max(owner.objects(), key=lambda value: value.size)

        def rescan() -> None:
            raise AssertionError("an object read must not rescan the manifest")

        monkeypatch.setattr(owner._require_owner(), "object_documents", rescan)
        with pytest.raises(EvidenceError, match="byte limit"):
            owner.read_object(reference, max_bytes=reference.size - 1)
        assert (
            len(owner.read_object(reference, max_bytes=reference.size))
            == reference.size
        )


# Cited objects ------------------------------------------------------------------------


def test_run_export_hydrates_the_evidence_the_store_holds(
    real: Fixture, archive: Path
) -> None:
    references = _cited(real)
    assert len(references) > 5
    with LocalStorage(real.store, read_only=True) as storage:
        expected = [storage.objects.get(reference) for reference in references]
    with open_evidence(archive) as exported:
        for reference, logical in zip(references, expected, strict=True):
            from_archive = exported.read_cited_document(reference, max_bytes=CEILING)
            assert canonical_bytes(from_archive) == logical
            assert exported.read_cited_object(reference, max_bytes=CEILING)
            # Stored size is bounded.
            with pytest.raises(EvidenceError, match="byte ceiling"):
                exported.read_cited_document(reference, max_bytes=_size(reference) - 1)
        # A different reference (wrong size) is refused.
        forged = replace(references[0], size=_size(references[0]) + 1)
        with pytest.raises(EvidenceError):
            exported.read_cited_object(forged, max_bytes=CEILING)
    with pytest.raises(EvidenceError, match="closed"):
        exported.read_cited_object(references[0], max_bytes=CEILING)


def test_a_working_store_is_not_evidence(real: Fixture) -> None:
    with pytest.raises(EvidenceError, match="export its run first"):
        open_evidence(real.store)
    with pytest.raises(EvidenceError, match="export its run first"):
        open_evidence(real.store, expected_content_root="sha256:" + "0" * 64)


def test_reads_verify_the_cited_media_type(
    real: Fixture, archive: Path, tmp_path: Path
) -> None:
    # An object that no record cites is in a copy of the store, not in the run export.
    store_copy = tmp_path / "store"
    shutil.copytree(real.store, store_copy)
    with LocalStorage(store_copy) as writable:
        orphan = writable.objects.put(b'{"orphan": 1}', media_type="application/json")
    references = _cited(real)
    reference = references[0]
    wrong = replace(reference, media_type="application/x-wrong")
    unlabelled = replace(reference, media_type=None)
    with open_evidence(archive) as exported:
        with pytest.raises(EvidenceError, match="differs from its reference"):
            exported.read_cited_object(wrong, max_bytes=CEILING)
        with pytest.raises(EvidenceError, match="differs from its reference"):
            exported.read_cited_document(wrong, max_bytes=CEILING)
        assert exported.read_cited_object(reference, max_bytes=CEILING)
        # An object no record cites is not evidence.
        with pytest.raises(EvidenceError, match="absent"):
            exported.read_cited_object(orphan, max_bytes=CEILING)
        # Without a media type the cited ones decide how a document unpacks.
        assert exported.read_cited_document(
            unlabelled, max_bytes=CEILING
        ) == exported.read_cited_document(reference, max_bytes=CEILING)


def test_evidence_documents_of_the_archive_are_the_journal_records(
    real: Fixture, archive: Path
) -> None:
    stream = _stream(real)
    stored = _hydrated(real, stream)
    with open_evidence(archive) as reader:
        documents = journal_documents(reader)
    assert [d["sequence"] for d in documents] == [r.sequence for r in stored]
    assert [d["record_type"] for d in documents] == [r.record_type for r in stored]
    assert [d["payload_digest"] for d in documents] == [
        r.payload_digest.value for r in stored
    ]
