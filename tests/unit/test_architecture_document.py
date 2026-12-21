"""`notes/ARCHITECTURE.md` matches the tree: its unit table, its verb table."""

from __future__ import annotations

import importlib
import re
from pathlib import Path

from tests.unit.test_import_architecture import _PACKAGE_DEPENDENCIES

_ROOT = Path(__file__).parents[2]
_DOCUMENT = (_ROOT / "notes" / "ARCHITECTURE.md").read_text(encoding="utf-8")
_UNIT_ROW = re.compile(r"^\| `(\w+)` \| .* \| (.*) \|$", re.MULTILINE)
_TICKED = re.compile(r"`([^`]+)`")
_NAME = re.compile(r"^[A-Za-z_]\w*(\.[A-Za-z_]\w*)*$")


def _units_on_disk() -> set[str]:
    return {
        path.stem if path.suffix == ".py" else path.name
        for path in (_ROOT / "src" / "awere").iterdir()
        if path.name not in {"__init__.py", "__pycache__", "py.typed"}
    } | {"awere"}


def _unit_table() -> dict[str, set[str]]:
    start = _DOCUMENT.index("| Unit | Role | May import |")
    end = _DOCUMENT.index("\n\n", start)
    return {
        unit: set(_TICKED.findall(imports))
        for unit, imports in _UNIT_ROW.findall(_DOCUMENT[start:end])
    }


def test_the_unit_table_lists_every_unit_of_the_tree() -> None:
    assert set(_unit_table()) == _units_on_disk()


def test_the_unit_table_states_the_enforced_dependencies() -> None:
    assert _unit_table() == _PACKAGE_DEPENDENCIES


def _resolves(path: str) -> bool:
    """Whether `awere.<path>` is a module, or an attribute reached from one."""
    parts = path.split(".")
    for count in range(len(parts), 0, -1):
        try:
            value: object = importlib.import_module(".".join(["awere", *parts[:count]]))
        except ImportError:
            continue
        for name in parts[count:]:
            if not hasattr(value, name):
                return False
            value = getattr(value, name)
        return True
    return False


# The modules of the columns of the verb table, in order.
_VERB_COLUMNS = (
    "cli",
    "experiment.operations",
    "runs",
    "localrun.run",
    "attempt.preparation",
)


def test_every_function_named_in_the_verb_table_exists() -> None:
    from awere.cli.parser import build_parser

    start = _DOCUMENT.index("| Verb | `cli` |")
    end = _DOCUMENT.index("Below `attempt.preparation`")
    rows = [line for line in _DOCUMENT[start:end].splitlines() if line.startswith("| ")]
    missing = []
    plan, extra = build_parser().parse_known_args(["run", "--plan", "example.json"])
    assert plan.plan and not extra
    for row in rows[1:]:
        cells = [cell.strip() for cell in row.strip("|").split(" | ")]
        if "plan" in cells[0]:
            assert plan.handler.replace(":", ".") in _TICKED.findall(cells[1])
        for module, cell in zip(_VERB_COLUMNS, cells[1:], strict=True):
            for token in _TICKED.findall(cell):
                if not _NAME.match(token):
                    continue
                if not (_resolves(token) or _resolves(f"{module}.{token}")):
                    missing.append((cells[0], module, token))
    assert missing == []
