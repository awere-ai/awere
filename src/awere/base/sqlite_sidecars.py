"""Choose a read-only SQLite mode without opening the database."""

import os
from pathlib import Path


def _size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


class Sidecars:
    """The rollback journal, WAL and WAL index for a SQLite database."""

    def __init__(self, path: Path) -> None:
        self.wal = path.with_name(path.name + "-wal")
        self.shm = path.with_name(path.name + "-shm")
        self.journal = path.with_name(path.name + "-journal")

    @property
    def wal_bytes(self) -> int:
        return _size(self.wal)

    @property
    def wal_index(self) -> bool:
        return os.path.lexists(self.shm)

    @property
    def rollback_journal(self) -> bool:
        return _size(self.journal) > 0

    def read_mode(self) -> tuple[str | None, str | None]:
        """The SQLite URI query, or the sidecar condition that requires recovery."""
        if self.rollback_journal:
            return None, "a rollback journal"
        if self.wal_index:
            return "mode=ro", None
        if self.wal_bytes:
            return None, "a write-ahead log without its index"
        return "mode=ro&immutable=1", None
