"""Object reachability of one working store, by role (S7 7.4.8).

An object is reachable when a row of the store owns it through a declared role
field (`awere.storage.record_roles`), or when the role fields of an owned
document own it (checkpoint documents, framework states, snapshot documents and
evidence records, each validated before its roles are read). An object's pages
are the object store's own layer: collection keeps every page of a kept object. A value that only has the shape of an
object reference, inside an inline payload, metadata, changes or component
state, keeps nothing alive.

Every table of the store's database declares how its rows own objects
(`record_roles.TABLES`); a store with an undeclared table is refused rather than
collected. The run-level rules live in `awere.runs.gc`.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator

from awere.base.canonical import require_canonical_json
from awere.storage.composition.local import LocalStorage
from awere.storage.objects.store import OBJECT_SCHEME, Garbage
from awere.storage.record_roles import (
    TABLES,
    Reader,
    Root,
    document_reader,
    journal_roots,
    metadata_roots,
)
from awere.values.common import CitedObjectReference
from awere.values.errors import StorageConflictError


def owned_digests(storage: LocalStorage) -> frozenset[str]:
    """Hex digests of every object the store's rows own, with their closure.

    Collection deletes data, so every owned document is validated before its
    roles are read.

    Raises:
        StorageConflictError: A table of the store declares no roles, a journal
            record type is not one AWERE writes, an owned document is invalid,
            or a reachable structural object is missing or corrupt.
    """
    connection = storage.sqlite_connection
    tables = [
        str(row[0])
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' "
            "AND name NOT GLOB 'sqlite_*' ORDER BY name"
        )
    ]
    undeclared = sorted(set(tables) - set(TABLES))
    if undeclared:
        raise StorageConflictError(
            "store tables declare no object roles; garbage collection is refused",
            details={"tables": tuple(undeclared)},
        )
    read = _validated(document_reader(storage.objects))
    found: list[Root] = []
    for table in tables:
        if TABLES[table].family is None:
            continue
        for row in connection.execute(f'SELECT * FROM "{table}"'):
            found.extend(_row_roots(storage, table, row, read))
    return frozenset(_closure(storage, found))


def _row_roots(
    storage: LocalStorage, table: str, row: sqlite3.Row, read: Reader
) -> list[Root]:
    """Objects one row owns through its declared columns and role fields."""
    declared = TABLES[table]
    found: list[Root] = []
    for column in declared.columns:
        raw = row[column]
        if raw is None:
            continue
        data = raw.encode() if isinstance(raw, str) else bytes(raw)
        document = require_canonical_json(data)
        if declared.family == "journal_record":
            found.extend(
                journal_roots(
                    str(row["record_type"]),
                    document,
                    StorageConflictError,
                    read,
                    version=int(row["record_version"]),
                )
            )
        else:
            found.extend(
                metadata_roots(str(row["kind"]), document, StorageConflictError, read)
            )
    return found


def _validated(read: Reader) -> Reader:
    """Refuse collection when an owned document does not validate."""

    def validated(kind: str, cited_object: CitedObjectReference) -> object:
        try:
            return read(kind, cited_object)
        except Exception as error:
            raise StorageConflictError(
                f"an owned {kind} document is missing or invalid; "
                "garbage collection is refused",
                details={"digest": cited_object.locator},
            ) from error

    return validated


def _closure(storage: LocalStorage, found: list[Root]) -> set[str]:
    """Hex digests of the owned store objects."""
    return {
        cited_object.locator.removeprefix("sha256:")
        for _, cited_object in found
        if cited_object.scheme == OBJECT_SCHEME
    }


def stored_objects(storage: LocalStorage) -> Iterator[tuple[str, int]]:
    """`(hex digest, size)` of every object the store holds (its own enumeration)."""
    return storage.objects.stored_objects()


def collect_garbage(
    storage: LocalStorage, owned: frozenset[str], *, delete: bool
) -> Garbage:
    """Objects of the store that `owned` (hex digests) neither is nor uses.

    The object store finds them along its own pages and index nodes
    (`LocalObjectStore.collect_garbage`); with `delete` they are removed.
    """
    return storage.objects.collect_garbage(owned, delete=delete)


__all__ = [
    "collect_garbage",
    "owned_digests",
    "stored_objects",
]
