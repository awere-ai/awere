"""`awere.runs` over the in-process fakes: live control, reading, export and gc.

The fakes run the scheduler harness's components under the real run controller
and store, so these tests exercise the run layer without host processes.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
from pathlib import Path
from typing import Any, cast

import pytest

from awere import runs as runs
from awere.attempt.history import run_trajectory
from awere.attempt.hosts import Evidence
from awere.attempt.preparation import restore_run
from awere.attempt.records import (
    CHECKPOINT_PUBLISHED,
    FAILURE,
    RETRY,
    RUN_ENDED,
    RecordError,
)
from awere.attempt.store import DEBUG_MODE_TAG, RunStore
from awere.base.experiment_layout import STORE
from awere.base.refusal import Refusal, RefusalClass, Refused
from awere.cli import main as cli_main
from awere.localrun.hosts import ProcessHosts
from awere.localrun.run import LocalRun
from awere.logical_time.position import Position
from awere.schedule.model import (
    CallRequest,
    ComponentDecl,
    End,
    Injection,
    Output,
    ScheduleSpec,
    TimerSet,
)
from awere.schedule.records import BatchRecord, EndRecord, Trajectory
from tests.support.run_fakes import (
    FakeHost,
    FakePool,
    Fault,
    fake_lock,
    fake_planner,
    fake_policy,
)
from tests.support.run_runs import durations_of, reference, start_scenario
from tests.support.run_summary import trajectory_summary
from tests.support.schedule_harness import Reaction, Sdk
from tests.unit.test_sched_properties import FAMILIES, Scenario
from tests.unit.test_trajectory_stream import _same_as_held


class Pool(FakePool):
    """A fake pool with the reporting surface of the process pool."""

    failures: dict[str, Any] = {}  # noqa: RUF012 - read-only here
    logs: dict[str, list[Any]] = {}  # noqa: RUF012 - read-only here


def make_pool(scenario: Any, **options: Any) -> Pool:
    return Pool(
        scenario.make, scenario.groups, durations=durations_of(scenario), **options
    )


@pytest.mark.parametrize("end_by", ["max_messages", "end", "restored_end"])
def test_end_includes_outputs_committed_before_the_cutoff_was_known(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, end_by: str
) -> None:
    monitor = end_by != "max_messages"
    restore = end_by == "restored_end"
    spec = ScheduleSpec(
        instances=(
            ComponentDecl("Fast"),
            ComponentDecl("Slow", lookahead=15 if monitor else 0, run_ending=monitor),
        ),
        max_messages=None if monitor else 1,
        injections=(Injection(Position(1, 0), "Slow", "in", "halt"),)
        if monitor
        else (),
    )
    slow_result = (
        Reaction(end=End("stop"))
        if monitor
        else Reaction(outputs=(Output("out", "slow"),))
    )
    scenario = Scenario(
        spec,
        lambda: {
            "Fast": Sdk(
                lambda state, *_: (state, Reaction(outputs=(Output("out", "fast"),))),
                initial=[TimerSet("go", 10)],
            ),
            "Slow": Sdk(
                lambda state, *_: (state, slow_result),
                initial=[] if monitor else [TimerSet("go", 1)],
            ),
        },
        {},
        {},
    )
    pool = make_pool(scenario)
    snapshots = {"Fast", "Slow"}

    async def main() -> None:
        controller = await start_scenario(
            tmp_path, scenario, pool, workers=1, snapshot=snapshots
        )
        if restore:
            paused = asyncio.Event()
            call = pool.call

            async def pause_at_fast_call(
                host: FakeHost, request: Any, *, tag: str | None
            ) -> Any:
                if host.launch.instance == "Fast":
                    controller.pause()
                    paused.set()
                return await call(host, request, tag=tag)

            monkeypatch.setattr(pool, "call", pause_at_fast_call)
            driver = asyncio.create_task(controller.run())
            await paused.wait()
            checkpoint = await controller.checkpoint()
            controller.stop()
            assert await driver == "stopped"
            controller.store.close()
            controller = await restore_run(
                tmp_path,
                checkpoint.checkpoint.name,
                fake_planner(
                    spec, fake_policy(spec, snapshot=snapshots), make_pool(scenario)
                ),
            )
        assert await controller.run() == "succeeded"
        controller.store.close()

    asyncio.run(asyncio.wait_for(main(), 5))
    attempt = "R:attempt-2" if restore else "R:attempt-1"
    with RunStore(tmp_path, read_only=True) as store:
        end: Any = next(
            record.payload
            for _, record in store.iterate(attempt)
            if record.record_type == RUN_ENDED
        )
        assert end["ends"][0]["condition"] == ("end" if monitor else end_by)
        assert end["after_end"] == [["Fast", [10, 1], 0]]
        replayed = run_trajectory(store).end
        assert replayed is not None
        assert replayed.after_end == (("Fast", Position(10, 1), 0),)
        _same_as_held(store)

        iterate = store.iterate

        def incomplete_end(attempt_id: str, *args: Any, **kwargs: Any):
            for sequence, record in iterate(attempt_id, *args, **kwargs):
                if attempt_id == attempt and record.record_type == RUN_ENDED:
                    record = dataclasses.replace(
                        record, payload={**record.payload, "after_end": []}
                    )
                yield sequence, record

        monkeypatch.setattr(store, "iterate", incomplete_end)
        with pytest.raises(RecordError, match="run.ended differs"):
            run_trajectory(store)


@pytest.mark.parametrize("follow", [False, True])
def test_read_evidence_from_includes_the_call_at_that_batch_time(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    follow: bool,
) -> None:
    scenario = Scenario(
        ScheduleSpec(instances=(ComponentDecl("world"),)),
        lambda: {
            "world": Sdk(
                lambda state, *_: (state, Reaction(outputs=(Output("out", "event"),))),
                initial=[TimerSet("first", 1), TimerSet("second", 2)],
            )
        },
        {},
        {},
    )
    pool = make_pool(scenario, faults=[Fault("world", "component_error", call=2)])

    async def run() -> None:
        controller = await start_scenario(tmp_path, scenario, pool)
        call = pool.call

        async def emit(host: FakeHost, request: CallRequest, *, tag: str | None):
            controller._evidence(Evidence("world", request.execution, 1, {}, tag=tag))
            return await call(host, request, tag=tag)

        monkeypatch.setattr(pool, "call", emit)
        assert await controller.run() == "succeeded"
        controller.store.close()

    asyncio.run(asyncio.wait_for(run(), 30))
    command = ["read", "evidence", "--path", str(tmp_path), "--from", "2", "--jsonl"]
    if follow:
        command.append("--follow")
    assert cli_main([arg for arg in command if arg != "--jsonl"]) == 0
    assert capsys.readouterr().out.count("2 s  attempt 1  world  {}") == 2
    assert cli_main(command) == 0
    records = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    evidence = [
        record for record in records if record["format"] == "awere.cli.evidence"
    ]
    assert [(record["execution"], record["t"]) for record in evidence] == [
        ("R:attempt-1:exec:world:2.0", 2),
        ("R:attempt-1:exec:world:2.0/retry-1", 2),
    ]


async def live_run(
    root: Path, scenario: Any, pool: Pool, *, snapshot: bool = True, **options: Any
) -> runs.Run:
    """A `runs.Run` over a fake scenario: the run directory is `root`."""
    names = {d.name for d in scenario.spec.instances} if snapshot else set()
    controller = await start_scenario(
        root / STORE, scenario, pool, snapshot=names, **options
    )
    local = LocalRun(
        root,
        fake_lock(scenario.spec),
        controller,
        cast(ProcessHosts, pool),
    )
    return runs.Run.from_local(local)


def test_the_commands_of_a_live_attempt(tmp_path: Path) -> None:
    scenario = FAMILIES["graph"](1)
    root = tmp_path / "run"
    taken: list[runs.CheckpointInfo] = []

    async def main() -> runs.RunResult:
        live = await live_run(root, scenario, make_pool(scenario))
        assert live.run_id == "R" and live.end_state is None and live.hold is None
        assert live.status().state == "running"
        live.pause()
        assert live.status().state == "paused"
        driving = asyncio.create_task(live.drive())
        for _ in range(5):
            await asyncio.sleep(0)
        info = await live.checkpoint()
        assert info.kind == "on_demand" and info.name.startswith("cp-1-")
        assert info.sequence > 0 and info.attempt == "R:attempt-1"
        taken.append(info)
        await live.resume()
        assert await driving is None
        assert live.end_state == "succeeded"
        return await live.finish()

    result = asyncio.run(main())
    assert result.state == "succeeded"
    with runs.open_run(root) as history:
        assert trajectory_summary(history.trajectory()) == reference(scenario)
        assert history.end() == result.end
        (info,) = [c for c in history.checkpoints() if c.kind == "on_demand"]
        assert info.name == taken[0].name and info.sequence == taken[0].sequence
        records = history.records("R:attempt-1")
        assert info.sequence in [
            n for n, r in records if r.record_type == CHECKPOINT_PUBLISHED
        ]
        view = history.checkpoint(info.name)
        assert view.info == info and view.lock_digest
        assert set(view.components) == {d.name for d in scenario.spec.instances}
        snapshots = view.snapshots()
        assert snapshots and all(entries for entries in snapshots.values()), (
            "every fake host keeps its state in its snapshot"
        )
        with pytest.raises(Refused) as unknown:
            history.records("R:attempt-7")
        assert unknown.value.refusal.code == "attempt_unknown"


def test_a_hold_is_reported_inspected_and_stopped(tmp_path: Path) -> None:
    scenario = FAMILIES["graph"](1)
    first = scenario.spec.instances[0].name
    pool = make_pool(scenario, faults=[Fault(first, "bad_result", call=3)])
    root = tmp_path / "run"

    async def main() -> runs.RunResult:
        live = await live_run(root, scenario, pool)
        hold = await live.drive()
        assert hold is not None and live.hold == hold and live.end_state is None
        assert hold.instance == first and hold.reason.stopped and hold.reason.fix
        status = live.status()
        assert status.state == "held" and len(status.holds) == 1
        # A run in progress can be read.
        summary = runs.inspect(root)
        assert summary.state == "held" and len(summary.holds) == 1
        assert summary.holds[0] == hold and summary.end is None
        return await live.finish()

    result = asyncio.run(main())
    assert result.state == "stopped" and result.hold is not None
    summary = runs.inspect(root)
    assert summary.state == "stopped"
    with runs.open_run(root) as history:
        assert history.attempts()[0].hold is not None
        assert FAILURE in {
            r.record_type for _, r in history.records(history.attempts()[0])
        }


def test_a_resumed_hold_is_not_in_the_result(tmp_path: Path) -> None:
    scenario = FAMILIES["graph"](1)
    first = scenario.spec.instances[0].name
    pool = make_pool(scenario, faults=[Fault(first, "component_error", call=2)])
    root = tmp_path / "run"

    async def main() -> runs.RunResult:
        live = await live_run(
            root, scenario, pool, overrides={first: {"retry": "none"}}
        )
        assert await live.drive() is not None and live.hold is not None
        await live.resume()
        assert live.hold is None and await live.drive() is None
        return await live.finish()

    result = asyncio.run(main())
    assert result.state == "succeeded" and result.hold is None


def test_a_retried_failure_reads_back_and_exports(tmp_path: Path) -> None:
    scenario = FAMILIES["population"](4)
    first = scenario.spec.instances[0].name
    pool = make_pool(scenario, faults=[Fault(first, "host_lost", call=3)])
    root = tmp_path / "run"

    async def main() -> None:
        live = await live_run(root, scenario, pool, preset="unattended")
        await live.drive()
        await live.finish()

    asyncio.run(main())
    archive = tmp_path / "run.awere-run"
    exported = runs.export(root, archive)
    assert exported.runs == ("R",) and exported.kind == "run_export"
    with (
        runs.open_run(root) as store,
        runs.open_run(archive) as packed,
    ):
        types = {r.record_type for _, r in store.records(store.attempts()[0])}
        assert FAILURE in types and RETRY in types
        assert trajectory_summary(packed.trajectory()) == reference(scenario)
        assert packed.trajectory() == store.trajectory()
        assert packed.attempts() == store.attempts()
        assert packed.lock().digest == store.lock().digest
        assert packed.tags == store.tags
    store_summary = runs.inspect(root)
    archive_summary = runs.inspect(archive)
    assert archive_summary.content_root == exported.content_root
    assert archive_summary.source_export_root is None
    for field in ("run_id", "lock_digest", "state", "end", "tags"):
        assert getattr(archive_summary, field) == getattr(store_summary, field)
    assert archive_summary.tags[0] == DEBUG_MODE_TAG
    # the recorded role text (S9 9.4.1 item 2).
    assert DEBUG_MODE_TAG == "developer debug mode — no containment"
    assert archive_summary.tags[1].startswith("includes")


def test_garbage_is_found_and_removed_in_a_store_of_fakes(tmp_path: Path) -> None:
    scenario = FAMILIES["graph"](2)
    root = tmp_path / "run"

    async def main() -> None:
        live = await live_run(root, scenario, make_pool(scenario))
        await live.drive()
        await live.finish()

    asyncio.run(main())
    assert runs.gc(root) == runs.GarbageReport(False, 0, 0)
    assert runs.gc(root, confirm=True) == runs.GarbageReport(False, 0, 0), (
        "nothing to delete: nothing was deleted"
    )
    with RunStore(root / STORE) as store:
        store.put_json({"unreferenced": True}, "application/json")
    found = runs.gc(root)
    assert (found.deleted, found.objects) == (False, 1) and found.bytes > 0
    deleted = runs.gc(root, confirm=True)
    assert (deleted.deleted, deleted.objects) == (True, 1)
    assert runs.gc(root).objects == 0
    with runs.open_run(root) as history:
        assert trajectory_summary(history.trajectory()) == reference(scenario)


def test_refused_carries_what_why_and_fix() -> None:
    refusal = Refusal("x", "a thing", "a reason", "a fix", RefusalClass.VALIDITY)
    refused = Refused(refusal)
    assert refused.refusal is refusal and refused.refusals == (refusal,)
    assert "stopped: a thing" in str(refused) and "fix: a fix" in str(refused)
    with pytest.raises(ValueError):
        Refused()


def test_a_hold_and_the_status_are_public_values(tmp_path: Path) -> None:
    scenario = FAMILIES["graph"](1)
    first = scenario.spec.instances[0].name
    pool = make_pool(scenario, faults=[Fault(first, "bad_result", call=3)])
    root = tmp_path / "run"

    async def main() -> runs.RunResult:
        live = await live_run(root, scenario, pool)
        before = live.status()
        assert isinstance(before.frontier, Position)
        assert all(isinstance(p, Position | None) for p in before.tau.values())
        hold = await live.drive()
        assert isinstance(hold, runs.Hold) and hold.kind == "failure"
        assert hold.instance == first and hold.failure and not hold.resumable
        assert isinstance(hold.reason, Refusal)
        status = live.status()
        assert status.holds == (hold,) and isinstance(status.attempt, str)
        with pytest.raises(dataclasses.FrozenInstanceError):
            hold.kind = "other"  # ty: ignore[invalid-assignment]
        return await live.finish()

    result = asyncio.run(main())
    # The same hold, read back from the attempt record and the summary.
    with runs.open_run(root) as history:
        (attempt,) = history.attempts()
        assert attempt.hold == result.hold
        assert isinstance(attempt.end, EndRecord)
    summary = runs.inspect(root)
    assert summary.holds == (result.hold,) and isinstance(summary.end, EndRecord)
    assert summary.end.condition == attempt.end.condition == "user_stop"


def test_a_result_is_frozen_and_holds_public_values(tmp_path: Path) -> None:
    scenario = FAMILIES["graph"](1)
    root = tmp_path / "run"

    async def main() -> runs.RunResult:
        live = await live_run(root, scenario, make_pool(scenario))
        await live.drive()
        return await live.finish()

    result = asyncio.run(main())
    assert isinstance(result.trajectory, Trajectory)
    assert isinstance(result.evidence, tuple)
    with pytest.raises(dataclasses.FrozenInstanceError):
        result.state = "failed"  # ty: ignore[invalid-assignment]
    batch = result.trajectory.batches[0]
    assert isinstance(batch, BatchRecord)
    assert isinstance(batch.position, Position)
    assert result.trajectory.to_json() == json.loads(result.trajectory_json())
    with runs.open_run(root) as history:
        assert history.trajectory() == result.trajectory
        assert history.end() == result.end and result.end is not None
        assert isinstance(history.end(), EndRecord)


def test_failures_and_logs_become_public_frozen_values() -> None:
    from awere.base.generated import host_protocol_1 as wire
    from awere.launch.interface import Collected
    from awere.localrun.run import LazyTrajectory
    from awere.localrun.run import RunResult as LocalResult
    from awere.lock.lock import Lock
    from awere.runs.running import _result_of
    from awere.schedule.records import Journal, Trajectory

    body = wire.FailureBody(
        call=wire.CallReference(execution="e1", kind="advance"),
        class_="host_lost",
        code="x",
        detail="d",
        finder="launcher",
        message="the host exited",
    )
    local = LocalResult(
        state="failed",
        lock=cast(Lock, None),
        notices=(),
        stored=LazyTrajectory.of(Trajectory.of(Journal(), None)),
        end=None,
        evidence=[],
        failures={"a": body},
        logs={"a": [Collected(3, "out", "err")]},
    )
    result = _result_of(local)
    failure = result.failures["a"]
    assert isinstance(failure, runs.Failure)
    assert (failure.failure_class, failure.finder) == ("host_lost", "launcher")
    assert (failure.message, failure.code, failure.detail) == (
        "the host exited",
        "x",
        "d",
    )
    assert (failure.call, failure.execution) == ("advance", "e1")
    assert result.logs == {"a": (runs.HostLog(3, "out", "err"),)}
    with pytest.raises(dataclasses.FrozenInstanceError):
        failure.message = "changed"  # ty: ignore[invalid-assignment]


def test_a_run_is_an_async_context_manager(tmp_path: Path) -> None:
    scenario = FAMILIES["graph"](1)

    async def completes() -> runs.RunResult:
        async with await live_run(
            tmp_path / "ok", scenario, make_pool(scenario)
        ) as live:
            assert await live.drive() is None
        assert live.end_state == "succeeded"
        return await live.finish()  # the result of leaving the block

    assert asyncio.run(completes()).state == "succeeded"
    assert runs.gc(tmp_path / "ok").deleted is False, "the store was released"

    async def fails() -> None:
        async with await live_run(
            tmp_path / "bad", scenario, make_pool(scenario)
        ) as live:
            live.pause()
            raise RuntimeError("the caller failed")

    with pytest.raises(RuntimeError, match="the caller failed"):
        asyncio.run(fails())
    assert runs.inspect(tmp_path / "bad").state == "stopped"
    assert runs.gc(tmp_path / "bad").deleted is False, "the store was released"


def test_stop_takes_now_as_a_keyword(tmp_path: Path) -> None:
    scenario = FAMILIES["graph"](1)

    async def main() -> None:
        live = await live_run(tmp_path / "run", scenario, make_pool(scenario))
        with pytest.raises(TypeError):
            live.stop(True)  # ty: ignore[too-many-positional-arguments]
        live.stop(now=True)
        await live.finish()

    asyncio.run(main())


def test_reading_failures_are_refusals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scenario = FAMILIES["graph"](1)
    root = tmp_path / "run"

    async def main() -> None:
        live = await live_run(root, scenario, make_pool(scenario))
        await live.drive()
        await live.finish()

    asyncio.run(main())
    from awere.attempt import history as _history
    from awere.attempt import trajectory_stream
    from awere.attempt.records import RecordError
    from awere.evidence import EvidenceError
    from awere.runs import sources as _sources

    def broken(error: Exception) -> Any:
        def raise_it(*args: object, **kwargs: object) -> Any:
            raise error

        return raise_it

    with runs.open_run(root) as history:
        for error in (
            RecordError("a record does not match the fold"),
            EvidenceError("the archive object is damaged"),
            KeyError("missing"),
        ):
            monkeypatch.setattr(_history, "run_trajectory", broken(error))
            monkeypatch.setattr(trajectory_stream, "stream_trajectory", broken(error))
            with pytest.raises(Refused) as raised:
                history.trajectory()
            refusal = raised.value.refusal
            assert refusal.code == "history_unreadable"
            assert refusal.refusal_class is RefusalClass.ENGINEERING
            assert refusal.stopped and refusal.why and refusal.fix
            with pytest.raises(Refused):
                history.end()
        monkeypatch.setattr(
            _sources.StoreSource, "get_json", broken(KeyError("object"))
        )
        with pytest.raises(Refused) as lock:
            history.lock()
        assert lock.value.refusal.code == "history_unreadable"


def test_restore_paths_refuse_the_same_damaged_checkpoint(tmp_path: Path) -> None:
    from awere.attempt.preparation import list_checkpoints
    from awere.experiment import operations
    from awere.experiment.directory import Experiment
    from tests.support.run_fixture import paged_run
    from tests.support.store_rows import replace_row

    experiment = Experiment.create(tmp_path / "study")
    run_id, directory = experiment.new_run_directory("working")
    fixture = paged_run(directory, run_id, checkpoints=1)
    with RunStore(fixture.store, read_only=True) as store:
        (listed,) = list_checkpoints(store)
        checkpoint = listed.published.checkpoint.name
        digest = listed.published.content_digest
    replace_row(fixture.store, digest, b"{}")

    with pytest.raises(Refused) as standalone:
        asyncio.run(
            runs.restore(directory, checkpoint=checkpoint, pool=experiment.pool)
        )
    with pytest.raises(Refused) as experiment_path:
        asyncio.run(operations.restore(experiment, run_id, checkpoint=checkpoint))
    assert standalone.value.refusal.code == "history_unreadable"
    assert standalone.value.refusals == experiment_path.value.refusals
