"""The schema pool of an experiment directory (S7 7.4.1): `schemas/<id>/<major>.<minor>.json`.

The pool holds one read-only document per `(id, version)`, in its canonical encoding.
`awere install DIR` of a schema package fills it: each document of the package (checked
as `awere schema check` checks it) is added, a document identical to the one in the pool
is skipped, and a different document under an `(id, version)` the pool holds is refused
with `schema_conflict`. A document with a built-in id is refused (`schema_id_builtin`),
even an identical one. Vectors are not imported. Nothing is ever removed: `gc` keeps the
pool, which is small, because a later run spec may need any of its documents.

Planning resolves a schema reference from the built-ins, then from the pool. Where a
document came from is not recorded: a schema is its `(id, version)` and its digest.
"""

from __future__ import annotations

import os
import secrets
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from awere.base.canonical import JsonValue, canonical_bytes, parse_json_bytes
from awere.base.refusal import Refusal, RefusalClass
from awere.base.schema import Schema, Version, schema_digest
from awere.base.schema.model import parse_version
from awere.schemas.builtin import builtin_document, is_builtin

SUFFIX = ".json"
TEMPORARY_PREFIX = ".awere-tmp-"
INSTALL_FIX = "install the release that provides it: `awere install RELEASE_DIR`"


VALIDITY_CODES = frozenset({"schema_conflict", "release_index_mismatch"})
"""The schema refusal codes of the validity class: a different document under an
`(id, version)` that is recorded already. Every other schema code (a malformed package or
document, a built-in id, an unresolved reference) is of the engineering class
(S10 §10.1 and docs/reference/refusal-codes.md)."""


def refusal_class(code: str) -> RefusalClass:
    """The one class of the schema refusal code `code`, wherever it is refused."""
    return RefusalClass.VALIDITY if code in VALIDITY_CODES else RefusalClass.ENGINEERING


def schema_refusal(code: str, stopped: str, why: str, fix: str) -> Refusal:
    """The refusal of a schema code, with the code's one class."""
    if code in VALIDITY_CODES:
        return Refusal(code, stopped, why, fix, RefusalClass.VALIDITY)
    return Refusal(code, stopped, why, fix, RefusalClass.ENGINEERING)


class SchemaPoolError(ValueError):
    """A schema cannot enter the pool, or a pool document is not what its path says."""

    def __init__(self, code: str, why: str, fix: str) -> None:
        super().__init__(why)
        self.code = code
        self.why = why
        self.fix = fix


@dataclass(frozen=True, slots=True)
class PoolEntry:
    """One document of the pool."""

    id: str
    version: str
    digest: str
    path: Path

    @property
    def key(self) -> str:
        """`id@major.minor`, as a lock names it."""
        return f"{self.id}@{self.version}"


@dataclass(frozen=True, slots=True)
class Added:
    """One document that an import added, or found in the pool already."""

    id: str
    version: str
    digest: str
    added: bool


def _version(text: str) -> Version | None:
    try:
        return parse_version(text)
    except ValueError:
        return None


def check_importable(schema: Schema, where: str) -> None:
    """Refuse a document that never enters a pool: a built-in id
    (`schema_id_builtin`), or an id that cannot name a pool directory.

    Raises:
        SchemaPoolError: the document is refused.
    """
    if is_builtin(schema.id):
        raise SchemaPoolError(
            "schema_id_builtin",
            f"{where}: {schema.id} {schema.version} has the id of a schema built"
            " into the framework, which is never imported",
            f"remove the document from the package; the framework provides {schema.id}",
        )
    if "/" in schema.id or schema.id.startswith("."):
        raise SchemaPoolError(
            "schema_invalid",
            f"{where}: the id {schema.id!r} cannot name a pool directory",
            "use an id of dot-separated names",
        )


