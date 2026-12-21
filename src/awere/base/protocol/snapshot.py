"""Snapshot entries, entry ids and the host's baseline (spec S5 5.7.4).

A snapshot is a set of named entries, each `json` (a portable value) or `binary`
(an object with its media type). The framework stores and returns every entry
and parses none. An entry id is the S1 digest of the canonical encoding of the
entry, kind included, so that `unchanged` never hides a change. The baseline is
the snapshot most recently confirmed by `captured_ok` or restored by `restore`;
`unchanged{entry_id}` is resolved against it.
"""

from __future__ import annotations

from collections.abc import Mapping

from awere.base.canonical import canonical_bytes, sha256_text
from awere.base.generated import host_protocol_1 as wire
from awere.base.protocol.errors import ProtocolViolation

type Entries = dict[str, wire.SnapshotEntry]


def json_entry_id(value: object) -> str:
    """The entry id of a `json` entry holding `value`."""
    return sha256_text(canonical_bytes({"kind": "json", "value": value}))


def binary_entry_id(reference: wire.ObjectReference) -> str:
    """The entry id of a `binary` entry holding the object `reference`."""
    return sha256_text(
        canonical_bytes(
            {
                "kind": "binary",
                "object": {
                    "digest": reference.digest,
                    "media_type": reference.media_type,
                    "size": reference.size,
                },
            }
        )
    )


def entry_id(entry: wire.SnapshotEntry) -> str:
    """The entry id of an entry that carries content (not `unchanged`)."""
    match entry:
        case wire.SnapshotEntryJson(value=value):
            return json_entry_id(value)
        case wire.SnapshotEntryBinary(object=reference):
            return binary_entry_id(reference)
        case wire.SnapshotEntryUnchanged():
            raise ValueError("an unchanged entry has no content of its own")
    raise AssertionError(entry)


def references(snapshot: wire.Snapshot) -> list[wire.ObjectReference]:
    """The objects that a snapshot references, in entry order."""
    return [
        entry.object
        for entry in snapshot.entries.values()
        if isinstance(entry, wire.SnapshotEntryBinary)
    ]


def check_snapshot(snapshot: wire.Snapshot, *, allow_unchanged: bool) -> None:
    """No `unchanged` where none belongs (5.7.4)."""
    if allow_unchanged:
        return
    for key, entry in snapshot.entries.items():
        if isinstance(entry, wire.SnapshotEntryUnchanged):
            raise ProtocolViolation(
                "snapshot_invalid",
                f"entry {key!r}: unchanged is only valid in captured",
            )


class Baseline:
    """The entries that a host holds as its baseline (5.7.4 item 1)."""

    def __init__(self) -> None:
        self.entries: Entries = {}
        self._ids: dict[str, tuple[wire.SnapshotEntry, str]] = {}
        """The entry id of each baseline entry, once computed, with the entry: an
        entry that stays in the baseline is not hashed again at every capture."""

    def entry_id(self, key: str) -> str:
        """The entry id of the baseline entry `key`."""
        held = self.entries[key]
        known = self._ids.get(key)
        if known is not None and known[0] is held:
            return known[1]
        found = entry_id(held)
        self._ids[key] = (held, found)
        return found

    def resolve(self, snapshot: wire.Snapshot) -> Entries:
        """Replace each `unchanged` entry by the baseline entry of the same key.

        No baseline entry for the key, or a different entry id, is a
        `protocol_violation` (5.7.4 item 4).
        """
        resolved: Entries = {}
        for key, entry in snapshot.entries.items():
            if isinstance(entry, wire.SnapshotEntryUnchanged):
                held = self.entries.get(key)
                if held is None or self.entry_id(key) != entry.entry_id:
                    raise ProtocolViolation(
                        "unchanged_invalid",
                        f"entry {key!r} is unchanged against a baseline that "
                        + ("lacks it" if held is None else "has another entry id"),
                    )
                resolved[key] = held
            else:
                resolved[key] = entry
        return resolved

    def adopt(self, entries: Mapping[str, wire.SnapshotEntry]) -> None:
        """Make `entries` the baseline (after `captured_ok` or `restore`)."""
        self.entries = dict(entries)
        self._ids = {
            key: known
            for key, known in self._ids.items()
            if self.entries.get(key) is known[0]
        }
