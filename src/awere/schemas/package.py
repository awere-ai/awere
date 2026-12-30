"""Check the schema documents and vectors of a release (spec/schema/README.md, Releases)."""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import cast

from awere.base.canonical import JsonValue, parse_json_bytes
from awere.base.schema import (
    Schema,
    SchemaDocumentError,
    ValidationError,
    Version,
    schema_from_value,
    validate,
)
from awere.base.schema.compat import SchemaRef, minor_evolution_problem
from awere.base.schema_package import (
    SCHEMAS_DIRECTORY,
    VECTORS_DIRECTORY,
    VECTORS_FORMAT,
)
from awere.base.versions import check_version, find_version_error
from awere.schemas.builtin import is_builtin


@dataclass(frozen=True, slots=True)
class Problem:
    """One problem of a package: its code, the file and why."""

    code: str
    path: Path
    why: str
    pointer: str | None = None


@dataclass(frozen=True, slots=True)
class Document:
    """One file of `schemas/`: its schema, or why it is not a valid document."""

    path: Path
    schema: Schema | None
    pointer: str | None = None
    error: str | None = None
    code: str | None = None
    """A specific refusal code when it differs from `schema_invalid`."""


@dataclass(frozen=True, slots=True)
class PackageCheck:
    """What `check_package` found."""

    directory: Path
    name: str | None
    documents: tuple[Document, ...]
    problems: tuple[Problem, ...] = field(default=())

    @property
    def ok(self) -> bool:
        return not self.problems and all(d.schema is not None for d in self.documents)

    def schemas(self) -> list[Schema]:
        """The valid documents, in file order."""
        return [d.schema for d in self.documents if d.schema is not None]

    def first_problem(self) -> Problem | None:
        """The first problem: a document that is not valid, or a package problem."""
        for document in self.documents:
            if document.schema is None:
                return Problem(
                    document.code or "schema_invalid",
                    document.path,
                    document.error or "not a valid schema document",
                    document.pointer,
                )
        return self.problems[0] if self.problems else None

    def refusal_text(self) -> str | None:
        """The first problem as a refusal's why: the file, the pointer, the reason."""
        problem = self.first_problem()
        if problem is None:
            return None
        where = "" if problem.pointer is None else f" at {problem.pointer}"
        return f"{problem.path}{where}: {problem.why}"


def _read_document(path: Path) -> Document:
    try:
        value = cast(JsonValue, parse_json_bytes(path.read_bytes()))
    except (OSError, ValueError) as error:
        return Document(path, None, None, str(error))
    try:
        return Document(path, schema_from_value(value))
    except SchemaDocumentError as error:
        return Document(
            path,
            None,
            error.pointer or "/",
            error.reason,
            "version_unsupported" if find_version_error(error) else None,
        )
    except ValueError as error:
        return Document(path, None, None, str(error))


def _entries(directory: Path) -> list[Path]:
    """The entries of `directory`, but those whose name starts with `.` (`.git`,
    `.gitkeep`, `.DS_Store`), which a package ignores at every level."""
    if not directory.is_dir():
        return []
    return sorted(e for e in directory.iterdir() if not e.name.startswith("."))


def _duplicates(documents: list[Document]) -> Iterator[Problem]:
    seen: dict[tuple[str, str], Path] = {}
    for document in documents:
        schema = document.schema
        assert schema is not None
        key = (schema.id, str(schema.version))
        if key in seen:
            yield Problem(
                "schema_duplicate",
                document.path,
                f"{schema.id} {schema.version} is also {seen[key].name}: a package"
                " holds one document per (id, version)",
            )
        else:
            seen[key] = document.path


def _evolution(documents: list[Document]) -> Iterator[Problem]:
    by_major: dict[tuple[str, int], dict[int, Document]] = {}
    for document in documents:
        schema = document.schema
        assert schema is not None
        by_major.setdefault((schema.id, schema.version.major), {}).setdefault(
            schema.version.minor, document
        )
    for minors in by_major.values():
        ordered = [minors[minor] for minor in sorted(minors)]
        for older, newer in zip(ordered, ordered[1:], strict=False):
            assert older.schema is not None and newer.schema is not None
            reason = minor_evolution_problem(older.schema, newer.schema)
            if reason is not None:
                yield Problem(
                    "schema_minor_invalid",
                    newer.path,
                    f"{newer.schema.id} {newer.schema.version} is not a valid minor of"
                    f" {older.schema.version}: {reason}. See Evolution check in"
                    " spec/schema/README.md.",
                )


def _exact(value: object) -> str:
    """JSON text that tells `1` from `1.0` and `true`, unlike `==`."""
    return json.dumps(value, sort_keys=True)


