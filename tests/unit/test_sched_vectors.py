"""``spec/vectors/scheduling-1-*.json`` reproduce through the scheduling engine.

Safe-time cases are pure functions of a state. Run cases without a schedule must
give the pinned trajectory for every order of calls and completions, and, where
the case names bound modes, for every legal bound (S4 4.14, 4.18).
"""

from __future__ import annotations

from typing import cast

import pytest

from awere.logical_time.position import Position
from awere.schedule.order import shuffle_key
from tests.support.schedule_harness import (
    change_case,
    drive,
    executor_from_case,
    order_case,
    run_case,
    safe_time_case,
)
from tests.support.vectors import VectorCase, load_vector_document, vector_cases

FILES = [
    "scheduling-1-order.json",
    *(f"scheduling-1-v{n}.json" for n in range(1, 16)),
]
SEEDS = range(6)


def _cases() -> list[object]:
    return [case for name in FILES for case in vector_cases(name)]


def test_every_file_states_its_layout() -> None:
    for name in FILES:
        document = load_vector_document(name)
        assert isinstance(document["description"], str)
        assert isinstance(document["layout"], dict)


@pytest.mark.parametrize("case", _cases())
def test_vector(case: VectorCase) -> None:
    spec = case.input
    match spec["kind"]:
        case "safe_time":
            assert safe_time_case(spec) == case.expected
        case "order":
            assert order_case(spec) == case.expected
        case "key":
            position = cast(list[int], spec["position"])
            key = shuffle_key(
                cast(int, spec["seed"]),
                cast(str, spec["receiver"]),
                Position(position[0], position[1]),
                cast(str, spec["sender"]),
            )
            assert key.hex() == case.expected
        case "change":
            assert change_case(spec) == case.expected
        case "run":
            assert run_case(spec) == case.expected
            if "schedule" in spec:
                return
            reference = executor_from_case(spec)
            drive(reference)
            digest = reference.scheduler.trajectory().digest()
            for mode in cast(list[str], spec.get("bounds_modes", ["max"])):
                for seed in SEEDS:
                    executor = executor_from_case(spec)
                    drive(executor, seed=seed, bounds=mode)
                    assert executor.scheduler.trajectory().digest() == digest
                    assert (
                        run_case({**spec, "bounds": mode}, seed=seed) == case.expected
                    )
        case other:
            raise AssertionError(f"unknown op {other!r}")
