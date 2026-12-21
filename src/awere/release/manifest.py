"""Read a release header and check its manifest before opening any indexed paths."""

from __future__ import annotations

from pathlib import Path
from typing import cast

from awere.base.canonical import JsonValue, canonical_bytes, parse_json_bytes
from awere.base.lock.reading import DeclarationError, read_extensions
from awere.base.lock.selectors import COMPONENT_NAME as COMPONENT_NAME
from awere.base.lock.selectors import RELEASE_NAME as RELEASE_NAME
from awere.base.lock.selectors import release_reserved
from awere.base.refusing import refuse
from awere.base.schema import ValidationError, Version, validate
from awere.base.versions import check_version
from awere.schemas.builtin import builtin_schema

FILE = "awere-release.json"
FORMAT = "awere.release"
VERSION = 1
COMPONENTS = "components"
INDEX = {"components", "schemas"}
PACK_FIX = "pack its source with `awere release pack DIR -o OUT`"


def present(path: Path) -> bool:
    return path.exists() or path.is_symlink()


def _read(path: Path, stopped: str, fix: str) -> object:
    try:
        if path.is_symlink() or not path.is_file():
            raise ValueError(f"{path} must be a regular file")
        return parse_json_bytes(path.read_bytes())
    except (OSError, ValueError) as error:
        refuse("release_invalid", stopped, str(error), fix)


def read_manifest(directory: Path) -> dict[str, JsonValue]:
    """Read the packed or source manifest, or refuse with a command-specific fix."""
    stopped = f"reading the release {directory}"
    fix = f"write {FILE} as an {FORMAT} version {VERSION} manifest (S2 2.3.1)"
    if directory.is_symlink() or not directory.is_dir():
        refuse("release_invalid", stopped, f"{directory} must be a directory", fix)
    document = _read(directory / FILE, stopped, fix)
    try:
        check_version(document, FORMAT, highest=VERSION)
    except ValueError as error:
        refuse(getattr(error, "code", "release_invalid"), stopped, str(error), fix)
    return checked_manifest(cast(dict[str, JsonValue], document), stopped)


def source_manifest(name: str, version: str) -> dict[str, JsonValue]:
    return checked_manifest(
        {
            "format": FORMAT,
            "version": VERSION,
            "name": name,
            "release_version": version,
        },
        f"creating the release {name}",
    )


def require_unreserved_name(
    name: str,
    stopped: str,
    *,
    fix: str = (
        "choose a different first segment in the release source, update its own "
        "schema ids to match, and pack again"
    ),
) -> None:
    """Refuse a release name in the framework's namespace."""
    if release_reserved(name):
        refuse(
            "release_name_reserved",
            stopped,
            f"the release name {name!r} starts with the reserved segment 'awere'",
            fix,
            pointer="/name",
        )


def checked_manifest(
    document: dict[str, JsonValue], stopped: str
) -> dict[str, JsonValue]:
    """Check a release document whose header is already known."""
    schema = builtin_schema(FORMAT, Version(1, 0))
    assert schema is not None
    fix = f"correct {FILE} as specified in S2 2.3.1"
    indexed = bool(INDEX.intersection(document))
    try:
        validate(schema, document, "Release" if indexed else "ReleaseSource")
        read_extensions(document, "")
        canonical_bytes(document)
    except (ValidationError, DeclarationError) as error:
        code = (
            "release_version_invalid"
            if error.pointer == "/release_version"
            else "release_invalid"
        )
        refuse(code, stopped, str(error), fix, pointer=error.pointer)
    except ValueError as error:
        refuse("release_invalid", stopped, str(error), fix)
    require_unreserved_name(cast(str, document["name"]), stopped)
    if indexed:
        components = cast(dict[str, JsonValue], document["components"])
        for name in components:
            if not COMPONENT_NAME.fullmatch(name):
                refuse(
                    "release_invalid", stopped, f"{name!r} is not a component name", fix
                )
        rows = cast(list[dict[str, JsonValue]], document["schemas"])
        keys = {(row["id"], row["version"]) for row in cast(list[dict[str, str]], rows)}
        if len(keys) != len(rows):
            refuse(
                "schema_duplicate",
                stopped,
                "the schema index repeats an id and version",
                fix,
            )
    return document


def require_source(document: dict[str, JsonValue], directory: Path) -> None:
    if "components" in document:
        refuse(
            "release_invalid",
            f"editing the release {directory}",
            "the release has an index",
            "name the release source",
        )
