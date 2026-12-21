"""The mediator in an attempt (S4 4.5.6, S7 7.7.1, S9 9.10, S10 10.3): an instance with
routes makes a request during each of its calls, journaled as an intent and a
settlement before the client gets the reply; the framework fences the mediator when the
call ends and computes the charge from the settled records, which `run.committed`
holds; a failed call's charge is void; a lost mediator settles the open intent as
`mediator_lost` before it holds the attempt, not resumably. The hosts are in-process;
the mediator's processes are real and confined.
"""

from __future__ import annotations

import asyncio
import math
import os
import signal
import socket
import threading
import time
from collections.abc import Iterator
from dataclasses import replace
from fractions import Fraction
from pathlib import Path
from typing import Any, cast

import pytest

from awere.attempt.hosts import Answer
from awere.attempt.records import CATCH_UP, COMMIT, HOLD, NETWORK
from awere.attempt.store import RunStore
from awere.base.duration import format_duration
from awere.localrun.network import route_table
from awere.lock.lock import Lock
from awere.network.attempt import NetworkAttempt
from awere.network.confine import MINIMUM_ABI, Role, landlock_abi
from awere.network.mediator import Mediator
from awere.schedule.model import CallRequest
from tests.support.run_fakes import FakeHost, FakePool, Fault, fake_lock
from tests.support.run_runs import durations_of, start_scenario
from tests.unit.test_sched_properties import FAMILIES, Scenario

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        landlock_abi() < MINIMUM_ABI, reason=f"needs Landlock ABI {MINIMUM_ABI}"
    ),
]
BASE = 18100
DURATION = Fraction(1, 2)


@pytest.fixture
def destination() -> Iterator[int]:
    yield from _destination(0.0)


@pytest.fixture
def slow_destination() -> Iterator[int]:
    yield from _destination(3.0)


def _destination(delay: float) -> Iterator[int]:
    server = socket.create_server(("127.0.0.1", 0))

    def serve() -> None:
        while True:
            try:
                client, _ = server.accept()
            except OSError:
                return
            data = b""
            while b"\r\n\r\n" not in data and (chunk := client.recv(65536)):
                data += chunk
            body = b"echo:" + data.split(b" ")[1]
            time.sleep(delay)
            client.sendall(
                b"HTTP/1.1 200 OK\r\ncontent-length: %d\r\n\r\n%s" % (len(body), body)
            )
            client.close()

    threading.Thread(target=serve, daemon=True).start()
    yield server.getsockname()[1]
    server.close()


class NetworkPool(FakePool):
    """In-process hosts whose instances with listeners request once per live call,
    on their base route, while the call's execution is open."""

    def __init__(
        self,
        *arguments: Any,
        kill: tuple[Role, int] | None = None,
        during: bool = False,
        **options: Any,
    ) -> None:
        super().__init__(*arguments, **options)
        self.ports: dict[str, int] = {}
        self.answers: list[bytes] = []
        self.kill = kill
        self.during = during
        """Kill once the request is in flight rather than before it."""
        self.mediator: Mediator | None = None

    async def _launch(self, launch: Any) -> FakeHost:
        host = await super()._launch(launch)
        if launch.listeners:
            made = {p: socket.create_server(("127.0.0.1", 0)) for p in launch.listeners}
            self.ports[launch.instance] = made[BASE].getsockname()[1]
            setattr(host, "listeners", made)  # noqa: B010 - FakeHost has none
        return host

    async def _call(
        self, host: FakeHost, request: CallRequest, *, tag: str | None
    ) -> Answer:
        name = host.launch.instance
        if tag is None and name in self.ports:
            count = self.live_calls.get(name, 0) + 1
            if self.kill is not None and count == self.kill[1] and self.mediator:
                pid = self.mediator.pids[self.kill[0]]
                if self.during:
                    threading.Timer(1.0, os.kill, (pid, signal.SIGKILL)).start()
                else:
                    os.kill(pid, signal.SIGKILL)
                    await asyncio.sleep(0.3)
            self.answers.append(await asyncio.to_thread(_request, self.ports[name]))
        return await super()._call(host, request, tag=tag)


