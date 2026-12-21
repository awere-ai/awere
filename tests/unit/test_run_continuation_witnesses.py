"""Continuation cases where outputs or positions diverge, replay stays exact,
or a restore or request is refused under S7.
"""

import asyncio
from collections import deque
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from awere_sdk.testing import Driver

from awere.attempt.netrecovery import Effects
from awere.attempt.preparation import list_checkpoints, restore_run, start_run
from awere.attempt.store import RunStore
from awere.attempt.tasklists import ambiguous, overlaps
from awere.attempt.values import AttemptEngineering
from awere.network.attempt import NetworkAttempt, Serving
from awere.network.confine import Role
from awere.network.replay import (
    NO_IGNORE,
    Occurrences,
    Sequence_,
    TaskList,
    list_document,
)
from awere.network.table import Route, RouteTable
from awere.network.wire import Message
from tests.support import run_property_oracles as replay_oracle
from tests.support.property_component.property_script import Action as ScriptAction
from tests.support.property_component.property_script import Config, Script
from tests.support.run_fakes import FakePool, Fault, fake_planner, fake_policy
from tests.support.run_properties import Action, Case, execute_case, faithful_lock
from tests.support.run_property_requests import lookup_request
from tests.support.run_recordings import make_recording


def test_lossy_snapshot_changes_output() -> None:
    config = Config(
        actions=[ScriptAction(at=1, value=3), ScriptAction(at=6, value=5)],
        seed=2,
        snapshot_mode="lossy",
    )
    with Driver(Script, config=config, timebase=1) as source:
        source.run_until(2)
        restored = source.restored(source.capture())
        source.run_until(10)
        restored.run_until(10)
        assert source.outputs(Script.outgoing)[-1].value.value == 92
        assert restored.outputs(Script.outgoing)[-1].value.value == 7


@pytest.mark.parametrize("kind", ("objects_unavailable", "host-dependent"))
def test_snapshot_and_catch_up_refusals(kind: str, tmp_path: Path) -> None:
    case = Case(actions=(Action(1, 3), Action(6, 5)), horizon=10)
    spec = case.spec()
    lock, _ = faithful_lock(spec)
    names = {"n0", "n1"}
    policy = fake_policy(spec, snapshot=names)
    source_pool = FakePool(case.make)

    async def execute():
        source = await start_run(tmp_path, "P", lock, spec, policy, source_pool)
        try:
            assert await source.run() == "succeeded"
            cut = list_checkpoints(source.store)[0].published.checkpoint.name
        finally:
            source.store.close()
        if kind == "objects_unavailable":
            fault = Fault("n0", "objects_unavailable", operation="restore")
            pool = FakePool(case.make, faults=[fault])
        else:
            # A fresh host depends on its host generation, so a retry's
            # catch-up cannot reproduce the committed output.
            fault = Fault("n0", "host_lost", call=2)
            pool = FakePool(
                case.make, faults=[fault], nondeterministic=frozenset({"n0"})
            )
        controller = None
        try:
            if kind == "objects_unavailable":
                controller = await restore_run(
                    tmp_path,
                    cut,
                    fake_planner(spec, policy, pool),
                    engineering=AttemptEngineering(backoff_base=0),
                )
            else:
                # No snapshot for the failed participant: replay its recorded
                # prefix on a fresh host. A changed host must hold, not succeed.
                p = fake_policy(spec, snapshot=set())
                controller = await start_run(
                    tmp_path / "catch-up",
                    "C",
                    lock,
                    spec,
                    p,
                    pool,
                    engineering=AttemptEngineering(backoff_base=0),
                )
            hold = await asyncio.wait_for(controller.run_until_held(), 30)
            assert hold is not None and fault.fired == 1
            assert hold.reason.code == (
                "snapshot_unavailable"
                if kind == "objects_unavailable"
                else "replay_diverged"
            )
            assert not hold.resumable
        finally:
            if controller is not None:
                controller.stop(now=True)
                await controller.run()
                controller.store.close()

    asyncio.run(execute())


