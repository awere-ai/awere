"""Static typing of the API: the example component passes the type
checker, and each deliberate error of `typing/errors.py` is reported, no other line."""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

TYPING = Path(__file__).resolve().parent / "typing"
TY = shutil.which("ty") or str(Path(sys.executable).parent / "ty")

pytestmark = pytest.mark.skipif(not Path(TY).exists(), reason="ty is not installed")


def _diagnostics(name: str, expected_exit: int) -> set[int]:
    completed = subprocess.run(
        [
            TY,
            "check",
            "--no-progress",
            "--python",
            sys.prefix,
            "--extra-search-path",
            str(TYPING),
            name,
        ],
        cwd=TYPING,
        capture_output=True,
        text=True,
    )
    assert completed.returncode == expected_exit and not completed.stderr, (
        completed.returncode,
        completed.stdout,
        completed.stderr,
    )
    return {
        int(line)
        for line in re.findall(rf"--> {re.escape(name)}:(\d+):", completed.stdout)
    }


def test_the_example_has_no_diagnostic() -> None:
    assert _diagnostics("good.py", expected_exit=0) == set()


def test_every_deliberate_error_is_reported() -> None:
    marked = {
        number
        for number, line in enumerate(
            (TYPING / "errors.py").read_text().splitlines(), start=1
        )
        if line.endswith("# error")
    }
    assert len(marked) == 14
    assert _diagnostics("errors.py", expected_exit=1) == marked
