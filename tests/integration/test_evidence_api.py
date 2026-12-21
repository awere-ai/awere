"""Stable portable-evidence facade and retained-file verification regressions."""

from __future__ import annotations

import pytest

import awere.evidence as evidence
from awere.evidence import (
    EvidenceError,
    EvidenceRecord,
)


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
