"""Fixed run-property cases with in-process hosts."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import tempfile
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

import pytest

from awere.attempt.history import journal_until, run_trajectory
from awere.attempt.preparation import list_checkpoints
from awere.attempt.store import RunStore
from awere.base.canonical import JsonValue
from awere.localrun.plan import scheduler_spec
from awere.lock.planning import lock_spec, plan
from awere.logical_time.position import Position
from awere.schedule.model import Injection
from awere.schedule.records import Journal, Trajectory
from tests.support import run_continuation
from tests.support.fold_vectors import Driver, _scheduling
from tests.support.git_checkout import require_git_checkout
from tests.support.lock_fixtures import StubResolver
from tests.support.run_journal import LiveJournal, join
from tests.support.run_properties import FAMILIES, Case, execute_case, faithful_lock
from tests.support.schema_packages import schema
from tests.support.vectors import load_vector_cases


@pytest.mark.parametrize("full_artifacts", [False, True])
def test_continuation_failure_retention(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, full_artifacts: bool
) -> None:
    async def fail(root: Path, *_: object) -> None:
        root.mkdir()
        (root / "intermediate").write_text("run tree")
        raise RuntimeError("failed to prepare continuation")

    monkeypatch.setattr(run_continuation, "l2_fixture", fail)
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    monkeypatch.delenv("AWERE_PROPERTY_ARTIFACTS", raising=False)
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    destination = tmp_path / "reproduction" if full_artifacts else None
    case = Case()
    with pytest.raises(RuntimeError, match="failed to prepare continuation"):
        run_continuation.run_continuation(
            case, image=(tmp_path / "images", "unused"), artifacts=destination
        )
    saved = destination or next((tmp_path / "awere-properties").iterdir())
    assert (saved / "case.json").read_text() == case.to_json()
    assert "failed to prepare continuation" in (saved / "result.json").read_text()
    assert (saved / "work" / "fixture" / "intermediate").is_file() is full_artifacts


def test_projection_refuses_unrepresentable_injection() -> None:
    spec = replace(
        Case().spec(), injections=(Injection(Position(1, 1), "n1", "in", 3),)
    )
    with pytest.raises(ValueError, match="microstep zero"):
        faithful_lock(spec)


@pytest.mark.parametrize("family", FAMILIES)
def test_projection_agrees_with_real_planning(family: str) -> None:
    case = Case(family=family, priority=True)
    lock, manifests = faithful_lock(case.spec())
    resolver = StubResolver()
    resolver.add_schema(
        cast(dict[str, JsonValue], schema("test.config", {"type": "any"}))
    )
    resolver.add_schema(cast(dict[str, JsonValue], schema("test.msg", {"type": "any"})))
    from awere.schemas.builtin import builtin_schemas

    for builtin in builtin_schemas():
        resolver.add_schema(cast(dict[str, JsonValue], builtin.document))
    # Plain in/out ports are irrelevant to scheduler_spec, but real planning
    # must see them and the paired request inputs.
    from tests.support.lock_fixtures import port

    for component in [
        *(i.component for i in lock.instances.values()),
        *(g.component for g in lock.dynamic_instances),
    ]:
        manifest = cast(dict[str, Any], manifests[component.manifest].to_document())
        manifest["ports"] += [
            port("in", "in"),
            port("out", "out"),
            port("question", "in", role="request"),
            port("answer", "in", role="reply"),
        ]
        resolver.add_component(
            component.package_digest, manifest, component.package_digest
        )
    planned = plan(lock_spec(lock), resolver)
    assert planned.lock is not None, planned.refusals
    from awere.base.lock.manifest import Manifest

    planned_manifests = {}
    for component in resolver.components.values():
        manifest = Manifest.from_document(component.manifest)
        planned_manifests[manifest.digest()] = manifest
    assert scheduler_spec(planned.lock, planned_manifests) == case.spec()


@pytest.mark.parametrize("family", FAMILIES)
def test_controller_live_and_checkpoint_vector(family: str, tmp_path: Path) -> None:
    # Fixed cases for the run properties.
    result = asyncio.run(execute_case(Case(family=family), tmp_path / "run"))
    with RunStore(tmp_path / "run", read_only=True) as store:
        assert result["digest"] == run_trajectory(store).digest()
        checkpoint = list_checkpoints(store)[0].published.checkpoint
        prefix = Trajectory.of(journal_until(store, checkpoint), None).digest()
        assert result["cuts"][0]["digest"] == prefix


@pytest.mark.parametrize(
    "name,options",
    [
        ("three-component-example", {"seed": 2}),
        (
            "failure-boundary-excludes-open-call",
            {"seed": 5, "workers": 2, "stop_after": 2, "stop_open": True},
        ),
        ("directed-order-2", {"seed": 2, "workers": 3}),
    ],
)
def test_live_collector_matches_committed_vectors(
    name: str, options: dict[str, Any]
) -> None:
    case = next(c for c in load_vector_cases("trajectory-1.json") if c.name == name)
    program = (
        _scheduling("scheduling-1-v12.json", "predicted-before-activation")
        if name.startswith("directed")
        else _scheduling("scheduling-1-v1.json")
    )
    collector = LiveJournal()

    class Observed(Driver):
        def _emit(self, records):
            records = list(records)
            super()._emit(records)
            collector.capture("live", len(self.records), self.fold, records)

    driver = Observed(program, **options).run()
    collector.capture("live", len(driver.records), driver.fold, [])
    actual = collector.trajectory("live", driver.fold.scheduler.end)
    assert actual.digest() == cast(dict[str, Any], case.expected)["digest"]
    assert actual.document() == cast(dict[str, Any], case.expected)["document"]
    assert not (
        driver.fold.left_out & {b.execution for b in collector.journals["live"].batches}
    )


def test_join_uses_journal_cut_instead_of_timestamp() -> None:
    from awere.schedule.records import OutputRecord

    at = Position(9, 1)  # output committed before the cut, positioned in the future
    output = OutputRecord("a", at, 0, "out", 1, None, None, ())
    prefix = Journal(outputs=[output])
    suffix = Journal(late_deliveries=[(output.key(), "member-input")])
    joined = join(prefix, suffix)
    assert joined.outputs[0].deliveries == ("member-input",)
    assert prefix.outputs[0].deliveries == ()
    assert Trajectory.of(joined, None).digest() == Trajectory.of(prefix, None).digest()


def test_standalone_json_reproduction(tmp_path: Path) -> None:
    head = require_git_checkout()
    case = tmp_path / "case.json"
    case.write_text(Case().to_json())
    output = tmp_path / "artifacts"
    command = [
        sys.executable,
        "-B",
        "-m",
        "tests.support.run_properties",
        "--case",
        str(case),
        "--property",
        "foundation",
        "--artifacts",
        str(output),
    ]
    result = subprocess.run(command, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    record = json.loads((output / "result.json").read_text())
    assert record["digest"].startswith("sha256:")
    assert record["dispatch"] and record["metadata"]["hypothesis"]
    assert record["metadata"]["revision"] == head
    assert Case.from_json((output / "case.json").read_text()) == Case()


def test_script_snapshot_retains_a_deferred_request() -> None:
    from awere_sdk._engine import Engine
    from awere_sdk._manifest import FEATURES
    from awere_sdk._protocol.objects import MemoryObjectBackend
    from awere_sdk._wire import host_protocol_1 as wire

    from tests.support.property_component.property_script import Script

    def fresh():
        return Engine(
            Script(),
            "server",
            features=frozenset(FEATURES),
            objects=MemoryObjectBackend(),
        )

    engine = fresh()
    config = {"actions": [], "seed": 3}
    engine.initialize(
        wire.InitializeBody(
            config=config, environment=wire.Environment(), t0=0, timebase=1
        )
    )
    engine.advance(
        wire.AdvanceBody(
            t=1,
            bound=wire.BoundTime(at=2),
            execution="first",
            inputs=(
                wire.Input(
                    id="question-1",
                    port="question",
                    effective=1,
                    stamp=1,
                    sender="client",
                    value={"value": 7},
                ),
            ),
        )
    )
    entries = engine.capture()
    assert engine.component.state.pending
    restored = fresh()
    assert (
        restored.restore(
            wire.RestoreBody(
                config=config,
                environment=wire.Environment(),
                snapshot=wire.Snapshot(entries=entries),
                t=1,
                timebase=1,
            )
        )
        is None
    )
    assert restored.component.state.pending[0].id == "question-1"
    result = restored.advance(
        wire.AdvanceBody(
            t=1,
            bound=wire.BoundNone(),
            execution="second",
            timers_due=(wire.Timer(id="release", at=2),),
        )
    )
    assert [(o.port, o.value, o.reply_to) for o in result.outputs] == [
        ("reply", {"value": 14}, "question-1")
    ]


@pytest.mark.parametrize("mode", ["untagged", "tagged", "open-task"])
def test_routed_script_outputs_depend_on_response(
    mode: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from tests.support.property_component.property_script import (
        Action,
        Config,
        Script,
        State,
    )

    def execute(status: int, body: bytes):
        if mode == "untagged":
            component = Script()
        else:
            from tests.support.run_l2 import SOURCE

            monkeypatch.syspath_prepend(str(SOURCE))
            from routed.routed_script import Routed

            component = cast(Any, Routed())
        component.config = Config(actions=[Action(at=1, value=3)], mode=mode)
        component.state = State()
        emitted = []
        calls = []

        async def pause(delay):
            calls.append(("sleep", delay))

        def fetch(method, url):
            calls.append((method, url))
            return SimpleNamespace(status=status, body=body)

        async def async_fetch(method, url):
            return fetch(method, url)

        context = SimpleNamespace(
            fetch=fetch if mode == "untagged" else async_fetch,
            emit=lambda port, value: emitted.append(value.value),
            sleep=pause,
        )
        if mode == "untagged":
            component.on_tick(cast(Any, context), cast(Any, None))
        else:
            asyncio.run(
                cast(Any, component).on_fetch(cast(Any, context), cast(Any, None))
            )
        return emitted, calls

    first, calls = execute(200, b"a")
    assert first != execute(503, b"a")[0]
    assert first != execute(200, b"b")[0]
    assert len([call for call in calls if call[0] == "GET"]) == 2
    assert ("sleep", 1) in calls if mode == "open-task" else True


def test_collector_joins_a_restored_attempt_at_the_journal_cut(tmp_path: Path) -> None:
    from awere.attempt.preparation import restore_run, start_run
    from awere.attempt.values import AttemptEngineering
    from tests.support.run_fakes import FakePool, fake_planner, fake_policy

    case = Case(family="request")
    spec = case.spec()
    lock, _ = faithful_lock(spec)
    policy = fake_policy(spec, snapshot={"n0", "n1"})
    collector = LiveJournal()

    async def run():
        with collector.install():
            first = await start_run(
                tmp_path / "run",
                "R",
                lock,
                spec,
                policy,
                FakePool(case.make),
                engineering=AttemptEngineering(workers=2),
            )
            try:
                assert await first.run() == "succeeded"
                selected = list_checkpoints(first.store)[0]
            finally:
                first.store.close()
            saved = collector.cuts[first.attempt_id, selected.sequence]
            second = await restore_run(
                tmp_path / "run",
                selected.published.checkpoint.name,
                fake_planner(spec, policy, FakePool(case.make, seed=17)),
                engineering=AttemptEngineering(workers=1),
            )
            try:
                assert await second.run() == "succeeded"
                combined = Trajectory.of(
                    join(saved, collector.journals[second.attempt_id]),
                    second.scheduler.end,
                )
            finally:
                second.store.close()
        with RunStore(tmp_path / "run", read_only=True) as store:
            assert combined.digest() == run_trajectory(store).digest()

    asyncio.run(run())


def test_packing_adapter_has_fixed_plain_and_task_variants(tmp_path: Path) -> None:
    from tests.support.run_l2 import prepare

    for routed in (False, True):
        root = tmp_path / str(routed)
        prepare(root, "sha256:" + "0" * 64, routed=routed)
        manifest = json.loads(
            (
                root / "packages" / ("routed" if routed else "script") / "manifest.json"
            ).read_text()
        )
        assert manifest["deterministic"] and manifest["snapshot"]
        assert manifest["entry"] == (
            "routed.routed_script:Routed" if routed else "property_script:Script"
        )
