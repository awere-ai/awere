"""Metadata-only races retain exact byte validation and conservative reuse."""

from __future__ import annotations

import os
import time

import pytest

from awere.storage import LocalStorage
from awere.storage.objects import LocalObjectStore
from awere.values.errors import ObjectIntegrityError

# Larger than a row: a file, whose stamps these races change.
DATA = b"immutable-object" * 65537


@pytest.mark.parametrize("operation", ["get", "verify"])
@pytest.mark.parametrize(
    "mutation", ["link", "chmod", "corrupt", "corrupt_reset_mtime"]
)
def test_read_during_metadata_or_content_change(
    tmp_path, monkeypatch, operation, mutation
):
    with LocalStorage(tmp_path / "source") as storage:
        cited_object = storage.objects.put(DATA)
        assert cited_object.digest is not None
        path = storage.objects._objects / cited_object.digest.replace(":", "-")
        original_stamp = LocalObjectStore._stamp
        calls = []

        def stamp(candidate):
            value = original_stamp(candidate)
            if candidate == path and not calls:
                calls.append(value)
                time.sleep(0.02)
                if mutation == "link":
                    os.link(path, tmp_path / "new-link")
                elif mutation == "chmod":
                    path.chmod(0o400)
                else:
                    path.write_bytes(b"changed!--object" * 65537)
                    if mutation == "corrupt_reset_mtime":
                        os.utime(path, ns=(path.stat().st_atime_ns, value[3]))
            return value

        monkeypatch.setattr(LocalObjectStore, "_stamp", staticmethod(stamp))
        with storage.objects.verification_scope():
            # Warm verification must not exempt bytes read across a ctime change.
            scope = storage.objects._verified_scope
            assert scope is not None and cited_object.digest is not None
            if operation == "get":
                scope[cited_object.digest] = original_stamp(path)
            read = getattr(storage.objects, operation)
            if mutation.startswith("corrupt"):
                with pytest.raises(ObjectIntegrityError):
                    read(cited_object)
            else:
                result = read(cited_object)
                assert result == (DATA if operation == "get" else None)
                assert original_stamp(path)[:4] == calls[0][:4]
                assert original_stamp(path)[4] != calls[0][4]
                # A changed stamp must not be memoized without stable validation.
                assert scope.get(cited_object.digest) == (
                    calls[0] if operation == "get" else None
                )


def test_put_publishes_bytes_idempotently(tmp_path):
    with LocalStorage(tmp_path / "store") as storage:
        cited_object = storage.objects.put(b"published")
        assert storage.objects.get(cited_object) == b"published"
        assert storage.objects.put(b"published") == cited_object
