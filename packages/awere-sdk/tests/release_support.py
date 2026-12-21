"""Install a packed release for SDK scratch experiments."""

from __future__ import annotations

from pathlib import Path

from awere_sdk import runs, testing


def scratch_with_release(root: Path, packed: testing.Packed) -> runs.Experiment:
    return testing.scratch_experiment(root, install=[packed])
