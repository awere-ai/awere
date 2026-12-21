"""The lock records the declarations for scheduling and recovery (S6B B.2, S7B 7B.8)."""

from __future__ import annotations

import asyncio
import copy
import dataclasses
import json
from pathlib import Path
from typing import Any

import pytest

from awere.attempt.changes import replan
from awere.attempt.fold import Fold
from awere.attempt.lockspec import check_spec_lock
from awere.attempt.policy import policy_from_lock
from awere.attempt.specdoc import spec_document
from awere.base.lock.manifest import Manifest, manifest_digest
from awere.base.lock.reading import DeclarationError
from awere.localrun.network import route_table
from awere.localrun.plan import scheduler_spec
from awere.lock.lock import Lock
from awere.lock.planning import plan
from awere.lock.runspec import RunSpec
from awere.schedule.model import (
    ComponentDecl,
    Connection,
    Result,
    ScheduleSpec,
    TimerSet,
)
from awere.schedule.network import Exchange, charge
from tests.support.lock_fixtures import (
    SPEC_SUPPORT,
    instance,
    lock_as_version,
    manifest,
    run_spec,
    stub_resolver,
)
from tests.support.lock_vectors import PATH, plan_case
from tests.support.run_fakes import fake_lock

CASE = "dynamic-group-port-kinds-and-timing"


def _case() -> tuple[Lock, dict[str, Manifest]]:
    document = json.loads(PATH.read_text(encoding="utf-8"))
    case = next(item for item in document["cases"] if item["name"] == CASE)
    result = plan_case(case["input"])
    assert result.lock is not None
    manifests = {
        manifest_digest(item["manifest"]): Manifest.from_document(item["manifest"])
        for item in case["input"]["components"].values()
    }
    return result.lock, manifests


def test_planned_lock_records_port_kinds_group_timing_and_deterministic() -> None:
    lock, _ = _case()
    document: Any = lock.to_document()
    assert document["version"] == 1
    world, sampled = document["instances"]["w"], document["instances"]["s"]
    assert world["port_kinds"] == {
        "ask": "request",
        "spawn": "dynamic_instance_request",
        "spawned": "dynamic_instance_reply",
    }
    assert world["deterministic"] is True
    assert sampled["port_kinds"] == {"answer": "reply"}
    assert "deterministic" not in sampled  # written only when true
    group = document["dynamic_instances"][0]
    assert group["lookahead"] == {"seconds": "1/10", "ticks": 100000000}
    assert group["duration_source"] == {"kind": "declared"}
    assert group["port_kinds"] == {"answer": "reply"}
    assert "deterministic" not in group
    assert group["retry"] == "none"
    assert Lock.from_document(document) == lock
    assert Lock.from_document(document).to_document() == document


@pytest.mark.parametrize(
    ("declarations", "expected"),
    [
        ({}, "single_step"),
        ({"deterministic": False}, "none"),
        ({"retry": "none"}, "none"),
    ],
)
def test_group_retry_is_resolved_for_export(
    declarations: dict[str, str], expected: str
) -> None:
    document = json.loads(PATH.read_text(encoding="utf-8"))
    case = next(item for item in document["cases"] if item["name"] == CASE)
    member = case["input"]["components"]["pkg/g"]["manifest"]
    member.update({"deterministic": True, **declarations})
    result = plan_case(case["input"])
    assert result.lock is not None, result.refusals
    lock = Lock.from_document(result.lock.to_document())
    assert lock.dynamic_instances[0].retry == expected


@pytest.mark.parametrize("level", ["debug", "L2"])
def test_group_id_cannot_be_a_static_instance_name(level: str) -> None:
    cases = json.loads(PATH.read_text())["cases"]
    source = next(item for item in cases if item["name"] == CASE)
    for document in (source["input"]["spec"], source["expected"]["lock"]):
        document["dynamic_instances"][0].update(id="s", isolation=level)
    result = plan_case(source["input"])
    assert "dynamic_instance_name_taken" in [item.code for item in result.refusals]
    assert result.lock is None
    with pytest.raises(DeclarationError, match="/dynamic_instances/0/id"):
        Lock.from_document(source["expected"]["lock"])


def test_scheduler_spec_can_be_built_from_a_serialized_lock() -> None:
    lock, manifests = _case()
    restored = Lock.from_document(lock.to_document())
    assert scheduler_spec(restored) == scheduler_spec(lock, manifests)
    with pytest.raises(DeclarationError, match="reads version 1"):
        Lock.from_document(lock_as_version(lock.to_document(), 2))


def test_static_connection_endpoints_keep_their_literal_names() -> None:
    spec = ScheduleSpec(
        instances=(ComponentDecl("instance"), ComponentDecl("receiver")),
        connections=(Connection("instance", "out", "receiver", "in"),),
    )
    lock = Lock.from_document(fake_lock(spec).to_document())
    check_spec_lock(spec_document(spec), lock)


