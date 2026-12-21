"""Build and check the dependency inventory of S7A 7A.4."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

from awere.base.canonical import JsonValue, canonical_bytes, sha256_text
from awere.base.lock.reading import join
from awere.base.lock.selectors import ComponentName
from awere.base.refusal import RefusalClass
from awere.base.refusing import refuse
from awere.base.schema.model import parse_version
from awere.directories.sources import SourceRefused, pool_entry, tree_nodes
from awere.experiment import named
from awere.experiment.index import Index
from awere.experiment.walk import dependencies
from awere.export.experiment_export import (
    ExperimentExportError,
    PackageSource,
    manifest_image,
    tree_member,
)
from awere.lock.lock import Lock
from awere.package.layout import MANIFEST_FILE
from awere.runs.changes import Rebind
from awere.schemas.builtin import builtin_schema, is_builtin


class SchemaConflict(ExperimentExportError):
    """One schema identity has inconsistent digests."""


def schema_identity(key: str) -> tuple[str, str]:
    schema, _, version = key.rpartition("@")
    parse_version(version)
    return schema, version


@dataclass
class EvidenceInventory:
    packages: set[str] = field(default_factory=set)
    schemas: dict[str, str] = field(default_factory=dict)
    data: set[str] = field(default_factory=set)
    protect_data: bool = False
    externals: set[tuple[str, str, str]] = field(default_factory=set)

    def add(self, origin: str, locks: Sequence[Lock], protect_data: bool) -> None:
        found = dependencies(locks)
        for key, digest in sorted(found.schemas):
            schema, version = schema_identity(key)
            builtin = builtin_schema(schema, parse_version(version))
            if builtin is not None:
                if digest != builtin.digest:
                    raise SchemaConflict(f"{key} differs from the built-in schema")
                continue
            if self.schemas.setdefault(key, digest) != digest:
                raise SchemaConflict(f"{key} has conflicting locked digests")
        self.packages.update(found.packages)
        self.data.update(found.data)
        self.protect_data |= protect_data
        self.externals.update(
            (origin, subject, entry) for subject, entry in found.externals
        )

    def check(
        self,
        index: Index,
        carried_packages: set[str],
        carried_schemas: dict[str, str],
        inventory: Mapping[str, Any],
        origins: set[str],
    ) -> None:
        packages = carried_packages | {
            row["package_digest"] for row in inventory["packages_missing"]
        }
        missing = {
            f"{row['id']}@{row['version']}": row["digest"]
            for row in inventory["schemas_missing"]
        }
        if carried_schemas.keys() & missing.keys():
            raise ExperimentExportError("carried and missing schemas overlap")
        schemas = carried_schemas | missing
        for key in schemas:
            schema, version = schema_identity(key)
            if builtin_schema(schema, parse_version(version)) is not None:
                raise ExperimentExportError(f"built-in schema {key} is listed")
        if unlisted := self.packages - packages:
            raise ExperimentExportError(
                f"locked packages are absent from inventory: {sorted(unlisted)}"
            )
        for key, digest in self.schemas.items():
            if schemas.get(key) != digest:
                raise ExperimentExportError(
                    f"locked schema {key} is absent or has a different digest"
                )
        if unlisted := self.data - index.data.keys():
            raise ExperimentExportError(
                f"locked trees are absent from inventory: {sorted(unlisted)}"
            )
        if self.protect_data and not inventory["protect_data"]:
            raise ExperimentExportError("outer protect_data omits protected evidence")
        externals = {
            (row["origin"], row["subject"], row["entry"])
            for row in inventory["externals"]
        }
        if (
            any(origin not in origins for origin, _, _ in externals)
            or externals != self.externals
        ):
            raise ExperimentExportError(
                "external rows differ from readable contributing locks"
            )


def missing_schemas(
    evidence: EvidenceInventory, carried: Mapping[str, str]
) -> list[dict[str, str]]:
    rows = []
    for key, digest in evidence.schemas.items():
        schema, version = schema_identity(key)
        if key in carried:
            if carried[key] != digest:
                raise SchemaConflict(f"{key} differs from the pooled schema")
        elif is_builtin(schema):
            raise SchemaConflict(f"{key} is not a version of the built-in schema")
        else:
            rows.append({"id": schema, "version": version, "digest": digest})
    return sorted(rows, key=lambda row: (row["id"], row["version"]))


def images(packages: Sequence[PackageSource]) -> list[dict[str, Any]]:
    refs: dict[str, set[str]] = {}
    owners: dict[str, list[str]] = {}
    for package in packages:
        image = manifest_image((package.directory / MANIFEST_FILE).read_bytes())
        if image is not None:
            digest, reference = image
            owners.setdefault(digest, []).append(package.package_digest)
            values = refs.setdefault(digest, set())
            if reference is not None:
                values.add(reference)
    return [
        {
            "digest": digest,
            "references": sorted(refs[digest]),
            "packages": sorted(owners[digest]),
        }
        for digest in sorted(owners)
    ]


@dataclass
class Trees:
    rows: list[dict[str, Any]] = field(default_factory=list)
    documents: dict[str, bytes] = field(default_factory=dict)
    blobs: dict[str, Path] = field(default_factory=dict)


def _nodes(pool: Path, digest: str) -> list[dict[str, JsonValue]]:
    try:
        nodes = tree_nodes(pool_entry(pool, digest))
        if sha256_text(canonical_bytes(nodes)) != digest:
            raise ValueError("the tree differs from its digest")
    except (OSError, ValueError, SourceRefused) as error:
        refuse(
            "data_tree_invalid",
            f"exporting data tree {digest}",
            str(error),
            "reinstall the tree by digest",
            RefusalClass.VALIDITY,
        )
    return nodes


def trees(
    evidence: EvidenceInventory,
    index: Index,
    pool: Path,
    available: set[str],
    *,
    protect_data: bool,
    requested: bool,
) -> Trees:
    result = Trees()
    digests = evidence.data | index.data.keys()
    for digest in sorted(digests):
        row: dict[str, Any] = {"digest": digest, "state": "missing"}
        result.rows.append(row)
        if protect_data:
            if digest in available:
                row.update(state="referenced", reason="protected")
            continue
        indexed = index.data.get(digest)
        row["names"] = list(indexed.names) if indexed is not None else []
        if digest not in available:
            continue
        nodes = _nodes(pool, digest)
        files = [node for node in nodes if node["kind"] == "file"]
        row["size"] = sum(cast(int, node["size"]) for node in files)
        row["files"] = len(files)
        if any(node["kind"] == "link" for node in nodes):
            row.update(state="referenced", reason="has_links")
        elif not requested:
            row.update(state="referenced", reason="not_requested")
        else:
            data = canonical_bytes(nodes)
            row.update(
                state="carried",
                member={
                    "path": tree_member(digest),
                    "digest": digest,
                    "size": len(data),
                },
            )
            result.documents[digest] = data
            directory = pool_entry(pool, digest)
            for node in files:
                result.blobs.setdefault(
                    cast(str, node["digest"]), directory / cast(str, node["path"])
                )
    return result


def validate_document(path: str, data: bytes) -> None:
    """Check a named member in full without planning or resolving it."""
    directory, _, filename = path.partition("/")
    if not filename.endswith(".json"):
        raise ExperimentExportError(f"invalid named document member {path}")
    named.check_name(filename[:-5])
    if directory == "changes":
        named.changes(data, named=True)
        return
    spec = named.spec(data, named=True)
    for key, ref in spec.components.items():
        if ref.named is not None and ref.named.version is None:
            pointer = join(join("/components", key), "version")
            refuse(
                "spec_version_missing",
                f"reading the named run spec {path}",
                "a named component reference requires an explicit version",
                "set the version of the named component",
                RefusalClass.VALIDITY,
                pointer,
            )


def portability(
    documents: Mapping[str, bytes],
    index: Index,
    packages: set[str],
    data: Trees,
) -> list[dict[str, object]]:
    carried = data.documents.keys()
    names = {
        name: row["digest"]
        for row in data.rows
        if row["state"] == "carried"
        for name in row["names"]
    }

    def portable_package(ref: ComponentName | str) -> bool:
        if isinstance(ref, str):
            return ref in packages
        assert ref.version is not None
        row = index.components.get((ref.name, ref.version))
        return row is not None and row.digest in packages

    def portable_data(ref: Mapping[str, JsonValue]) -> bool:
        name = ref.get("name")
        return (
            names.get(name) in carried
            if isinstance(name, str)
            else ref.get("digest") in carried
        )

    reports: list[dict[str, object]] = []
    for path, raw in sorted(documents.items()):
        references: list[dict[str, object]] = []

        def add(pointer: str, ref: object, portable: bool) -> None:
            references.append(
                {"pointer": pointer, "reference": ref, "portable": portable}
            )

        if path.startswith("specs/"):
            spec = named.spec(raw, named=True)
            for key, ref in spec.components.items():
                add(
                    join("/components", key),
                    ref.document(key),
                    portable_package(ref.named or ref.digest or ""),
                )
            for prefix, subjects in (
                ("/instances", spec.instances.items()),
                ("/dynamic_instances", enumerate(spec.dynamic_instances)),
            ):
                for key, subject in subjects:
                    for name, binding in subject.data_bindings.items():
                        add(
                            join(join(join(prefix, str(key)), "data_bindings"), name),
                            dict(binding),
                            portable_data(binding),
                        )
            network_packages = cast(
                Mapping[str, Mapping[str, str]], spec.network.get("packages", {})
            )
            for key, package in network_packages.items():
                digest = package["package"]
                add(
                    join("/network/packages", key) + "/package",
                    digest,
                    portable_package(digest),
                )
        else:
            for number, change in enumerate(named.changes(raw, named=True)):
                if isinstance(change, Rebind):
                    ref = change.component
                    value = (
                        ref.document() if isinstance(ref, ComponentName) else str(ref)
                    )
                    add(
                        f"/changes/{number}/component",
                        value,
                        portable_package(
                            ref if isinstance(ref, ComponentName) else str(ref)
                        ),
                    )
        reports.append(
            {
                "path": path,
                "references": sorted(references, key=lambda row: str(row["pointer"])),
            }
        )
    return reports
