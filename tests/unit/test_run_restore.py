"""Restore, derive and their change sets (S10 10.8-10.9, S7 7.3, 7.11.5-7.11.6, S4 4.11.3)."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from fractions import Fraction
from pathlib import Path
from typing import Any, cast

import pytest

from awere.attempt import store as attempt_store
from awere.attempt.changes import (
    Inject,
    Rebind,
    ReplacePending,
    SetConfig,
    Settings,
    check_derive,
    check_restore,
)
from awere.attempt.checkpoints import read_state
from awere.attempt.controller import RunController
from awere.attempt.history import replay_attempt, run_trajectory
from awere.attempt.preparation import (
    derive_from,
    derive_run,
    find_checkpoint,
    list_checkpoints,
    restore_run,
    store_source,
)
from awere.attempt.records import CHECKPOINT_PUBLISHED, Record
from awere.attempt.store import AuthoredInput, RunStore
from awere.attempt.values import RunControlRefused
from awere.base.digest import sha256_text
from awere.base.lock.manifest import HostDecl, Manifest, PortDecl, ProtocolDecl
from awere.base.refusal import Refusal, RefusalClass, Refused
from awere.base.schema.compat import SchemaRef
from awere.cli import main
from awere.schedule.state import STATE_FORMAT
from tests.support.run_fakes import (
    Fault,
    component_of,
    fake_lock,
    fake_planner,
    fake_policy,
)
from tests.support.run_runs import (
    pool_for,
    reference,
    scheduler_harness,
    start_scenario,
    stored_trajectory,
)
from tests.support.run_summary import trajectory_summary
from tests.support.store_rows import replace_row
from tests.unit.test_sched_properties import FAMILIES

pytestmark = pytest.mark.usefixtures(scheduler_harness.__name__)


async def _no_sleep(seconds: float) -> None:
    del seconds


def _run_with_checkpoint(
    root: Path, scenario, *, snapshot: set[str], steps: int = 6, stop: bool = False
) -> str:  # noqa: ANN001
    """Run, take an on-demand checkpoint after a few loop turns; return its name."""

    async def main() -> str:
        controller = await start_scenario(
            root, scenario, pool_for(scenario), snapshot=snapshot
        )
        task = asyncio.create_task(controller.run())
        for _ in range(steps):
            await asyncio.sleep(0)
        published = await controller.checkpoint()
        if stop:
            controller.stop()
        await task
        controller.store.close()
        return published.checkpoint.name

    return asyncio.run(main())


def _restore(
    root: Path, scenario, name: str, *, snapshot: set[str], changes=(), pool=None
) -> RunController:  # noqa: ANN001
    async def main() -> RunController:
        policy = fake_policy(scenario.spec, snapshot=snapshot)
        controller = await restore_run(
            root,
            name,
            fake_planner(scenario.spec, policy, pool or pool_for(scenario)),
            changes=changes,
            sleep=_no_sleep,
        )
        await controller.run()
        controller.store.close()
        return controller

    return asyncio.run(main())


@pytest.mark.parametrize("family", sorted(FAMILIES))
def test_restore_continues_the_run_as_a_new_attempt(
    family: str, tmp_path: Path
) -> None:
    for seed in range(4):
        scenario = FAMILIES[family](seed)
        names = {d.name for d in scenario.spec.instances}
        snapshot = names | {f"template-{t.id}" for t in scenario.spec.dynamic_instances}
        root = tmp_path / f"{family}-{seed}"
        name = _run_with_checkpoint(root, scenario, snapshot=snapshot, stop=True)
        controller = _restore(root, scenario, name, snapshot=snapshot)
        assert controller.attempt_id == "R:attempt-2"
        assert controller._result == "succeeded"
        assert stored_trajectory(root) == reference(scenario), (family, seed)
        with RunStore(root, read_only=True) as store:
            attempts: Any = dict(store.attempts())
            assert attempts["R:attempt-1"]["state"] == "stopped"
            start = attempts["R:attempt-2"]["start"]
            assert start["kind"] == "restored" and start["name"] == name
            assert isinstance(attempts["R:attempt-2"]["superseded"], int)


def test_restore_is_refused_while_an_attempt_runs(tmp_path: Path) -> None:
    scenario = FAMILIES["graph"](1)
    names = {d.name for d in scenario.spec.instances}

    async def main() -> None:
        pool = pool_for(
            scenario,
            faults=[Fault(scenario.spec.instances[0].name, call=3, kind="bad_result")],
        )
        controller = await start_scenario(tmp_path, scenario, pool, snapshot=names)
        published = await controller.checkpoint()
        held = await controller.run_until_held()
        assert held is not None
        with pytest.raises(RunControlRefused) as error:
            await restore_run(
                tmp_path,
                published.checkpoint.name,
                fake_planner(scenario.spec, fake_policy(scenario.spec), pool),
            )
        assert error.value.refusal.code == "attempt_running"
        controller.stop()
        await controller.run()
        controller.store.close()
        # Once stopped, the restore from the checkpoint before the failure works.
        restored = await restore_run(
            tmp_path,
            published.checkpoint.name,
            fake_planner(
                scenario.spec,
                fake_policy(scenario.spec, snapshot=names),
                pool_for(scenario),
            ),
        )
        assert await restored.run() == "succeeded"
        restored.store.close()

    asyncio.run(main())
    assert stored_trajectory(tmp_path) == reference(scenario)


def _manifest(**fields) -> Manifest:  # noqa: ANN003
    base = Manifest(
        entry="world",
        ports=(PortDecl("out", "out", SchemaRef.parse("x", "1.0")),),
        config_schema=SchemaRef.parse("config", "1.0"),
        protocol=ProtocolDecl({11: (0, 0)}),
        host=HostDecl(("awere-host",)),
    )
    return replace(base, **fields)


def test_restore_change_set_rules() -> None:
    scenario = FAMILIES["graph"](1)
    lock = fake_lock(scenario.spec)
    name = scenario.spec.instances[0].name
    cited_object, _ = component_of("v2")
    strict = Rebind(name, cited_object, "sha256:" + "1" * 64, _manifest(), _manifest())
    assert (
        check_restore(
            [strict, Settings(failure_preset="strict", recording="digest")], lock
        )
        == []
    )
    for changed in (
        {"lookahead": Fraction(1)},
        {"duration_source": "measured"},
        {"entry": "other"},
        {"ports": (PortDecl("out", "out", SchemaRef.parse("x", "2.0")),)},
    ):
        loose = replace(strict, manifest=_manifest(**changed))
        (refusal,) = check_restore([loose], lock)
        assert refusal.code == "rebind_not_strict"
        assert refusal.refusal_class is RefusalClass.VALIDITY
        assert refusal.fix == "derive a new run with this rebind"
    for change in (
        SetConfig(name, {"x": 1}),
        Inject(name, "in", 1),
        ReplacePending("in:1.0:a:0:b:in"),
    ):
        (refusal,) = check_restore([change], lock)
        assert refusal.code == "restore_change_refused"
        assert refusal.stopped and refusal.why and refusal.fix
    (refusal,) = check_restore([Settings(retry={name: "single_step"})], lock)
    assert refusal.code == "retry_setting_invalid"


def test_a_restore_with_a_rebind_is_patched_and_records_versions(
    tmp_path: Path,
) -> None:
    scenario = FAMILIES["graph"](1)
    names = {d.name for d in scenario.spec.instances}
    first = scenario.spec.instances[0].name
    name = _run_with_checkpoint(tmp_path, scenario, snapshot=names, stop=True)
    cited_object = "sha256:" + "2" * 64
    manifest_digest = "sha256:" + "3" * 64
    rebind = Rebind(first, cited_object, manifest_digest, _manifest(), _manifest())
    pool = pool_for(scenario, code={first: (cited_object, manifest_digest)})
    controller = _restore(
        tmp_path, scenario, name, snapshot=names, changes=[rebind], pool=pool
    )
    assert controller._result == "succeeded"
    with RunStore(tmp_path, read_only=True) as store:
        run: Any = store.run()[1]
        assert "patched" in run["tags"]
        attempts: Any = dict(store.attempts())
        assert (
            attempts["R:attempt-1"]["component_versions"][first]["package_digest"]
            == component_of(first)[0]
        )
        assert (
            attempts["R:attempt-2"]["component_versions"][first]["package_digest"]
            == cited_object
        )
        assert attempts["R:attempt-2"]["change_set"][0]["kind"] == "rebind"


def test_derive_checks_input_before_publishing_a_staged_rebind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scenario = FAMILIES["graph"](1)
    names = {item.name for item in scenario.spec.instances}
    first = scenario.spec.instances[0].name
    source_root = tmp_path / "source"
    checkpoint = _run_with_checkpoint(source_root, scenario, snapshot=names, stop=True)
    digest = "sha256:" + "2" * 64
    manifest = "sha256:" + "3" * 64
    rebind = Rebind(first, digest, manifest, _manifest(), _manifest())
    pool = pool_for(scenario, code={first: (digest, manifest)})
    planner = fake_planner(
        scenario.spec, fake_policy(scenario.spec, snapshot=names), pool
    )
    raw = (
        '{"format":"awere.change-set","version":1,"changes":'
        f'[{{"kind":"rebind","instance":"{first}","component":"./replacement"}}]}}'
    ).encode()
    authored = AuthoredInput.from_bytes("change_set", "changes.json", raw)
    # This input fits on its own. The planned attempt needs more room.
    monkeypatch.setattr(attempt_store, "EXPORT_STRUCTURAL_LIMIT", 1024)
    promoted = tmp_path / "published"

    async def derive() -> None:
        with RunStore(source_root, read_only=True) as source:
            await derive_from(
                store_source(source, checkpoint),
                tmp_path / "derived",
                "D",
                planner,
                changes=[rebind],
                authored_input=authored,
                before_record=promoted.touch,
            )

    with pytest.raises(Refused) as error:
        asyncio.run(derive())
    assert error.value.refusal.code == "input_too_large"
    assert "64 MiB attempt metadata line limit" in error.value.refusal.why
    assert not promoted.exists()


def test_restore_checks_refuse_and_record(tmp_path: Path) -> None:
    scenario = FAMILIES["graph"](1)
    names = {d.name for d in scenario.spec.instances}
    first = scenario.spec.instances[0].name
    name = _run_with_checkpoint(tmp_path, scenario, snapshot=names, stop=True)
    pool = pool_for(
        scenario, code={first: ("sha256:" + "9" * 64, "sha256:" + "9" * 64)}
    )

    async def main() -> None:
        with pytest.raises(RunControlRefused) as error:
            await restore_run(
                tmp_path,
                name,
                fake_planner(
                    scenario.spec, fake_policy(scenario.spec, snapshot=names), pool
                ),
            )
        assert error.value.refusal.code == "code_mismatch"

    asyncio.run(main())
    with RunStore(tmp_path) as store:
        run: Any = store.run()[1]
        assert run["refused_restores"][0]["refusals"][0]["code"] == "code_mismatch"
        # A corrupt object of the closure refuses the restore.
        listed = next(
            i for i in list_checkpoints(store) if i.published.checkpoint.name == name
        )
        state = listed.published.checkpoint.framework_state
    replace_row(tmp_path, str(state.digest), b"{}")

    async def again() -> None:
        with pytest.raises(RunControlRefused) as error:
            await restore_run(
                tmp_path,
                name,
                fake_planner(
                    scenario.spec,
                    fake_policy(scenario.spec, snapshot=names),
                    pool_for(scenario),
                ),
            )
        assert error.value.refusal.code == "checkpoint_integrity_invalid"

    asyncio.run(again())


def test_a_refused_snapshot_holds_without_initialize_fallback(tmp_path: Path) -> None:
    scenario = FAMILIES["graph"](1)
    names = {d.name for d in scenario.spec.instances}
    first = scenario.spec.instances[0].name
    name = _run_with_checkpoint(tmp_path, scenario, snapshot=names, stop=True)
    pool = pool_for(
        scenario, faults=[Fault(first, "refuse_restore", operation="restore")]
    )

    async def main() -> str:
        controller = await restore_run(
            tmp_path,
            name,
            fake_planner(
                scenario.spec, fake_policy(scenario.spec, snapshot=names), pool
            ),
            sleep=_no_sleep,
        )
        held = await controller.run_until_held()
        assert held is not None and held.reason.code == "snapshot_refused"
        assert "rebind" in held.reason.fix
        assert "replace_component_snapshot" not in held.reason.fix
        # No initialize: the refused host was closed, not initialized.
        assert first in pool.terminated
        # A refused snapshot is not retried: a resume would repeat the refusal
        # (S10 10.6 item 6).
        assert not held.resumable and "resume" not in held.reason.fix
        with pytest.raises(RunControlRefused) as refused:
            await controller.resume()
        assert refused.value.refusal.code == "hold_not_resumable"
        controller.stop()
        state = await controller.run()
        controller.store.close()
        return state

    assert asyncio.run(main()) == "stopped"


def test_an_object_the_framework_could_not_serve_is_not_the_components_refusal(
    tmp_path: Path,
) -> None:
    """S5 5.10.2 item 5: a restore that fails because the framework
    could not serve an object of the snapshot holds with a framework-side reason."""
    scenario = FAMILIES["graph"](1)
    names = {d.name for d in scenario.spec.instances}
    first = scenario.spec.instances[0].name
    name = _run_with_checkpoint(tmp_path, scenario, snapshot=names, stop=True)
    pool = pool_for(
        scenario, faults=[Fault(first, "objects_unavailable", operation="restore")]
    )

    async def main() -> str:
        controller = await restore_run(
            tmp_path,
            name,
            fake_planner(
                scenario.spec, fake_policy(scenario.spec, snapshot=names), pool
            ),
            sleep=_no_sleep,
        )
        held = await controller.run_until_held()
        assert held is not None and held.reason.code == "snapshot_unavailable"
        assert "refused" not in held.reason.why
        assert "another checkpoint" in held.reason.fix
        assert first in pool.terminated
        assert not held.resumable
        controller.stop()
        state = await controller.run()
        controller.store.close()
        return state

    assert asyncio.run(main()) == "stopped"


# Derive ------------------------------------------------------------------------------


def _derive(
    source: Path, target: Path, scenario, name: str, changes, *, snapshot: set[str]
) -> RunController:  # noqa: ANN001
    async def main() -> RunController:
        controller = await derive_run(
            source,
            name,
            target,
            "D",
            fake_planner(
                scenario.spec,
                fake_policy(scenario.spec, snapshot=snapshot),
                pool_for(scenario),
            ),
            changes=changes,
            sleep=_no_sleep,
        )
        await controller.run()
        controller.store.close()
        return controller

    return asyncio.run(main())


def test_derive_with_an_empty_change_set_continues_the_source(tmp_path: Path) -> None:
    for family in sorted(FAMILIES):
        scenario = FAMILIES[family](2)
        names = {d.name for d in scenario.spec.instances}
        source = tmp_path / f"{family}-source"
        name = _run_with_checkpoint(source, scenario, snapshot=names)
        controller = _derive(
            source, tmp_path / f"{family}-derived", scenario, name, [], snapshot=names
        )
        assert controller._result == "succeeded"
        with RunStore(source, read_only=True) as store:
            attempt = store.attempt("R:attempt-1")
            cut = replay_attempt(store, "R:attempt-1", attempt).cuts[name][1]
            assert cut is not None
            full = run_trajectory(store)
        with RunStore(tmp_path / f"{family}-derived", read_only=True) as store:
            derived = run_trajectory(store)
            run: Any = store.run()[1]
            origin = run["origin"]
            assert origin["source_run_id"] == "R"
            assert origin["change_set"] == []
            assert origin["start_checkpoint"]["name"] == "start"
        before = {o.key() for o in cut.outputs}
        expected = [o.to_json() for o in full.outputs if o.key() not in before]
        assert [o.to_json() for o in derived.outputs] == expected, family
        assert derived.end is not None and full.end is not None
        assert derived.end.to_json(invariant=True) == full.end.to_json(invariant=True)


def test_derive_injection_is_checked_and_names_the_earliest_time(
    tmp_path: Path,
) -> None:
    scenario = FAMILIES["graph"](1)
    names = {d.name for d in scenario.spec.instances}
    name = _run_with_checkpoint(tmp_path / "source", scenario, snapshot=names, steps=30)
    with RunStore(tmp_path / "source", read_only=True) as store:
        listed = next(
            i for i in list_checkpoints(store) if i.published.checkpoint.name == name
        )
        state: Any = read_state(store, listed.published.checkpoint)
    assert state["format"] == STATE_FORMAT
    taus = {n: c["tau"][0] for n, c in state["components"].items()}
    target, tau = max(taus.items(), key=lambda item: item[1])
    assert tau > 0
    port = "in"

    async def refused() -> RunControlRefused:
        with pytest.raises(RunControlRefused) as error:
            await derive_run(
                tmp_path / "source",
                name,
                tmp_path / "refused",
                "D",
                fake_planner(
                    scenario.spec,
                    fake_policy(scenario.spec, snapshot=names),
                    pool_for(scenario),
                ),
                changes=[Inject(target, port, "late", at=Fraction(0))],
            )
        return error.value

    error = asyncio.run(refused())
    assert error.refusal.code == "change_before_tau"
    assert error.refusal.refusal_class is RefusalClass.VALIDITY
    # The fix speaks in seconds, as the change set does (timebase 1 tick/s).
    assert f"at or after {tau} s (the earliest acceptable time)" in error.refusal.fix
    # "Inject here" places it at the earliest acceptable time, in the start state.
    _derive(
        tmp_path / "source",
        tmp_path / "derived",
        scenario,
        name,
        [Inject(target, port, "here")],
        snapshot=names,
    )
    with RunStore(tmp_path / "derived", read_only=True) as store:
        records = [r for _, r in store.read("D:attempt-1")]
        assert not [r for r in records if r.record_type == "run.change"]
        start = find_checkpoint(store, "start")
        started: Any = read_state(store, start.published.checkpoint)
        assert "here" in repr(started["components"][target])
        assert _unowned(store) == set()
        trajectory = run_trajectory(store)
    delivered = [
        i
        for b in trajectory.batches
        for i in b.inputs
        if i.sender == "awere" and i.value == "here"
    ]
    dropped = [d for d in trajectory.drops if d.receiver == target]
    assert delivered or dropped, (target, tau)
    if delivered:
        assert delivered[0].effective.t_ticks >= tau


def test_a_restore_from_a_derived_start_keeps_the_derive_changes(
    tmp_path: Path,
) -> None:
    """The start of a derived run holds its injection, so a restore
    from `start` runs the same experiment as the derived run's first attempt."""
    scenario = FAMILIES["graph"](1)
    names = {d.name for d in scenario.spec.instances}
    name = _run_with_checkpoint(tmp_path / "source", scenario, snapshot=names, steps=30)
    with RunStore(tmp_path / "source", read_only=True) as store:
        listed = next(
            i for i in list_checkpoints(store) if i.published.checkpoint.name == name
        )
        state: Any = read_state(store, listed.published.checkpoint)
    target = max(state["components"], key=lambda n: state["components"][n]["tau"][0])
    derived = tmp_path / "derived"
    _derive(
        tmp_path / "source",
        derived,
        scenario,
        name,
        [Inject(target, "in", "here")],
        snapshot=names,
    )

    def injected(trajectory) -> list:  # noqa: ANN001
        delivered = [
            i.to_json()
            for b in trajectory.batches
            for i in b.inputs
            if i.sender == "awere" and i.value == "here"
        ]
        dropped = [d.to_json() for d in trajectory.drops if d.receiver == target]
        return delivered + dropped

    with RunStore(derived, read_only=True) as store:
        first = run_trajectory(store)
    assert injected(first)
    controller = _restore(derived, scenario, "start", snapshot=names)
    assert controller.attempt_id == "D:attempt-2"
    with RunStore(derived, read_only=True) as store:
        again = run_trajectory(store)
    assert injected(again) == injected(first)
    assert [o.to_json() for o in again.outputs] == [o.to_json() for o in first.outputs]


