"""Schema-only release sources, schema pools, and legacy package fixtures."""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from pathlib import Path

from awere.release.reader import checks_for_schemas, require_valid_schemas
from awere.schemas.pool import SchemaPool
from tests.support.schema_packages import write_package


def write_release(
    directory: Path, name: str, documents: Iterable[Mapping[str, object]]
) -> Path:
    """Write a schemas-only release source for schema consumers."""
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "awere-release.json").write_text(
        json.dumps(
            {
                "format": "awere.release",
                "version": 1,
                "name": name,
                "release_version": "0.1.0",
            }
        )
    )
    for document in documents:
        path = (
            directory / "schemas" / str(document["id"]) / f"{document['version']}.json"
        )
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(document, indent=2))
    return directory


def pool_from_releases(directory: Path, releases: Iterable[Path]) -> SchemaPool:
    """Validate schema sources and add their schemas directly to a test pool."""
    pool = SchemaPool(directory)
    for release in releases:
        checked = checks_for_schemas(release)
        require_valid_schemas(checked)
        pool.add(checked.schemas(), str(release))
    return pool


def legacy_schema_package(directory: Path, release: Path) -> Path:
    """Wrap a schema-only release in the legacy package format for installer tests."""
    checked = checks_for_schemas(release)
    require_valid_schemas(checked)
    assert checked.name is not None
    return write_package(
        directory, checked.name, (s.document for s in checked.schemas())
    )
