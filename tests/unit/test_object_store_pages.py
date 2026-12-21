"""The object store keeps objects of at most 1 MiB as rows of its database, and
larger ones as fixed-size pages (notes/ARCHITECTURE.md §9).

A reference names the whole bytes; rows, pages, index nodes and indexes are
internal. Most page tests use a small page size and a small row bound so that
multi-page objects stay small; one uses the real 8 MiB page.
"""

from __future__ import annotations

import hashlib
import os
import sqlite3
from pathlib import Path

import pytest

import awere.storage.objects.store as store_module
from awere.storage.objects import LocalObjectStore
from awere.values.common import CitedObjectReference
from awere.values.errors import (
    ObjectIntegrityError,
    ObjectNotFoundError,
    StorageConflictError,
)


@pytest.fixture
def small_pages(monkeypatch: pytest.MonkeyPatch) -> int:
    monkeypatch.setattr(store_module, "PAGE_BYTES", 16)
    monkeypatch.setattr(store_module, "NODE_PAGES", 4)
    monkeypatch.setattr(store_module, "ROW_BYTES", 4)
    return 16


def _store(tmp_path: Path) -> LocalObjectStore:
    root = tmp_path / "store"
    root.mkdir()
    return LocalObjectStore(root)


def _files(root: Path, name: str) -> list[str]:
    directory = root / "store" / "objects"
    if name != "sha256":
        directory /= name
    return sorted(
        p.name.removeprefix("sha256-") for p in directory.iterdir() if p.is_file()
    )


def _ref(data: bytes) -> CitedObjectReference:
    digest = "sha256:" + hashlib.sha256(data).hexdigest()
    return CitedObjectReference("awere-object", digest, digest=digest, size=len(data))


def test_an_object_of_at_most_1_mib_is_a_row_and_a_larger_one_a_file(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path)
    row = store.put(bytes(store_module.ROW_BYTES), media_type="text/plain")
    empty = store.put(b"")
    assert _files(tmp_path, "sha256") == []
    file = store.put(bytes(store_module.ROW_BYTES + 1))
    assert _files(tmp_path, "sha256") == [file.locator.removeprefix("sha256:")]
    assert _files(tmp_path, "nodes") == [] and _files(tmp_path, "index") == []
    for ref, size in ((row, 1 << 20), (empty, 0), (file, (1 << 20) + 1)):
        assert store.get(ref) == bytes(size) and store.size(ref.locator) == size
        assert store.has(ref) and store.holds(ref)
        with store.open(ref) as reader:
            assert reader.read(max(size - 2, 0), 4) == bytes(min(2, size))
            assert b"".join(reader.chunks()) == bytes(size)
    assert sorted(store.stored_objects()) == sorted(
        (ref.locator.removeprefix("sha256:"), ref.size) for ref in (row, empty, file)
    )
    absent = _ref(b"absent")
    assert not store.holds(absent) and store.size(absent.locator) is None
    with pytest.raises(ObjectNotFoundError):
        store.get(absent)
    # A reference whose size differs from the row's is not held.
    wrong = CitedObjectReference(
        "awere-object", row.locator, digest=row.digest, size=65535
    )
    assert not store.holds(wrong) and not store.has(wrong)


def test_a_corrupt_row_is_refused_on_use(tmp_path: Path) -> None:
    store = _store(tmp_path)
    ref = store.put(b"row bytes")
    store.close()
    connection = sqlite3.connect(tmp_path / "store" / "metadata.sqlite")
    with pytest.raises(sqlite3.IntegrityError, match="immutable"):
        connection.execute("UPDATE objects SET data = x'00'")
    # Changed behind the trigger's back, as a damaged file would be.
    connection.execute("DROP TRIGGER objects_no_update")
    connection.execute("UPDATE objects SET data = ?", (b"row bytez",))
    connection.commit()
    connection.close()
    with pytest.raises(ObjectIntegrityError):
        store.get(ref)
    assert not store.has(ref)


