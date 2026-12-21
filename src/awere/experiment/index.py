"""The tracked component and data rows of one held experiment view (S7 7.4.1)."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, NoReturn

from awere.base.canonical import JsonValue, parse_json_bytes
from awere.base.lock.reading import (
    digest,
    join,
    members,
    sequence,
)
from awere.base.lock.selectors import (
    RELEASE_VERSION_PATTERN,
    ComponentName,
    NoNames,
    ReservedComponentName,
    data_name,
    installed_component_name,
    selector_text,
)
from awere.base.refusal import RefusalClass
from awere.base.refusing import refuse
from awere.base.versions import check_version, find_version_error, version_fix

if TYPE_CHECKING:
    from awere.experiment.transaction import View

INDEX_FORMAT = "awere.experiment-index"
INDEX_VERSION = 1


@dataclass(frozen=True, slots=True)
class ComponentRow:
    name: str
    version: str
    digest: str


@dataclass(frozen=True, slots=True)
class DataRow:
    digest: str
    names: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class Index:
    components: Mapping[tuple[str, str], ComponentRow] = field(default_factory=dict)
    data: Mapping[str, DataRow] = field(default_factory=dict)

    def to_bytes(self) -> bytes:
        """Write sorted rows and members with indentation and a final newline."""
        document = {
            "format": INDEX_FORMAT,
            "version": INDEX_VERSION,
            "components": self.component_rows(),
            "data": [
                {
                    "digest": row.digest,
                    "names": sorted(row.names),
                }
                for _, row in sorted(self.data.items())
            ],
        }
        return (json.dumps(document, sort_keys=True, indent=2) + "\n").encode("utf-8")

    def component_rows(self) -> list[dict[str, str]]:
        return [
            {"name": row.name, "version": row.version, "digest": row.digest}
            for _, row in sorted(self.components.items())
        ]

    def package_digests(self) -> set[str]:
        return {row.digest for row in self.components.values()}

    def data_named(self, name: str) -> DataRow | None:
        return next((row for row in self.data.values() if name in row.names), None)

    def resolve_data(self, name: str, stopped: str) -> str:
        row = self.data_named(name)
        if row is None:
            NoNames().resolve_data(name, stopped)
        return row.digest

    def resolve_component(self, ref: ComponentName, stopped: str) -> tuple[str, str]:
        """Return the chosen component version and package digest."""
        if ref.version is not None:
            row = self.components.get((ref.name, ref.version))
            if row is None:
                NoNames().resolve_component(ref, stopped)
            return row.version, row.digest
        candidates = [row for row in self.components.values() if row.name == ref.name]
        if not candidates:
            NoNames().resolve_component(ref, stopped)
        if len(candidates) > 1:
            versions = ", ".join(sorted(row.version for row in candidates))
            refuse(
                "component_version_ambiguous",
                stopped,
                f"{ref.name} is installed in versions {versions}",
                "give the component reference an explicit version",
            )
        (row,) = candidates
        return row.version, row.digest


EMPTY_INDEX = Index().to_bytes()


def invalid_index(
    root: Path,
    why: str,
    *,
    code: str = "experiment_index_invalid",
    fix: str = "restore index.json from version control or backup",
    pointer: str | None = None,
) -> NoReturn:
    refuse(
        code,
        f"reading the index in {root}",
        why,
        fix,
        RefusalClass.VALIDITY,
        pointer=pointer,
    )


def read_index(root: Path, view: View) -> Index:
    """Read the exact bytes selected by the held journal view."""
    return parse_index(root, view.index_bytes(root))


def parse_index(root: Path, raw: bytes | None) -> Index:
    """Validate the index header, closed rows and cross-row constraints."""
    if raw is None:
        return Index()
    try:
        document = parse_json_bytes(raw)
        check_version(document, INDEX_FORMAT, highest=INDEX_VERSION)
        body = members(
            document, "", required=("format", "version", "components", "data")
        )
        components = {}
        for number, item in enumerate(sequence(body["components"], "/components")):
            row = _component(item, join("/components", number))
            key = row.name, row.version
            if key in components:
                raise ValueError(
                    f"/components/{number}: duplicate component name and version"
                )
            if components and key < next(reversed(components)):
                invalid_index(
                    root,
                    f"/components/{number}: expected component rows in Unicode code-point"
                    " string order by (name, version)",
                    fix="sort index.json component rows by name, then by version, in Unicode code-point string order",
                )
            components[key] = row
        data = {}
        used_names: set[str] = set()
        for number, item in enumerate(sequence(body["data"], "/data")):
            row_data = _data(item, join("/data", number))
            if data and row_data.digest <= next(reversed(data)):
                raise ValueError("duplicate or unsorted data rows")
            if used_names.intersection(row_data.names):
                raise ValueError("a data name occurs in more than one row")
            used_names.update(row_data.names)
            data[row_data.digest] = row_data
        return Index(components, data)
    except ReservedComponentName as error:
        invalid_index(
            root, error.reason, code="component_name_reserved", pointer=error.pointer
        )
    except (ValueError, RecursionError) as error:
        code = (
            "version_unsupported"
            if find_version_error(error)
            else "experiment_index_invalid"
        )
        if code == "version_unsupported":
            invalid_index(
                root,
                str(error),
                code=code,
                fix=version_fix(INDEX_FORMAT),
                pointer="/version",
            )
        invalid_index(root, str(error), code=code)


def _component(value: JsonValue, path: str) -> ComponentRow:
    body = members(value, path, required=("name", "version", "digest"))
    return ComponentRow(
        installed_component_name(body["name"], join(path, "name")),
        selector_text(
            body["version"],
            join(path, "version"),
            RELEASE_VERSION_PATTERN,
            "component version",
        ),
        digest(body["digest"], join(path, "digest")),
    )


def _data(value: JsonValue, path: str) -> DataRow:
    body = members(value, path, required=("digest", "names"))
    names_path = join(path, "names")
    names = tuple(
        data_name(value, join(names_path, index))
        for index, value in enumerate(sequence(body["names"], names_path))
    )
    if list(names) != sorted(set(names)):
        raise ValueError(f"{path}: duplicate or unsorted data names")
    return DataRow(digest(body["digest"], join(path, "digest")), names)
