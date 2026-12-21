"""Exercise the run-continuation checks in process."""

import asyncio
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from awere.attempt.preparation import derive_run, restore_run, start_run
from awere.base.experiment_layout import STORE
from awere.localrun.component_pool import PackageResolver
from tests.support import run_continuation as oracle
from tests.support.run_fakes import FakePool, fake_planner, fake_policy
from tests.support.run_properties import (
    FAMILIES,
    Action,
    Case,
    faithful_lock,
    schema_scope,
)
from tests.support.run_property_oracles import check_lock
from tests.support.run_strategies import continuation_cases


@pytest.mark.parametrize("family", FAMILIES)
def test_oracle_u_p_r_e_and_two_level_inprocess(
    family: str, tmp_path: Path, monkeypatch
) -> None:
    case = Case(family=family, actions=(Action(1, 3), Action(6, 5)), horizon=10)
    schedule = replace(case.spec(), checkpoints=(2, 4))
    lock, manifests = faithful_lock(schedule)
    policy = fake_policy(schedule, snapshot={"n0", "n1", "template-members"})

    class Local:
        def __init__(self, controller):
            self.controller = controller
            self.pool = controller.pool

        async def drive(self):
            return await self.controller.run()

        async def finish(self):
            try:
                if self.controller.end_state is None:
                    self.controller.stop(now=True)
                    await self.controller.run()
                return SimpleNamespace(
                    state=self.controller.end_state, failures={}, hold=None
                )
            finally:
                self.controller.store.close()

    def pool(seed):
        return FakePool(
            case.make, {"members": lambda added: case.component(1)}, seed=seed
        )

    async def start(document, resolver, root, *, run_id, engineering):
        current = (
            schedule
            if document["options"]["checkpoints"]
            else replace(schedule, checkpoints=())
        )
        current_lock, _ = faithful_lock(current)
        return Local(
            await start_run(
                root / STORE,
                run_id,
                current_lock,
                current,
                policy,
                pool(3),
                engineering=engineering,
            )
        )

    async def restore(root, cut, resolver, *, engineering):
        return Local(
            await restore_run(
                root / STORE,
                cut,
                fake_planner(schedule, policy, pool(7)),
                engineering=engineering,
            )
        )

    async def derive(parent, cut, child, run_id, resolver, *, changes, engineering):
        assert changes == []
        return Local(
            await derive_run(
                parent / STORE,
                cut,
                child / STORE,
                run_id,
                fake_planner(schedule, policy, pool(11)),
                changes=changes,
                engineering=engineering,
            )
        )

    def inspect(path, resolver):
        # Check all stored lock projections, but never claim FakePool is L2.
        spec = replace(schedule, checkpoints=()) if path.name == "U" else schedule
        evidence = {}
        check_lock(path / STORE, spec, manifests, evidence)
        return {"hypotheses": ["lock_as_planned"], "backend": "inprocess"}

    monkeypatch.setattr(oracle, "start_local", start)
    monkeypatch.setattr(oracle, "restore_local", restore)
    monkeypatch.setattr(oracle, "derive_local", derive)
    monkeypatch.setattr(oracle, "check_hypotheses", inspect)
    evidence: dict[str, Any] = {}
    with schema_scope():
        asyncio.run(
            oracle.continuation(
                tmp_path,
                PackageResolver(None, tmp_path),
                case,
                "",
                evidence,
                boundaries=True,
            )
        )
    assert len(set(evidence["digests"].values())) == 1
    assert evidence["executions"] == 6
    assert all(
        c["hypotheses"] == ["lock_as_planned"] for c in evidence["checks"].values()
    )


@pytest.mark.parametrize(
    "family,network",
    [(f, "none") for f in FAMILIES]
    + [("graph", n) for n in ("sequential", "tagged", "open-task")],
)
@pytest.mark.parametrize("extended", (False, True))
@settings(max_examples=4)
@given(data=st.data())
def test_continuation_draws_have_constructive_triggers(
    family: str, network: str, extended: bool, data
) -> None:
    case = data.draw(continuation_cases(family, network=network, extended=extended))
    assert Case.from_json(case.to_json()) == case
    assert case.actions[0].at < case.checkpoint < case.actions[-1].at < case.horizon
    assert case.workers > 1
    assert not case.lookahead and case.sample is None and not case.priority
    assert all(a < b for a, b in case.edges)
