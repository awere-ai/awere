"""Stored component snapshots and the objects of values by pointer (S5 5.7.2, 5.7.4, S7 7.11.1)."""

from __future__ import annotations

from pathlib import Path

import pytest

from awere.attempt.snapshots import (
    JSON_MEDIA,
    SNAPSHOT_MEDIA,
    BinaryEntry,
    JsonEntry,
    SnapshotMemo,
    SnapshotViolation,
    UnchangedEntry,
    entry_id,
    load_snapshot,
    resolve,
    store_snapshot,
)
from awere.attempt.store import cited_object_doc
from awere.base.canonical import canonical_bytes
from awere.base.generated import host_protocol_1 as wire
from awere.base.protocol.snapshot import entry_id as wire_entry_id
from awere.base.versions import find_version_error
from awere.schedule.model import get_objects, object_references, put_value
from awere.storage.objects import LocalObjectStore
from awere.storage.record_roles import (
    document_reader,
    document_roots,
    journal_roots,
    require_version,
)
from awere.values.common import CitedObjectReference

OBJECT = {
    "digest": "sha256:2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b9824",
    "media_type": "text/plain",
    "size": 5,
}


def _store(tmp_path: Path) -> LocalObjectStore:
    root = tmp_path / "store"
    root.mkdir()
    return LocalObjectStore(root)


def test_entry_ids_are_those_of_the_wire_entries() -> None:
    value = {"b": [1, 2], "a": None}
    assert entry_id(JsonEntry(value)) == wire_entry_id(
        wire.SnapshotEntryJson(value=value)
    )
    reference = wire.ObjectReference(**OBJECT)  # ty: ignore[invalid-argument-type]
    binary = BinaryEntry(OBJECT["digest"], 5, "text/plain")  # ty: ignore[invalid-argument-type]
    assert entry_id(binary) == wire_entry_id(wire.SnapshotEntryBinary(object=reference))
    # A JSON value shaped like a reference is another entry than the binary one.
    assert entry_id(JsonEntry(OBJECT)) != entry_id(binary)


def test_a_stored_snapshot_round_trips_and_owns_its_entry_objects(
    tmp_path: Path,
) -> None:
    objects = _store(tmp_path)
    blob = objects.put(b"hello", media_type="text/plain")
    entries = {
        "state": JsonEntry({"n": 1, "names": ["a", "b"]}),
        "blob": BinaryEntry(str(blob.digest), 5, "text/plain"),
    }
    stored = store_snapshot(objects, entries)
    assert stored.media_type == SNAPSHOT_MEDIA
    assert load_snapshot(objects, stored) == entries
    # The checkpoint's roles reach the snapshot's objects: the binary one and the
    # object that holds the JSON entry's canonical bytes.
    owned = {
        (cited_object.digest, cited_object.media_type)
        for _, cited_object in document_roots(
            "snapshot", stored, ValueError, document_reader(objects)
        )
    }
    json_digest = objects.put(
        canonical_bytes({"n": 1, "names": ["a", "b"]}), media_type=JSON_MEDIA
    ).digest
    assert owned == {(blob.digest, "text/plain"), (json_digest, JSON_MEDIA)}


def test_an_unchanged_entry_is_the_same_object(tmp_path: Path) -> None:
    objects = _store(tmp_path)
    first = store_snapshot(objects, {"a": JsonEntry({"big": "x" * 1000})})
    again = store_snapshot(objects, {"a": JsonEntry({"big": "x" * 1000})})
    assert first == again


def test_unchanged_entries_resolve_only_against_the_same_entry() -> None:
    baseline = {"a": JsonEntry(1), "b": BinaryEntry(OBJECT["digest"], 5)}  # ty: ignore[invalid-argument-type]
    resolved = resolve(
        {"a": UnchangedEntry(entry_id(JsonEntry(1))), "c": JsonEntry(2)}, baseline
    )
    assert resolved == {"a": JsonEntry(1), "c": JsonEntry(2)}
    with pytest.raises(SnapshotViolation):
        resolve({"b": UnchangedEntry(entry_id(JsonEntry(1)))}, baseline)
    with pytest.raises(SnapshotViolation):
        resolve({"z": UnchangedEntry(entry_id(JsonEntry(1)))}, baseline)


def test_an_entry_manifest_of_0_5_0a6_is_refused(tmp_path: Path) -> None:
    objects = _store(tmp_path)
    old = objects.put(
        canonical_bytes({"entries": {}, "schema": {}}),
        media_type="application/vnd.awere.entry-manifest+json",
    )
    with pytest.raises(ValueError) as caught:
        load_snapshot(objects, old)
    assert find_version_error(caught.value) is None
    assert "unsupported media type" in str(caught.value)