class SchemaPool:
    """The `schemas/` directory of an experiment directory."""

    def __init__(
        self, directory: Path, *, hidden: frozenset[str] = frozenset()
    ) -> None:
        self.directory = directory
        self.hidden = hidden

    def file(self, schema_id: str, version: Version | str) -> Path:
        """Where the document of `(schema_id, version)` is, or would be."""
        return self.directory / schema_id / f"{version}{SUFFIX}"

    def select(self, selector: str) -> tuple[PoolEntry, JsonValue]:
        """Read one installed document selected by ID or ID@VERSION."""
        schema_id, at, requested = selector.partition("@")
        version = _version(requested) if at else None
        if schema_id and "/" not in schema_id and not schema_id.startswith("."):
            if not at:
                directory = self.directory / schema_id
                self._check_links(self.directory, directory)
                versions = [
                    candidate
                    for path in directory.glob(f"*{SUFFIX}")
                    if path.is_file()
                    and path.relative_to(self.directory).as_posix() not in self.hidden
                    and (candidate := _version(path.stem)) is not None
                ]
                if len(versions) > 1:
                    versions.sort(key=lambda item: (item.major, item.minor))
                    raise SchemaPoolError(
                        "schema_ambiguous",
                        "the id matches "
                        + ", ".join(f"{schema_id}@{v}" for v in versions),
                        "choose an ID@VERSION from `awere list schemas`",
                    )
                version = versions[0] if versions else None
            if (
                version is not None
                and (document := self.get(schema_id, version)) is not None
            ):
                return PoolEntry(
                    schema_id,
                    str(version),
                    schema_digest(document),
                    self.file(schema_id, version),
                ), document
        raise SchemaPoolError(
            "schema_unknown",
            "no installed schema matches",
            "choose an ID@VERSION from `awere list schemas`",
        )

    @staticmethod
    def _check_links(*entries: Path) -> None:
        for entry in entries:
            if entry.is_symlink():
                raise SchemaPoolError(
                    "schema_invalid",
                    f"the pool entry {entry} is a symbolic link",
                    "remove the link and install the schema package again",
                )

    def get(self, schema_id: str, version: Version | str) -> JsonValue | None:
        """The document of `(schema_id, version)`, or None when the pool has none.

        Raises:
            SchemaPoolError: the file is not a document of that id and version.
        """
        if "/" in schema_id or schema_id.startswith("."):
            return None
        path = self.file(schema_id, version)
        if path.relative_to(self.directory).as_posix() in self.hidden:
            return None
        self._check_links(self.directory, path.parent, path)
        if not path.is_file():
            return None
        try:
            document = cast(JsonValue, parse_json_bytes(path.read_bytes()))
        except (OSError, ValueError) as error:
            raise SchemaPoolError(
                "schema_invalid",
                f"the pool document {path} cannot be read: {error}",
                "delete it and install the release that provides it",
            ) from None
        # The language itself is checked by the reader (planning names the pointer).
        if (
            not isinstance(document, dict)
            or document.get("id") != schema_id
            or document.get("version") != str(version)
        ):
            raise SchemaPoolError(
                "schema_invalid",
                f"the pool document {path} is not the document of {schema_id}"
                f" {version}",
                "delete it and install the release that provides it",
            )
        return document

    def entries(self) -> list[PoolEntry]:
        """Every document of the pool, by id and version."""
        found: list[PoolEntry] = []
        if self.directory.is_symlink():
            raise SchemaPoolError(
                "schema_invalid",
                f"the schema pool {self.directory} is a symbolic link",
                "remove the link and install the schema packages again",
            )
        if not self.directory.is_dir():
            return found
        for directory in sorted(self.directory.iterdir()):
            if (
                directory.is_symlink()
                or not directory.is_dir()
                or directory.name.startswith(".")
            ):
                continue
            for path in sorted(directory.glob(f"*{SUFFIX}")):
                version = _version(path.name.removesuffix(SUFFIX))
                if version is None:
                    continue
                document = self.get(directory.name, version)
                if document is None:
                    continue
                found.append(
                    PoolEntry(
                        directory.name, str(version), schema_digest(document), path
                    )
                )
        return sorted(
            found,
            key=lambda e: (e.id, *(int(part) for part in e.version.split("."))),
        )

    def files(self) -> list[tuple[str, Path]]:
        """`(relative path, file)` of every document, for an experiment export."""
        return [
            (f"{entry.id}/{entry.version}{SUFFIX}", entry.path)
            for entry in self.entries()
        ]

    def plan(self, schemas: Iterable[Schema], where: str) -> list[Added]:
        """What adding `schemas` would do, without writing.

        Raises:
            SchemaPoolError: a document has a built-in id (`schema_id_builtin`), or the
                pool holds another document under its `(id, version)`
                (`schema_conflict`).
        """
        result: list[Added] = []
        for schema in schemas:
            check_importable(schema, where)
            present = self.get(schema.id, schema.version)
            if present is not None and canonical_bytes(present) != canonical_bytes(
                schema.document
            ):
                raise SchemaPoolError(
                    "schema_conflict",
                    f"{where}: the pool holds another document for {schema.id}"
                    f" {schema.version}: the pool's has the digest"
                    f" {schema_digest(present)}, the new one {schema.digest}",
                    "a published (id, version) never changes: give the changed"
                    " document a new version, or use the document the pool holds",
                )
            result.append(
                Added(schema.id, str(schema.version), schema.digest, present is None)
            )
        return result

    def add(self, schemas: Sequence[Schema], where: str) -> list[Added]:
        """Add `schemas` to the pool: all of them or, when one is refused, none.

        Raises:
            SchemaPoolError: as `plan`, or a document could not be written.
        """
        planned = self.plan(schemas, where)
        for schema, item in zip(schemas, planned, strict=True):
            if item.added:
                self._write(schema)
        return planned

    def _write(self, schema: Schema) -> None:
        target = self.file(schema.id, schema.version)
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.parent / (
            f"{TEMPORARY_PREFIX}{os.getpid()}-{secrets.token_hex(4)}"
        )
        try:
            temporary.write_bytes(canonical_bytes(schema.document))
            temporary.chmod(0o444)
            try:
                os.link(temporary, target)
            except FileExistsError:
                present = self.get(schema.id, schema.version)
                if present is None or canonical_bytes(present) != canonical_bytes(
                    schema.document
                ):
                    raise SchemaPoolError(
                        "schema_conflict",
                        f"another import added {schema.id} {schema.version} with"
                        " another document",
                        "a published (id, version) never changes",
                    ) from None
        finally:
            temporary.unlink(missing_ok=True)


def carried_schemas(locked: Mapping[str, str]) -> dict[str, str]:
    """The schemas of a lock's `schemas` (`id@major.minor` → digest) that a run
    directory and a run export carry: every one but the built-ins."""
    found: dict[str, str] = {}
    for key, digest in locked.items():
        schema_id, _, text = key.rpartition("@")
        version = _version(text)
        builtin = builtin_document(schema_id, version) if version is not None else None
        if builtin is None:
            found[key] = digest
        elif schema_digest(builtin) != digest:
            raise SchemaPoolError(
                "schema_conflict",
                f"built-in schema {key} has a different digest",
                "plan with the published built-in schema",
            )
    return found
