"""The requester's host program: `python -m awere.component_conformance.requester_host
BOOTSTRAP` (see `_requester.py`).

It reads the bootstrap file (S5 5.2.2) and `requester.json` from the bundle root it
names, connects, restates the requester's declarations in `hello` and serves its calls
with the framework's own host end of the protocol (`awere.base.protocol.host`):

- `initialize` sets one timer per request, `r<index>`, at the request's time;
- `advance` sends each request whose timer is due on its port, with the request id
  `r<index>` and its objects (offered before the answer), and records each reply, by
  its `reply_to`, as answered;
- the snapshot is one JSON entry, the sorted indexes of the answered requests; the
  framework keeps the timers.

It exits 0 after a clean close, 2 when it cannot start, 3 when the framework refuses the
hello and 1 when the connection fails. The suite runs it in the `awere` process, as a task
under the launcher `peer` (`peer.py`), and `main` is the same program for a bootstrap file.
"""

from __future__ import annotations

import asyncio
import base64
import socket
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TextIO, cast

from awere.base.canonical import JsonValue, parse_json_bytes
from awere.base.duration import parse_duration, to_ticks
from awere.base.generated import host_protocol_1 as wire
from awere.base.launch.bootstrap import Bootstrap, BootstrapError, parse_bootstrap
from awere.base.launch.declarations import declarations_from_manifest
from awere.base.lock.manifest import Manifest
from awere.base.protocol.connection import open_socket_streams
from awere.base.protocol.errors import ProtocolError, ProtocolRefused
from awere.base.protocol.handshake import HostProfile
from awere.base.protocol.host import CallContext, HostConnection, HostHandler
from awere.base.protocol.objects import MemoryObjectBackend
from awere.base.protocol.snapshot import Entries
from awere.component_conformance.requester import DATA_FILE
from awere.version import __version__

STATE_ENTRY = "answered"
"""The snapshot entry: the sorted indexes of the requests that have been answered."""


def request_id(index: int) -> str:
    """The request id, and the timer id, of the request at `index`."""
    return f"r{index:06d}"


def _index(identifier: str | None) -> int | None:
    if identifier is None or not identifier.startswith("r"):
        return None
    digits = identifier[1:]
    return int(digits) if digits.isdigit() else None


class Requester(HostHandler):
    """Sends the requests at their times and counts the replies."""

    def __init__(
        self, requests: Sequence[Mapping[str, JsonValue]], objects: MemoryObjectBackend
    ) -> None:
        self.requests = list(requests)
        self.objects = objects
        self.answered: list[int] = []

    async def initialize(
        self, context: CallContext, body: wire.InitializeBody
    ) -> Sequence[wire.Timer]:
        self.answered = []
        return [
            wire.Timer(
                id=request_id(index),
                at=to_ticks(parse_duration(str(request["at"])), body.timebase).ticks,
            )
            for index, request in enumerate(self.requests)
        ]

    async def restore(self, context: CallContext, body: wire.RestoreBody) -> str | None:
        entry = body.snapshot.entries.get(STATE_ENTRY)
        value = entry.value if isinstance(entry, wire.SnapshotEntryJson) else None
        if not isinstance(value, list) or not all(
            type(item) is int and 0 <= item < len(self.requests) for item in value
        ):
            return "the snapshot is not one of the requester's"
        self.answered = list(cast(list[int], value))
        return None

    async def advance(
        self, context: CallContext, body: wire.AdvanceBody
    ) -> wire.AdvancedBody:
        outputs: list[wire.Output] = []
        for timer in body.timers_due:
            index = _index(timer.id)
            if index is None or index >= len(self.requests):
                continue
            request = self.requests[index]
            listed = request.get("objects")
            pointers: list[str] = []
            for entry in listed if isinstance(listed, list) else []:
                assert isinstance(entry, dict)
                self.objects.add(
                    base64.b64decode(str(entry["data"])), str(entry["media_type"])
                )
                pointers.append(str(entry["pointer"]))
            outputs.append(
                wire.Output(
                    port=str(request["port"]),
                    value=request["value"],
                    object_pointers=tuple(sorted(pointers)),
                    request_id=request_id(index),
                )
            )
        for item in body.inputs:
            index = _index(item.reply_to)
            if index is not None and index not in self.answered:
                self.answered.append(index)
        # The call ends at the batch time: the latest of the instance's time, its
        # inputs' and its timers' (S4 4.5); the outputs are stamped with it.
        t_end = max(
            [body.t]
            + [item.effective for item in body.inputs]
            + [timer.at for timer in body.timers_due]
        )
        return wire.AdvancedBody(outputs=tuple(outputs), t_end=t_end)

    async def capture(self, context: CallContext) -> Entries:
        return {STATE_ENTRY: wire.SnapshotEntryJson(value=sorted(self.answered))}


async def connect(
    bootstrap: Bootstrap,
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    connection = bootstrap.connection
    if connection.kind == "fd":
        assert connection.fd is not None
        return await open_socket_streams(socket.socket(fileno=connection.fd))
    assert connection.path is not None
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.connect(connection.path)
    return await open_socket_streams(sock)


async def serve(
    bootstrap: Bootstrap,
    document: Mapping[str, JsonValue],
    streams: tuple[asyncio.StreamReader, asyncio.StreamWriter] | None = None,
    log: TextIO = sys.stderr,
) -> int:
    """Serve the requester's calls until it is closed. `streams` are the connection of
    an in-process peer (`peer.py`); a host program connects as the bootstrap file says."""
    manifest = Manifest.from_document(document["manifest"])
    requests = cast(list[Mapping[str, JsonValue]], document["requests"])
    profile = HostProfile(
        instance=bootstrap.instance,
        implementation=wire.Implementation(
            name="awere-conformance-requester", version=__version__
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
        await connection.serve(Requester(requests, objects))
    except ProtocolRefused as refused:
        print(
            f"requester: the framework refused the connection: {refused}",
            file=log,
        )
        return 3
    except ProtocolError as error:
        print(f"requester: {error}", file=log)
        return 1
    if connection.failure is not None:
        if connection.failure.class_ != "host_lost":
            print(f"requester: {connection.failure.message}", file=log)
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    arguments = sys.argv[1:] if argv is None else argv
    if len(arguments) != 1:
        print(
            "usage: python -m awere.component_conformance.requester_host BOOTSTRAP",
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
        document = parse_json_bytes((Path(bootstrap.bundle) / DATA_FILE).read_bytes())
        if not isinstance(document, dict):
            raise ValueError(f"{DATA_FILE} is not a JSON object")
    except (BootstrapError, OSError, ValueError) as error:
        print(f"requester: {error}", file=sys.stderr)
        return 2
    return asyncio.run(serve(bootstrap, document))


if __name__ == "__main__":
    raise SystemExit(main())
