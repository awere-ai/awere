"""Schema packages for tests: write one from documents, and fill a schema pool.

Component packages carry no schemas. A test that plans or runs
components gives their schemas as a schema package (`write_package`), imports it into an
experiment's schema pool (`awere import`), or hands the documents to a resolver as a pool
(`pool_of`).
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import cast

from awere.base.canonical import JsonValue
from awere.base.schema import schema_from_value
from awere.schemas.pool import SchemaPool


def schema(
    schema_id: str, root: Mapping[str, object] | None = None, **extra: object
) -> dict[str, object]:
    """A schema document of version 1.0 (or `version=`), with `root` (default: any)."""
    document: dict[str, object] = {
        "format": "awere.schema",
        "format_version": 1,
        "id": schema_id,
        "version": "1.0",
        "root": dict(root) if root is not None else {"type": "any"},
        "types": {},
    }
    document.update(extra)
    return document


def write_package(directory: Path, name: str, documents: Iterable[object]) -> Path:
    """Write the schema package `directory` named `name` holding `documents`. Every
    document's id must lie under `name`."""
    (directory / "schemas").mkdir(parents=True, exist_ok=True)
    (directory / "awere-schema-package.json").write_text(
        json.dumps({"format": "awere.schema-package", "version": 1, "name": name}),
        encoding="utf-8",
    )
    for document in documents:
        assert isinstance(document, Mapping)
        schema_id = str(document["id"])
        assert schema_id.startswith(name + "."), (schema_id, name)
        local = schema_id[len(name) + 1 :]
        (directory / "schemas" / f"{local}-{document['version']}.json").write_text(
            json.dumps(document, indent=2), encoding="utf-8"
        )
    return directory


def pool_of(directory: Path, documents: Iterable[object]) -> SchemaPool:
    """A schema pool at `directory` that holds `documents` (no package check)."""
    pool = SchemaPool(directory)
    pool.add(
        [schema_from_value(cast(JsonValue, d)) for d in documents],
        f"test pool {directory}",
    )
    return pool


def pool_from_packages(directory: Path, packages: Iterable[Path]) -> SchemaPool:
    """A schema pool at `directory` filled from the schema packages `packages`, as
    `awere import` fills an experiment's."""
    from tests.support.releases import pool_from_releases

    return pool_from_releases(directory, packages)
