"""Check cold and warm continuation runs on the selected L2 backend."""

from pathlib import Path

import pytest

from tests.support.run_budget import measure

# Use the backend selected for the containment tests.
from tests.support.sandbox_image import network_backend as network_backend  # noqa: F401

pytestmark = pytest.mark.timeout(600)


def test_representative_l2_cold_and_warm(tmp_path: Path, record_property) -> None:
    result = measure("l2", tmp_path)
    record_property("l2_continuation_measurements", result)
    # U is uncut, P is the parent, R is restored and E is derived.
    # Restore appends a second attempt to a copy of the parent.
    attempt_counts = {"U": 1, "P": 1, "R": 2, "E": 1}
    hypotheses = {
        "logical_time",
        "deterministic_components",
        "complete_snapshots",
        "recorded_inputs",
        "route_limits_not_reached",
        "ordered_replies",
        "no_side_doors",
        "lock_as_planned",
    }
    for temperature in ("cold", "warm"):
        sample = result[temperature]
        assert sample["digests"].keys() == attempt_counts.keys(), temperature
        assert sample["checks"].keys() == attempt_counts.keys(), temperature
        for name, check in sample["checks"].items():
            assert len(check["attempts"]) == attempt_counts[name], (temperature, name)
            assert set(check["hypotheses"]) == hypotheses, (temperature, name)
