"""The internal launcher `peer`: the requester and the stub instance of a
check as tasks of the `awere` process.

Both are ordinary packages with ordinary manifests, and both use the framework's own
host end of the protocol, which is asynchronous. A launch makes a socket pair, gives one
end to the framework as for any host, and runs the host program's
`serve` on the other end as a task: the peer stays outside, like the framework, whatever
the level of the subject. A run spec cannot name the launcher (`launcher_internal`,
planning), and this one serves only a package whose `host` file is `PEER_HOST`, written
by this suite.

`peers()` is what the suite hands to `LocalProcessLauncher(..., peers=...)`.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import socket
from dataclasses import dataclass, field
from pathlib import Path

from awere.base.canonical import parse_json_bytes
from awere.base.launch.bootstrap import Bootstrap, Connection
from awere.base.protocol.connection import open_socket_streams
from awere.base.protocol.redaction import Redactor
from awere.base.refusal import Refusal, RefusalClass
from awere.component_conformance.requester import (
    DATA_FILE,
    HOST_PROGRAM,
    PEER_HOST,
)
from awere.component_conformance.requester import (
    ENTRY as REQUESTER_ENTRY,
)
from awere.component_conformance.requester_host import serve as serve_requester
from awere.component_conformance.stub_instance import (
    ENTRY as STUB_ENTRY,
)
from awere.component_conformance.stub_instance import (
    PORTS_FILE,
)
from awere.component_conformance.stub_instance_host import serve as serve_stub
from awere.launch.interface import (
    Collected,
    LaunchFailure,
    LaunchSpec,
    LaunchStatus,
    LocalLaunch,
    Place,
)

SERVED = (REQUESTER_ENTRY, STUB_ENTRY)
"""The entries a peer serves: nothing else is a stand-in of the suite."""
STOPPED = -15
"""The exit status of a peer that the framework ended, as a host that got `SIGTERM`."""


def _unsupported(why: str, fix: str) -> LaunchFailure:
    return LaunchFailure(
        Refusal(
            "launcher_unsupported",
            "launcher 'peer'",
            why,
            fix,
            RefusalClass.ENGINEERING,
        ),
        retryable=False,
    )


@dataclass
class PeerHandle:
    """One peer: a task whose exit status is `serve`'s, and the framework's end."""

    instance: str
    connection: socket.socket
    scratch: Path
    log: io.StringIO
    task: asyncio.Task[int] | None = None
    exited: asyncio.Future[int] = field(
        default_factory=lambda: asyncio.get_running_loop().create_future()
    )
    component_scratch: str = ""
    """A peer has no working directory."""

    def place(self, declared: str) -> Place:
        """A peer declares no snapshot directory, so nothing asks."""
        raise AssertionError(f"a peer keeps no snapshot directory ({declared})")

    def _finish(self, task: asyncio.Task[int]) -> None:
        if self.exited.done():
            return
        if task.cancelled():
            self.exited.set_result(STOPPED)
        elif (error := task.exception()) is not None:
            print(f"{self.instance}: {error!r}", file=self.log)
            self.exited.set_result(1)
        else:
            self.exited.set_result(task.result())

    def status(self) -> LaunchStatus:
        if self.exited.done():
            return LaunchStatus("exited", self.exited.result())
        return LaunchStatus("running")

    async def wait_exit(self) -> int:
        # A waiter that is cancelled (the launch watchdog) must not end the peer.
        return await asyncio.shield(self.exited)

    async def terminate(self) -> None:
        """End the peer. Idempotent."""
        task = self.task
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        with contextlib.suppress(OSError):
            self.connection.close()

    async def collect(self, redactor: Redactor | None = None) -> Collected:
        if not self.exited.done():
            raise RuntimeError("collect after the host exited or was terminated")
        redactor = redactor or Redactor()
        return Collected(self.exited.result(), "", redactor.text(self.log.getvalue()))


class PeerLauncher:
    """Starts a requester or a stub instance as a task."""

    async def start(self, spec: LaunchSpec, bootstrap: Bootstrap) -> LocalLaunch:
        bundle = spec.bundle_path
        if bundle is None:
            raise _unsupported(
                "no code directory was given for the package of the lock",
                "resolve the component to a package and unpack its bundle",
            )
        if bootstrap.entry not in SERVED or spec.host != (HOST_PROGRAM,):
            raise _unsupported(
                f"the entry {bootstrap.entry!r} is not a stand-in of the conformance"
                " suite",
                "name the launcher kind 'local' in the launch spec",
            )
        try:
            written = (bundle / HOST_PROGRAM).read_bytes()
        except OSError:
            written = b""
        if written != PEER_HOST:
            raise _unsupported(
                "the package is not one that the conformance suite wrote",
                "name the launcher kind 'local' in the launch spec",
            )
        try:
            if bootstrap.entry == REQUESTER_ENTRY:
                data = parse_json_bytes((bundle / DATA_FILE).read_bytes())
            else:
                data = parse_json_bytes((bundle / PORTS_FILE).read_bytes())
        except (OSError, ValueError) as error:
            raise _unsupported(
                f"the data of the stand-in cannot be read: {error}",
                "pack the stand-in again",
            ) from None
        if not isinstance(data, dict if bootstrap.entry == REQUESTER_ENTRY else list):
            raise _unsupported(
                "the data of the stand-in is not what its host reads",
                "pack the stand-in again",
            )
        framework_end, host_end = socket.socketpair()
        handle = PeerHandle(bootstrap.instance, framework_end, bundle, io.StringIO())
        full = Bootstrap(
            bootstrap.major,
            bootstrap.minor_min,
            bootstrap.minor_max,
            Connection("fd", fd=host_end.fileno()),
            bootstrap.frame_limit,
            bootstrap.instance,
            bootstrap.entry,
            bootstrap.timebase,
            str(bundle),
        )
        handle.task = asyncio.ensure_future(_serve(full, data, host_end, handle.log))
        handle.task.add_done_callback(handle._finish)
        return handle


async def _serve(
    bootstrap: Bootstrap, data: object, sock: socket.socket, log: io.StringIO
) -> int:
    try:
        streams = await open_socket_streams(sock)
        try:
            if bootstrap.entry == REQUESTER_ENTRY:
                assert isinstance(data, dict)
                return await serve_requester(bootstrap, data, streams, log)
            assert isinstance(data, list)
            return await serve_stub(bootstrap, data, streams, log)
        finally:
            streams[1].close()
    finally:
        sock.close()


def peers() -> PeerLauncher:
    """The launcher for `LocalProcessLauncher(..., peers=...)`."""
    return PeerLauncher()
