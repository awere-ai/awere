"""How the local pool ends a host and what it keeps of it.

The stubs stand for the launcher's handle and the framework's connection; the
real hosts are covered by `test_localrun` and the integration suites.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from awere.attempt.hosts import HostFailure, HostLog, RestoreRefused
from awere.launch.interface import Collected, LaunchStatus
from awere.localrun import hosts as pool_module
from awere.localrun.hosts import ProcessHost, ProcessHosts


class Handle:
    """A launch handle whose process exits when told to, or by itself."""

    def __init__(self, exit_status: int | None = None) -> None:
        self.exit_status = exit_status
        self._exited = asyncio.Event()
        if exit_status is not None:
            self._exited.set()

    def exit(self, status: int) -> None:
        self.exit_status = status
        self._exited.set()

    def status(self) -> LaunchStatus:
        if self.exit_status is None:
            return LaunchStatus("running")
        return LaunchStatus("exited", self.exit_status)

    async def wait_exit(self) -> int:
        await self._exited.wait()
        assert self.exit_status is not None
        return self.exit_status

    async def terminate(self) -> None:
        if self.exit_status is None:
            self.exit(-15)

    async def collect(self, redactor: object = None) -> Collected:
        del redactor
        return Collected(self.exit_status, "", "line one\nline two\n")


class Connection:
    def __init__(self, handle: Handle, *, exits_on_shutdown: int | None = None) -> None:
        self.handle = handle
        self.failure: object = None
        self.exits_on_shutdown = exits_on_shutdown

    async def shutdown(self) -> None:
        if self.exits_on_shutdown is not None:
            # The SDK host exits when the framework closes the connection.
            self.handle.exit(self.exits_on_shutdown)


def _pool_and_host(handle: Handle, connection: Connection) -> tuple[ProcessHosts, Any]:
    pool = ProcessHosts(
        cast(
            Any,
            SimpleNamespace(
                instances={}, dynamic_instances=(), network={}, credential_identities={}
            ),
        ),
        cast(Any, None),
        cast(Any, None),
        Path("unused"),
    )
    host = SimpleNamespace(
        gone=False,
        handle=handle,
        connection=connection,
        launch=SimpleNamespace(instance="a"),
        manifest=SimpleNamespace(output_directories=()),
        redactor=None,
    )
    return pool, cast(ProcessHost, host)


def _ended(handle: Handle, connection: Connection) -> HostLog | None:
    pool, host = _pool_and_host(handle, connection)

    async def go() -> None:
        await pool._end(host)

    asyncio.run(go())
    return pool.host_log("a")


def test_a_host_that_exits_because_the_framework_closed_it_has_no_exit_status() -> None:
    """The stored status of a framework-ended host does not depend on whether the
    process exited before the framework could handle its failure. The host log carries
    the exit status."""
    handle = Handle()
    log = _ended(handle, Connection(handle, exits_on_shutdown=1))
    assert log is not None and log.exit_status is None
    assert log.stderr_tail == ("line one", "line two")


def test_a_host_that_ended_before_the_framework_acted_keeps_its_exit_status() -> None:
    handle = Handle(exit_status=3)
    log = _ended(handle, Connection(handle))
    assert log is not None and log.exit_status == 3


def test_a_host_whose_connection_failed_is_given_time_to_exit_with_its_status(
    monkeypatch: Any,
) -> None:
    handle = Handle()
    connection = Connection(handle)
    connection.failure = object()
    monkeypatch.setattr(pool_module, "EXIT_GRACE_SECONDS", 5.0)
    pool, host = _pool_and_host(handle, connection)

    async def go() -> None:
        asyncio.get_running_loop().call_later(0.05, handle.exit, 1)
        await pool._end(host)

    asyncio.run(go())
    log = pool.host_log("a")
    assert log is not None and log.exit_status == 1


def _restoring_pool(unserved: set[str]) -> tuple[ProcessHosts, Any]:
    from awere.base.generated import host_protocol_1 as wire
    from awere.base.protocol.errors import ConnectionFailed

    class Restoring:
        def __init__(self) -> None:
            self.exchange = SimpleNamespace(unserved=unserved)

        def call_elapsed_ns(self) -> None:
            return None

        async def restore(self, body: object) -> object:
            del body
            raise ConnectionFailed(
                wire.FailureBody(
                    class_="component_error", finder="host", message="boom"
                )
            )

    pool = ProcessHosts(
        cast(
            Any,
            SimpleNamespace(
                timebase=10**9,
                instances={},
                dynamic_instances=(),
                network={},
                credential_identities={},
            ),
        ),
        cast(Any, None),
        cast(Any, None),
        Path("unused"),
    )
    host = SimpleNamespace(
        launch=SimpleNamespace(instance="a", limits={}, config={}),
        handle=SimpleNamespace(scratch=Path("scratch"), component_scratch="scratch"),
        connection=Restoring(),
    )
    return pool, host


def test_a_restore_that_failed_on_an_object_the_framework_could_not_serve_is_refused() -> (
    None
):
    """The failure is not recorded against the component."""
    pool, host = _restoring_pool({"sha256:" + "a" * 64, "sha256:" + "b" * 64})
    answer = asyncio.run(pool.restore(host, {}, 0))
    assert isinstance(answer, RestoreRefused) and answer.framework
    assert "2 object(s)" in answer.reason and "sha256:" + "a" * 64 in answer.reason
    assert pool.failures == {}
    assert host.connection.exchange.unserved == set()


def test_a_restore_failure_with_nothing_unserved_is_the_components_failure() -> None:
    pool, host = _restoring_pool(set())
    with pytest.raises(HostFailure) as raised:
        asyncio.run(pool.restore(host, {}, 0))
    assert raised.value.failure_class == "component_error"
    assert set(pool.failures) == {"a"}


def test_a_conformance_host_is_told_the_scratch_directory_the_component_sees() -> None:
    """At L2 the component's scratch is `/awere/work`, not the host path."""
    from awere.component_conformance.harness import ConformanceHosts, Variant

    pool = object.__new__(ConformanceHosts)
    pool.variant = Variant()
    host = SimpleNamespace(
        handle=SimpleNamespace(scratch=Path("/host/s"), component_scratch="/awere/work")
    )
    assert pool._environment(cast(Any, host)).scratch == "/awere/work"


def test_the_stored_stderr_keeps_the_hosts_lines_before_apptainers_notices() -> None:
    """Apptainer's `WARNING:` lines do not push out the host's error."""
    handle = Handle(exit_status=1)

    async def collect(redactor: object = None) -> Collected:
        del redactor
        notices = [f"WARNING: notice {n}" for n in range(30)]
        return Collected(1, "", "\n".join([*notices, "Traceback", "RealError: x\n"]))

    handle.collect = collect  # ty: ignore[invalid-assignment]
    log = _ended(handle, Connection(handle))
    assert log is not None and len(log.stderr_tail) == 20
    assert log.stderr_tail[-2:] == ("Traceback", "RealError: x")
    assert log.stderr_tail[0] == "WARNING: notice 12"
