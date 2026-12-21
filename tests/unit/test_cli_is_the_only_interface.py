"""The `awere` command is AWERE's only external interface: nothing outside the framework
imports the `awere` Python package.

Only `src/awere` (the framework), `tests/` (its tests) and `benchmarks/` (development
tools) may import `awere`. Everything else is a user of AWERE and drives the command, or
imports `awere_sdk`: the examples (and their runner), the packages
and their own tests, the documentation snippets and the `docs/_tools` scripts, and the
code in the documentation pages.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

ROOT = Path(__file__).parents[2]

ALLOWED = ("src/awere", "tests", "benchmarks")
"""The places that may import `awere`."""

EXEMPT = {
    "docs/reference/guarantees-and-status.md": "names the internal `awere` modules to say that they are"
    " internal",
}
"""Paths (a directory with everything under it, or a file) that are not checked, with
the reason."""

SKIPPED_DIRECTORIES = {
    ".git",
    ".venv",
    ".pytest_cache",
    ".ruff_cache",
    "__pycache__",
    "site",
}
USER_PAGES = ("README.md", "CHANGELOG.md", "docs", "examples", "packages")
"""The pages that users read; the specification (`spec/`) and the generated format table
name the framework's own modules as the readers of formats, which is not an interface."""
RETIRED_MODULES = ("evidence", "component_conformance", "protocol_conformance")
"""The `awere` modules that the documentation used to teach as interfaces: no user page
names them except the exempt status page."""

_IMPORT = re.compile(r"(?:^|[\s;'\"(])(?:from|import)\s+awere(?![\w-])(?!_)")
_FENCE = re.compile(r"^\s*(```|~~~)")
_RETIRED = re.compile(r"\bawere\.(?:" + "|".join(RETIRED_MODULES) + r")\b")


def _inside(path: Path, places: tuple[str, ...] | dict[str, str]) -> bool:
    relative = path.relative_to(ROOT).as_posix()
    return any(
        relative == place or relative.startswith(place + "/") for place in places
    )


def _files() -> list[Path]:
    found: list[Path] = []
    for path in sorted(ROOT.rglob("*")):
        if not path.is_file() or SKIPPED_DIRECTORIES & set(
            path.relative_to(ROOT).parts
        ):
            continue
        if _inside(path, ALLOWED) or _inside(path, EXEMPT):
            continue
        if path.suffix in {".py", ".sh", ".md", ".txt"}:
            found.append(path)
        elif not path.suffix:
            with path.open("rb") as stream:
                if re.match(rb"#!.*\bpython", stream.readline()):
                    found.append(path)
    return found


def _imports_awere(source: str) -> list[int]:
    """The lines of the `import awere...` and `from awere... import` statements."""
    tree = ast.parse(source)
    lines: list[int] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            names = [node.module or ""]
        else:
            continue
        if any(name == "awere" or name.startswith("awere.") for name in names):
            lines.append(node.lineno)
    return lines


def _fenced_lines(text: str) -> list[tuple[int, str]]:
    """The lines of a Markdown page that are inside code fences."""
    result: list[tuple[int, str]] = []
    inside = False
    for number, line in enumerate(text.splitlines(), 1):
        if _FENCE.match(line):
            inside = not inside
        elif inside:
            result.append((number, line))
    return result


def violations() -> list[str]:
    found: list[str] = []
    for path in _files():
        name = path.relative_to(ROOT).as_posix()
        text = path.read_text(encoding="utf-8")
        if path.suffix == ".py" or not path.suffix:
            found.extend(f"{name}:{n}" for n in _imports_awere(text))
        elif path.suffix == ".md":
            found.extend(
                f"{name}:{n}" for n, line in _fenced_lines(text) if _IMPORT.search(line)
            )
            # The stability policy names historical modules to define the boundary.
            if _inside(path, USER_PAGES) and name != "docs/reference/api-stability.md":
                found.extend(
                    f"{name}:{n}"
                    for n, line in enumerate(text.splitlines(), 1)
                    if _RETIRED.search(line)
                )
        else:
            found.extend(
                f"{name}:{n}"
                for n, line in enumerate(text.splitlines(), 1)
                if _IMPORT.search(line)
            )
    return found


def test_nothing_outside_the_framework_imports_awere() -> None:
    assert violations() == []


def test_the_check_sees_the_places_it_is_meant_to_check() -> None:
    checked = {path.relative_to(ROOT).as_posix() for path in _files()}
    for expected in (
        "examples/__main__.py",
        "examples/own_host/probe/bundle/bin/host",
        "docs/_snippets/cli_from_python.py",
        "docs/_snippets/quickstart.sh",
        "docs/_tools/build_zensical.py",
        "docs/guide/evidence/read-a-run.md",
        "packages/awere-sdk/src/awere_sdk/__init__.py",
        "packages/awere-sdk/tests/test_authoring.py",
        "README.md",
    ):
        assert expected in checked, expected
    assert not any(name.startswith(("src/awere/", "tests/")) for name in checked)


def test_the_check_finds_an_import() -> None:
    assert _imports_awere("import awere\n") == [1]
    assert _imports_awere("import awere.evidence as e\n") == [1]
    assert _imports_awere("def f():\n    from awere.runs import run\n") == [2]
    assert _imports_awere("import awere_sdk\nfrom awere_sdk import pack\n") == []
    assert _imports_awere("text = 'import awere'\n") == []
    assert _IMPORT.search("python -c 'import awere; print(1)'")
    assert not _IMPORT.search("import awere_sdk")
    assert not _IMPORT.search("from awere_sdk import testing")
    assert _fenced_lines("a\n```python\nimport awere\n```\nb\n") == [
        (3, "import awere")
    ]