def test_a_derive_change_at_or_after_the_logical_end_is_refused(
    tmp_path: Path,
) -> None:
    """A change that would never take effect is refused, in seconds."""
    scenario = FAMILIES["graph"](1)
    end = scenario.spec.end_time
    assert end is not None
    names = {d.name for d in scenario.spec.instances}
    name = _run_with_checkpoint(tmp_path / "source", scenario, snapshot=names, steps=6)
    target = scenario.spec.instances[0].name

    async def refused(at: Fraction) -> Refusal:
        with pytest.raises(RunControlRefused) as error:
            await derive_run(
                tmp_path / "source",
                name,
                tmp_path / f"refused-{at}",
                "D",
                fake_planner(
                    scenario.spec,
                    fake_policy(scenario.spec, snapshot=names),
                    pool_for(scenario),
                ),
                changes=[Inject(target, "in", "late", at=at)],
            )
        return error.value.refusal

    for at in (Fraction(end), Fraction(end) + Fraction(1, 2)):
        refusal = asyncio.run(refused(at))
        assert refusal.code == "change_after_end", refusal
        assert refusal.refusal_class is RefusalClass.VALIDITY
        assert f"logical end of the run is {end} s" in refusal.why
        assert not (tmp_path / f"refused-{at}").exists()


def test_derive_replace_pending(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    scenario = FAMILIES["requests"](3)
    names = {d.name for d in scenario.spec.instances}
    source = tmp_path / "source"
    name = _run_with_checkpoint(source, scenario, snapshot=names, steps=3)
    with RunStore(source, read_only=True) as store:
        listed = next(
            i for i in list_checkpoints(store) if i.published.checkpoint.name == name
        )
    assert main(["read", "checkpoints", "--path", str(source), name, "--json"]) == 0
    view = json.loads(capsys.readouterr().out)
    pending = [
        item
        for value in view["state"]["components"].values()
        for item in value["pending"]
    ]
    assert pending
    [entry, *_] = [
        entry
        for capture in view["components"].values()
        for entry in capture["entries"].values()
    ]
    assert main(["read", "summary", "--path", str(source), "--json"]) == 0
    lock_digest = json.loads(capsys.readouterr().out)["lock_digest"]
    for digest, path in (
        (entry["digest"], tmp_path / "entry"),
        (lock_digest, tmp_path / "lock.json"),
    ):
        assert (
            main(["read", "object", "--path", str(source), digest, "-o", str(path)])
            == 0
        )
        assert sha256_text(path.read_bytes()) == digest
    changes = [ReplacePending(pending[0]["id"], value="replaced", replace_value=True)]
    controller = _derive(
        source,
        tmp_path / "derived",
        scenario,
        name,
        changes,
        snapshot=names,
    )
    assert controller._result == "succeeded"
    with RunStore(tmp_path / "derived", read_only=True) as store:
        run: Any = store.run()[1]
        origin = run["origin"]
        assert origin["source_checkpoint"] == listed.published.content_digest
        # A derived run starts from a checkpoint of its own, under its lock.
        assert (
            origin["start_checkpoint"]["content_digest"]
            != listed.published.content_digest
        )
        start = find_checkpoint(store, "start")
        assert "replaced" in repr(read_state(store, start.published.checkpoint))
        # nothing the derive copied is left unowned.
        assert _unowned(store) == set()


def _unowned(store: RunStore) -> set[str]:
    from awere.storage.retention import owned_digests, stored_objects

    owned = owned_digests(store.storage)
    return {digest for digest, _ in stored_objects(store.storage)} - owned


def test_derive_refuses_the_source_run_id(tmp_path: Path) -> None:
    scenario = FAMILIES["graph"](1)
    name = _run_with_checkpoint(tmp_path / "source", scenario, snapshot=set())

    async def main() -> str:
        with pytest.raises(RunControlRefused) as error:
            await derive_run(
                tmp_path / "source",
                name,
                tmp_path / "t",
                "R",
                fake_planner(
                    scenario.spec, fake_policy(scenario.spec), pool_for(scenario)
                ),
            )
        return error.value.refusal.code

    assert asyncio.run(main()) == "run_id_reused"


def test_a_component_without_snapshot_is_neither_restored_nor_derived(
    tmp_path: Path,
) -> None:
    """Only catch-up inside its own run recovers it."""
    scenario = FAMILIES["graph"](1)
    name = _run_with_checkpoint(
        tmp_path / "source", scenario, snapshot=set(), stop=True
    )

    async def main() -> tuple[Refusal, Refusal]:
        with pytest.raises(RunControlRefused) as derived:
            await derive_run(
                tmp_path / "source",
                name,
                tmp_path / "derived",
                "D",
                fake_planner(
                    scenario.spec, fake_policy(scenario.spec), pool_for(scenario)
                ),
                sleep=_no_sleep,
            )
        with pytest.raises(RunControlRefused) as restored:
            await restore_run(
                tmp_path / "source",
                name,
                fake_planner(
                    scenario.spec, fake_policy(scenario.spec), pool_for(scenario)
                ),
                sleep=_no_sleep,
            )
        return derived.value.refusal, restored.value.refusal

    derived, restored = asyncio.run(main())
    for refusal in (derived, restored):
        assert (
            refusal.code == "snapshot_unavailable" and "snapshot: true" in refusal.fix
        )
    assert not (tmp_path / "derived").exists() or not any(
        (tmp_path / "derived").iterdir()
    )
    with RunStore(tmp_path / "source", read_only=True) as store:
        _, run = store.run()
        assert run["refused_restores"]  # the refused restore is recorded


def test_an_injection_into_an_ended_component_is_refused(tmp_path: Path) -> None:
    """The target ended at the checkpoint; the derive refuses (validity)."""
    # Graph scenario 9 ends a component before 24 loop turns.
    scenario = FAMILIES["graph"](9)
    names = {d.name for d in scenario.spec.instances}
    source = tmp_path / "source"
    name = _run_with_checkpoint(source, scenario, snapshot=names, steps=24)
    with RunStore(source, read_only=True) as store:
        listed = next(
            i for i in list_checkpoints(store) if i.published.checkpoint.name == name
        )
        state: Any = read_state(store, listed.published.checkpoint)
    ended = sorted(n for n, c in state["components"].items() if c["status"] == "ended")
    assert ended

    async def refused() -> Refusal:
        with pytest.raises(RunControlRefused) as error:
            await derive_run(
                source,
                name,
                tmp_path / "derived",
                "D",
                fake_planner(
                    scenario.spec,
                    fake_policy(scenario.spec, snapshot=names),
                    pool_for(scenario),
                ),
                changes=[Inject(ended[0], "in", "late")],
            )
        return error.value.refusal

    refusal = asyncio.run(refused())
    assert refusal.code == "instance_not_live"
    assert refusal.refusal_class is RefusalClass.VALIDITY


def test_every_setting_of_a_change_set_is_validated() -> None:
    """An invalid setting is refused before anything is written."""
    scenario = FAMILIES["graph"](1)
    lock = fake_lock(scenario.spec)
    name = scenario.spec.instances[0].name
    for settings in (
        Settings(watchdog={name: {"advance": -5}}),
        Settings(watchdog={name: {"advance": 0}}),
        Settings(watchdog={name: {"nap": 5}}),
        Settings(watchdog={name: cast(Any, 5)}),  # not a map
        Settings(hold_timeout=0.0),
        Settings(hold_timeout=float("nan")),
    ):
        for check in (check_restore, check_derive):
            (refusal,) = check([settings], lock)
            assert refusal.code == "setting_unknown", settings
            assert refusal.stopped and refusal.why and refusal.fix
    assert check_restore([Settings(watchdog={name: {"advance": None}})], lock) == []


def test_a_refused_plan_refuses_the_restore_and_is_recorded(tmp_path: Path) -> None:
    """The planner's refusal (the changed lock does not plan) is a restore refusal,
    recorded like the restore checks (S7 7.11.5)."""
    scenario = FAMILIES["graph"](1)
    names = {d.name for d in scenario.spec.instances}
    name = _run_with_checkpoint(tmp_path, scenario, snapshot=names, stop=True)
    refusal = Refusal(
        "config_invalid",
        "config",
        "it does not conform",
        "fix it",
        RefusalClass.VALIDITY,
    )

    def planner(base: Any, changes: Any) -> Any:
        raise Refused(refusal)

    async def main() -> Refusal:
        with pytest.raises(RunControlRefused) as error:
            await restore_run(tmp_path, name, planner)
        return error.value.refusal

    assert asyncio.run(main()) == refusal
    with RunStore(tmp_path, read_only=True) as store:
        run: Any = store.run()[1]
        assert run["refused_restores"][-1]["refusals"][0]["code"] == "config_invalid"
        assert len(store.attempts()) == 1


def _unused() -> tuple[object, ...]:
    return (Record, CHECKPOINT_PUBLISHED, trajectory_summary)


def test_derive_cannot_shorten_lookahead_used_by_a_checkpoint() -> None:
    from awere.attempt.changes import check_derive
    from awere.logical_time.position import Position
    from awere.schedule.engine import Scheduler
    from awere.schedule.model import (
        ComponentDecl,
        Connection,
        Injection,
        Result,
        ScheduleSpec,
        TimerSet,
    )

    spec = ScheduleSpec(
        instances=(ComponentDecl("A", lookahead=10), ComponentDecl("B")),
        connections=(Connection("A", "out", "B", "in"),),
        injections=(Injection(Position(1, 0), "A", "in", 1),),
    )
    scheduler = Scheduler(spec, {"B": [TimerSet("go", 5)]})
    scheduler.step_framework()
    scheduler.build_call("B")
    scheduler.accept("B", Result(5))
    assert scheduler.cut()["B"].tau == Position(5, 1)
    rebind = Rebind(
        "A",
        component_of("v2")[0],
        "sha256:" + "1" * 64,
        _manifest(lookahead=Fraction(0)),
        _manifest(lookahead=Fraction(10)),
    )
    lock = fake_lock(spec)
    (refusal,) = check_derive([rebind], lock)
    assert refusal.code == "rebind_scheduling_incompatible" and refusal.fix
    stronger = replace(rebind.previous, lookahead=Fraction(11))
    assert check_derive([replace(rebind, manifest=stronger)], lock) == []
    for changed in (
        replace(stronger, driving="real"),
        replace(stronger, duration_source="measured"),
        replace(stronger, ports=()),
    ):
        (refusal,) = check_derive([replace(rebind, manifest=changed)], lock)
        assert refusal.code == "rebind_scheduling_incompatible"


def test_derive_delaying_one_sender_preserves_the_other_two(tmp_path: Path) -> None:
    from awere.schedule.model import (
        ComponentDecl,
        Connection,
        Output,
        ScheduleSpec,
        TimerSet,
    )
    from tests.support.schedule_harness import Component, Reaction, Sdk
    from tests.unit.test_sched_properties import Scenario

    senders = ("A", "B", "C")
    names = {*senders, "R"}
    spec = ScheduleSpec(
        instances=tuple(ComponentDecl(n) for n in sorted(names)),
        connections=tuple(Connection(n, "out", "R", "in") for n in senders),
        end_time=5,
        checkpoints=(1,),
    )

    def send(
        state: object, t: int, timers: tuple, inputs: tuple
    ) -> tuple[object, Reaction]:
        if inputs:
            return state, Reaction(cancel=("send",), timers=(TimerSet("later", 3),))
        return state, Reaction(outputs=(Output("out", state),))

    def make() -> dict[str, Component]:
        components: dict[str, Component] = {
            n: Sdk(send, state=n, initial=[TimerSet("send", 2)]) for n in senders
        }
        components["R"] = Sdk(lambda state, *_: (state, Reaction()))
        return components

    def received(root: Path) -> list[tuple[int, list[str]]]:
        with RunStore(root, read_only=True) as store:
            return [
                (b.position.t_ticks, [i.sender for i in b.inputs])
                for b in run_trajectory(store).batches
                if b.component == "R"
            ]

    source, child = tmp_path / "source", tmp_path / "child"
    scenario = Scenario(spec, make, {}, {})

    async def run_source() -> None:
        controller = await start_scenario(
            source, scenario, pool_for(scenario), snapshot=names
        )
        assert await controller.run() == "succeeded"
        controller.store.close()

    asyncio.run(run_source())
    with RunStore(source, read_only=True) as store:
        checkpoint = list_checkpoints(store)[0].published.checkpoint
    controller = _derive(
        source,
        child,
        scenario,
        checkpoint.name,
        [Inject("C", "in", "delay", at=Fraction(1))],
        snapshot=names,
    )
    assert controller._result == "succeeded"
    ((tick, original),) = received(source)
    assert tick == 2
    assert sorted(original) == list(senders)
    assert received(child) == [(2, [n for n in original if n != "C"]), (3, ["C"])]
