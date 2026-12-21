"""Author snapshots and their stored form (S5 5.7.4, S7 7.11.1).

To the framework a snapshot is a set of named entries, each `json` (a portable
value) or `binary` (an object with its media type). It stores every entry,
returns every entry on restore and parses none. A host may send an entry as
`unchanged{entry_id}`, which the framework resolves against the host's baseline.

The stored snapshot is one `awere.snapshot` document (`SNAPSHOT_MEDIA`) that
names each entry's kind and object: a JSON entry is stored as the object of its
value's canonical bytes (`application/json`), a binary entry is its own object.
Unchanged entries therefore cost nothing on disk, and the store pages large
objects internally (notes/ARCHITECTURE.md §9). The document owns the entries' objects by role
(`awere.storage.record_roles`).

These types are the controller's own; a host pool converts its wire entries.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import cast

from awere.base.canonical import canonical_bytes, require_canonical_json
from awere.base.digest import sha256_text
from awere.base.versions import check_version
from awere.storage.record_roles import (
    SNAPSHOT_FORMAT,
    SNAPSHOT_MEDIA_TYPE,
)
from awere.values.common import CitedObjectReference
from awere.values.storage import ObjectStore

SNAPSHOT_MEDIA = SNAPSHOT_MEDIA_TYPE
SNAPSHOT_FORMAT_NAME, SNAPSHOT_FORMAT_VERSION = SNAPSHOT_FORMAT
"""The current `awere.snapshot` format."""
JSON_MEDIA = "application/json"
"""The media type of the stored object of a JSON entry."""
OBJECT_SCHEME = "awere-object"


@dataclass(frozen=True, slots=True)
class JsonEntry:
    """`json{value}`: a portable value."""

    value: object


@dataclass(frozen=True, slots=True)
class BinaryEntry:
    """`binary{object}`: an object of the store with its media type."""

    digest: str
    size: int
    media_type: str = "application/octet-stream"


@dataclass(frozen=True, slots=True)
class UnchangedEntry:
    """`unchanged{entry_id}`: the baseline's entry under the same key."""

    entry_id: str


type Entry = JsonEntry | BinaryEntry
type SnapshotValue = JsonEntry | BinaryEntry | UnchangedEntry
type Entries = dict[str, Entry]


class SnapshotViolation(ValueError):
    """An `unchanged` entry does not match the baseline: a protocol violation."""


def _reference(entry: BinaryEntry) -> dict[str, object]:
    return {"digest": entry.digest, "media_type": entry.media_type, "size": entry.size}


def entry_id(entry: Entry) -> str:
    """The entry id of S5 5.7.4: the S1 digest of the canonical encoding of the
    entry, kind included (as `awere.base.protocol.snapshot.entry_id` computes it
    for wire entries)."""
    match entry:
        case JsonEntry(value=value):
            return sha256_text(canonical_bytes({"kind": "json", "value": value}))
        case BinaryEntry():
            return sha256_text(
                canonical_bytes({"kind": "binary", "object": _reference(entry)})
            )
    raise TypeError(entry)


def resolve(
    entries: Mapping[str, SnapshotValue],
    baseline: Mapping[str, object],
    entry_id_of: Callable[[str, Entry], str] | None = None,
) -> Entries:
    """Replace every `unchanged` entry by the baseline entry with that id.

    `entry_id_of(name, entry)` gives the id of a baseline entry (`SnapshotMemo`
    knows them); by default it is computed.

    Raises:
        SnapshotViolation: no baseline entry for the key, or another entry id
            (S5 5.7.4 item 4).
    """
    resolved: Entries = {}
    for key, entry in entries.items():
        if isinstance(entry, UnchangedEntry):
            held = baseline.get(key)
            if not isinstance(held, (JsonEntry, BinaryEntry)):
                raise SnapshotViolation(
                    f"entry {key!r} is unchanged against no baseline"
                )
            held_id = entry_id(held) if entry_id_of is None else entry_id_of(key, held)
            if held_id != entry.entry_id:
                raise SnapshotViolation(
                    f"entry {key!r} is unchanged against another baseline entry id"
                )
            resolved[key] = held
        else:
            resolved[key] = entry
    return resolved


def entry_cited_object(digest: str, size: int, media_type: str) -> CitedObjectReference:
    return CitedObjectReference(
        OBJECT_SCHEME, digest, digest=digest, media_type=media_type, size=size
    )


def snapshot_document(objects: ObjectStore, entries: Entries) -> dict[str, object]:
    """The `awere.snapshot` document of resolved entries, storing the object of
    each JSON entry. A binary entry's object must already be in the store (the
    host transfers only what the store lacks, S5 5.10)."""
    stored: dict[str, object] = {}
    for key, entry in sorted(entries.items()):
        match entry:
            case JsonEntry(value=value):
                ref = objects.put(canonical_bytes(value), media_type=JSON_MEDIA)
                stored[key] = {
                    "kind": "json",
                    "object": {
                        "digest": ref.digest,
                        "media_type": JSON_MEDIA,
                        "size": ref.size,
                    },
                }
            case BinaryEntry():
                stored[key] = {"kind": "binary", "object": _reference(entry)}
    return {
        "format": SNAPSHOT_FORMAT_NAME,
        "version": SNAPSHOT_FORMAT_VERSION,
        "entries": stored,
    }


