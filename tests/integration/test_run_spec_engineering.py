"""The run spec's `engineering` section reaches the attempt (S6 6.5, S4 4.13).

`eager_advance` and `workers` set the attempt's settings unless the caller passes
`AttemptEngineering`; a restore or derive reuses what the source attempt journaled; the
policy `adaptive` is refused because the controller does not implement it.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, cast

import pytest

from awere.attempt.store import RunStore
from awere.attempt.values import AttemptEngineering
from awere.base.refusal import RefusalClass
from awere.localrun.component_pool import PackageResolver
from awere.localrun.plan import PlanRefused, plan_run
from awere.localrun.run import (
    RunResult,
    derive_local,
    restore_local,
    run_local,
    store_lock,
)
from tests.support.sdk_examples import resolver as sdk_resolver
from tests.support.sdk_examples import turn_based_spec

STORE = "store"


def resolver() -> PackageResolver:
    return sdk_resolver()


def spec(**engineering: Any) -> dict[str, Any]:
    document = turn_based_spec(end="4", checkpoints=["2"])
    document["engineering"] = engineering
    return document


def run(document: dict[str, Any], root: Path, **kwargs: Any) -> RunResult:
    return asyncio.run(
        asyncio.wait_for(run_local(document, resolver(), root, seed=7, **kwargs), 180)
    )


def journaled(root: Path) -> list[dict[str, Any]]:
    with RunStore(root / STORE, read_only=True) as store:
        return [cast(dict[str, Any], a["engineering"]) for _, a in store.attempts()]


THRESHOLD = {"policy": "threshold", "delta_min": "1/4"}


def test_the_attempt_uses_the_eager_policy_and_workers_of_the_run_spec(
    tmp_path: Path,
) -> None:
    result = run(spec(eager_advance=THRESHOLD, workers=2), tmp_path)
    assert result.state == "succeeded"
    timebase = store_lock(tmp_path).timebase
    (settings,) = journaled(tmp_path)
    assert settings["workers"] == 2
    assert settings["eager_advance"] == "threshold"
    # The journal holds the public settings, in seconds.
    assert settings["delta_min"] == "1/4"
    assert set(settings) == {"workers", "eager_advance", "delta_min"}
    assert timebase > 0


def test_a_run_spec_without_engineering_keeps_the_defaults(tmp_path: Path) -> None:
    document = turn_based_spec(end="2")
    run(document, tmp_path)
    assert journaled(tmp_path) == [
        AttemptEngineering().document(store_lock(tmp_path).timebase)
    ]


def test_an_explicit_engineering_overrides_the_run_spec(tmp_path: Path) -> None:
    explicit = AttemptEngineering(workers=3, backoff_base=0.0)
    run(spec(eager_advance=THRESHOLD, workers=2), tmp_path, engineering=explicit)
    assert journaled(tmp_path) == [explicit.document(store_lock(tmp_path).timebase)]


def test_the_adaptive_policy_is_refused_with_stopped_why_and_fix(
    tmp_path: Path,
) -> None:
    with pytest.raises(PlanRefused) as caught:
        run(spec(eager_advance={"policy": "adaptive"}), tmp_path)
    (refusal,) = caught.value.refusals
    assert "adaptive" in refusal.stopped
    assert "threshold" in refusal.fix and "never" in refusal.fix
    assert not (tmp_path / STORE).exists()


def test_planning_refuses_the_adaptive_policy(tmp_path: Path) -> None:
    planned = plan_run(spec(eager_advance={"policy": "adaptive"}), resolver(), seed=1)
    assert planned.lock is None
    (refusal,) = planned.refusals
    assert refusal.code == "eager_advance_adaptive"
    assert refusal.refusal_class is RefusalClass.ENGINEERING
    assert "adaptive" in refusal.stopped and "threshold" in refusal.fix
    assert plan_run(spec(eager_advance=THRESHOLD), resolver(), seed=1).lock is not None


def test_an_explicit_engineering_cannot_ask_for_adaptive() -> None:
    with pytest.raises(ValueError, match="fix: use 'threshold'"):
        AttemptEngineering(eager="adaptive")


def test_a_restore_reuses_the_journaled_settings_unless_overridden(
    tmp_path: Path,
) -> None:
    run(spec(eager_advance=THRESHOLD, workers=2), tmp_path)
    first = journaled(tmp_path)[0]

    async def restore(**kwargs: Any) -> None:
        local = await restore_local(tmp_path, "cp-1-1", resolver(), **kwargs)
        await asyncio.wait_for(local.drive(), 180)
        await local.finish()

    asyncio.run(restore())
    other = AttemptEngineering(workers=1, backoff_base=0.0)
    asyncio.run(restore(engineering=other))
    assert journaled(tmp_path) == [
        first,
        first,
        other.document(store_lock(tmp_path).timebase),
    ]


def test_a_derived_run_reuses_the_source_settings(tmp_path: Path) -> None:
    run(spec(eager_advance=THRESHOLD, workers=2), tmp_path / "source")
    first = journaled(tmp_path / "source")[0]

    async def derive() -> None:
        local = await derive_local(
            tmp_path / "source", "cp-1-1", tmp_path / "derived", "derived", resolver()
        )
        await asyncio.wait_for(local.drive(), 180)
        await local.finish()

    asyncio.run(derive())
    assert journaled(tmp_path / "derived") == [first]
