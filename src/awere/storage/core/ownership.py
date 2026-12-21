"""Internal protocol shared by root-owned and transaction-bound store views."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from typing import Protocol

from awere.values.storage import JournalRecord, ObjectStore


class StoreOwner(Protocol):
    """Minimum transaction and object capabilities required by store views."""

    @property
    def sqlite_connection(self) -> sqlite3.Connection:
        """The owner’s configured SQLite connection."""

    @property
    def objects(self) -> ObjectStore:
        """The sibling immutable object store."""

    def execute_write[T](self, operation: Callable[[], T]) -> T:
        """Run a database mutation in the applicable explicit transaction."""

    def require_durable(self) -> None:
        """Make the current or next transaction durable at its commit."""

    def observe(self, layer: str, duration_ns: int) -> None:
        """Report one framework timing span to the attached observer."""

    def require_open(self) -> None:
        """Reject use after owner or transaction closure."""

    # Derived-index notification. The composition owner supplies it so the
    # journal repository never imports the index built over it.
    def journal_appended(self, record: JournalRecord) -> None:
        """Advance derived journal indexes inside the append transaction."""