def test_values_list_their_objects_by_pointer() -> None:
    value = {"caption": "c", "parts": [{"image": OBJECT}], "a/b": OBJECT}
    document = put_value({}, value, ("/a~1b", "/parts/0/image"))
    assert document["object_pointers"] == ["/a~1b", "/parts/0/image"]
    assert get_objects(document) == ("/a~1b", "/parts/0/image")
    refs = object_references(value, get_objects(document))
    assert [ref.to_json() for ref in refs] == [OBJECT, OBJECT]
    with pytest.raises(ValueError):
        get_objects({"object_pointers": ["/b", "/a"]})
    with pytest.raises(ValueError):
        object_references(value, ("/caption",))


def test_a_record_owns_the_objects_at_its_pointers_unless_kept_as_a_digest() -> None:
    output = {"port": "out", "value": {"image": OBJECT}, "object_pointers": ["/image"]}
    payload = {"result": {"outputs": [output]}}
    roots = journal_roots("run.committed", payload, version=1)
    assert [(role, cited_object.digest) for role, cited_object in roots] == [
        ("message", OBJECT["digest"])
    ]
    digested = {
        "port": "out",
        "object_pointers": ["/image"],
        "value_digest": "sha256:" + "0" * 64,
    }
    assert journal_roots("run.committed", {"result": {"outputs": [digested]}}) == []
    with pytest.raises(ValueError):
        journal_roots(
            "run.committed",
            {"result": {"outputs": [{**output, "object_pointers": ["/nothing"]}]}},
        )


def test_evidence_objects_are_read_from_the_record_document(tmp_path: Path) -> None:
    objects = _store(tmp_path)
    record = objects.put(
        canonical_bytes({"note": "n", "page": OBJECT}),
        media_type="application/vnd.awere.evidence+json",
    )
    payload = {
        "instance": "A",
        "execution": "execution",
        "sequence": 1,
        "tag": None,
        "record": cited_object_doc(record),
        "object_pointers": ["/page"],
    }
    without = journal_roots("run.evidence", payload, version=1)
    assert [cited_object.digest for _, cited_object in without] == [record.digest]
    found = journal_roots(
        "run.evidence", payload, read=document_reader(objects), version=1
    )
    assert [cited_object.digest for _, cited_object in found] == [
        record.digest,
        OBJECT["digest"],
    ]


def test_prior_evidence_record_version_is_refused() -> None:
    with pytest.raises(ValueError) as caught:
        require_version("run.evidence", 0)
    assert find_version_error(caught.value) is not None


def test_an_cited_object_of_a_snapshot_is_an_cited_object_ref(tmp_path: Path) -> None:
    objects = _store(tmp_path)
    stored = store_snapshot(objects, {})
    assert isinstance(stored, CitedObjectReference)
    assert load_snapshot(objects, stored) == {}


def test_the_memo_stores_an_unchanged_entry_once_with_the_same_ids(
    tmp_path: Path,
) -> None:
    objects = _store(tmp_path)
    memo = SnapshotMemo()
    blob = objects.put(b"hello", media_type="text/plain")
    entries = {
        "a": JsonEntry({"n": [1, 2]}),
        "b": BinaryEntry(str(blob.digest), 5, "text/plain"),
    }
    first = memo.store(objects, entries)
    assert first == store_snapshot(objects, entries)
    assert memo.entry_ids(entries) == {k: entry_id(e) for k, e in entries.items()}
    # The same entry objects (resolved from the baseline) reuse the stored objects.
    puts: list[bytes] = []
    original = objects.put

    def counting(data: bytes, **kwargs: object) -> CitedObjectReference:
        puts.append(data)
        return original(data, **kwargs)  # ty: ignore[invalid-argument-type]

    objects.put = counting  # ty: ignore[invalid-assignment]
    changed = {**entries, "c": JsonEntry(3)}
    second = memo.store(objects, changed)
    assert puts[0] == b"3" and len(puts) == 2  # the new entry and the document
    assert load_snapshot(objects, second) == changed
    restored = SnapshotMemo()
    loaded = restored.load(objects, second)
    assert restored.entry_ids(loaded) == {k: entry_id(e) for k, e in changed.items()}


def test_digest_named_member_owns_its_object() -> None:
    output = {
        "port": "out",
        "value": {"awere.digest": OBJECT},
        "object_pointers": ["/awere.digest"],
    }
    assert len(journal_roots("run.committed", {"result": {"outputs": [output]}})) == 1
