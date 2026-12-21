"""Canonical safe codecs shared by local durable store implementations."""

from __future__ import annotations

from typing import cast

from awere.base.canonical import canonical_bytes, require_canonical_json
from awere.values.common import (
    CitedObjectReference,
    FrozenMap,
    Sha256Digest,
)


def metadata_document(record: object) -> dict[str, object]:
    return {
        "kind": getattr(record, "kind").value,
        "identity": getattr(record, "identity").value,
        "revision": getattr(record, "revision"),
        "record_version": getattr(record, "record_version"),
        "created_at_unix_ns": getattr(record, "created_at_unix_ns"),
        "updated_at_unix_ns": getattr(record, "updated_at_unix_ns"),
        "payload_digest": Sha256Digest.from_bytes(
            canonical_bytes(getattr(record, "payload"))
        ).value,
        "payload": getattr(record, "payload"),
    }


def encode_mapping(value: FrozenMap) -> bytes:
    """Serialize one immutable portable mapping canonically."""
    return canonical_bytes(value)


def decode_mapping(data: bytes | memoryview) -> FrozenMap:
    """Load one canonical immutable portable mapping."""
    return FrozenMap(_object(require_canonical_json(bytes(data)), "mapping"))


def decode_object(data: bytes) -> dict[str, object]:
    """`decode_mapping` as plain JSON values: the strict parse refuses all that freezing
    would (S1 1.4), so a reader that wants dicts and lists need not freeze and thaw."""
    return _object(require_canonical_json(data), "mapping")


def parse_cited_object(value: object) -> CitedObjectReference:
    """Parse the exact canonical CitedObjectReference document."""
    document = _exact_object(
        value,
        {"scheme", "locator", "digest", "media_type", "size"},
        "object",
    )
    digest = document["digest"]
    media_type = document["media_type"]
    size = document["size"]
    if digest is not None and not isinstance(digest, str):
        raise ValueError("object digest must be text or null")
    if media_type is not None and not isinstance(media_type, str):
        raise ValueError("object media type must be text or null")
    if size is not None and type(size) is not int:
        raise ValueError("object byte size must be integer or null")
    return CitedObjectReference(
        _string(document["scheme"], "object scheme"),
        _string(document["locator"], "object locator"),
        digest,
        media_type,
        size,
    )


def _object(value: object, role: str) -> dict[str, object]:
    if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
        raise ValueError(f"{role} must be an object")
    return cast("dict[str, object]", value)


def _exact_object(value: object, fields: set[str], role: str) -> dict[str, object]:
    result = _object(value, role)
    if set(result) != fields:
        raise ValueError(f"{role} fields are not exact")
    return result


def _string(value: object, role: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{role} must be text")
    return value
