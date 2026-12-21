"""S4-V18 documents and S1 digests, computed by replay without component code."""

from __future__ import annotations

import hashlib
from collections import defaultdict
from copy import deepcopy
from dataclasses import replace
from typing import Any, cast

import pytest

from awere.attempt.trajectory_stream import trajectory_digest
from awere.base.canonical import JsonValue, canonical_bytes
from awere.base.schema import ValidationError, validate
from awere.schedule.records import Trajectory
from tests.support.fold_vectors import render
from tests.support.format_schemas import schema_of, validate_record
from tests.support.trajectory_vectors import TrajectorySource, document, evaluate
from tests.support.vectors import VECTOR_DIRECTORY, load_vector_document, vector_cases


def _cases() -> list[dict[str, Any]]:
    return cast(
        list[dict[str, Any]], load_vector_document("trajectory-1.json")["cases"]
    )


@pytest.mark.parametrize("case", vector_cases("trajectory-1.json"))
def test_vector(case) -> None:
    for attempt in case.input["attempts"]:
        for record in attempt:
            validate_record(record)
    assert evaluate(case.input) == case.expected
    expected = case.expected
    assert (
        expected["digest"]
        == "sha256:" + hashlib.sha256(canonical_bytes(expected["document"])).hexdigest()
    )
    validate(schema_of("trajectory", 1), expected["document"])
    if expected["document"]["run_end"] is not None:
        validate(schema_of("trajectory", 1), expected["document"]["run_end"], "RunEnd")
    digest, ended = trajectory_digest(TrajectorySource(case.input))
    assert digest == expected["digest"]
    assert ended == (expected["document"]["run_end"] is not None)


def test_vectors_regenerate_and_equal_groups_have_one_document() -> None:
    assert (VECTOR_DIRECTORY / "trajectory-1.json").read_text("utf-8") == render(
        document()
    )
    groups: dict[str, list[Any]] = defaultdict(list)
    for case in _cases():
        if "same_trajectory" in case:
            groups[case["same_trajectory"]].append(case["expected"])
    assert set(groups) == {
        "three-component",
        "partitioned-step",
        "directed",
        "drain-wait",
    }
    for cases in groups.values():
        assert all(case == cases[0] for case in cases)


def test_open_empty_run_has_a_digest_and_exact_canonical_bytes() -> None:
    trajectory = Trajectory((), (), (), (), (), (), None)
    assert trajectory.document() == {
        "format": "awere.trajectory",
        "version": 1,
        "outputs": [],
        "inputs": [],
        "drops": [],
        "component_ends": [],
        "dynamic_instances": [],
        "run_end": None,
    }
    data = deepcopy(_cases()[0]["input"])
    data["attempts"] = [data["attempts"][0][:1]]  # Initialized, before any call.
    assert evaluate(data)["document"] == trajectory.document()
    assert trajectory_digest(TrajectorySource(data)) == (trajectory.digest(), False)
    # No schema permits old inspection members in the normative document.
    with pytest.raises(ValidationError):
        validate(
            schema_of("trajectory", 1),
            cast(JsonValue, {**trajectory.document(), "batches": []}),
        )


def test_timer_names_and_cut_state_never_enter_the_document() -> None:
    from awere.attempt.history import run_trajectory

    case = _cases()[3]
    trajectory = run_trajectory(TrajectorySource(case["input"]))
    changed = replace(
        trajectory,
        batches=tuple(
            replace(batch, timers=(("any component-chosen id", 900),))
            for batch in trajectory.batches
        ),
        cuts=(),
    )
    assert changed.to_json() != trajectory.to_json()
    assert changed.document() == trajectory.document()
    assert changed.digest() == trajectory.digest()
    # Inputs handed over are observable even when no output results from them.
    batch = next(batch for batch in trajectory.batches if batch.inputs)
    changed = replace(
        trajectory,
        batches=tuple(
            replace(item, inputs=()) if item is batch else item
            for item in trajectory.batches
        ),
    )
    assert changed.digest() != trajectory.digest()


def test_draining_end_and_failure_boundary_retain_only_the_selected_result() -> None:
    from awere.attempt.history import run_trajectory

    cases = {case["name"]: case for case in _cases()}
    drained = run_trajectory(
        TrajectorySource(cases["draining-end-with-after-end-outputs"]["input"])
    )
    assert drained.end is not None and drained.end.after_end
    assert drained.end.cutoff is not None
    assert all(output.position <= drained.end.cutoff for output in drained.outputs)
    assert all(
        item.effective < drained.end.cutoff
        for batch in drained.batches
        for item in batch.inputs
    )
    stopped = cases["failure-boundary-excludes-open-call"]
    source = TrajectorySource(stopped["input"])
    excluded = cast(
        list[str],
        next(
            record.payload["excluded"]
            for record in source.records["R:attempt-1"]
            if record.record_type == "run.stopped"
        ),
    )
    assert excluded
    selected = run_trajectory(source)
    assert not any(batch.execution in excluded for batch in selected.batches)
    raw = [
        record.payload["inputs"]
        for record in source.records["R:attempt-1"]
        if record.record_type == "run.called"
        and record.payload["execution"] in excluded
    ]
    assert any(raw)  # The cut really excludes a handed-over input, not only a timer.
