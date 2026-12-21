"""Generated replay and prefix cases with fixed boundary and negative cases."""

from __future__ import annotations

import json
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from awere.attempt.history import journal_until
from awere.attempt.preparation import list_checkpoints
from awere.attempt.store import RunStore
from awere.base.digest import canonical_digest
from tests.support.git_checkout import require_git_checkout
from tests.support.run_properties import FAMILIES, Action, Case
from tests.support.run_property_oracles import run_property
from tests.support.run_strategies import cases, prefix_cases


@pytest.mark.parametrize("family", FAMILIES)
@given(data=st.data())
def test_generated_replay(family: str, data) -> None:
    case = data.draw(
        cases(family, extended=settings.get_current_profile_name() == "extended")
    )
    run_property(case, "replay")


@pytest.mark.parametrize("family", FAMILIES)
@settings(max_examples=100 if settings.get_current_profile_name() == "extended" else 6)
@given(data=st.data())
def test_generated_changed_prefix(family: str, data) -> None:
    case = data.draw(
        prefix_cases(family, extended=settings.get_current_profile_name() == "extended")
    )
    run_property(case, "prefix")


@pytest.mark.parametrize(
    "property_name",
    [
        "replay-measured",
        "replay-held",
        "replay-stopped",
        "replay-failed",
        "replay-rejected",
    ],
)
def test_replay_boundary_witnesses(property_name: str) -> None:
    run_property(Case(actions=(Action(1, 3), Action(3, 5))), property_name)


def test_live_full_and_digest_are_equal() -> None:
    full = run_property(Case(), "replay-full")
    digest = run_property(Case(), "replay-digest")
    assert full["digest"] == digest["digest"]


@pytest.mark.parametrize(
    "property_name", ["prefix-mixed", "prefix-inject", "prefix-two-level"]
)
def test_changed_prefix_boundary_witnesses(property_name: str) -> None:
    run_property(
        Case(actions=(Action(0, 3), Action(3, 5)), horizon=10, lookahead=2),
        property_name,
    )


def test_negative_recorded_value_is_detected(tmp_path: Path) -> None:
    # Mutate one otherwise valid recorded return, not the expected live journal.
    # A store double retains the original lock and every other journal field.
    iterate = RunStore.iterate

    def changed(store, attempt, start=1, only=None):
        records = list(iterate(store, attempt, start, only))
        candidates = [
            index
            for index, (_, r) in enumerate(records)
            if r.record_type == "run.committed"
            and cast(dict[str, Any], r.payload["result"]).get("outputs")
        ]
        for index, (seq, record) in enumerate(records):
            if candidates and index == candidates[-1]:
                payload = dict(record.payload)
                returned = dict(cast(dict[str, Any], payload["result"]))
                returned["outputs"] = [dict(o) for o in returned["outputs"]]
                returned["outputs"][0]["value"] = 999999
                payload["result"] = returned
                payload["result_digest"] = canonical_digest(returned)
                record = replace(record, payload=payload)
            yield seq, record

    with (
        patch.object(RunStore, "iterate", changed),
        pytest.raises(AssertionError, match="expected_digest"),
    ):
        run_property(Case(), "replay-full", artifacts=tmp_path / "negative-value")
    result = json.loads((tmp_path / "negative-value" / "result.json").read_text())
    assert result["comparisons"][0]["first_difference"]["part"] == "outputs"


def test_negative_prefix_boundary_is_detected(tmp_path: Path) -> None:

    # Resolve the real origin but substitute a later journal cut. The production
    # lineage reader and the saved live prefix stay untouched.
    def later(store, checkpoint):
        later_cut = list_checkpoints(store)[1].published.checkpoint
        assert later_cut.journal != checkpoint.journal
        return journal_until(store, later_cut)

    with (
        patch("tests.support.run_property_oracles.journal_until", later),
        pytest.raises(AssertionError, match="expected_digest"),
    ):
        run_property(
            Case(actions=(Action(0, 3), Action(3, 5))),
            "prefix",
            artifacts=tmp_path / "negative-prefix",
        )
    result = json.loads((tmp_path / "negative-prefix" / "result.json").read_text())
    assert result["comparisons"][-1]["label"] == "source-prefix"
    assert result["comparisons"][-1]["first_difference"] is not None


@pytest.mark.parametrize("property_name", ["replay", "prefix"])
def test_standalone_property_reproduction(property_name: str, tmp_path: Path) -> None:
    head = require_git_checkout()
    case = tmp_path / "case.json"
    case.write_text(Case().to_json())
    output = tmp_path / "artifacts"
    result = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "tests.support.run_properties",
            "--case",
            str(case),
            "--property",
            property_name,
            "--artifacts",
            str(output),
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    evidence = json.loads((output / "result.json").read_text())
    assert evidence["dispatch"] and evidence["comparisons"]
    assert evidence["fixture_version"] == 1
    assert evidence["metadata"]["hypothesis"]
    assert evidence["metadata"]["revision"] == head
    assert list(output.glob("*.awere-run"))


def test_replaces_a_real_pending_input() -> None:
    run_property(
        Case(actions=(Action(0, 3), Action(4, 5)), horizon=10, sample=3),
        "prefix-replace",
    )


def test_structural_failure_shrinks_and_keeps_diagnostics() -> None:
    """Exercise shrinking through the real runner, retention and store cleanup."""
    import tempfile

    from hypothesis import seed

    from tests.support import run_property_oracles as oracles

    head = require_git_checkout()
    compare_original = oracles.compare
    observed = []
    retained = []

    with tempfile.TemporaryDirectory(prefix="shrink-evidence-") as directory:
        root = Path(directory)

        @seed(42)
        @settings(max_examples=8, database=None, deadline=None)
        @given(st.lists(st.integers(0, 8), min_size=1, max_size=3))
        def fails(values):
            case = Case(actions=tuple(Action(1, value) for value in values))
            destination = root / str(len(observed))
            observed.append(case)

            def perturbed(expected, actual, evidence, label):
                if len(values) >= 2 and actual.outputs:
                    actual = replace(
                        actual,
                        outputs=(
                            replace(actual.outputs[0], value=999999),
                            *actual.outputs[1:],
                        ),
                    )
                compare_original(expected, actual, evidence, label)

            with patch.object(oracles, "compare", perturbed):
                try:
                    run_property(case, "replay-full", artifacts=destination)
                except AssertionError:
                    retained.append(destination)
                    raise

        with pytest.raises(AssertionError, match="expected_digest"):
            fails()
        assert any(len(case.actions) > 2 for case in observed)
        minimized = Case.from_json((retained[-1] / "case.json").read_text())
        assert minimized.actions == (Action(1, 0), Action(1, 0))
        for destination in retained:
            evidence = json.loads((destination / "result.json").read_text())
            assert evidence["dispatch"] and evidence["metadata"]["revision"] == head
            assert evidence["comparisons"][-1]["first_difference"]["part"] == "outputs"
            assert (destination / "source-records.json").exists()
            assert (destination / "source.awere-run").exists()
            with RunStore(destination / "stores" / "source") as store:
                store.claim()
