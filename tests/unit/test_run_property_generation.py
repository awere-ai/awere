"""Check construction and shrinking of generated cases with Hypothesis."""

import asyncio
import tempfile
from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest
from hypothesis import given, seed, settings
from hypothesis import strategies as st

from awere.attempt.records import COMMIT
from awere.attempt.store import RunStore
from awere.localrun.plan import scheduler_spec
from tests.support.run_journal import LiveJournal
from tests.support.run_properties import FAMILIES, Case, execute_case, faithful_lock
from tests.support.run_strategies import cases


@pytest.mark.parametrize("family", FAMILIES)
@given(data=st.data())
def test_case_round_trip_and_executing_projection(family: str, data) -> None:
    case = data.draw(cases(family))
    assert Case.from_json(case.to_json()) == case
    lock, manifests = faithful_lock(case.spec())
    assert scheduler_spec(lock, manifests) == case.spec()
    with pytest.raises(FrozenInstanceError):
        case.horizon = 99


def test_cleanup_during_a_shrinking_failure(tmp_path: Path) -> None:
    created = []
    failed_seeds = []
    original = LiveJournal.capture

    from unittest.mock import patch

    @seed(42)
    @settings(max_examples=8, database=None, deadline=None)
    @given(st.integers(0, 64))
    def fails(executor_seed):
        with tempfile.TemporaryDirectory(dir=tmp_path) as directory:
            root = Path(directory)
            created.append(root)
            injected = False

            def broken(collector, attempt, sequence, fold, records):
                nonlocal injected
                original(collector, attempt, sequence, fold, records)
                if (
                    executor_seed >= 2
                    and not injected
                    and any(record.record_type == COMMIT for record in records)
                ):
                    injected = True
                    failed_seeds.append(executor_seed)
                    raise AssertionError("deliberate shrinking witness")

            try:
                with patch.object(LiveJournal, "capture", broken):
                    asyncio.run(
                        execute_case(Case(executor_seed=executor_seed), root / "run")
                    )
            finally:
                # A deleted directory alone would conceal an unreleased store.
                with RunStore(root / "run") as store:
                    store.claim()
            assert not injected

    with pytest.raises(AssertionError, match="deliberate shrinking witness"):
        fails()
    assert max(failed_seeds) > 2
    assert failed_seeds[-1] == 2
    assert len(set(failed_seeds)) > 1
    assert len(created) > 1
    assert all(not path.exists() for path in created)
    assert LiveJournal.capture is original
