"""Test the verifier’s independence and source line budget."""

import ast
import sys
from pathlib import Path

import pytest

PACKAGE = Path(__file__).resolve().parents[1] / "src" / "awere_verify"
MODULES = sorted(PACKAGE.rglob("*.py"))

# The global budget counts non-blank, non-comment, non-docstring lines with Ruff
# formatting. Each module also has its own source-size budget.
SOURCE_LINE_LIMIT = 9500
BUDGET = {
    "__init__.py": 1,
    "__main__.py": 2,
    "interfaces.py": 21,  # the internal interfaces as type aliases
    "canonical.py": 121,  # S1
    "container.py": 1040,  # S7A, S7B 7B.2
    "sealed.py": 216,  # S7A 7A.5
    "records.py": 895,  # S7B 7B.3-7B.5, 7B.7-7B.9
    # The fold (S4, S7 7.8): dispatch, start, calls and commits;
    "fold.py": 794,
    "foldbase.py": 84,  # the refusal, record-type sets, position and order helpers
    "returns.py": 123,  # S4 4.5.5, S7B 7B.3 return checks
    "delivery.py": 158,  # S7B 7B.3 deliveries, S4 4.6
    "dynamic.py": 183,  # S3 3.8, S4 4.6.3
    "ends.py": 382,  # S4 4.12, framework events, stops, settling
    "replay.py": 377,  # S7 7.8, S7B 7B.8.1
    "observations.py": 729,  # S7B 7B.9.1 cross-record authorities
    "charges.py": 239,  # S4 4.5.6-4.5.7, 4.8; S7 7.8.4
    "derive.py": 219,  # S4 4.11.3, S7 7.11.6
    "trajectory.py": 73,  # S4 4.19
    "hypotheses.py": 274,  # S7 7.9
    "report.py": 263,  # report shape and verdict
    "terminal.py": 8,  # visible escapes for reports and ZIP member names
    "cli.py": 137,  # commands and checkpoint state output
    "vectors.py": 392,  # specification vectors
    "experiment.py": 312,  # S7A 7A.4 outer container and report
    "experiment_archive.py": 129,  # ZIP inventory and streaming member reads
    "experiment_dependencies.py": 195,  # data closure and dependency walk
    "experiment_documents.py": 290,  # authored run spec and change set rules
    "experiment_evidence.py": 218,  # enclosed evidence and checkpoint closure
    "experiment_tar.py": 85,  # S7A 7A.4 cumulative nested tar limits
    "experiment_packages.py": 196,  # S2 2.3 package digests and image rows
    "wire.py": 146,  # strict document shapes and shared wire types
    "schema_document.py": 185,  # carried S3 schema documents
    "iregexp.py": 247,  # S3 pattern grammar and default matching
    "run_index.py": 85,  # scratch indexes for run objects and documents
    "run_lock.py": 146,  # S6 lock forms and schema identities
    "run_objects.py": 306,  # S7 7.4.4 owned closure
    "run_summary.py": 135,  # S7A 7A.2 completeness, counts and warnings
}
assert sum(BUDGET.values()) <= SOURCE_LINE_LIMIT


def docstring_lines(tree):
    """The line numbers of module, class and function docstrings."""
    lines = set()
    for node in ast.walk(tree):
        kinds = (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
        if not isinstance(node, kinds) or not node.body:
            continue
        first = node.body[0]
        if (
            isinstance(first, ast.Expr)
            and isinstance(first.value, ast.Constant)
            and isinstance(first.value.value, str)
            and first.end_lineno is not None
        ):
            lines.update(range(first.lineno, first.end_lineno + 1))
    return lines


def code_lines(path):
    """Non-blank, non-comment, non-docstring lines."""
    text = path.read_text()
    docstrings = docstring_lines(ast.parse(text))
    count = 0
    for number, line in enumerate(text.splitlines(), 1):
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and number not in docstrings:
            count += 1
    return count


def imports(path):
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            yield from (a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            yield node.module


@pytest.mark.parametrize("path", MODULES, ids=lambda p: p.name)
def test_imports_only_the_standard_library(path):
    allowed = (
        set(sys.stdlib_module_names)
        | {"awere_verify"}
        | ({"cryptography"} if path.name == "sealed.py" else set())
    )
    bad = [name for name in imports(path) if name.split(".")[0] not in allowed]
    assert not bad, f"{path.name} imports {bad}"


def test_the_runtime_cannot_be_imported():
    for name in ("awere", "awere_sdk", "awere_toolkits.x"):
        with pytest.raises(
            ImportError,
            match=rf"^{name.partition('.')[0]}: the independent verifier must not import the runtime$",
        ):
            __import__(name)


def test_size_budget():
    counts = {p.relative_to(PACKAGE).as_posix(): code_lines(p) for p in MODULES}
    unplaced = sorted(set(counts) - set(BUDGET))
    assert not unplaced, f"modules without a budget: {unplaced}"
    over = {}
    for name, limit in BUDGET.items():
        if counts.get(name, 0) > limit:
            over[name] = (counts[name], limit)
    assert not over, f"over budget: {over}"


def test_within_the_verifier_source_size_budget():
    assert sum(code_lines(p) for p in MODULES) <= SOURCE_LINE_LIMIT
