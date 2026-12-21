"""Digests `sha256:<64 lowercase hex>` (S1 1.7): the framework's one place
to make and to recognise them.

`sha256_text` (bytes) comes from `awere.base.canonical`, a deliberate copy (ARCHITECTURE
section 3); the rest is the framework's own. A reader whose refusal says more than "not a digest" keeps its own text
and tests the form with `is_digest`.
"""

from __future__ import annotations

import hashlib
import os
import re
from typing import BinaryIO

from awere.base.canonical import canonical_bytes, sha256_text

PREFIX = "sha256:"
"""What every digest starts with."""
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
"""The form of a digest, for `fullmatch`."""
CHUNK = 1 << 20
"""How much of a file or stream is hashed at a time."""


def is_digest(text: str) -> bool:
    """Whether `text` is `sha256:` and 64 lowercase hexadecimal digits."""
    return DIGEST.fullmatch(text) is not None


def canonical_digest(value: object) -> str:
    """The digest of `value`'s canonical JSON bytes (S1 1.4, 1.7)."""
    return sha256_text(canonical_bytes(value))


def stream_digest(stream: BinaryIO) -> tuple[str, int]:
    """The digest and the size of what `stream` holds from its position on."""
    hasher = hashlib.sha256()
    size = 0
    while chunk := stream.read(CHUNK):
        hasher.update(chunk)
        size += len(chunk)
    return PREFIX + hasher.hexdigest(), size


def file_digest(path: str | os.PathLike[str]) -> str:
    """The digest of the file at `path` (links are followed).

    Raises:
        OSError: The file cannot be opened or read.
    """
    with open(path, "rb") as stream:
        return stream_digest(stream)[0]


__all__ = [
    "CHUNK",
    "DIGEST",
    "PREFIX",
    "canonical_digest",
    "file_digest",
    "is_digest",
    "sha256_text",
    "stream_digest",
]
