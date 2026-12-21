"""Exercise run entry points against the stored journal headers and payloads."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import cast

import pytest

from awere.attempt.hosts import Answer
from awere.attempt.records import (
    ATTEMPT_STARTED,
    CATCH_UP,
    COMMIT,
    FAILURE,
    FRAMEWORK_EVENT,
    HOLD,
    NETWORK,
    REJECTED,
    RETRY,
    Record,
    record_type,
)
from awere.attempt.store import RunStore, stream_of
from awere.attempt.values import Hold
from awere.network.attempt import NetworkAttempt
from awere.network.confine import Role
from awere.network.mediator import Mediator
from awere.network.table import from_lock
from awere.network.wire import Value, record
from awere.schedule.model import (
    CallRequest,
    ComponentDecl,
    Result,
    ScheduleSpec,
    TimerSet,
)
from tests.support.run_fakes import FakeHost, Fault, fake_lock
from tests.support.run_runs import pool_for, scheduler_harness, start_scenario
from tests.support.schedule_harness import Raw
from tests.unit.test_run_restore import _derive, _restore, _run_with_checkpoint
from tests.unit.test_sched_properties import FAMILIES, Scenario

pytestmark = pytest.mark.usefixtures(scheduler_harness.__name__)


def _read_current_journal(root: Path, attempt: str) -> list[Record]:
    with RunStore(root, read_only=True) as store:
        rows = store.storage.journal.stored(
            stream_of(attempt),
            start_sequence=1,
            stop_sequence=store.last_sequence(attempt),
        )
        assert rows and rows[0].record_type == ATTEMPT_STARTED
        for row in rows:
            assert row.record_version == record_type(row.record_type).version, (
                attempt,
                row.sequence,
                row.record_type,
            )
        return [entry for _, entry in store.read(attempt)]


@pytest.mark.parametrize("start", ["fresh", "restored", "derived"])
def test_attempt_start_paths_write_only_current_records(
    tmp_path: Path, start: str
) -> None:
    scenario = FAMILIES["graph"](1)
    names = {decl.name for decl in scenario.spec.instances}
    root = tmp_path / "source"
    name = _run_with_checkpoint(
        root, scenario, snapshot=names, stop=start == "restored"
    )
    attempt = "R:attempt-1"
    if start == "restored":
        attempt = _restore(root, scenario, name, snapshot=names).attempt_id
    elif start == "derived":
        source, root = root, tmp_path / "derived"
        attempt = _derive(source, root, scenario, name, (), snapshot=names).attempt_id

    records = _read_current_journal(root, attempt)
    header = cast(dict[str, object], records[0].payload["start"])
    assert header["kind"] == start
    assert {COMMIT, FRAMEWORK_EVENT} <= {entry.record_type for entry in records}


@pytest.mark.parametrize(
    ("fault", "expected"),
    [
        pytest.param(
            Fault("unused", "launch_failure", operation="launch"), HOLD, id="held-start"
        ),
        pytest.param(
            Fault("unused", "host_lost", call=4), CATCH_UP, id="retry-and-catch-up"
        ),
        pytest.param(
            Fault("unused", "bad_result", call=3), REJECTED, id="host-failure"
        ),
    ],
)
def test_attempt_recovery_paths_write_only_current_records(
    tmp_path: Path, fault: Fault, expected: str
) -> None:
    scenario = FAMILIES["graph"](1)
    pool = pool_for(
        scenario, faults=[replace(fault, instance=scenario.spec.instances[0].name)]
    )

    async def drive() -> None:
        controller = await start_scenario(tmp_path, scenario, pool)
        try:
            held = await controller.run_until_held()
            if expected == HOLD:
                assert isinstance(held, Hold) and held.kind == "start"
                await controller.resume()
            elif expected == REJECTED:
                assert isinstance(held, Hold)
                controller.stop()
            else:
                assert held is None
            state = await controller.run()
            assert state == ("stopped" if expected == REJECTED else "succeeded")
        finally:
            controller.store.close()

    asyncio.run(drive())
    records = _read_current_journal(tmp_path, "R:attempt-1")
    assert {expected, FAILURE} <= {entry.record_type for entry in records}
    if expected == CATCH_UP:
        assert any(entry.record_type == RETRY for entry in records)
        assert any(
            entry.record_type == CATCH_UP and entry.payload["phase"] == "finished"
            for entry in records
        )


class _NetworkPeer:
    ca = ""
    upstream_trust = None

    def start(self) -> None:
        pass

    def shutdown(self) -> None:
        pass

    def end(self, execution: str, cause: str) -> None:
        pass

    def begin(self, source: str, execution: str, lookup: bool = False) -> None:
        pass


def test_network_settlements_write_only_current_records(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def inline[ResultT](
        function: Callable[..., ResultT], *args: object, **kwargs: object
    ) -> ResultT:
        return function(*args, **kwargs)

    # The in-process mediator needs no worker thread or socketpair wakeup.
    monkeypatch.setattr(asyncio, "to_thread", inline)
    scenario = Scenario(
        ScheduleSpec(instances=(ComponentDecl("a", routes=True),), end_time=10),
        lambda: {"a": Raw([Result(t_end=1)], [TimerSet("start", 1)])},
        {},
        {},
    )
    lock = fake_lock(
        scenario.spec,
        network={
            "routes": {
                "api.test": {
                    "scheme": "http",
                    "target": "real",
                    "duration_source": {"kind": "declared", "duration": "1"},
                }
            }
        },
    )
    network = NetworkAttempt(
        from_lock(lock.network, {"a": ["api.test"]}), 1, cast(Mediator, _NetworkPeer())
    )
    pool = pool_for(scenario)
    call = pool.call

    async def call_with_network(
        host: FakeHost, request: CallRequest, *, tag: str | None
    ) -> Answer:
        for number, status in enumerate((429, 200), 1):
            common: dict[str, Value] = {
                "network": number,
                "source": host.launch.instance,
                "execution": request.execution,
                "route": 1,
                "scheme": "http",
                "host": "api.test",
                "port": 80,
                "method": "GET",
                "target": "/",
                "start": number * 10,
            }
            await network._journal(Role.PARSING, record(phase="intent", **common))
            await network._journal(
                Role.PARSING,
                record(
                    phase="settled",
                    status=status,
                    end=number * 10 + 1,
                    outcome="ok",
                    resolved=1,
                    **common,
                ),
            )
        return await call(host, request, tag=tag)

    monkeypatch.setattr(pool, "call", call_with_network)

    async def drive() -> None:
        controller = await start_scenario(
            tmp_path, scenario, pool, lock=lock, network=network
        )
        try:
            held = await controller.run_until_held()
            assert held is None, held
            assert await controller.run() == "succeeded"
        finally:
            controller.store.close()

    asyncio.run(drive())
    written = _read_current_journal(tmp_path, "R:attempt-1")
    settlements = [
        entry.payload
        for entry in written
        if entry.record_type == NETWORK and entry.payload["phase"] == "settled"
    ]
    assert [entry["recording_entry"] for entry in settlements] == [None, None]
    assert settlements[0]["charge"] is None
    assert settlements[1]["charge"] == {"duration": "1"}
    assert [
        entry.payload["charge"] for entry in written if entry.record_type == COMMIT
    ] == [1]