def store_snapshot(objects: ObjectStore, entries: Entries) -> CitedObjectReference:
    """Store a resolved snapshot as an `awere.snapshot` document; return it."""
    return objects.put(
        canonical_bytes(snapshot_document(objects, entries)),
        media_type=SNAPSHOT_MEDIA,
    )


def read_document(data: bytes) -> dict[str, object]:
    """A stored snapshot document, checked for its format.

    Raises:
        ValueError: not an `awere.snapshot` of this version.
    """
    document = require_canonical_json(data)
    check_version(document, SNAPSHOT_FORMAT_NAME)
    assert isinstance(document, dict)
    if set(document) != {"format", "version", "entries"} or not isinstance(
        document["entries"], dict
    ):
        raise ValueError("snapshot document fields are not exact")
    return cast(dict[str, object], document)


def load_snapshot(objects: ObjectStore, snapshot: CitedObjectReference) -> Entries:
    """Read a stored snapshot back as entries for `restore`. The value of each JSON
    entry is read from its object; binary entries are references only.

    Raises:
        ValueError: not a stored snapshot of this release; an entry manifest of
            unsupported versions are refused with the shared version message.
    """
    return _load(objects, snapshot)[0]


def _load(
    objects: ObjectStore, snapshot: CitedObjectReference
) -> tuple[Entries, dict[str, dict[str, object]]]:
    if snapshot.media_type != SNAPSHOT_MEDIA:
        raise ValueError("not an awere.snapshot document: unsupported media type")
    document = read_document(objects.get_document(snapshot))
    result: Entries = {}
    references: dict[str, dict[str, object]] = {}
    for key, raw in sorted(cast(Mapping[str, object], document["entries"]).items()):
        item = cast(Mapping[str, object], raw)
        reference = cast(Mapping[str, object], item["object"])
        digest = cast(str, reference["digest"])
        size = cast(int, reference["size"])
        media_type = cast(str, reference["media_type"])
        references[key] = {"digest": digest, "media_type": media_type, "size": size}
        if item["kind"] == "json":
            data = objects.get_document(entry_cited_object(digest, size, media_type))
            result[key] = JsonEntry(_thaw(require_canonical_json(data)))
        elif item["kind"] == "binary":
            result[key] = BinaryEntry(digest, size, media_type)
        else:
            raise ValueError(f"snapshot entry {key!r} has an unknown kind")
    return result, references


def _thaw(value: object) -> object:
    if isinstance(value, Mapping):
        return {key: _thaw(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_thaw(item) for item in value]
    return value


_JSON_ID_PREFIX = b'{"kind":"json","value":'


@dataclass(slots=True)
class _Stored:
    entry: Entry
    entry_id: str | None
    object: dict[str, object]


class SnapshotMemo:
    """The entries a host's baseline holds as the framework stored them: per name, the
    entry, its id and the reference of its object.

    An entry that the framework resolved from the baseline (`unchanged` on the
    wire) is the same object as the baseline's, so its id and stored object are
    taken from here: an unchanged entry is neither encoded, hashed nor stored again
    at the next capture.
    """

    def __init__(self) -> None:
        self._held: dict[str, _Stored] = {}

    def clear(self) -> None:
        self._held = {}

    def entry_id(self, name: str, entry: Entry) -> str:
        held = self._held.get(name)
        if held is None or held.entry is not entry:
            return entry_id(entry)
        if held.entry_id is None:
            held.entry_id = entry_id(entry)
        return held.entry_id

    def entry_ids(self, entries: Entries) -> dict[str, str]:
        """The entry id of each key (`snapshot_entry_ids`), from the memo when it can."""
        return {
            key: self.entry_id(key, entry) for key, entry in sorted(entries.items())
        }

    def store(self, objects: ObjectStore, entries: Entries) -> CitedObjectReference:
        """Store resolved entries as an `awere.snapshot` document (`store_snapshot`)
        and make them the memo."""
        held: dict[str, _Stored] = {}
        stored: dict[str, object] = {}
        for key, entry in sorted(entries.items()):
            known = self._held.get(key)
            if known is not None and known.entry is entry:
                item = known
            elif isinstance(entry, JsonEntry):
                data = canonical_bytes(entry.value)
                ref = objects.put(data, media_type=JSON_MEDIA)
                item = _Stored(
                    entry,
                    sha256_text(_JSON_ID_PREFIX + data + b"}"),
                    {"digest": ref.digest, "media_type": JSON_MEDIA, "size": len(data)},
                )
            else:
                item = _Stored(entry, entry_id(entry), _reference(entry))
            held[key] = item
            stored[key] = {
                "kind": "json" if isinstance(entry, JsonEntry) else "binary",
                "object": item.object,
            }
        document = {
            "format": SNAPSHOT_FORMAT_NAME,
            "version": SNAPSHOT_FORMAT_VERSION,
            "entries": stored,
        }
        cited_object = objects.put(canonical_bytes(document), media_type=SNAPSHOT_MEDIA)
        self._held = held
        return cited_object

    def load(self, objects: ObjectStore, snapshot: CitedObjectReference) -> Entries:
        """Read a stored snapshot for `restore` (`load_snapshot`) and make it the memo."""
        entries, references = _load(objects, snapshot)
        self._held = {
            key: _Stored(entry, None, references[key]) for key, entry in entries.items()
        }
        return entries


def snapshot_entry_ids(entries: Entries) -> dict[str, str]:
    """The entry id of each key."""
    return {key: entry_id(entry) for key, entry in sorted(entries.items())}
