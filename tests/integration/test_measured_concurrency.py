"""Measured dispatch and end-of-run evidence through the controller and store."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from awere.attempt.fold import Fold
from awere.attempt.history import run_trajectory
from awere.attempt.hosts import Answer, MeasuredClock
from awere.attempt.preparation import restore_run
from awere.attempt.records import (
    CALL,
    COMMIT,
    DROPPED,
    PENDING_END,
    RUN_ENDED,
    Record,
    RecordError,
)
from awere.attempt.store import RunStore, stream_of
from awere.logical_time.position import Position
from awere.schedule.model import (
    CallRequest,
    ComponentDecl,
    Connection,
    DurationSource,
    End,
    Injection,
    Output,
    ScheduleSpec,
    TimerSet,
)
from tests.support.run_fakes import (
    FakeHost,
    FakePool,
    fake_lock,
    fake_planner,
    fake_policy,
)
from tests.support.run_runs import pool_for, start_scenario
from tests.support.schedule_harness import Component, Reaction, Sdk
from tests.unit.test_sched_properties import Scenario


def _reply(state: object, *_: object) -> tuple[object, Reaction]:
    return state, Reaction(outputs=(Output("reply", "answer"),))


class _FixedTime(FakePool):
    """The same wall delay on each live measured call, one tick rounded up."""

    async def _call(
        self, host: FakeHost, request: CallRequest, *, tag: str | None
    ) -> Answer:
        if request.measured and tag is None:
            await asyncio.sleep(0.2)
        return await super()._call(host, request, tag=tag)


def _busy_fraction(store: RunStore, attempt: str, agents: int) -> float:
    """Share of busy wall time with at least half the agents in flight."""
    flying: set[str] = set()
    previous = busy = overlapping = calls = 0
    for row in store.storage.journal.read(stream_of(attempt)):
        if row.record_type not in (CALL, COMMIT) or row.payload["instance"] == "World":
            continue
        now = row.created_at_unix_ns
        if flying:
            busy += now - previous
            if len(flying) * 2 >= agents:
                overlapping += now - previous
        execution = str(row.payload["execution"])
        if row.record_type == CALL:
            flying.add(execution)
            calls += 1
        else:
            assert row.payload["measured_duration"] == 1
            flying.remove(execution)
        previous = now
    assert calls == 3 * agents and not flying and busy > 0
    return overlapping / busy


@pytest.mark.parametrize("count", [4, 16])
def test_measured_agents_overlap_and_restore(tmp_path: Path, count: int) -> None:
    agents = [f"agent{i:02}" for i in range(count)]
    spec = ScheduleSpec(
        instances=(
            ComponentDecl("World", run_ending=True),
            *(ComponentDecl(n, duration=DurationSource.MEASURED) for n in agents),
        ),
        connections=tuple(
            c
            for n in agents
            for c in (
                Connection("World", "ask", n, "in"),
                Connection(n, "reply", "World", "in"),
            )
        ),
        checkpoints=(1,),
    )

    def world(state: Any, t: int, timers: Any, inputs: Any) -> tuple[int, Reaction]:
        if state:
            assert sorted(i.sender for i in inputs) == agents
        if state == 3:
            return state, Reaction(end=End("done"))
        return state + 1, Reaction(outputs=(Output("ask", state),))

    def make() -> dict[str, Component]:
        return {
            "World": Sdk(world, state=0, initial=[TimerSet("start", 0)]),
            **{name: Sdk(_reply) for name in agents},
        }

    snapshots = {"World", *agents}
    scenario = Scenario(spec, make, {}, {}, lambda *_: 1)

    async def main() -> None:
        controller = await start_scenario(
            tmp_path,
            scenario,
            _FixedTime(make, durations=scenario.measured_duration),
            workers=count,
            snapshot=snapshots,
        )
        with controller.store as store:
            assert await controller.run() == "succeeded"
            fraction = _busy_fraction(store, controller.attempt_id, count)
            assert fraction > 0.5, (count, fraction)
            assert controller.last_checkpoint is not None
            checkpoint = controller.last_checkpoint.checkpoint.name
            original = run_trajectory(store)
            assert original.end is not None and original.end.condition == "end"

        # Replay reads recorded durations. Fresh suffix calls have the same d by
        # construction, so their trajectory must match too.
        restored = await restore_run(
            tmp_path,
            checkpoint,
            fake_planner(
                controller.spec,
                fake_policy(spec, snapshot=snapshots),
                pool_for(scenario),
            ),
        )
        with restored.store as store:
            assert await restored.run() == "succeeded"
            assert run_trajectory(store).digest() == original.digest()

    asyncio.run(asyncio.wait_for(main(), 30))


def test_write_and_elapsed_time_wake_the_controller(tmp_path: Path) -> None:
    """A's answer cannot wake the controller. It waits for the World to start."""
    spec = ScheduleSpec(
        instances=(
            ComponentDecl("A", duration=DurationSource.MEASURED),
            ComponentDecl("World", run_ending=True),
        ),
        connections=(Connection("A", "reply", "World", "in"),),
    )

    def make() -> dict[str, Component]:
        return {
            "A": Sdk(_reply, initial=[TimerSet("go", 0)]),
            "World": Sdk(
                lambda *_: (None, Reaction(end=End("done"))),
                initial=[TimerSet("stop", 10)],
            ),
        }

    started = asyncio.Event()

    class Waiting(FakePool):
        clock: MeasuredClock | None = None

        def measuring(self, host: FakeHost) -> MeasuredClock | None:
            return self.clock if host.launch.instance == "A" else None

        def elapsed(self, host: FakeHost) -> int | None:
            clock = self.measuring(host)
            return None if clock is None else clock.ticks_at(time.monotonic_ns())

        async def _call(
            self, host: FakeHost, request: CallRequest, *, tag: str | None
        ) -> Answer:
            if request.measured:
                await asyncio.sleep(0)
                self.clock = MeasuredClock(time.monotonic_ns(), 1000)
                assert self.on_measured_write is not None
                self.on_measured_write()
                await started.wait()
                duration = self.clock.ticks_at(time.monotonic_ns()) + 1
                self.clock = None
                return Answer(host.component.advance(request), duration)
            started.set()
            return await super()._call(host, request, tag=tag)

    async def main() -> None:
        controller = await start_scenario(
            tmp_path,
            Scenario(spec, make, {}, {}),
            Waiting(make),
            workers=2,
            lock=replace(fake_lock(spec), timebase=1000),
        )
        with controller.store as store:
            assert await controller.run() == "succeeded"
            records = store.read(controller.attempt_id)
            calls: list[Any] = [r.payload for _, r in records if r.record_type == CALL]
            assert [c["instance"] for c in calls] == ["A", "World"]
            assert calls[1]["elapsed"]["A"] > 10  # strict at (10, 0)
            end = run_trajectory(store).end
            assert end is not None and end.position == Position(10, 1)

    asyncio.run(asyncio.wait_for(main(), 10))


