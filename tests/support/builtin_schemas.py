"""The built-in schema package `awere` and the files generated from it.

`spec/schema/awere/` is the one normative schema package for the framework's own schemas. It
includes the host protocol, the population schema, the CLI documents,
the probe's schemas and the conformance requester's configuration. One copy is
generated from it, never edited by hand: `src/awere/schemas/builtin/`, byte for byte,
which the implementation loads (an installed `awere` has no `spec/`).

`spec/S11-command-line.md` 11.4 refers to the package's `awere.cli` document by its path
and does not repeat it.

`python -m tests.support.builtin_schemas` regenerates the copy; the tests check that it
is current.
"""

from __future__ import annotations

import re
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PACKAGE = ROOT / "spec" / "schema" / "awere"
COPY = ROOT / "src" / "awere" / "schemas" / "builtin"
S11 = ROOT / "spec" / "S11-command-line.md"
_REFERENCE = re.compile(r"\]\(schema/awere/schemas/(cli-\d+\.\d+\.json)\)")


def package_files() -> dict[str, bytes]:
    """Every file of the normative package, by its path inside the package."""
    return {
        path.relative_to(PACKAGE).as_posix(): path.read_bytes()
        for path in sorted(PACKAGE.rglob("*"))
        if path.is_file()
    }


def copy_files() -> dict[str, bytes]:
    """Every file of the implementation's copy, by its path inside the package."""
    return {
        path.relative_to(COPY).as_posix(): path.read_bytes()
        for path in sorted(COPY.rglob("*"))
        if path.is_file() and "__pycache__" not in path.parts
    }


def s11_cli_schema() -> Path:
    """The `awere.cli` document of the package that S11 11.4 names as normative."""
    found = _REFERENCE.search(S11.read_text(encoding="utf-8"))
    assert found is not None, "S11 names no awere.cli schema document"
    return PACKAGE / "schemas" / found.group(1)


def main() -> int:
    if COPY.exists():
        shutil.rmtree(COPY)
    COPY.mkdir(parents=True)
    for relative, data in package_files().items():
        target = COPY / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    print(f"regenerated {COPY.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
