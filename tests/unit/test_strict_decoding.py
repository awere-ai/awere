"""Stored and received JSON is read with the S1 decoder and, where canonical, checked."""

from __future__ import annotations

import os
from pathlib import Path

from awere.base.canonical import canonical_bytes
from awere.values.common import is_exact_version
from awere.workspace import OwnedWorkspace


def _scratch(container: Path, name: str, marker: bytes) -> Path:
    root = container / f".awere-scratch-{name}"
    root.mkdir()
    (root / ".awere-owner.json").write_bytes(marker)
    return root


def test_workspace_markers_are_read_as_canonical_documents(tmp_path: Path) -> None:
    """A noncanonical marker leaves its root as a residual instead of reclaiming it."""
    ended = {"boot": "boot", "pid": 2**31 - 1, "start": "1"}
    document = {
        "format": "awere.workspace-owner",
        "children": [],
        "owner": ended,
        "version": 1,
    }
    canonical = _scratch(tmp_path, "canonical", canonical_bytes(document))
    spaced = _scratch(
        tmp_path, "spaced", canonical_bytes(document).replace(b",", b", ")
    )

    reclaimed, residuals = OwnedWorkspace.reclaim(tmp_path)

    assert reclaimed == (str(canonical),)
    assert residuals == (str(spaced),)
    assert spaced.exists() and not canonical.exists()


def test_operator_and_catalogue_paths_do_not_use_lenient_json() -> None:
    """Stored and received JSON uses the strict decoder outside named exceptions."""
    repository = Path(__file__).resolve().parents[2]
    sources = (
        repository / "src" / "awere",
        repository / "packages" / "awere-sdk" / "src" / "awere_sdk",
    )
    lenient = {
        os.fspath(path.relative_to(repository))
        for root in sources
        for path in root.rglob("*.py")
        if "json.loads(" in path.read_text(encoding="utf-8")
    }
    # Allowed: the SDK's copy of the strict decoder (the framework's own keeps one
    # strict `JSONDecoder` and calls no `json.loads`), and the authoring tool's reading
    # of what its own helper process prints (`awere-sdk`: the introspection of the
    # project's classes); none of it is stored or received data.
    # Shell completion reads JSON only to suggest names. The commands themselves
    # decode and validate their inputs independently when invoked. The model-bot example
    # shows an author's code, which reads a provider's reply with the standard library.
    authoring = "packages/awere-sdk/src/awere_sdk/_authoring/"
    assert lenient == {
        "packages/awere-sdk/src/awere_sdk/canonical.py",
        authoring + "examples/model-bot/src/model_bot/bot.py",
        authoring + "examples/model-bot/tests/test_bot.py",
        authoring + "introspect.py",
        authoring + "project.py",
        "src/awere/cli/completion_commands.py",
    }


def test_exact_versions_refuse_booleans_and_floats() -> None:
    """The shared version check is integer-only."""
    assert is_exact_version(2, 1, 2)
    assert not is_exact_version(2.0, 2)
    assert not is_exact_version(True, 1)
    assert not is_exact_version(False, 0)
    assert not is_exact_version("1", 1)
    assert not is_exact_version(3, 1, 2)