def _request(port: int) -> bytes:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=20) as client:
            client.sendall(
                b"GET /inside HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n"
            )
            answer = b""
            while chunk := client.recv(65536):
                answer += chunk
        return answer
    except OSError as error:
        return repr(error).encode()


def _setup(
    destination: int, pool_class: type[NetworkPool] = NetworkPool, **pool_options: Any
) -> tuple[Scenario, NetworkPool, Mediator, str, Lock]:
    scenario = FAMILIES["graph"](0)
    routed = scenario.spec.instances[0].name
    spec = replace(
        scenario.spec,
        instances=tuple(
            replace(d, routes=d.name == routed) for d in scenario.spec.instances
        ),
    )
    scenario = replace(scenario, spec=spec)
    lock = fake_lock(
        spec,
        network={
            "routes": {
                "api.test": {
                    "scheme": "http",
                    "target": "real",
                    "base": {"port": BASE},
                    "duration_source": {
                        "kind": "declared",
                        "duration": format_duration(DURATION),
                    },
                }
            }
        },
    )
    table = route_table(lock, {}, {"api.test": ("127.0.0.1", destination)})
    assert table is not None
    pool = pool_class(
        scenario.make, scenario.groups, durations=durations_of(scenario), **pool_options
    )
    mediator = Mediator(table)
    pool.mediator = mediator
    return scenario, pool, mediator, routed, lock


def _committed(root: Path, name: str) -> list[dict[str, object]]:
    with RunStore(root, read_only=True) as store:
        attempt = store.attempts()[0][0]
        return [
            cast(dict[str, object], record.payload)
            for _, record in store.iterate(attempt)
            if record.record_type == COMMIT and record.payload.get("instance") == name  # type: ignore[union-attr]
        ]


def _records(root: Path) -> list[tuple[str, dict[str, object]]]:
    with RunStore(root, read_only=True) as store:
        attempt = store.attempts()[0][0]
        return [
            (record.record_type, cast(dict[str, object], record.payload))
            for _, record in store.iterate(attempt)
        ]


def test_each_call_with_a_request_is_charged_its_route_s_duration(
    tmp_path: Path, destination: int
) -> None:
    scenario, pool, mediator, routed, lock = _setup(destination)
    timebase = lock.timebase

    async def run() -> str:
        network = NetworkAttempt(mediator.table, timebase, mediator)
        controller = await start_scenario(
            tmp_path / "run", scenario, pool, lock=lock, network=network
        )
        state = await controller.run()
        controller.store.close()
        return state

    assert asyncio.run(run()) == "succeeded"
    assert pool.answers and all(
        answer.endswith(b"\r\n\r\necho:/inside") for answer in pool.answers
    )
    committed = _committed(tmp_path / "run", routed)
    expected = math.ceil(DURATION * timebase)
    assert len(committed) == len(pool.answers)
    assert all(item.get("charge") == expected for item in committed)
    others = [
        item
        for d in scenario.spec.instances
        if d.name != routed
        for item in _committed(tmp_path / "run", d.name)
    ]
    assert others and all(item["charge"] is None for item in others)
    network = [p for kind, p in _records(tmp_path / "run") if kind == NETWORK]
    assert [p["phase"] for p in network] == ["intent", "settled"] * len(pool.answers)
    settled = [p for p in network if p["phase"] == "settled"]
    assert all(p["outcome"] == "ok" and p["resolved"] is True for p in settled)
    assert all(p["route"] == "api.test" and p["source"] == routed for p in settled)
    response = cast(dict[str, Any], settled[0]["response"])
    assert response["status"] == 200 and response["body"]["size"] == len(
        b"echo:/inside"
    )
    assert len({cast(dict[str, Any], p["request"])["digest"] for p in network}) == 1
    assert mediator.lost is None and all(
        process.poll() is not None for process in mediator.processes.values()
    )


