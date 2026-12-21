"""``spec/vectors/fold-1-*.json`` reproduce through the 4.0 fold (S7 7.8.5).

Each vector folds journal records with `Fold.apply` and gives the framework state
and its digest, or the refusal of a record that does not match. The files are
written by ``tests/support/fold_vectors.py``; the last test checks that they are
what the generator writes now.
"""

from __future__ import annotations

from typing import cast

import pytest

from awere.attempt.fold import Fold, state_digest
from awere.attempt.records import RECORD_TYPES, Record, RecordKind
from awere.schedule import engine, safetime
from awere.schedule.safetime import GraphView, SafeTime
from tests.support.fold_vectors import files, fold_case, render
from tests.support.vectors import (
    VECTOR_DIRECTORY,
    VectorCase,
    load_vector_cases,
    load_vector_document,
    vector_cases,
)

FILES = [f"fold-1-{n}.json" for n in range(1, 7)]


def test_every_file_states_its_layout() -> None:
    for name in FILES:
        document = load_vector_document(name)
        assert isinstance(document["description"], str)
        layout = cast(dict[str, str], document["layout"])
        assert set(layout) == {"case", "input", "expected"}


@pytest.mark.parametrize(
    "case", [case for name in FILES for case in vector_cases(name)]
)
def test_vector(case: VectorCase) -> None:
    result = fold_case(case.input)
    expected = cast(dict[str, object], case.expected)
    if "error" in expected:
        assert set(result) == {"error"}
        assert cast(str, expected["error"]) in cast(str, result["error"])
    else:
        assert result == expected


@pytest.mark.parametrize(
    "case",
    [
        case
        for name in FILES
        for case in vector_cases(name)
        if "error"
        not in cast(
            dict[str, object], cast(VectorCase, getattr(case, "values")[0]).expected
        )
    ],
)
def test_accepted_vector_needs_no_safe_time(
    case: VectorCase, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Recorded decisions reproduce state even with every path bound infinite.

    The call-legality check still runs, with the weakened bound. In particular,
    this patches construction and checkpoint replay as well as causal operations.
    """
    digests: list[str] = []
    apply = Fold.apply

    def capture(
        fold: Fold, record: Record, *, excluded: frozenset[str] = frozenset()
    ) -> None:
        apply(fold, record, excluded=excluded)
        digests.append(
            state_digest(fold.scheduler.state(include_flights=True), full=fold.full)
        )

    monkeypatch.setattr(Fold, "apply", capture)
    assert fold_case(case.input) == case.expected
    reference = list(digests)
    digests.clear()

    def no_safe_time(view: GraphView, name: str) -> SafeTime:
        return SafeTime(None, None, None, None, None, None)

    def no_emission_bounds(
        view: GraphView, *, excluded: object = ()
    ) -> dict[str, None]:
        return dict.fromkeys(view.nodes)

    for module in (engine, safetime):
        monkeypatch.setattr(module, "safe_time", no_safe_time)
        monkeypatch.setattr(module, "emission_bounds", no_emission_bounds)
    assert fold_case(case.input) == case.expected
    assert digests == reference


def test_the_vectors_cover_the_causal_record_types() -> None:
    seen: set[str] = set()
    for name in FILES:
        for case in load_vector_cases(name):
            records = cast(list[dict[str, object]], case.input["records"])
            seen.update(cast(str, record["record_type"]) for record in records)
    causal = {
        name for name, value in RECORD_TYPES.items() if value.kind is RecordKind.CAUSAL
    }
    # `violation` is a host-connection finding (S5 5.14) and has no scenario here.
    assert causal - seen <= {"run.violation", "run.member_initialized"}
    assert {"run.paused", "run.resumed", "run.evidence"} <= seen


def test_the_files_are_what_the_generator_writes() -> None:
    for name, document in files().items():
        assert (VECTOR_DIRECTORY / name).read_text(encoding="utf-8") == render(
            document
        ), f"{name} is out of date; run `python -m tests.support.fold_vectors`"