def _run_vectors(path: Path, schema: Schema, *, invalid: str) -> Iterator[Problem]:
    def problem(why: str) -> Problem:
        return Problem(invalid, path, f"the vector file {why}")

    try:
        document = parse_json_bytes(path.read_bytes())
        check_version(document, VECTORS_FORMAT)
    except (OSError, ValueError) as error:
        if find_version_error(error) is not None:
            # Another version of `awere.schema-vectors`: the shared version refusal.
            yield Problem("version_unsupported", path, str(error))
        else:
            yield problem(f"cannot be read: {error}")
        return
    assert isinstance(document, dict)
    allowed = {"format", "version", "description", "cases"}
    unknown = sorted(set(document) - allowed)
    if unknown:
        yield problem(
            f"has the unknown member {unknown[0]!r}. Accepted members: {', '.join(sorted(allowed))}"
        )
        return
    cases = document.get("cases")
    if not isinstance(cases, list):
        yield problem("has no list `cases`")
        return
    for index, case in enumerate(cases):
        if (
            not isinstance(case, dict)
            or not isinstance(case.get("name"), str)
            or "value" not in case
            or ("ok" in case) == ("error" in case)
            or not set(case) <= {"name", "type", "value", "ok", "error"}
            or not isinstance(case.get("type", ""), str)
            or not isinstance(case.get("error", ""), str)
        ):
            yield problem(
                f"case {index} is not {{name, type?, value, ok | error}}",
            )
            continue
        type_name = cast(str | None, case.get("type"))
        try:
            result: JsonValue = validate(schema, case["value"], type_name)
            found: tuple[str, JsonValue] = ("ok", result)
        except ValidationError as error:
            found = ("error", error.pointer or "")
        except ValueError as error:
            yield problem(f"case {case['name']!r}: {error}")
            continue
        expected = ("ok", case["ok"]) if "ok" in case else ("error", case["error"])
        if _exact(found) != _exact(expected):
            yield Problem(
                "schema_vector_failed",
                path,
                f"case {case['name']!r} expects {expected[0]} {expected[1]!r} and"
                f" gives {found[0]} {found[1]!r}",
            )


def release_document_path(
    directory: Path, schema_id: str, version: Version | str
) -> Path:
    """The pool-shaped path of a schema with a checked id and version."""
    return directory / schema_id / f"{version}.json"


def _release_files(directory: Path, problems: list[Problem]) -> Iterator[Path]:
    if directory.is_symlink() or (directory.exists() and not directory.is_dir()):
        problems.append(
            Problem("release_entry_unknown", directory, "expected a directory")
        )
        return
    for namespace in _entries(directory):
        if namespace.is_symlink() or not namespace.is_dir():
            problems.append(
                Problem(
                    "release_entry_unknown", namespace, "expected a schema id directory"
                )
            )
            continue
        for path in _entries(namespace):
            if path.is_symlink() or not path.is_file() or path.suffix != ".json":
                problems.append(
                    Problem(
                        "release_entry_unknown", path, "expected a regular JSON file"
                    )
                )
                continue
            yield path


def check_release_schemas(
    directory: Path, name: str, required: set[SchemaRef]
) -> PackageCheck:
    """Check schema documents, minor evolution and vectors in a release."""
    problems: list[Problem] = []
    documents = []
    schemas = directory / SCHEMAS_DIRECTORY
    for path in _release_files(schemas, problems):
        document = _read_document(path)
        documents.append(document)
        if (schema := document.schema) is None:
            continue
        if path != release_document_path(schemas, schema.id, schema.version):
            expected = f"schemas/{schema.id}/{schema.version}.json"
            problems.append(
                Problem("schema_file_name_invalid", path, f"expected {expected}")
            )
        if is_builtin(schema.id):
            problems.append(
                Problem("schema_id_builtin", path, f"{schema.id} is built in")
            )
        elif (
            "." not in schema.id
            or not schema.id.partition(".")[2]
            or (
                not schema.id.startswith(name + ".")
                and SchemaRef(schema.id, schema.version) not in required
            )
        ):
            problems.append(
                Problem(
                    "schema_id_outside_release",
                    path,
                    f"{schema.id} {schema.version} is outside {name} and no component references it",
                )
            )
    valid = [document for document in documents if document.schema is not None]
    problems.extend(_duplicates(valid))
    problems.extend(_evolution(valid))
    by_path = {
        document.path.relative_to(schemas): document.schema for document in valid
    }
    vectors = directory / VECTORS_DIRECTORY
    for path in _release_files(vectors, problems):
        schema = by_path.get(path.relative_to(vectors))
        if schema is None:
            problems.append(
                Problem(
                    "release_entry_unknown",
                    path,
                    "no schema document has these vectors",
                )
            )
        else:
            problems.extend(_run_vectors(path, schema, invalid="release_invalid"))
    return PackageCheck(directory, name, tuple(documents), tuple(problems))