def test_rows_are_read_from_any_thread(tmp_path: Path) -> None:
    import threading

    store = _store(tmp_path)
    refs = [store.put(b"row %d" % number) for number in range(20)]
    found: list[bytes] = []

    def read() -> None:
        found.extend(store.get(ref) for ref in refs)

    threads = [threading.Thread(target=read) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(found) == sorted([b"row %d" % n for n in range(20)] * 4)


def test_collection_deletes_rows_and_gives_their_pages_back(tmp_path: Path) -> None:
    store = _store(tmp_path)
    kept = store.put(b"kept")
    garbage = [store.put(os.urandom(60_000)) for _ in range(40)]
    store.close()
    database = tmp_path / "store" / "metadata.sqlite"
    before = database.stat().st_size
    keep = {kept.locator.removeprefix("sha256:")}
    found = store.collect_garbage(keep, delete=False)
    assert (found.objects, found.bytes) == (40, 40 * 60_000)
    assert all(store.has(ref) for ref in garbage)
    removed = store.collect_garbage(keep, delete=True)
    assert (removed.objects, removed.bytes) == (40, 40 * 60_000)
    assert not any(store.holds(ref) for ref in garbage) and store.get(kept) == b"kept"
    store.close()  # the log is checkpointed: the file is smaller
    assert database.stat().st_size < before - 30 * 60_000


def test_multi_page_object_round_trip(tmp_path: Path, small_pages: int) -> None:
    store = _store(tmp_path)
    data = os.urandom(16 * 9 + 5)  # 10 pages, 3 nodes
    ref = store.put(data, media_type="application/octet-stream")
    assert ref.digest == "sha256:" + hashlib.sha256(data).hexdigest()
    assert ref.size == len(data)
    assert len(_files(tmp_path, "sha256")) == 10
    assert len(_files(tmp_path, "nodes")) == 3
    assert _files(tmp_path, "index") == [ref.locator.removeprefix("sha256:")]
    assert store.get(ref) == data
    store.verify(ref)
    assert store.size(ref.locator) == len(data)
    with store.open(ref) as reader:
        assert reader.size == len(data)
        assert b"".join(reader.chunks(7)) == data
        assert reader.read(10, 40) == data[10:50]
        assert reader.read(len(data) - 3, 100) == data[-3:]
    assert dict(store.stored_objects()) == {
        ref.locator.removeprefix("sha256:"): len(data)
    }


def test_exact_page_multiples(tmp_path: Path, small_pages: int) -> None:
    store = _store(tmp_path)
    for size in (16, 32, 16 * 4, 16 * 4 + 1):
        data = os.urandom(size)
        ref = store.put(data)
        assert store.get(ref) == data
        store.verify(ref)


def test_versions_share_unchanged_pages(tmp_path: Path, small_pages: int) -> None:
    store = _store(tmp_path)
    first = os.urandom(16 * 8)
    second = first[:-1] + bytes([first[-1] ^ 1])
    store.put(first)
    pages, nodes = len(_files(tmp_path, "sha256")), len(_files(tmp_path, "nodes"))
    store.put(second)
    # One changed page and one changed node.
    assert len(_files(tmp_path, "sha256")) == pages + 1
    assert len(_files(tmp_path, "nodes")) == nodes + 1


def test_streaming_writer(tmp_path: Path, small_pages: int) -> None:
    store = _store(tmp_path)
    data = os.urandom(100)
    with store.writer(media_type="application/x-test") as writer:
        for start in range(0, len(data), 3):
            writer.write(data[start : start + 3])
        ref = writer.commit(digest=_ref(data).digest, size=len(data))
    assert ref.media_type == "application/x-test" and store.get(ref) == data


def test_writer_refuses_other_bytes(tmp_path: Path, small_pages: int) -> None:
    store = _store(tmp_path)
    data = bytes(range(50))  # deterministic: its last byte is never the b"x" below
    expected = _ref(data)
    with pytest.raises(ObjectIntegrityError):
        with store.writer() as writer:
            writer.write(data[:-1] + b"x")
            writer.commit(digest=expected.digest, size=len(data))
    with pytest.raises(ObjectNotFoundError):
        store.get(expected)
    assert list((tmp_path / "store" / "temporary").iterdir()) == []


def test_corrupt_page_is_detected_and_repaired(
    tmp_path: Path, small_pages: int
) -> None:
    store = _store(tmp_path)
    data = os.urandom(16 * 5)
    ref = store.put(data)
    page = (
        tmp_path
        / "store"
        / "objects"
        / ("sha256-" + hashlib.sha256(data[16:32]).hexdigest())
    )
    page.chmod(0o600)
    page.write_bytes(b"0" * 16)
    with pytest.raises(ObjectIntegrityError, match="page"):
        store.verify(ref)
    with pytest.raises(ObjectIntegrityError):
        store.get(ref)
    with pytest.raises(ObjectIntegrityError), store.open(ref) as reader:
        b"".join(reader.chunks())
    # Publishing the same bytes again replaces the corrupt page.
    store.put(data)
    store.verify(ref)
    assert store.get(ref) == data


def test_missing_page_and_index(tmp_path: Path, small_pages: int) -> None:
    store = _store(tmp_path)
    data = os.urandom(16 * 3)
    ref = store.put(data)
    hexdigest = ref.locator.removeprefix("sha256:")
    (
        tmp_path
        / "store"
        / "objects"
        / ("sha256-" + hashlib.sha256(data[:16]).hexdigest())
    ).unlink()
    with pytest.raises(ObjectNotFoundError):
        store.verify(ref)
    (tmp_path / "store" / "objects" / "index" / ("sha256-" + hexdigest)).unlink()
    with pytest.raises(ObjectNotFoundError):
        store.get(ref)
    assert store.size(ref.locator) is None


def test_collection_keeps_pages_of_kept_objects(
    tmp_path: Path, small_pages: int
) -> None:
    store = _store(tmp_path)
    first = os.urandom(16 * 6)
    second = first[:16] + os.urandom(16 * 5)
    small = first[:16]  # also the first page of both
    kept = store.put(first)
    gone = store.put(second)
    page = store.put(small)
    other = store.put(b"unreferenced")
    keep = {kept.locator[7:], page.locator[7:]}
    found = store.collect_garbage(keep, delete=False)
    assert found.objects == 2  # `second` and `other`; their pages are not objects
    assert found.bytes > 0
    assert store.get(gone) == second
    found = store.collect_garbage(keep, delete=True)
    assert found.objects == 2
    assert store.get(kept) == first and store.get(page) == small
    for ref in (gone, other):
        with pytest.raises(ObjectNotFoundError):
            store.get(ref)
    assert store.collect_garbage(keep, delete=False).bytes == 0
    held = dict(store.stored_objects())
    assert set(held) == {kept.locator[7:]}  # the small object is one of its pages


def test_collection_refuses_a_broken_kept_object(
    tmp_path: Path, small_pages: int
) -> None:
    store = _store(tmp_path)
    ref = store.put(os.urandom(16 * 6))
    for node in (tmp_path / "store" / "objects" / "nodes").iterdir():
        node.unlink()
    with pytest.raises(StorageConflictError):
        store.collect_garbage({ref.locator[7:]}, delete=True)
    assert (
        tmp_path / "store" / "objects" / "index" / ("sha256-" + ref.locator[7:])
    ).exists()


def test_copy_between_stores_streams(tmp_path: Path, small_pages: int) -> None:
    source = _store(tmp_path)
    target_root = tmp_path / "target"
    target_root.mkdir()
    target = LocalObjectStore(target_root)
    data = os.urandom(16 * 7 + 1)
    ref = source.put(data, media_type="application/x-test")
    copied = target.copy_from(source, ref)
    assert copied == ref and target.get(ref) == data


def test_verification_scope_sees_page_changes(tmp_path: Path, small_pages: int) -> None:
    store = _store(tmp_path)
    data = os.urandom(16 * 4)
    ref = store.put(data)
    with store.verification_scope():
        store.verify(ref)
        page = (
            tmp_path
            / "store"
            / "objects"
            / ("sha256-" + hashlib.sha256(data[32:48]).hexdigest())
        )
        page.chmod(0o600)
        page.write_bytes(b"1" * 16)
        with pytest.raises(ObjectIntegrityError):
            store.verify(ref)
    first = store.closure_stamp(ref)
    assert first is not None
    store.put(data)  # repairs the page: a new file, a new stamp
    assert store.closure_stamp(ref) != first


def test_object_size_bound(tmp_path: Path, small_pages: int) -> None:
    store = _store(tmp_path)
    limit = store_module.max_object_bytes()
    assert limit == 64 * 4 * 16
    with store.writer() as writer, pytest.raises(ObjectIntegrityError):
        writer.write(b"x" * (limit + 1))
    assert LocalObjectStore.MAX_OBJECT_BYTES == 64 * 1024 * 8 * 1024 * 1024


def test_real_page_size(tmp_path: Path) -> None:
    store = _store(tmp_path)
    page = store_module.PAGE_BYTES
    assert page == 8 * 1024 * 1024
    data = os.urandom(page + 1)
    ref = store.put(data)
    assert len(_files(tmp_path, "sha256")) == 2
    assert len(_files(tmp_path, "index")) == 1
    assert store.get(ref) == data
    with store.open(ref) as reader:
        assert reader.read(page - 2, 4) == data[page - 2 : page + 2]
    store.verify(ref)


def test_a_background_writer_never_fsyncs_on_the_writing_thread(
    tmp_path: Path, small_pages: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Chunks that complete a page are written on the event loop by
    the protocol sink; the page's fsync and publication run in the writer's thread."""
    import threading

    store = _store(tmp_path)
    caller = threading.get_ident()
    synced: list[int] = []
    fsync = os.fsync

    def recording(descriptor: int) -> None:
        synced.append(threading.get_ident())
        fsync(descriptor)

    monkeypatch.setattr(store_module.os, "fsync", recording)
    data = bytes(range(256)) * 3  # 48 pages of 16 bytes
    writer = store.writer(media_type="application/octet-stream", background=True)
    for start in range(0, len(data), 5):
        writer.write(data[start : start + 5])
    for future in writer._publishing:
        future.result()
    # Each page but the last is published (and fsynced) by the writer's thread.
    # Each of the 31 reuses of one of the 16 distinct pages also confirms the
    # file and directory.
    assert len(synced) == 47 + 2 * 31 and caller not in synced
    synced.clear()
    reference = writer.commit()
    assert store.get(reference) == data and reference.digest == _ref(data).digest
    aborted = store.writer(background=True)
    aborted.write(b"x" * 40)
    aborted.abort()  # waits for its pages; they stay as garbage


def test_collection_removes_the_temporaries_of_unfinished_writes(
    tmp_path: Path,
) -> None:
    """A process killed mid-page leaves `temporary/page-*`."""
    store = _store(tmp_path)
    kept = store.put(b"kept")
    temporary = tmp_path / "store" / "temporary"
    (temporary / "page-left").write_bytes(b"p" * 1000)
    (temporary / "object-left").write_bytes(b"o" * 24)
    found = store.collect_garbage({kept.locator.removeprefix("sha256:")}, delete=False)
    assert found.bytes == 1024 and sorted(os.listdir(temporary)) == [
        "object-left",
        "page-left",
    ]
    removed = store.collect_garbage({kept.locator.removeprefix("sha256:")}, delete=True)
    assert removed.bytes == 1024 and os.listdir(temporary) == []
    assert store.get(kept) == b"kept"
