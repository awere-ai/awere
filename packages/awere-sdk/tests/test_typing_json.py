"""Static typing of the JSON form: `json=True` gives
`In[JsonValue]`, `Out[JsonValue]`, `Request[JsonValue, JsonValue]` and
`Serve[JsonValue, JsonValue]`, checked by mypy and pyright on a small declaration file
(`typing/json_good.py`: no diagnostic; `typing/json_errors.py`: exactly the marked lines).

The overloads use a self type, which ty (0.0.69) does not apply to a class whose
parameter is invariant (`Out`, `Request`): ty reads `json=True` as `Any`. mypy and
pyright are in the development dependency group. Pyright uses the machine's Node.js or
fetches its own."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

TYPING = Path(__file__).resolve().parent / "typing"


def _tool(name: str) -> str | None:
    return shutil.which(
        name,
        path=str(Path(sys.executable).parent) + os.pathsep + os.environ.get("PATH", ""),
    )


def _mypy(name: str) -> set[int]:
    command = [
        _tool("mypy") or "mypy",
        "--python-executable",
        sys.executable,
        "--no-incremental",
        "--cache-dir",
        os.devnull,
        name,
    ]
    done = subprocess.run(command, cwd=TYPING, capture_output=True, text=True)
    assert done.returncode in (0, 1) and not done.stderr, done.stderr
    return {
        int(line)
        for line in re.findall(rf"^{re.escape(name)}:(\d+): error", done.stdout, re.M)
    }


def _pyright(name: str) -> set[int]:
    command = [
        _tool("pyright") or "pyright",
        "--outputjson",
        "--pythonpath",
        sys.executable,
        name,
    ]
    done = subprocess.run(command, cwd=TYPING, capture_output=True, text=True)
    if "nodeenv failed" in done.stderr:
        # Pyright brings its own Node.js when the machine has none; that needs the network.
        pytest.skip("gate dependency missing: pyright could not get Node.js")
    assert done.returncode in (0, 1) and not done.stderr, (done.stdout, done.stderr)
    return {
        diagnostic["range"]["start"]["line"] + 1
        for diagnostic in json.loads(done.stdout)["generalDiagnostics"]
        if diagnostic["severity"] == "error" and Path(diagnostic["file"]).name == name
    }


CHECKERS = {
    "mypy": _mypy,
    "pyright": _pyright,
}


@pytest.fixture(params=sorted(CHECKERS))
def checker(request: pytest.FixtureRequest):
    assert _tool(request.param) is not None, (
        f"{request.param} is not installed; it is in the dev dependency group (uv sync --dev)"
    )
    return CHECKERS[request.param]


def test_the_json_declarations_have_no_diagnostic(checker) -> None:
    assert checker("json_good.py") == set()


def test_every_deliberate_json_error_is_reported(checker) -> None:
    marked = {
        number
        for number, line in enumerate(
            (TYPING / "json_errors.py").read_text().splitlines(), start=1
        )
        if line.endswith("# error")
    }
    assert len(marked) == 4
    assert checker("json_errors.py") == marked


def test_pyright_preserves_task_argument_types() -> None:
    assert _pyright("good.py") == set()
    marked = {
        number
        for number, line in enumerate(
            (TYPING / "errors.py").read_text().splitlines(), start=1
        )
        if line.endswith("# error")
    }
    assert _pyright("errors.py") == marked


def test_ty_reports_diagnostics_only_on_json_type_assertions() -> None:
    """ty can infer Any inside the port types asserted by mypy and Pyright."""
    ty = shutil.which("ty") or str(Path(sys.executable).parent / "ty")
    if not Path(ty).exists():
        pytest.skip("ty is not installed")
    done = subprocess.run(
        [
            ty,
            "check",
            "--no-progress",
            "--error-on-warning",
            "--output-format",
            "gitlab",
            "--python",
            sys.prefix,
            "--extra-search-path",
            str(TYPING),
            "json_good.py",
        ],
        cwd=TYPING,
        capture_output=True,
        text=True,
    )
    assert done.returncode in (0, 1) and not done.stderr, (
        done.returncode,
        done.stdout,
        done.stderr,
    )
    diagnostics = json.loads(done.stdout)
    assert done.returncode == (1 if diagnostics else 0), done.stdout
    asserted = {
        number
        for number, line in enumerate(
            (TYPING / "json_good.py").read_text().splitlines(), start=1
        )
        if "assert_type(" in line
    }
    for diagnostic in diagnostics:
        location = diagnostic["location"]
        assert location["path"] == "json_good.py", diagnostic
        assert diagnostic["check_name"] == "type-assertion-failure", diagnostic
        assert location["positions"]["begin"]["line"] in asserted, diagnostic
