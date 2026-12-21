"""Checks on the project's own schema exports and the release they replace."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from awere_sdk._authoring.project import refusal
from awere_sdk._schemas import Schema
from awere_sdk.canonical import canonical_bytes, parse_json_bytes


def check_schema_namespace(
    handle: Schema[Any], release: str | None, stopped: str
) -> None:
    """Check the inferred namespace of an own schema against the release name."""
    if handle.source_digest is not None:
        return
    namespace = handle._default_namespace
    if namespace is not None and release is not None and namespace != release:
        assert isinstance(handle.root, type) and handle.module is not None
        package = handle.module.partition(".")[0]
        raise refusal(
            "schema_namespace_mismatch",
            stopped,
            f"{handle.root.__name__} has the namespace {namespace}, the release is {release}",
            f'add sdk.namespace("{release}") to {package}/__init__.py',
        )


def check_defaulted_versions(
    previous: Path, staged: Path, defaulted: dict[str, str], stopped: str
) -> None:
    """Refuse changed documents at the inferred version before replacing a release."""
    for filename, name in defaulted.items():
        old = previous / filename
        if not old.is_file():
            continue
        earlier = parse_json_bytes(old.read_bytes())
        current = parse_json_bytes((staged / filename).read_bytes())
        assert isinstance(current, dict)
        if not isinstance(earlier, dict) or any(
            earlier.get(key) != current[key] for key in ("id", "version")
        ):
            continue
        if canonical_bytes(earlier) != canonical_bytes(current):
            raise refusal(
                "schema_conflict",
                stopped,
                f"{current['id']}@{current['version']} differs from the document already in {previous}",
                f"give {name} a new minor version, or advance the major for a breaking change",
            )
