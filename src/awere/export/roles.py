"""Owned objects of exported records, selected by declared role (S7 7.2, 7.4).

A run export or checkpoint file embeds exactly the objects that its records own
through a declared role field, with their structural closure. The role fields
are declared once, in `awere.storage.record_roles`, for export, verification,
derivation, the source-mode driver and garbage
collection alike. Every other value, including inline message payloads,
metadata, controls and component state, stays exact data even when it has the
shape of an object reference: it is never collected, never resolved and never
makes an export fail.

Construction and verification use the same functions, so a verifier derives the
owned object set from the verified records and requires it to equal the
embedded object table, role for role. Owned documents whose content owns
further objects (framework states, state views) are
read through `document_reader`, which validates them as their readers do.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterator, Mapping, Sequence
from typing import cast

from awere.base.canonical import canonical_bytes, require_canonical_json
from awere.schemas.documents import (
    TREE_MAX_DEPTH,
    TREE_MAX_ENTRIES,
    TREE_MAX_PATH_BYTES,
)
from awere.storage import record_roles as _registry
from awere.storage.objects.store import OBJECT_SCHEME
from awere.storage.record_roles import ROLES, Reader, Root
from awere.values.common import CitedObjectReference, FrozenMap
from awere.values.storage import ObjectStore, cited_object_document

_SCRATCH_CACHE_KIB = 8 * 1024
"""Page cache of a scratch closure database; its pages spill to disk."""

__all__ = [
    "ROLES",
    "OwnedObjects",
    "Root",
    "document_reader",
    "family_roots",
    "journal_roots",
    "metadata_roots",
]


def document_reader(objects: ObjectStore, *, check_trees: bool = False) -> Reader:
    """Read owned documents of `objects`, validated as their own readers do."""
    read = _registry.document_reader(objects)
    if not check_trees:
        return read
    tree_kind = _registry.DIRECTORY_TREE_DOCUMENT
    summaries: dict[CitedObjectReference, tuple[int, int, int, bool]] = {}

    def summarize(ref: CitedObjectReference, depth: int) -> tuple[int, int, int]:
        if ref.media_type != _registry.DIRECTORY_TREE_MEDIA_TYPE:
            raise ValueError("directory tree reference has the wrong media type")
        if depth > TREE_MAX_DEPTH:
            raise ValueError(f"directory tree is deeper than {TREE_MAX_DEPTH} levels")
        if ref not in summaries:
            tree = cast(Mapping[str, object], read(tree_kind, ref))
            nodes = cast(Sequence[Mapping[str, object]], tree["nodes"])
            count, paths, height = len(nodes), 0, 1
            for node in nodes:
                length = len(cast(str, node["name"]).encode("utf-8"))
                paths += length
                if node["kind"] == "directory":
                    child = _registry.directory_child(node["tree"])
                    entries, child_paths, child_height = summarize(child, depth + 1)
                    count += entries
                    paths += child_paths + entries * (length + 1)
                    height = max(height, child_height + 1)
            if count > TREE_MAX_ENTRIES or paths > TREE_MAX_PATH_BYTES:
                raise ValueError("directory tree exceeds the entry or path-byte limit")
            summaries[ref] = count, paths, height, "mode" in tree
        count, paths, height, present = summaries[ref]
        if not present and depth > 1:
            raise ValueError(
                "directory tree includes a subdirectory that did not exist"
            )
        if depth + height - 1 > TREE_MAX_DEPTH:
            raise ValueError(f"directory tree is deeper than {TREE_MAX_DEPTH} levels")
        return count, paths, height

    def checked(kind: str, ref: CitedObjectReference) -> object:
        result = read(kind, ref)
        if kind == tree_kind:
            summarize(ref, 1)
        return result

    return checked


def journal_roots(
    record_type: str,
    payload: object,
    error: Callable[[str], Exception],
    read: Reader | None = None,
    *,
    version: int | None = None,
) -> list[Root]:
    """Role roots of one journal record, by its declared record type and version."""
    return _registry.journal_roots(record_type, payload, error, read, version=version)


def metadata_roots(
    kind: str,
    payload: object,
    error: Callable[[str], Exception],
    read: Reader | None = None,
) -> list[Root]:
    """Locks and a starting checkpoint a run or attempt record owns."""
    return _registry.metadata_roots(kind, payload, error, read)


def family_roots(
    kind: str,
    document: object,
    error: Callable[[str], Exception],
    read: Reader | None = None,
) -> list[Root]:
    """Role roots of one exported store-table record, by record family."""
    return _registry.family_roots(kind, document, error, read)


class OwnedObjects:
    """Owned object closure with each object's media types and roles.

    Objects are added through role roots; their structural dependencies inherit
    their role here. References with another scheme are external citations:
    listed, never resolved.

    The closure lives in a private scratch database with a bounded page cache.
    For sealed exports the database and SQLite temporary tables stay in memory. Each
    object remembers the `origin` that was current when it was first added
    (the index of the store an exporter reads it from).
    """

    def __init__(
        self,
        objects: ObjectStore,
        error: Callable[[str], Exception],
        *,
        verify: bool = True,
        sealed: bool = False,
    ) -> None:
        self.source = objects
        self.origin = 0
        self._error = error
        self._verify = verify
        self.external: dict[bytes, dict[str, object]] = {}
        # An empty file name is a private temporary database on disk for unsealed exports.
        self._db = (
            sqlite3.connect(":memory:", check_same_thread=False)
            if sealed
            else sqlite3.connect("", check_same_thread=False)
        )
        if sealed:
            self._db.execute("PRAGMA temp_store = MEMORY")
        self._db.execute(f"PRAGMA cache_size = -{_SCRATCH_CACHE_KIB}")
        self._db.execute(
            "CREATE TABLE owned (digest TEXT PRIMARY KEY, size INTEGER, "
            "media_types BLOB, roles BLOB, origin INTEGER) WITHOUT ROWID"
        )

        # A later catch-up, possibly in another attempt, may repeat any commit.
        self._db.execute(
            "CREATE TABLE commits (attempt TEXT, ordinal INTEGER, execution TEXT UNIQUE, "
            "name TEXT, ticks TEXT, PRIMARY KEY (attempt, ordinal)) WITHOUT ROWID"
        )

    def add_commit(
        self, attempt: str, ordinal: int, execution: str, name: str, t: int
    ) -> None:
        """Index commit order without retaining the journal in memory."""
        try:
            self._db.execute(
                "INSERT INTO commits VALUES (?, ?, ?, ?, ?)",
                (attempt, ordinal, execution, name, str(t)),
            )
        except sqlite3.IntegrityError as error:
            raise self._error("duplicate committed execution") from error

    def commits(self, attempt: str) -> Iterator[tuple[str, str, int]]:
        for execution, name, ticks in self._db.execute(
            "SELECT execution, name, ticks FROM commits WHERE attempt=? ORDER BY ordinal",
            (attempt,),
        ):
            yield execution, name, int(ticks)

    def close(self) -> None:
        """Release the scratch database."""
        self._db.close()

    def __enter__(self) -> OwnedObjects:
        return self

    def __exit__(self, *unused: object) -> None:
        self.close()

    def __len__(self) -> int:
        return int(self._db.execute("SELECT COUNT(*) FROM owned").fetchone()[0])

    def add_all(self, roots: list[Root]) -> None:
        """Add every root of one record."""
        for role, cited_object in roots:
            self.add(role, cited_object)

    def add(self, role: str, cited_object: CitedObjectReference) -> None:
        """Add one owned object and its closure under `role`."""
        if role not in ROLES:
            raise self._error(f"unknown object role {role!r}")
        document = cited_object_document(cited_object)
        if cited_object.scheme != OBJECT_SCHEME:
            if cited_object.digest is None or cited_object.size is None:
                raise self._error(
                    "external object references require digest and byte size"
                )
            self.external[canonical_bytes(document)] = document
            return
        if cited_object.digest != cited_object.locator or cited_object.size is None:
            raise self._error("embedded object reference is not canonical")
        row = self._db.execute(
            "SELECT size, media_types, roles FROM owned WHERE digest = ?",
            (cited_object.locator,),
        ).fetchone()
        if row is None:
            if self._verify:
                self.source.verify(cited_object)
            media: set[str] = set()
            roles: set[str] = set()
        else:
            if row[0] != cited_object.size:
                raise self._error("one content address claims conflicting object sizes")
            media = set(cast(list[str], require_canonical_json(row[1])))
            roles = set(cast(list[str], require_canonical_json(row[2])))
        changed = row is None or role not in roles
        roles.add(role)
        if cited_object.media_type is not None and cited_object.media_type not in media:
            media.add(cited_object.media_type)
            changed = True
        if changed:
            self._db.execute(
                "INSERT INTO owned VALUES (?, ?, ?, ?, ?) ON CONFLICT(digest) DO "
                "UPDATE SET media_types = excluded.media_types, "
                "roles = excluded.roles",
                (
                    cited_object.locator,
                    cited_object.size,
                    canonical_bytes(sorted(media)),
                    canonical_bytes(sorted(roles)),
                    self.origin,
                ),
            )

    def rows(self) -> Iterator[tuple[str, int, int]]:
        """`(digest, size, origin)` of every owned object, in digest order."""
        for digest, size, origin in self._db.execute(
            "SELECT digest, size, origin FROM owned ORDER BY digest"
        ):
            yield str(digest), int(size), int(origin)

    def documents(self, path: Callable[[str], str]) -> Iterator[dict[str, object]]:
        """Canonical embedded-object table, sorted by digest, streamed."""
        for digest, size, media, roles in self._db.execute(
            "SELECT digest, size, media_types, roles FROM owned ORDER BY digest"
        ):
            yield {
                "digest": digest,
                "size": size,
                "media_types": tuple(cast(list[str], require_canonical_json(media))),
                "roles": tuple(cast(list[str], require_canonical_json(roles))),
                "path": path(digest),
            }

    def external_documents(self) -> tuple[FrozenMap, ...]:
        """External citations in role fields, in canonical order."""
        return tuple(FrozenMap(value) for _, value in sorted(self.external.items()))