def test_measured_replies_across_a_pending_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The World can end at its input despite its lookahead. A settles below
    # the frontier before the end is known. B and C commit after it is pending.
    spec = ScheduleSpec(
        instances=(
            ComponentDecl("World", run_ending=True, lookahead=20),
            *(
                ComponentDecl(
                    n, duration=DurationSource.MEASURED, lookahead=0 if n == "A" else 3
                )
                for n in "ABC"
            ),
        ),
        connections=tuple(Connection(n, "reply", "World", "in") for n in "ABC"),
        injections=(Injection(Position(1), "World", "in", "end"),),
    )
    initial = {n: [TimerSet("go", 1)] for n in "ABC"}

    def make() -> dict[str, Component]:
        return {
            "World": Sdk(lambda *_: (None, Reaction(end=End("done")))),
            **{n: Sdk(_reply, initial=initial[n]) for n in "ABC"},
        }

    settled, pending = asyncio.Event(), asyncio.Event()

    class Ordered(FakePool):
        async def _call(
            self, host: FakeHost, request: CallRequest, *, tag: str | None
        ) -> Answer:
            if request.component == "World":
                await settled.wait()
            elif request.component in ("B", "C"):
                await pending.wait()
            return await super()._call(host, request, tag=tag)

    async def main() -> None:
        controller = await start_scenario(
            tmp_path,
            Scenario(spec, make, {}, {}),
            Ordered(make, durations=lambda n, _: {"A": 2, "B": 3, "C": 4}[n]),
            workers=4,
        )
        with controller.store as store:
            append = store.append

            def observe(attempt: str, records: Sequence[Record]) -> int:
                sequence = append(attempt, records)
                for record in records:
                    if (
                        record.record_type == COMMIT
                        and record.payload["instance"] == "A"
                    ):
                        settled.set()
                    if record.record_type == PENDING_END:
                        pending.set()
                return sequence

            monkeypatch.setattr(store, "append", observe)
            assert await controller.run() == "succeeded"
            records = [r for _, r in store.read(controller.attempt_id)]
            assert [
                r.payload["reason"] for r in records if r.record_type == DROPPED
            ] == ["receiver_ended"] * 3
            end = run_trajectory(store).end
            assert end is not None and end.position == Position(1, 1)
            assert end.after_end == tuple(
                (n, Position(i, 1), 0) for i, n in enumerate("ABC", 3)
            )

            # A fold holding its own journal must check the same complete list.
            def replay(keys: list[object]) -> None:
                fold = Fold.fresh(spec, initial)
                for record in records:
                    if record.record_type == RUN_ENDED:
                        record = Record(
                            RUN_ENDED, {**record.payload, "after_end": keys}
                        )
                    fold.apply(record)

            keys = end.to_json()["after_end"]
            assert isinstance(keys, list)
            replay(keys)
            for index in range(3):
                incomplete = keys[:index] + keys[index + 1 :]
                with pytest.raises(RecordError, match="run.ended differs"):
                    replay(incomplete)

    asyncio.run(asyncio.wait_for(main(), 10))
