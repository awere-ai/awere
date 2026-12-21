"""Repeated object references keep metadata checks without repeat byte reads."""

from typing import cast

import pytest

from awere.export.roles import OwnedObjects
from awere.export.run_export import RunExportError
from awere.storage import LocalStorage
from awere.values.common import CitedObjectReference


def test_export_reference_verifies_bytes_once_and_rejects_size_conflict(
    tmp_path, monkeypatch
):
    with LocalStorage(tmp_path / "store") as storage:
        cited_object = storage.objects.put(b"retained", media_type="text/plain")
        verified = []
        original = storage.objects.verify

        def count(reference):
            verified.append(reference.digest)
            original(reference)

        monkeypatch.setattr(storage.objects, "verify", count)
        collected = OwnedObjects(storage.objects, RunExportError)
        collected.add("message", cited_object)
        collected.add("evidence", cited_object)
        assert verified == [cited_object.digest]
        (document,) = collected.documents(lambda digest: digest)
        assert document["roles"] == ("evidence", "message")
        conflict = CitedObjectReference(
            cited_object.scheme,
            cited_object.locator,
            digest=cited_object.digest,
            media_type=cited_object.media_type,
            size=cast(int, cited_object.size) + 1,
        )
        with pytest.raises(RunExportError, match="conflicting object sizes"):
            collected.add("message", conflict)
        conflicting_identity = CitedObjectReference(
            cited_object.scheme,
            cited_object.locator,
            digest="sha256:" + "0" * 64,
            media_type=cited_object.media_type,
            size=cited_object.size,
        )
        with pytest.raises(RunExportError, match="not canonical"):
            collected.add("message", conflicting_identity)
        with pytest.raises(RunExportError, match="unknown object role"):
            collected.add("anything", cited_object)
        assert verified == [cited_object.digest]
