"""Disk-backed inventories for streaming a run export."""

import sqlite3

from . import canonical


class ObjectIndex:
    """The listed rows, derived ownership, and decoded structural documents."""

    def __init__(self, sealed=False):
        # SQLite's empty filename creates a private temporary database.
        self.db = sqlite3.connect(":memory:" if sealed else "")
        if sealed:
            self.db.execute("PRAGMA temp_store = MEMORY")
        self.db.execute("PRAGMA cache_size = -8192")
        self.db.executescript("""
            CREATE TABLE objects (
                digest TEXT PRIMARY KEY, row BLOB, media BLOB, roles BLOB
            ) WITHOUT ROWID;
            CREATE TABLE documents (
                digest TEXT PRIMARY KEY, document BLOB
            ) WITHOUT ROWID;
            CREATE TABLE visited (
                digest TEXT, kind TEXT, PRIMARY KEY (digest, kind)
            ) WITHOUT ROWID;
        """)

    def close(self):
        self.db.close()

    def insert(self, row):
        cursor = self.db.execute(
            "INSERT OR IGNORE INTO objects (digest, row) VALUES (?, ?)",
            (row["digest"], canonical.encode(row)),
        )
        return cursor.rowcount == 1

    def get(self, digest):
        row = self.db.execute(
            "SELECT row FROM objects WHERE digest = ?", (digest,)
        ).fetchone()
        return canonical.decode(row[0]) if row else None

    def values(self):
        for (row,) in self.db.execute("SELECT row FROM objects ORDER BY digest"):
            yield canonical.decode(row)

    def owned_count(self):
        return self.db.execute(
            "SELECT COUNT(*) FROM objects WHERE roles IS NOT NULL"
        ).fetchone()[0]

    def own(self, digest, media_type, role):
        ownership = self.ownership(digest)
        media, roles = ownership if ownership else ([], [])
        if role in roles and (media_type is None or media_type in media):
            return
        if media_type is not None and media_type not in media:
            media.append(media_type)
        if role not in roles:
            roles.append(role)
        self.db.execute(
            "UPDATE objects SET media = ?, roles = ? WHERE digest = ?",
            (canonical.encode(sorted(media)), canonical.encode(sorted(roles)), digest),
        )

    def ownership(self, digest):
        row = self.db.execute(
            "SELECT media, roles FROM objects WHERE digest = ?", (digest,)
        ).fetchone()
        if row and row[1]:
            return canonical.decode(row[0]), canonical.decode(row[1])
        return None

    def visit(self, digest, kind):
        """Return whether this is the first walk of an owned document."""
        cursor = self.db.execute(
            "INSERT OR IGNORE INTO visited VALUES (?, ?)", (digest, kind)
        )
        return cursor.rowcount == 1


class Documents:
    """The verified checkpoints and framework states, loaded on demand."""

    def __init__(self, objects):
        self.db = objects.db

    def __setitem__(self, digest, document):
        self.db.execute(
            "INSERT OR REPLACE INTO documents VALUES (?, ?)",
            (digest, canonical.encode(document)),
        )

    def get(self, digest, default=None):
        row = self.db.execute(
            "SELECT document FROM documents WHERE digest = ?", (digest,)
        ).fetchone()
        return canonical.decode(row[0]) if row else default

    def __getitem__(self, digest):
        document = self.get(digest)
        if document is None:
            raise KeyError(digest)
        return document

    def items(self):
        for digest, data in self.db.execute("SELECT * FROM documents ORDER BY digest"):
            yield digest, canonical.decode(data)
