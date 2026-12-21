"""The stub dynamic instance's host program: `python -m awere.component_conformance.stub_instance_host
BOOTSTRAP` (see `stub_instance.py`).

It connects, restates the stub's declarations in `hello` and serves its calls with the
framework's own host end of the protocol: `initialize` sets no timer, `advance` sends
nothing, and the snapshot has no entry. It exits 0 after a clean close, 2 when it cannot
start, 3 when the framework refuses the hello and 1 when the connection fails. The suite
runs it in the `awere` process, as a task under the launcher `peer` (`peer.py`).
"""

from __future__ import annotations

import asyncio
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import TextIO

from awere.base.canonical import JsonValue, parse_json_bytes
from awere.base.generated import host_protocol_1 as wire
from awere.base.launch.bootstrap import Bootstrap, BootstrapError, parse_bootstrap
from awere.base.launch.declarations import declarations_from_manifest
from awere.base.lock.manifest import Manifest
from awere.base.protocol.errors import ProtocolError, ProtocolRefused
from awere.base.protocol.handshake import HostProfile
from awere.base.protocol.host import CallContext, HostConnection, HostHandler
from awere.base.protocol.objects import MemoryObjectBackend
from awere.base.protocol.snapshot import Entries
from awere.component_conformance.requester_host import connect
from awere.component_conformance.stub_instance import PORTS_FILE
from awere.component_conformance.stub_instance import manifest as stub_manifest
from awere.version import __version__


class StubInstance(HostHandler):
    """A dynamic instance that does nothing."""

    async def initialize(
        self, context: CallContext, body: wire.InitializeBody
    ) -> Sequence[wire.Timer]:
        return []

    async def restore(self, context: CallContext, body: wire.RestoreBody) -> str | None:
        return None

    async def advance(
        self, context: CallContext, body: wire.AdvanceBody
    ) -> wire.AdvancedBody:
        # With nothing to send the call ends at its bound, as a host that has nothing to do ends one: a stub
        # that ended at the batch time would be called again at once by an eager-advance
        # policy, for ever (S4 4.13); without a bound, at the batch time (S4 4.5).
        t_end = max([body.t] + [item.effective for item in body.inputs])
        if isinstance(body.bound, wire.BoundTime):
            t_end = max(t_end, body.bound.at)
        return wire.AdvancedBody(outputs=(), t_end=t_end)

    async def capture(self, context: CallContext) -> Entries:
        return {}


async def serve(
    bootstrap: Bootstrap,
    ports: list[JsonValue],
    streams: tuple[asyncio.StreamReader, asyncio.StreamWriter] | None = None,
    log: TextIO = sys.stderr,
) -> int:
    """Serve the stub's calls until it is closed. `ports` are its input ports; `streams`
    are the connection of an in-process peer (`peer.py`)."""
    document: JsonValue = stub_manifest(ports)
    manifest = Manifest.from_document(document)
    profile = HostProfile(
        instance=bootstrap.instance,
        implementation=wire.Implementation(
            name="awere-conformance-stub-instance", version=__version__
        ),
        declarations=declarations_from_manifest(manifest, bootstrap.timebase),
        versions=dict(manifest.protocol.versions),
        features=manifest.protocol.features,
        frame_limit=bootstrap.frame_limit,
    )
    objects = MemoryObjectBackend()
    reader, writer = streams or await connect(bootstrap)
    connection = HostConnection(reader, writer, profile, objects)
    try:
        await connection.handshake()
        await connection.serve(StubInstance())
    except ProtocolRefused as refused:
        print(
            f"stub instance: the framework refused the connection: {refused}",
            file=log,
        )
        return 3
    except ProtocolError as error:
        print(f"stub instance: {error}", file=log)
        return 1
    if connection.failure is not None:
        if connection.failure.class_ != "host_lost":
            print(f"stub instance: {connection.failure.message}", file=log)
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    arguments = sys.argv[1:] if argv is None else argv
    if len(arguments) != 1:
        print(
            "usage: python -m awere.component_conformance.stub_instance_host BOOTSTRAP",
            file=sys.stderr,
        )
        return 2
    try:
        data = (
            sys.stdin.buffer.read()
            if arguments[0] == "-"
            else Path(arguments[0]).read_bytes()
        )
        bootstrap = parse_bootstrap(data)
        ports = parse_json_bytes((Path(bootstrap.bundle) / PORTS_FILE).read_bytes())
        if not isinstance(ports, list):
            raise ValueError(f"{PORTS_FILE} is not a JSON list")
    except (BootstrapError, OSError, ValueError) as error:
        print(f"stub instance: {error}", file=sys.stderr)
        return 2
    return asyncio.run(serve(bootstrap, ports))


if __name__ == "__main__":
    raise SystemExit(main())