def test_a_lost_mediator_holds_the_attempt_and_the_hold_cannot_be_resumed(
    tmp_path: Path, destination: int
) -> None:
    scenario, pool, mediator, routed, lock = _setup(destination, kill=(Role.BROKER, 2))
    timebase = lock.timebase

    async def run() -> Any:
        network = NetworkAttempt(mediator.table, timebase, mediator)
        controller = await start_scenario(
            tmp_path / "run", scenario, pool, lock=lock, network=network
        )
        hold = await controller.run_until_held()
        controller.stop(now=True)
        await controller.run()
        controller.store.close()
        return hold

    hold = asyncio.run(run())
    assert hold is not None and hold.reason.code == "mediator_lost"
    assert hold.resumable is False and hold.instance == routed
    assert "broker" in hold.reason.why
    assert len(_committed(tmp_path / "run", routed)) == 1
    journal = _records(tmp_path / "run")
    network = [p for kind, p in journal if kind == NETWORK]
    assert [p["phase"] for p in network] == ["intent", "settled"]  # call 1 only
    assert all(process.poll() is not None for process in mediator.processes.values())


def test_a_mediator_lost_mid_request_settles_its_intent_before_the_hold(
    tmp_path: Path, slow_destination: int
) -> None:
    """S7 7.7.1 item 5: the parsing process is killed while a request is upstream; the
    framework journals `mediator_lost`, unresolved, for the open intent, then the hold."""
    scenario, pool, mediator, routed, lock = _setup(
        slow_destination, kill=(Role.PARSING, 1), during=True
    )
    timebase = lock.timebase

    async def run() -> Any:
        network = NetworkAttempt(mediator.table, timebase, mediator)
        controller = await start_scenario(
            tmp_path / "run", scenario, pool, lock=lock, network=network
        )
        hold = await controller.run_until_held()
        controller.stop(now=True)
        await controller.run()
        controller.store.close()
        return hold

    hold = asyncio.run(run())
    assert hold is not None and hold.reason.code == "mediator_lost"
    assert not pool.answers[0].startswith(b"HTTP/1.1 200")
    journal = _records(tmp_path / "run")
    network = [p for kind, p in journal if kind == NETWORK]
    assert [(p["phase"], p["outcome"], p["resolved"]) for p in network] == [
        ("intent", None, None),
        ("settled", "mediator_lost", False),
    ]
    assert network[0]["network"] == network[1]["network"]
    kinds = [kind for kind, _ in journal]
    lost_at = max(i for i, (kind, _) in enumerate(journal) if kind == NETWORK)
    assert kinds.index(HOLD) > lost_at  # the settlement before the hold
    assert not _committed(tmp_path / "run", routed)


class _LostAtRelaunch(NetworkPool):
    """Kills the parsing process when the instance with routes is launched again."""

    async def _launch(self, launch: Any) -> FakeHost:
        if launch.instance in self.ports and self.mediator is not None:
            os.kill(self.mediator.pids[Role.PARSING], signal.SIGKILL)
            await asyncio.sleep(0.3)
        return await super()._launch(launch)


def test_a_mediator_lost_during_a_catch_up_holds_the_attempt_not_resumably(
    tmp_path: Path, destination: int
) -> None:
    """S7 7.7.1 item 5, S10 10.3: the instance with routes fails and is retried; the
    mediator is lost before its catch-up begins. The catch-up fails, the open intents
    are settled, and the attempt holds with `mediator_lost`, which cannot be
    resumed."""
    first = FAMILIES["graph"](0).spec.instances[0].name  # the one `_setup` routes
    scenario, pool, mediator, routed, lock = _setup(
        destination, _LostAtRelaunch, faults=[Fault(first, "host_lost", call=2)]
    )
    timebase = lock.timebase

    async def run() -> Any:
        network = NetworkAttempt(mediator.table, timebase, mediator)
        controller = await start_scenario(
            tmp_path / "run", scenario, pool, lock=lock, network=network
        )
        hold = await controller.run_until_held()
        controller.stop(now=True)
        await controller.run()
        controller.store.close()
        return hold

    hold = asyncio.run(run())
    assert hold is not None and hold.reason.code == "mediator_lost"
    assert hold.resumable is False and hold.instance == routed
    journal = _records(tmp_path / "run")
    phases = [p["phase"] for kind, p in journal if kind == CATCH_UP]
    assert phases == ["started", "failed"]
    network = [p for kind, p in journal if kind == NETWORK]
    opened = {p["network"] for p in network if p["phase"] == "intent"}
    assert opened == {p["network"] for p in network if p["phase"] == "settled"}
