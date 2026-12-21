"""Static verification of a release directory, with no experiment or execution."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import cast

from awere.base.canonical import JsonValue, canonical_bytes, sha256_text
from awere.base.lock.manifest import Manifest
from awere.base.lock.netpackage import NetworkPackage
from awere.base.refusal import RefusalClass
from awere.base.refusing import refuse
from awere.base.schema.compat import SchemaRef
from awere.base.schema_package import SCHEMAS_DIRECTORY, VECTORS_DIRECTORY
from awere.base.tar import BundleError, TarBudget
from awere.package.content import PackedContent, content_digest
from awere.package.inspection import (
    carried_schema_content,
    directory_opener,
    package_files,
)
from awere.package.layout import Layout
from awere.package.pack import COMPONENT_SCHEMA_FIX, read_package_manifest
from awere.release.manifest import (
    COMPONENT_NAME,
    COMPONENTS,
    FILE,
    PACK_FIX,
    present,
    read_manifest,
)
from awere.schemas.package import (
    PackageCheck,
    check_release_schemas,
    release_document_path,
)


@dataclass(frozen=True, slots=True)
class Component:
    """A verified package and the schemas it needs at install time."""

    path: Path
    digest: str
    manifest: Manifest | NetworkPackage
    layout: Layout

    @property
    def required_schemas(self) -> frozenset[SchemaRef]:
        return frozenset(required_schemas(self.manifest))


@dataclass(frozen=True, slots=True)
class Release:
    """A verified release and the packages and schema documents it supplies."""

    path: Path
    manifest: dict[str, JsonValue]
    components: dict[str, Component]
    schemas: PackageCheck

    @property
    def digest(self) -> str:
        return sha256_text(canonical_bytes(self.manifest))


def required_schemas(manifest: Manifest | NetworkPackage) -> set[SchemaRef]:
    if isinstance(manifest, NetworkPackage):
        return set()
    return {manifest.config_schema, *(port.schema for port in manifest.ports)}


def visible(path: Path) -> list[Path]:
    return sorted(entry for entry in path.iterdir() if not entry.name.startswith("."))


def unknown(path: Path, stopped: str, why: str) -> None:
    refuse(
        "release_entry_unknown",
        stopped,
        f"{path}: {why}",
        "remove or rename the entry according to the release layout (S2 2.3.1)",
    )


def component_paths(directory: Path) -> dict[str, Path]:
    stopped = f"checking the release {directory}"
    components = directory / COMPONENTS
    for entry in visible(directory):
        if entry.name not in {FILE, COMPONENTS, SCHEMAS_DIRECTORY, VECTORS_DIRECTORY}:
            unknown(entry, stopped, "unknown release entry")
    if not present(components):
        return {}
    if components.is_symlink() or not components.is_dir():
        unknown(components, stopped, "expected a directory")
    entries = visible(components)
    if not entries:
        unknown(
            components, stopped, "a release without components omits this directory"
        )
    for entry in entries:
        if (
            not COMPONENT_NAME.fullmatch(entry.name)
            or entry.is_symlink()
            or not entry.is_dir()
        ):
            unknown(
                entry,
                stopped,
                "expected a component package directory with a name matching [a-z][a-z0-9-]*",
            )
    return {entry.name: entry for entry in entries}


def verify_component(
    path: Path,
    stopped: str,
    *,
    budget: TarBudget | None = None,
    spool_directory: Path | None = None,
) -> Component:
    """Use the package digest, layout and carried-schema checks used by install."""
    try:
        layout = package_files(path, ignore_dots=True)
        manifest = read_package_manifest(path, stopped)
        content = PackedContent(
            layout,
            directory_opener(path),
            budget=budget,
            spool_directory=spool_directory
            if spool_directory is not None
            else path.parent,
        )
        with content.reuse_bundle():
            digest = content_digest(content)
            found = carried_schema_content(content)
    except BundleError as error:
        code = (
            "release_entry_unknown"
            if error.code == "package_entry_unknown"
            else error.code
        )
        refuse(
            code, stopped, error.why, error.fix or "correct the package and pack again"
        )
    except OSError as error:
        refuse(
            "package_unreadable", stopped, str(error), "repair the package directory"
        )
    if found is not None:
        refuse(
            "component_schema_present",
            stopped,
            f"{path} carries {found}",
            COMPONENT_SCHEMA_FIX,
        )
    return Component(path, digest, manifest, layout)


def require_valid_schemas(checked: PackageCheck) -> None:
    if problem := checked.first_problem():
        refuse(
            problem.code,
            f"checking the release {checked.directory}",
            str(checked.refusal_text()),
            f"correct the release at {problem.path} and run `awere schema check {checked.directory}`",
            pointer=problem.pointer,
        )


def schema_index(checked: PackageCheck) -> list[JsonValue]:
    """The schema index, including vector file digests, in identity order."""
    directory = checked.directory / VECTORS_DIRECTORY
    rows: list[JsonValue] = []
    for schema in sorted(
        checked.schemas(), key=lambda s: (s.id, s.version.major, s.version.minor)
    ):
        row: dict[str, JsonValue] = {
            "id": schema.id,
            "version": str(schema.version),
            "digest": schema.digest,
        }
        vectors = release_document_path(directory, schema.id, schema.version)
        if vectors.is_file():
            row["vectors"] = sha256_text(vectors.read_bytes())
        rows.append(row)
    return rows


def _mismatch(directory: Path, index: str) -> None:
    refuse(
        "release_index_mismatch",
        f"checking the release {directory}",
        f"the {index} index in {directory / FILE} differs from the release contents",
        PACK_FIX,
        RefusalClass.VALIDITY,
    )


def _check_component_names(
    directory: Path, document: dict[str, JsonValue], paths: dict[str, Path]
) -> None:
    indexed = cast(dict[str, JsonValue], document["components"])
    if indexed.keys() != paths.keys():
        _mismatch(directory, "components")


def checks_for_schemas(directory: Path) -> PackageCheck:
    """Read the schemas of a source or packed release, accumulating schema problems."""
    document = read_manifest(directory)
    stopped = f"checking the schemas of {directory}"
    try:
        paths = component_paths(directory)
        required: set[SchemaRef] = set()
        for path in paths.values():
            required.update(required_schemas(read_package_manifest(path, stopped)))
        checked = check_release_schemas(
            directory, cast(str, document["name"]), required
        )
        if (
            checked.ok
            and "schemas" in document
            and document["schemas"] != schema_index(checked)
        ):
            _mismatch(directory, "schemas")
        return checked
    except OSError as error:
        refuse("release_invalid", stopped, str(error), "repair the release directory")


def verify(directory: Path, *, spool_directory: Path | None = None) -> Release:
    """Verify a packed release so callers can select and publish its contents."""
    document = read_manifest(directory)
    stopped = f"checking the release {directory}"
    if "components" not in document:
        refuse("release_not_packed", stopped, "the release has no index", PACK_FIX)
    try:
        paths = component_paths(directory)
        _check_component_names(directory, document, paths)
        budget = TarBudget()
        components = {
            name: verify_component(
                path, stopped, budget=budget, spool_directory=spool_directory
            )
            for name, path in paths.items()
        }
        required = set().union(
            *(component.required_schemas for component in components.values())
        )
        checked = check_release_schemas(
            directory, cast(str, document["name"]), required
        )
        require_valid_schemas(checked)
        index = {
            name: {"digest": component.digest} for name, component in components.items()
        }
        if document["components"] != index:
            _mismatch(directory, "components")
        if document["schemas"] != schema_index(checked):
            _mismatch(directory, "schemas")
        return Release(directory, document, components, checked)
    except OSError as error:
        refuse("release_invalid", stopped, str(error), "repair the release directory")
