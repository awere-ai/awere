"""The framework tests' development script for the schema classes of the SDK fixtures.

`python -m tests.support.fixture_schema_modules [--check]` regenerates
`fixture_schemas.py` of each fixture group (`sdk_components`,
`conformance_components`, `soak_components`) from the group's JSON schemas with the
SDK's generator, as `awere-sdk schema sync` writes the modules of others' schemas.
The JSON stays the source (the tests install it); the modules are never edited.
With `--check` it writes nothing and exits 1 when a module is out of date
(`tests/unit/test_fixture_schema_modules.py`).
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import cast

from awere_sdk._authoring.generate import generate_module
from awere_sdk.canonical import JsonValue, parse_json_bytes

from tests.support.sdk_schemas import FILES_CONFIG, SCHEMAS

SUPPORT = Path(__file__).resolve().parent


def _package(directory: Path) -> list[JsonValue]:
    return [
        cast(JsonValue, parse_json_bytes(path.read_bytes()))
        for path in sorted((directory / "schemas").rglob("*.json"))
    ]


def outputs() -> dict[Path, str]:
    groups: dict[str, tuple[str, list[JsonValue]]] = {
        "sdk_components": (
            "the schemas of the SDK example components (tests/support/sdk_schemas.py)",
            [*SCHEMAS.values(), FILES_CONFIG],
        ),
        "conformance_components": (
            "the schemas of the conformance fixtures (schemas/ and object-schemas/)",
            _package(SUPPORT / "conformance_components" / "schemas")
            + _package(SUPPORT / "conformance_components" / "object-schemas"),
        ),
        "soak_components": (
            "the schemas of the soak components (schemas/ and blob-schemas/)",
            _package(SUPPORT / "soak_components" / "schemas")
            + _package(SUPPORT / "soak_components" / "blob-schemas"),
        ),
    }
    return {
        SUPPORT / group / "fixture_schemas.py": generate_module(
            documents, title=title, disambiguate=True
        )
        for group, (title, documents) in groups.items()
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="regenerate the fixtures' schema classes"
    )
    parser.add_argument("--check", action="store_true")
    options = parser.parse_args(argv)
    stale = []
    for path, text in outputs().items():
        current = path.read_text(encoding="utf-8") if path.exists() else None
        if current == text:
            continue
        if options.check:
            stale.append(path)
        else:
            path.write_text(text, encoding="utf-8")
            print(f"wrote {path}")
    for path in stale:
        print(f"{path} is out of date", file=sys.stderr)
    return 1 if stale else 0


if __name__ == "__main__":
    raise SystemExit(main())
