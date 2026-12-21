"""Git provenance for tests that exercise a source checkout."""

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def checkout_head(root: Path = ROOT) -> str | None:
    git = shutil.which("git")
    if git is None:
        return None
    result = subprocess.run(
        [git, "rev-parse", "--show-toplevel", "HEAD"],
        cwd=root,
        capture_output=True,
        text=True,
    )
    if result.returncode:
        return None
    checkout, _, head = result.stdout.rstrip().rpartition("\n")
    return head if Path(checkout).resolve() == root.resolve() else None


def require_git_checkout(root: Path = ROOT) -> str:
    head = checkout_head(root)
    if not head:
        pytest.skip(
            "gate dependency missing: a git checkout and the git executable are required"
        )
    return head
