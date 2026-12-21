"""AttemptEngineering settings change how calls are made, never the results (S4 4.13, 4.14).

The controller can give each call a smaller legal bound and make eager calls under
the `threshold` policy. The component conformance suite runs a run under these
settings to check bound and policy invariance through the real runtime.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from pathlib import Path

import pytest

from awere.attempt.records import CALL
from awere.attempt.store import RunStore
from awere.attempt.values import AttemptEngineering
from tests.support.run_runs import (
    pool_for,
    reference,
    scheduler_harness,
    start_scenario,
    stored_trajectory,
)
from tests.unit.test_sched_properties import FAMILIES

SEEDS = 4

pytestmark = pytest.mark.usefixtures(scheduler_harness.__name__)


def calls_of(root: Path) -> list[Mapping[str, object]]:
    with RunStore(root, read_only=True) as store:
        return [
            record.payload
            for attempt_id, _ in store.attempts()
            for _, record in store.read(attempt_id)
            if record.record_type == CALL
        ]


def run_with(
    root: Path, family: str, seed: int, engineering: AttemptEngineering
) -> None:
    scenario = FAMILIES[family](seed)

    async def main() -> None:
        controller = await start_scenario(
            root,
            scenario,
            pool_for(scenario, seed=seed),
            engineering=engineering,
        )
        assert await controller.run() == "succeeded"
        controller.store.close()

    asyncio.run(main())


@pytest.mark.parametrize("family", sorted(FAMILIES))
@pytest.mark.parametrize(
    "engineering",
    [
        AttemptEngineering(workers=3, backoff_base=0.0, bounds="smallest"),
        AttemptEngineering(workers=3, backoff_base=0.0, bounds="middle"),
        AttemptEngineering(
            workers=3, backoff_base=0.0, eager="threshold", eager_delta=0
        ),
        AttemptEngineering(
            workers=3,
            backoff_base=0.0,
            eager="threshold",
            eager_delta=5,
            bounds="smallest",
        ),
    ],
    ids=["smallest", "middle", "eager", "eager-smallest"],
)
def test_results_do_not_depend_on_bounds_or_the_eager_policy(
    family: str, engineering: AttemptEngineering, tmp_path: Path
) -> None:
    for seed in range(SEEDS):
        scenario = FAMILIES[family](seed)
        run_with(tmp_path / f"{seed}", family, seed, engineering)
        assert stored_trajectory(tmp_path / f"{seed}") == reference(scenario), (
            family,
            seed,
        )


def test_the_settings_take_effect(tmp_path: Path) -> None:
    settings = {
        "plain": AttemptEngineering(workers=3, backoff_base=0.0),
        "smallest": AttemptEngineering(workers=3, backoff_base=0.0, bounds="smallest"),
        "eager": AttemptEngineering(
            workers=3, backoff_base=0.0, eager="threshold", eager_delta=0
        ),
    }
    calls = {name: 0 for name in settings}
    eager_calls = 0
    for family in sorted(FAMILIES):
        for name, engineering in settings.items():
            root = tmp_path / f"{family}-{name}"
            run_with(root, family, 1, engineering)
            made = calls_of(root)
            calls[name] += len(made)
            if name == "eager":
                eager_calls += sum(1 for call in made if call["eager"])
    assert eager_calls > 0
    assert calls["smallest"] >= calls["plain"]
    assert calls["eager"] > calls["plain"]


def test_the_journal_names_the_settings() -> None:
    """The journal holds the public names, in seconds; `bounds` and
    `backoff_base` are private knobs and are not journaled."""
    assert AttemptEngineering().document(1000) == {
        "workers": 4,
        "eager_advance": "never",
    }
    document = AttemptEngineering(
        eager="threshold", eager_delta=7, bounds="middle"
    ).document(1000)
    assert document == {
        "workers": 4,
        "eager_advance": "threshold",
        "delta_min": "7/1000",
    }
    assert AttemptEngineering.from_document(document, 2000) == AttemptEngineering(
        eager="threshold", eager_delta=14
    )


def test_unknown_settings_are_refused() -> None:
    with pytest.raises(ValueError, match="eager"):
        AttemptEngineering(eager="adaptive")
    with pytest.raises(ValueError, match="bound"):
        AttemptEngineering(bounds="random")
    with pytest.raises(ValueError, match="eager_delta"):
        AttemptEngineering(eager_delta=-1)
