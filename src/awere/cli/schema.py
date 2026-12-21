"""`awere schema`: check schema documents and validate values (S11 11.3)."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import cast

from awere.base.canonical import JsonValue, parse_json_bytes
from awere.base.refusal import Refusal, RefusalClass, Refused
from awere.base.schema import (
    Schema,
    SchemaDocumentError,
    ValidationError,
    read_schema,
    validate,
)
from awere.base.versions import find_version_error
from awere.cli.output import EXIT_FAILED, EXIT_SUCCESS, Output, UsageError
from awere.release.reader import checks_for_schemas, require_valid_schemas
from awere.schemas.package import Document, PackageCheck


def _unusable(stopped: str, why: str, fix: str, pointer: str | None = None) -> Refused:
    return Refused(
        Refusal(
            "schema_unusable",
            stopped,
            why,
            fix,
            RefusalClass.ENGINEERING,
            pointer,
        )
    )


def _document_result(document: Document) -> dict[str, object]:
    schema = document.schema
    if schema is None:
        return {
            "path": str(document.path),
            "ok": False,
            "pointer": document.pointer,
            "error": document.error,
            "code": document.code,
        }
    return {
        "path": str(document.path),
        "ok": True,
        "id": schema.id,
        "version": str(schema.version),
        "digest": schema.digest,
        "types": len(schema.types),
    }


def _check(options: argparse.Namespace, out: Output) -> int:
    failed = 0
    results: list[dict[str, object]] = []
    problems: list[dict[str, object]] = []
    for path in options.documents:
        if not path.is_dir():
            continue
        checked = checks_for_schemas(path)
        for document in checked.documents:
            result = _document_result(document)
            results.append(result)
            if document.schema is None:
                failed += 1
                out.text(
                    f"{document.path}: {out.stdout.status('invalid')} at {document.pointer or '/'}:"
                    f" {document.error}"
                )
            else:
                out.text(
                    f"{document.path}: {out.stdout.status('ok')}: {result['id']} {result['version']}"
                    f" {out.stdout.dim(document.schema.digest)}"
                )
        for problem in checked.problems:
            failed += 1
            problems.append(
                {"code": problem.code, "path": str(problem.path), "error": problem.why}
            )
            out.text(
                f"{problem.path}: {out.stdout.failure(problem.code)}: {problem.why}"
            )
    for path in (path for path in options.documents if not path.is_dir()):
        try:
            schema: Schema = read_schema(path)
        except SchemaDocumentError as error:
            failed += 1
            results.append(
                {
                    "path": str(path),
                    "ok": False,
                    "pointer": error.pointer or "/",
                    "error": error.reason,
                    **(
                        {"code": "version_unsupported"}
                        if find_version_error(error)
                        else {}
                    ),
                }
            )
            out.text(
                f"{path}: {out.stdout.status('invalid')} at {error.pointer or '/'}: {error.reason}"
            )
        except (OSError, ValueError) as error:
            failed += 1
            results.append({"path": str(path), "ok": False, "error": str(error)})
            out.text(f"{path}: {out.stdout.failure('unreadable')}: {error}")
        else:
            results.append(
                {
                    "path": str(path),
                    "ok": True,
                    "id": schema.id,
                    "version": str(schema.version),
                    "digest": schema.digest,
                    "types": len(schema.types),
                }
            )
            out.text(
                f"{path}: {out.stdout.status('ok')}: {schema.id} {schema.version} {out.stdout.dim(schema.digest)}"
            )
    out.document(
        "schema-check",
        {
            "ok": not failed,
            "documents": results,
            "problems": problems or None,
        },
        None,
    )
    return EXIT_FAILED if failed else EXIT_SUCCESS


def _release_schema(
    checked: PackageCheck, release: Path, schema_id: str, version: str
) -> Schema:
    for schema in checked.schemas():
        if schema.id == schema_id and str(schema.version) == version:
            return schema
    raise _unusable(
        f"reading {schema_id} {version} from {release}",
        "the release has no schema with that id and version",
        f"list the available schemas with `awere schema check {release}`",
    )


def _validate(options: argparse.Namespace, out: Output) -> int:
    """Validate each value in order; stop at the first invalid one, which the document
    names."""
    words = [options.schema_id, options.schema_version, options.value, *options.more]
    if len(words) % 3:
        raise UsageError("give each further value as ID VERSION VALUE")
    checked = checks_for_schemas(options.release)
    require_valid_schemas(checked)
    for schema_id, version, path in zip(*[iter(words)] * 3, strict=True):
        schema = _release_schema(checked, options.release, schema_id, version)
        try:
            value = cast(JsonValue, parse_json_bytes(Path(path).read_bytes()))
        except (OSError, ValueError) as error:
            raise _unusable(
                f"reading the value {path}",
                str(error),
                "name a readable JSON file",
            ) from None
        try:
            validate(schema, value, options.type)
        except ValidationError as error:
            pointer = error.pointer or "/"
            out.document(
                "schema-validate",
                {"ok": False, "pointer": pointer, "error": error.reason, "value": path},
                f"{path}: {out.stdout.status('invalid')} at {pointer}: {error.reason}"
                if options.more
                else f"{out.stdout.status('invalid')} at {pointer}: {error.reason}",
            )
            return EXIT_FAILED
        except ValueError as error:
            raise _unusable(
                "validating the value", str(error), "name a type the schema defines"
            ) from None
    out.document(
        "schema-validate",
        {"ok": True, "pointer": None, "error": None},
        out.stdout.status("valid"),
    )
    return EXIT_SUCCESS
