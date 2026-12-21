"""Damage to the object rows of a working store, as a disk or a stray writer could
cause it, for tests of what the store's readers refuse."""

from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path

from awere.storage.objects.store import LocalObjectStore
from awere.values.common import CitedObjectReference


def _digest(digest: str) -> bytes:
    return bytes.fromhex(digest.removeprefix("sha256:"))


def replace_row(store_root: Path, digest: str, data: bytes) -> None:
    """Give the committed row of `digest` other bytes, behind the trigger's back."""
    connection = sqlite3.connect(store_root / "metadata.sqlite")
    try:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute("DROP TRIGGER objects_no_update")
        changed = connection.execute(
            "UPDATE objects SET data = ? WHERE digest = ?", (data, _digest(digest))
        ).rowcount
        assert changed == 1, f"no committed row of {digest}"
        connection.execute(
            "CREATE TRIGGER objects_no_update BEFORE UPDATE ON objects "
            "BEGIN SELECT RAISE(ABORT, 'objects are immutable'); END"
        )
        connection.execute("COMMIT")
    finally:
        connection.close()


def delete_row(store_root: Path, digest: str) -> None:
    """Remove the committed row of `digest`."""
    connection = sqlite3.connect(store_root / "metadata.sqlite")
    try:
        with connection:
            connection.execute(
                "DELETE FROM objects WHERE digest = ?", (_digest(digest),)
            )
    finally:
        connection.close()


def held_objects(store_root: Path) -> dict[str, str]:
    """Every object the store holds, rows and files: hex digest to the SHA-256 of the
    bytes read (reading refuses an object that differs from its digest)."""
    store = LocalObjectStore(store_root, read_only=True)
    try:
        return {
            name: hashlib.sha256(
                store.get(
                    CitedObjectReference(
                        "awere-object",
                        f"sha256:{name}",
                        digest=f"sha256:{name}",
                        size=size,
                    )
                )
            ).hexdigest()
            for name, size in store.stored_objects()
        }
    finally:
        store.close()
