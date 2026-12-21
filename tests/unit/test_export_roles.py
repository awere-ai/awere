"""Owned export objects are selected by declared role fields, never by shape."""

from __future__ import annotations

import pytest

from awere.export.roles import (
    family_roots,
    journal_roots,
    metadata_roots,
)
from awere.values.common import CitedObjectReference, FrozenMap
from awere.values.storage import cited_object_document

_OWNED = CitedObjectReference(
    "awere-object",
    "sha256:" + "1" * 64,
    digest="sha256:" + "1" * 64,
    media_type="application/octet-stream",
    size=3,
)
_QUOTED = FrozenMap(
    cited_object_document(
        CitedObjectReference(
            "awere-object",
            "sha256:" + "2" * 64,
            digest="sha256:" + "2" * 64,
            media_type=None,
            size=9,
        )
    )
)


def _error(message: str) -> Exception:
    return ValueError(message)


def _ref(cited_object: CitedObjectReference) -> dict[str, object]:
    return {
        "digest": cited_object.digest,
        "size": cited_object.size,
        "media_type": cited_object.media_type,
    }


def test_journal_roles_follow_record_types_and_ignore_quotations() -> None:
    committed = {
        "result": {
            "outputs": [
                # A reference in a value that `objects` does not list is exact data.
                {"value": {"also": _QUOTED, "inside": _ref(_OWNED)}},
                {
                    "value": {"inside": _ref(_OWNED)},
                    "object_pointers": ["/inside"],
                },
            ]
        },
        "request": {"context": {"quoted": _QUOTED}},
    }
    assert journal_roots("run.committed", committed, _error) == [("message", _OWNED)]
    assert journal_roots("run.rejected", committed, _error) == [("message", _OWNED)]
    # Unsupported record versions are refused before their role fields are interpreted.
    for record_type, reads in (
        ("run.committed", "1"),
        ("run.rejected", "1"),
        ("run.evidence", "1"),
    ):
        for version in (0, 2, 4, 5):
            with pytest.raises(ValueError, match=f"reads version {reads}\\."):
                journal_roots(record_type, committed, _error, version=version)
    assert journal_roots("run.committed", committed, _error, version=1)
    assert journal_roots("run.called", {}, _error, version=1) == []
    # An unrecognized record type is refused regardless of its payload.
    for record_type in ("causal-event", "execution_committed", "run_paused"):
        with pytest.raises(ValueError, match=f"{record_type!r} is not one"):
            journal_roots(record_type, {"x": _QUOTED}, _error)
    evidence = {
        "instance": "A",
        "execution": "execution",
        "sequence": 1,
        "tag": None,
        "record": cited_object_document(_OWNED),
        "object_pointers": ["/page"],
    }
    # The record is stored apart: its objects are followed only by a reader that
    # can read the stored record (the pointers name members of that value).
    assert journal_roots("run.evidence", evidence, _error, version=1) == [
        ("evidence", _OWNED)
    ]
    stored = {"page": _ref(_OWNED)}
    reads: list[str] = []

    def read(document: str, cited_object: object) -> object:
        reads.append(document)
        return stored

    assert journal_roots("run.evidence", evidence, _error, read) == [
        ("evidence", _OWNED),
        ("evidence", _OWNED),
    ]
    assert "evidence" in reads
    stored["page"] = {"not": "a reference"}
    with pytest.raises(ValueError, match="malformed"):
        journal_roots("run.evidence", evidence, _error, read)
    with pytest.raises(ValueError, match="malformed object"):
        journal_roots("run.evidence", {**evidence, "record": {"x": 1}}, _error)
    with pytest.raises(ValueError, match="fields are not exact"):
        journal_roots("run.evidence", {**evidence, "private": True}, _error)
    with pytest.raises(ValueError, match="object reference is malformed"):
        journal_roots(
            "run.committed",
            {"result": {"outputs": [{"value": {}, "object_pointers": [""]}]}},
            _error,
        )


def test_table_roles_follow_record_families() -> None:
    assert metadata_roots(
        "run",
        {"lock": cited_object_document(_OWNED), "origin": None, "tags": [_QUOTED]},
        _error,
    ) == [("lock", _OWNED)]
    assert metadata_roots(
        "attempt", {"lock": cited_object_document(_OWNED), "spec": _QUOTED}, _error
    ) == [("lock", _OWNED)]
    for kind in ("experiment", "lease"):
        with pytest.raises(ValueError, match="declares no roles"):
            metadata_roots(kind, {"embedded": _QUOTED}, _error)
    for family in ("pending-inputs", "evaluation-results", "commands", "checkpoints"):
        with pytest.raises(ValueError, match="declares no roles"):
            family_roots(family, {"item": _QUOTED}, _error)