def test_measured_reexecution_moves_positions_but_each_replay_is_exact(
    tmp_path: Path, monkeypatch
) -> None:
    case = Case(actions=(Action(1, 3), Action(6, 5)), horizon=10)
    documents = []
    for duration in (1, 2):

        class ClockPool(FakePool):
            def __init__(self, *args, **kwargs):
                kwargs["durations"] = lambda name, request: duration
                super().__init__(*args, **kwargs)

        monkeypatch.setattr(replay_oracle, "FakePool", ClockPool)
        evidence: dict[str, Any] = {}
        asyncio.run(
            replay_oracle.replay(
                case, tmp_path / str(duration), "replay-measured", evidence
            )
        )
        assert all(
            c["expected_digest"] == c["actual_digest"] for c in evidence["comparisons"]
        )
        documents.append(evidence["live"])
    assert documents[0]["outputs"] != documents[1]["outputs"]
    assert (
        documents[0]["outputs"][0]["position"] != documents[1]["outputs"][0]["position"]
    )


def test_wrong_task_request_is_refused_without_live_fallback(tmp_path: Path) -> None:
    recording = make_recording(Case(actions=(Action(1, 3),)))
    entries = recording.entries("plain.test")[:1]
    table = RouteTable(
        (Route(0, "plain.test", scheme="http", host="plain.test", port=80),),
        {"n0": (0,)},
    )
    mediator = SimpleNamespace(begin=lambda *args: None, end=lambda *args: ())
    network = NetworkAttempt(table, 1, cast(Any, mediator))
    written = []
    network.attach(lambda p, durable: written.append(p), lambda data: {})

    async def execute():
        await network.begin(
            "n0",
            "restore",
            None,
            Serving("restore", Sequence_(deque(entries)), recording.body),
        )
        answer = await network._answer(
            Role.PARSING,
            lookup_request(
                table,
                "GET",
                "http://plain.test/WRONG",
                network=1,
                execution="restore",
                tag=("1", 1),
            ),
        )
        assert isinstance(answer, Message) and answer.text("code") == "task_diverged"
        await network.end("n0", "restore", "failed")
        assert network.fenced["restore"].missed == 1

    asyncio.run(execute())
    assert written[-1]["code"] == "task_diverged"


def test_forced_untagged_duplicate_swap_changes_output_and_marks_restore_lists(
    tmp_path: Path,
) -> None:
    case = Case(actions=(Action(1, 3),), repeated_requests=True)
    recording = make_recording(case)
    entries = [replace(e, interval=(1, 4)) for e in recording.entries("plain.test")]

    def output(order):
        occurrences = Occurrences.of(order)
        a, b = (occurrences.take(entries[0].content) for _ in range(2))
        assert a is not None and b is not None

        def value(e):
            return e.status + sum(recording.body(e.response["body"]))

        return value(a) * 17 + value(b)

    assert output(entries) != output(entries[::-1])
    asyncio.run(execute_case(case, tmp_path / "source"))
    with RunStore(tmp_path / "source") as store:
        checkpoint = list_checkpoints(store)[0].published.checkpoint
        listed = list_document([TaskList("1", tuple(e.exchange() for e in entries))])
        ref = store.put_json(listed, "application/json")
        capture = replace(checkpoint.components["n0"], network=ref)
        checkpoint = replace(checkpoint, components={"n0": capture})
        count = overlaps(
            checkpoint, store.get_json, recording.body, lambda route: NO_IGNORE
        )
        assert count == 1
        assert (
            Effects(overlapped=count).document(True)["restore_duplicates_overlapped"]
            == 1
        )
        # A capture can be recorded while attribution is ambiguous; restoration
        # must refuse before selecting replies from the wrong task.
        bad = list_document(
            [TaskList("1", tuple(e.exchange() for e in entries), ("shared-execution",))]
        )
        bad_ref = store.put_json(bad, "application/json")
        checkpoint = replace(
            checkpoint, components={"n0": replace(capture, network=bad_ref)}
        )
        refusals = ambiguous(checkpoint, store.get_json, "restore")
        assert [r.code for r in refusals] == ["network_restore_ambiguous"]
