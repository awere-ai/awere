"""Read and rewrite archive manifests whose growing lists are segmented.

Tests that inspect or tamper with an archive work on the expanded manifest:
every segmented list inlined. `collapse` writes the lists back as canonical
segments, so a test changes semantics, never the segment encoding.
"""

from __future__ import annotations

import hashlib
import json
import zipfile
from pathlib import Path

from awere.base.canonical import canonical_bytes
from awere.export.container import (
    MANIFEST_SEGMENT_RECORDS,
    OBJECT_SEGMENTS,
    RUN_LISTS,
    RUN_PREFIX,
)


def _lists(content: dict) -> list[tuple[dict, str, str]]:
    """(owner, key, segment prefix) of every segmented list of a content."""
    found = [(content, "objects", OBJECT_SEGMENTS)]
    for key, directory in RUN_LISTS.items():
        found.append((content["run"], key, f"{RUN_PREFIX}manifest/{directory}/"))
    return found


def expand(members: dict[str, bytes], content: dict) -> dict:
    """Inline every segmented list of `content` (in place) and return it."""
    for owner, key, _ in _lists(content):
        values = []
        for segment in owner[key]["segments"]:
            data = members[segment["path"]]
            values.extend(json.loads(line) for line in data.splitlines())
        owner[key] = values
    return content


def collapse(members: dict[str, bytes], content: dict) -> dict:
    """Write every inlined list back as segments (in place) and return `content`."""
    for owner, key, prefix in _lists(content):
        for name in [name for name in members if name.startswith(prefix)]:
            del members[name]
        values = owner[key]
        segments = []
        for start in range(0, len(values), MANIFEST_SEGMENT_RECORDS):
            chunk = values[start : start + MANIFEST_SEGMENT_RECORDS]
            data = b"".join(canonical_bytes(value) + b"\n" for value in chunk)
            path = f"{prefix}{len(segments) + 1:06d}.jsonl"
            members[path] = data
            segments.append(
                {
                    "path": path,
                    "digest": "sha256:" + hashlib.sha256(data).hexdigest(),
                    "size": len(data),
                    "count": len(chunk),
                }
            )
        owner[key] = {"count": len(values), "segments": segments}
    return content


def read_members(path: Path) -> dict[str, bytes]:
    with zipfile.ZipFile(path) as archive:
        return {name: archive.read(name) for name in archive.namelist()}


def read_content(path: Path) -> dict:
    """The expanded manifest content of an archive."""
    members = read_members(path)
    return expand(members, json.loads(members["run-export.json"])["content"])


def load_root(members: dict[str, bytes]) -> dict:
    """The archive root with its content expanded."""
    root = json.loads(members["run-export.json"])
    expand(members, root["content"])
    return root


def store_root(members: dict[str, bytes], root: dict) -> str:
    """Collapse, redigest and store an expanded root; return its content root."""
    from awere.values.common import Sha256Digest

    collapse(members, root["content"])
    root["content_root"] = Sha256Digest.from_bytes(
        canonical_bytes(root["content"])
    ).value
    members["run-export.json"] = canonical_bytes(root)
    return root["content_root"]
