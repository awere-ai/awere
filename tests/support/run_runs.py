"""Helpers that run harness scenarios through the 4.0 run controller."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from awere.attempt import history
from awere.attempt.controller import RunController
from awere.attempt.history import run_trajectory
from awere.attempt.preparation import start_run
from awere.attempt.store import RunStore
from awere.attempt.values import AttemptEngineering
from awere.base.canonical import canonical_bytes
from awere.lock.lock import Lock
from tests.support.run_fakes import (
    HARNESS_SCHEDULES,
    FakePool,
    fake_lock,
    fake_policy,
    harness_schedule,
)
from tests.support.run_summary import trajectory_summary
from tests.support.schedule_harness import drive, start, summary


async def _no_sleep(seconds: float) -> None:
    del seconds


@pytest.fixture
def scheduler_harness(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Replay the exact specs supplied by the in-process scheduler harness."""
    schedules: set[tuple[str, bytes]] = set()
    token = HARNESS_SCHEDULES.set(schedules)
    check_spec_lock = history.check_spec_lock

    def check(spec: Mapping[str, object], lock: Lock) -> None:
        if (lock.digest, canonical_bytes(dict(spec))) not in schedules:
            check_spec_lock(spec, lock)

    monkeypatch.setattr(history, "check_spec_lock", check)
    try:
        yield
    finally:
        HARNESS_SCHEDULES.reset(token)


def reference(scenario: Any) -> dict[str, object]:
    """The failure-free trajectory of a scenario, from the scheduler harness."""
    executor = start(
        scenario.spec,
        scenario.make(),
        scenario.groups,
        {name: list(d) for name, d in scenario.durations.items()},
        scenario.measured_duration,
    )
    drive(executor)
    assert not executor.violations
    return summary(executor)


def durations_of(scenario: Any):
    """Measured durations by call: deterministic per (component, batch)."""
    tables = {name: list(d) for name, d in scenario.durations.items()}
    seen: dict[tuple[str, object], int] = {}

    def duration(name: str, request: Any) -> int:
        key = (name, request.batch_position)
        if key not in seen:
            if name in tables:
                seen[key] = tables[name].pop(0)
            else:
                seen[key] = scenario.measured_duration(name, request)
        return seen[key]

    return duration


def pool_for(scenario: Any, **options: Any) -> FakePool:
    return FakePool(
        scenario.make,
        scenario.groups,
        durations=durations_of(scenario),
        **options,
    )


async def start_scenario(
    root: Path,
    scenario: Any,
    pool: FakePool,
    *,
    run_id: str = "R",
    preset: str = "hold",
    recording: str = "full",
    snapshot: frozenset[str] | set[str] = frozenset(),
    overrides: Mapping[str, Mapping[str, object]] | None = None,
    watchdog: float | None = None,
    hold_timeout: float = 900.0,
    workers: int = 3,
    engineering: AttemptEngineering | None = None,
    lock: Lock | None = None,
    **options: Any,
) -> RunController:
    if lock is None:
        lock = fake_lock(scenario.spec, preset=preset, recording=recording)
    spec = harness_schedule(lock, scenario.spec, project_lock=True)
    policy = fake_policy(
        scenario.spec,
        preset=preset,
        recording=recording,
        snapshot=snapshot,
        overrides=overrides,
        watchdog=watchdog,
        hold_timeout=hold_timeout,
    )
    options.setdefault("sleep", _no_sleep)
    return await start_run(
        root,
        run_id,
        lock,
        spec,
        policy,
        pool,
        engineering=engineering
        or AttemptEngineering(workers=workers, backoff_base=0.0),
        **options,
    )


def stored_trajectory(root: Path) -> dict[str, object]:
    with RunStore(root, read_only=True) as store:
        return trajectory_summary(run_trajectory(store))


def run(coroutine: Any) -> Any:
    return asyncio.run(coroutine)


async def rerun_with(resolver: Any, source: Path, root: Path, **options: Any) -> Any:
    """`runs.running.rerun` with the test's resolver, which resolves packages in place
    and has no component pool."""
    from awere.runs import running

    with patch.object(running, "resolver_for", lambda pool, base=None: resolver):
        return await running.rerun(source, root, pool=None, **options)
