"""Create the component template and its schema documents in a release source."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from awere.base.refusing import refused
from awere.base.schema_package import SCHEMAS_DIRECTORY
from awere.package.authoring import (
    check_empty,
    empty_directory,
    write_component,
    write_json,
)
from awere.release.manifest import (
    FILE,
    present,
    read_manifest,
    require_source,
    source_manifest,
)
from awere.schemas.package import release_document_path


@dataclass(frozen=True, slots=True)
class ComponentSchemas:
    """The release source and the schema ids for a new component."""

    release: Path
    name: str
    new: bool
    value: str
    config: str


def plan_schemas(
    directory: Path, schemas: Path | None, release_name: str | None
) -> ComponentSchemas:
    """Check all schema destinations before writing the template."""
    component = re.sub(r"[^a-z0-9]+", "-", directory.name.lower()).strip("-")
    if schemas is None:
        name = component if release_name is None else release_name
        source_manifest(name, "0.1.0")
        release = directory.parent / f"{directory.name}-schemas"
        check_empty(release)
        return ComponentSchemas(release, name, True, f"{name}.value", f"{name}.config")

    stopped = f"initializing into the release {schemas}"
    if release_name is not None:
        raise refused(
            "release_invalid",
            stopped,
            "--schemas already supplies the release name",
            "omit --release-name",
        )
    manifest = read_manifest(schemas)
    require_source(manifest, schemas)
    name = cast(str, manifest["name"])
    if not component:
        raise refused(
            "release_invalid",
            stopped,
            f"{directory.name!r} gives no schema id segment",
            "choose a directory name with letters or digits",
        )
    found = ComponentSchemas(
        schemas,
        name,
        False,
        f"{name}.{component}.value",
        f"{name}.{component}.config",
    )
    schema_dir = schemas / SCHEMAS_DIRECTORY
    for schema_id in (found.value, found.config):
        path = release_document_path(schema_dir, schema_id, "1.0")
        for parent in (schema_dir, path.parent):
            if parent.is_symlink() or (present(parent) and not parent.is_dir()):
                raise refused(
                    "release_entry_unknown",
                    stopped,
                    f"{parent} must be a directory",
                    "repair the release source layout",
                )
        if present(path):
            raise refused(
                "schema_duplicate",
                stopped,
                f"the release already has {schema_id} 1.0 ({path})",
                "name the component differently or choose another release source",
            )
    return found


def write_schemas(planned: ComponentSchemas, value_root: str = "string") -> None:
    """Write the template's message schema and config schema into the release."""
    if planned.new:
        empty_directory(planned.release)
        write_json(planned.release / FILE, source_manifest(planned.name, "0.1.0"))
    for schema_id, root in ((planned.value, value_root), (planned.config, "any")):
        path = release_document_path(
            planned.release / SCHEMAS_DIRECTORY, schema_id, "1.0"
        )
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("x", encoding="utf-8") as stream:
            json.dump(
                {
                    "format": "awere.schema",
                    "format_version": 1,
                    "id": schema_id,
                    "version": "1.0",
                    "root": {"type": root},
                    "types": {},
                },
                stream,
                indent=2,
            )
            stream.write("\n")


def init(
    directory: Path, schemas: Path | None = None, *, release_name: str | None = None
) -> ComponentSchemas:
    """Write the component template and its schemas into a release source."""
    check_empty(directory)
    planned = plan_schemas(directory, schemas, release_name)
    write_component(directory, planned.value, planned.config)
    write_schemas(planned)
    return planned