def test_a_locked_route_preserves_its_scheduler_charge_after_replanning() -> None:
    resolver = stub_resolver(c=manifest([], version=1, network=[{"name": "api.test"}]))
    declared = RunSpec.from_document(
        run_spec(
            {"c0": instance(network=["api.test"])},
            options={"timebase": 10},
            network={
                "routes": {
                    "api.test": {
                        "target": "real",
                        "scheme": "http",
                        "duration_source": {"kind": "declared", "duration": "1/2"},
                        "timeout": "10",
                        "limits": {"requests": "none", "bytes": "none"},
                        "side_effects": False,
                    }
                }
            },
        )
    )
    planned = plan(declared, resolver, support=SPEC_SUPPORT, seed_source=lambda: 7)
    assert planned.lock is not None, planned.refusals
    stored = Lock.from_document(planned.lock.to_document())
    reparsed, _ = replan(stored, (), resolver, SPEC_SUPPORT)
    schedule = scheduler_spec(planned.lock)
    fixture_lock = fake_lock(schedule, network=stored.network)
    assert scheduler_spec(fixture_lock).instances[0].routes
    for lock in (stored, reparsed):
        check_spec_lock(spec_document(schedule), lock)
        table = route_table(lock, {})
        assert table is not None
        (index,) = table.grants["c0"]
        route = table.routes[index]
        assert route.duration is not None
        ticks = charge([Exchange(duration=route.duration)], lock.timebase)
        assert ticks == 5
        fold = Fold.fresh(scheduler_spec(lock), {"c0": (TimerSet("go", 0),)})
        called = fold.call("c0")
        offered = fold.offer(
            "c0", Result(0), execution=called.request.execution, charge=ticks
        )
        assert offered.commit is not None and offered.commit.position.t_ticks == ticks


def test_local_start_restore_and_archive_derive_record_the_lock_projection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from awere.attempt.history import replay_attempt
    from awere.attempt.store import RunStore
    from awere.export.construction import create_run_export
    from awere.localrun import run
    from awere.runs.history import open_export_history
    from tests.support.run_fakes import FakePool
    from tests.support.schedule_harness import Reaction, Sdk
    from tests.support.sdk_examples import resolver

    class Pool(FakePool):
        credentials: dict[str, str] = {}
        failures: dict = {}
        unchecked_credentials = None
        packages = None
        resolver: Any = None

    def components() -> dict[str, Sdk]:
        return {
            "c0": Sdk(
                lambda state, *_: (state, Reaction()),
                initial=(TimerSet("before", 1), TimerSet("after", 3)),
            )
        }

    def hosts(**options: Any) -> Pool:
        fake = Pool(components)
        fake.resolver = options["resolver"]
        return fake

    monkeypatch.setattr(run, "ProcessHosts", hosts)
    packages = resolver()
    source, target = tmp_path / "source", tmp_path / "target"
    archive = tmp_path / "source.awere-run"
    document = run_spec(
        {"c0": instance("chaos", config={"mode": "none", "at": 3})},
        components={"chaos": "chaos"},
        options={"timebase": 1, "checkpoints": ["2"], "end": {"logical_end": "4"}},
    )

    async def drive() -> None:
        fresh = await run.start_local(document, packages, source, seed=7)
        assert await fresh.drive() == "succeeded"
        await fresh.finish()
        create_run_export(source / run.STORE, archive)

        restored = await run.restore_local(source, "cp-1-1", packages)
        assert await restored.drive() == "succeeded"
        await restored.finish()

        with open_export_history(archive, None) as history:
            kept, engineering = history.derive_source("cp-1-1")
            derived = await run.derive_from_source(
                kept, target, "child", packages, engineering=engineering
            )
            assert await derived.drive() == "succeeded"
            await derived.finish()

    asyncio.run(drive())
    for root, count in ((source, 2), (target, 1)):
        with RunStore(root / run.STORE, read_only=True) as store:
            attempts = store.attempts()
            assert len(attempts) == count
            for attempt_id, attempt in attempts:
                assert replay_attempt(store, attempt_id, attempt).fold is not None


@pytest.mark.parametrize(
    ("where", "member", "value"),
    [
        ("instance", "deterministic", False),
        ("instance", "port_kinds", {"ask": "message"}),
        ("group", "deterministic", False),
        ("group", "duration_source", {"kind": "measured", "concurrency_limit": 1}),
        ("group", "lookahead", {"seconds": "1/10", "ticks": 1}),
    ],
)
def test_reader_refuses_malformed_scheduling_members(
    where: str, member: str, value: Any
) -> None:
    lock, _ = _case()
    document: Any = lock.to_document()
    owner = (
        document["dynamic_instances"][0]
        if where == "group"
        else (document["instances"]["w"])
    )
    owner[member] = value
    with pytest.raises(DeclarationError):
        Lock.from_document(document)


@pytest.mark.parametrize(
    "member", ["port_kinds", "lookahead", "duration_source", "retry"]
)
def test_current_lock_requires_the_scheduling_members(member: str) -> None:
    lock, _ = _case()
    document: Any = copy.deepcopy(lock.to_document())
    del document["dynamic_instances"][0][member]
    with pytest.raises(DeclarationError) as caught:
        Lock.from_document(document)
    assert caught.value.pointer.endswith("/" + member)


def test_a_lock_records_its_scheduling_members_everywhere_or_nowhere() -> None:
    lock, _ = _case()
    partial = dataclasses.replace(
        lock,
        instances={
            **lock.instances,
            "s": dataclasses.replace(lock.instances["s"], port_kinds=None),
        },
    )
    with pytest.raises(ValueError, match="every scheduling member"):
        partial.to_document()


def test_recovery_policy_reads_deterministic_from_the_lock() -> None:
    lock, manifests = _case()
    policy = policy_from_lock(lock, manifests)
    assert policy.instances["w"].deterministic
    assert not policy.instances["s"].deterministic
    assert not policy.groups["crowd"].deterministic
    # Use the scheduling declarations recorded in the lock.
    flipped = dataclasses.replace(
        lock,
        instances={
            **lock.instances,
            "w": dataclasses.replace(lock.instances["w"], deterministic=False),
            "s": dataclasses.replace(lock.instances["s"], deterministic=True),
        },
        dynamic_instances=tuple(
            dataclasses.replace(group, deterministic=True, retry="single_step")
            for group in lock.dynamic_instances
        ),
    )
    policy = policy_from_lock(flipped, manifests)
    assert not policy.instances["w"].deterministic
    assert policy.instances["s"].deterministic
    assert policy.groups["crowd"].deterministic
    assert policy.groups["crowd"].retry == "single_step"
