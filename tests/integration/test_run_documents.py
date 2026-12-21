"""Snapshot documents, binary objects, verification scopes and owned scratch in run stores."""

from __future__ import annotations

import base64
import hashlib
import json
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from awere.attempt.preparation import list_checkpoints
from awere.attempt.records import EVIDENCE, PAUSED, Record
from awere.attempt.snapshots import (
    BinaryEntry,
    JsonEntry,
    load_snapshot,
    store_snapshot,
)
from awere.attempt.store import EVIDENCE_MEDIA, RunStore, cited_object_doc
from awere.base.canonical import canonical_bytes, require_canonical_json
from awere.evidence import open_evidence
from awere.export.construction import create_run_export
from awere.storage import LocalStorage
from awere.values.common import CitedObjectReference, FrozenMap, freeze_portable
from awere.values.errors import ObjectIntegrityError
from awere.workspace import OwnedWorkspace
from tests.support.run_fixture import paged_run

pytestmark = pytest.mark.integration

# Deterministic mostly incompressible content, no provider or scientific input.
# Larger than a row of the store (1 MiB): a file.
RESOURCE = b"".join(hashlib.sha256(str(i).encode()).digest() for i in range(32_769))
TEXT = "  exact whitespace\r\n" + base64.b64encode(RESOURCE).decode() + "\n"
IMAGE = b"\x89PNG\r\n\x1a\n" + RESOURCE


def test_binary_resource_history_and_evidence(tmp_path: Path) -> None:
    value = FrozenMap(
        {
            "role": "assistant",
            "parts": [
                TEXT,
                "data:image/png;base64," + base64.b64encode(IMAGE).decode(),
            ],
        }
    )
    data = canonical_bytes(value)
    record: CitedObjectReference | None = None
    event: FrozenMap

    def write(store: RunStore, attempt: str, instance: str, execution: str) -> None:
        nonlocal record, event
        # A non-normative type: its payload is not decoded (S7B 7B.1).
        for n in range(3):
            store.append(
                attempt,
                [Record(PAUSED, {"id": str(n), "payload": dict(value.items())})],
            )
        storage = store.storage
        resource = storage.objects.put(RESOURCE, media_type="application/octet-stream")
        assert resource.digest is not None
        state = store_snapshot(
            storage.objects,
            {
                "history": JsonEntry(value),
                "resource": BinaryEntry(resource.digest, len(RESOURCE)),
            },
        )
        entries = load_snapshot(storage.objects, state)
        assert entries == {
            "history": JsonEntry(json.loads(data)),
            "resource": BinaryEntry(resource.digest, len(RESOURCE)),
        }
        # A bounded observed part is an object of its own.
        event = FrozenMap(
            {
                "schema": "offline.response@1",
                "content": TEXT[:32_000],
                "resource": {
                    "digest": resource.digest,
                    "media_type": "application/octet-stream",
                    "size": len(RESOURCE),
                },
            }
        )
        record = store.put_json(dict(event.items()), EVIDENCE_MEDIA)
        store.append(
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
                        "object_pointers": ["/resource"],
                    },
                )
            ],
        )
        assert storage.objects.get(record) == canonical_bytes(event)

    root = paged_run(tmp_path / "native", "native", first_call=write).store
    with RunStore(root, read_only=True) as store:
        ((attempt, _),) = store.attempts()
        paths = list((root / "objects").glob("sha256-*"))
        # The binary entry's object is stored once, as itself. A JSON value that
        # carries a resource keeps it as its own base64 text (nothing is packed).
        assert sum(p.read_bytes() == RESOURCE for p in paths) == 1
        saved = [r for _, r in store.read(attempt) if r.record_type == PAUSED]
        assert [
            FrozenMap(r.payload)["payload"] for r in saved if "id" in r.payload
        ] == [value] * 3
    archive = tmp_path / "full.awere-run"
    create_run_export(root, archive)
    assert archive.stat().st_mode & 0o077 == 0
    with open_evidence(archive) as evidence:
        assert record is not None
        ref = next(r for r in evidence.objects() if r.digest == record.digest)
        data = evidence.read_object(ref, max_bytes=64 * 1024)
        assert freeze_portable(require_canonical_json(data)) == event
        with pytest.raises(Exception):
            evidence.read_object(ref, max_bytes=100)
    with zipfile.ZipFile(archive) as zipped:
        assert (
            zipped.getinfo(
                "objects/sha256-" + hashlib.sha256(RESOURCE).hexdigest()
            ).compress_type
            == zipfile.ZIP_STORED
        )
    with RunStore(root, read_only=True) as store:
        assert list_checkpoints(store)


def test_owner_restart_and_concurrency(tmp_path: Path) -> None:
    container = tmp_path / "scratch"
    one, two = OwnedWorkspace(container), OwnedWorkspace(container)
    with pytest.raises(AttributeError):
        setattr(one, "root", tmp_path)
    with pytest.raises(ValueError):
        one.path(".awere-owner.json.partial")
    one.path("db").write_bytes(b"scratch")
    assert OwnedWorkspace.reclaim(container)[0] == ()
    # A third real process crashes without context close, leaving a marked root.
    script = (
        "from pathlib import Path; from awere.workspace import OwnedWorkspace; "
        "import os,sys; w=OwnedWorkspace(Path(sys.argv[1])); "
        "w.path('log').write_bytes(b'previous transient'); os._exit(23)"
    )
    assert (
        subprocess.run([sys.executable, "-c", script, str(container)]).returncode == 23
    )
    three = OwnedWorkspace(container)
    assert len(three.reclaimed) == 1
    assert one.root.exists() and two.root.exists()
    for workspace in (one, two, three):
        workspace.close()
    with pytest.raises(RuntimeError, match="synthetic"):
        with OwnedWorkspace(container) as failed:
            failed.path("partial.db").write_bytes(b"scratch")
            raise RuntimeError("synthetic failure")
    assert not failed.root.exists()
    assert not tuple(container.glob(".awere-scratch-*"))


def test_verification_scope_invalidates_and_releases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with LocalStorage(tmp_path / "s") as stored:
        ref = stored.objects.put(RESOURCE)
        calls = []
        original = stored.objects._verify_bytes

        def count(*args):  # type: ignore[no-untyped-def]
            calls.append(1)
            return original(*args)

        monkeypatch.setattr(stored.objects, "_verify_bytes", count)
        with stored.objects.verification_scope():
            assert stored.objects.get(ref) == RESOURCE
            assert stored.objects.get(ref) == RESOURCE
            assert len(calls) == 1
            path = stored.objects._objects / ref.locator.replace(":", "-")
            path.write_bytes(b"x" * len(RESOURCE))
            with pytest.raises(ObjectIntegrityError):
                stored.objects.get(ref)
        assert stored.objects._verified_scope is None


def test_registered_child_blocks_close_and_abandoned_cleanup(tmp_path: Path) -> None:
    workspace = OwnedWorkspace(tmp_path / "scratch")
    child = subprocess.Popen(
        [sys.executable, "-c", "import sys;sys.stdin.read()"], stdin=subprocess.PIPE
    )
    assert child.stdin is not None
    try:
        workspace.watch_process(child.pid)
        with pytest.raises(RuntimeError, match="alive"):
            workspace.close()
        assert workspace.root.exists()
        assert OwnedWorkspace.reclaim(workspace.container)[0] == ()
    finally:
        child.stdin.close()
        child.wait(timeout=5)
        workspace.close()
