"""Helpers for host protocol 11 tests: a socket pair, a scripted component, builders."""

from __future__ import annotations

import asyncio
import socket
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from awere.base.generated import host_protocol_1 as wire
from awere.base.protocol.connection import open_socket_streams
from awere.base.protocol.handshake import FrameworkProfile, HostProfile
from awere.base.protocol.host import CallContext, HostConnection, HostHandler
from awere.base.protocol.objects import MemoryObjectBackend, ObjectBackend
from awere.base.protocol.snapshot import Entries
from awere.protocol.framework import (
    FrameworkConnection,
    FrameworkHooks,
    Handshake,
)

INSTANCE = "pilot"
TEST_TIMEOUT = 30.0


def declarations(**changes: Any) -> wire.Declarations:
    values: dict[str, Any] = {
        "ports": (
            wire.PortDeclaration(
                direction="in",
                name="obs",
                schema=wire.SchemaReference(id="obs", version="1.0"),
            ),
            wire.PortDeclaration(
                direction="out",
                name="act",
                schema=wire.SchemaReference(id="act", version="1.0"),
            ),
            wire.PortDeclaration(
                direction="out",
                name="ask",
                role="request",
                schema=wire.SchemaReference(id="ask", version="1.0"),
            ),
        ),
        "deterministic": True,
        "retry": "single_step",
        "snapshot": True,
    }
    values.update(changes)
    return wire.Declarations(**values)


def host_profile(**changes: Any) -> HostProfile:
    values: dict[str, Any] = {
        "instance": INSTANCE,
        "implementation": wire.Implementation(name="test-sdk", version="0"),
        "declarations": declarations(),
        "features": frozenset({"wake_on"}),
    }
    values.update(changes)
    return HostProfile(**values)


def advance_body(execution: str = "e1", **changes: Any) -> wire.AdvanceBody:
    values: dict[str, Any] = {
        "bound": wire.BoundNone(),
        "execution": execution,
        "t": 0,
    }
    values.update(changes)
    return wire.AdvanceBody(**values)


def initialize_body() -> wire.InitializeBody:
    return wire.InitializeBody(
        config={"seed": 1}, environment=wire.Environment(), t0=0, timebase=10**9
    )


def advanced_body(**changes: Any) -> wire.AdvancedBody:
    values: dict[str, Any] = {"t_end": 5}
    values.update(changes)
    return wire.AdvancedBody(**values)


class Scripted(HostHandler):
    """A fake component: each call runs a callable, with defaults that just answer."""

    def __init__(self, backend: MemoryObjectBackend | None = None) -> None:
        self.backend = backend or MemoryObjectBackend()
        self.credentials_seen: dict[str, str] | None = None
        self.calls: list[str] = []
        self.on_advance: (
            Callable[[CallContext, wire.AdvanceBody], Awaitable[wire.AdvancedBody]]
            | None
        ) = None
        self.on_capture: Callable[[CallContext], Awaitable[Entries]] | None = None
        self.on_restore: (
            Callable[[CallContext, wire.RestoreBody], Awaitable[str | None]] | None
        ) = None
        self.on_initialize: (
            Callable[
                [CallContext, wire.InitializeBody], Awaitable[Sequence[wire.Timer]]
            ]
            | None
        ) = None
        self.timers: Sequence[wire.Timer] = (wire.Timer(at=0, id="t0"),)

    async def credentials(self, needs: Mapping[str, str]) -> None:
        self.credentials_seen = dict(needs)
        self.calls.append("credentials")

    async def initialize(
        self, context: CallContext, body: wire.InitializeBody
    ) -> Sequence[wire.Timer]:
        self.calls.append("initialize")
        if self.on_initialize is not None:
            return await self.on_initialize(context, body)
        return self.timers

    async def restore(self, context: CallContext, body: wire.RestoreBody) -> str | None:
        self.calls.append("restore")
        if self.on_restore is not None:
            return await self.on_restore(context, body)
        return None

    async def advance(
        self, context: CallContext, body: wire.AdvanceBody
    ) -> wire.AdvancedBody:
        self.calls.append("advance")
        if self.on_advance is not None:
            return await self.on_advance(context, body)
        return advanced_body()

    async def capture(self, context: CallContext) -> Entries:
        self.calls.append("capture")
        if self.on_capture is not None:
            return await self.on_capture(context)
        return {"state": wire.SnapshotEntryJson(value={"n": 1})}

    async def close(self, context: CallContext, reason: str) -> None:
        self.calls.append(f"close:{reason}")


@dataclass
class Pair:
    framework: FrameworkConnection
    host: HostConnection
    handler: Scripted
    handshake: Handshake
    framework_backend: Any
    serving: asyncio.Task[None]
    sockets: tuple[socket.socket, socket.socket]

    async def stop(self) -> None:
        await self.framework.shutdown()
        await self.host._release(None, graceful=False)
        self.serving.cancel()
        await asyncio.gather(self.serving, return_exceptions=True)


async def connect(
    handler: Scripted | None = None,
    *,
    profile: FrameworkProfile | None = None,
    host: HostProfile | None = None,
    hooks: FrameworkHooks | None = None,
    framework_backend: ObjectBackend | None = None,
    host_backend: ObjectBackend | None = None,
    progress_seconds: float = 300.0,
    auto_offer: bool = True,
    max_object_size: int = 1 << 32,
) -> Pair:
    """Connect a framework end and a host end over a socket pair and handshake."""
    handler = handler or Scripted()
    framework_backend = framework_backend or MemoryObjectBackend()
    left, right = socket.socketpair()
    freader, fwriter = await open_socket_streams(left)
    hreader, hwriter = await open_socket_streams(right)
    framework = FrameworkConnection(
        freader,
        fwriter,
        profile or FrameworkProfile(expected_instance=INSTANCE),
        framework_backend,
        hooks=hooks,
        progress_seconds=progress_seconds,
        max_object_size=max_object_size,
    )
    host_end = HostConnection(
        hreader,
        hwriter,
        host or host_profile(),
        host_backend or handler.backend,
        auto_offer=auto_offer,
    )
    accepting = asyncio.ensure_future(framework.accept())
    await host_end.handshake()
    handshake = await accepting
    serving = asyncio.ensure_future(host_end.serve(handler))
    return Pair(
        framework,
        host_end,
        handler,
        handshake,
        framework_backend,
        serving,
        (left, right),
    )


async def start(pair: Pair, needs: Mapping[str, str] | None = None) -> None:
    """credentials and initialize, the usual beginning."""
    await pair.framework.send_credentials(needs or {})
    result = await pair.framework.initialize(initialize_body())
    assert not result.failed


# A hand-driven host, for sending what a conforming host never would. ----------------


class RawHost:
    """The host end of a socket, driven frame by frame by the test."""

    def __init__(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        from awere.base.protocol.codec import MessageCodec

        self.reader = reader
        self.writer = writer
        self.codec = MessageCodec("host")
        self.next_id = 1
        self.welcome: wire.WelcomeBody | None = None

    def write(self, data: bytes) -> None:
        self.writer.write(data)

    async def send_frame(self, kind: int, payload: bytes) -> None:
        from awere.base.protocol.framing import encode_frame

        self.writer.write(encode_frame(kind, payload))
        await self.writer.drain()

    async def send(
        self,
        kind: str,
        body: object,
        *,
        instance: str | None = None,
        re: int | None = None,
        id: int | None = None,
    ) -> int:
        """Send a message by the codec (so it is well formed unless the test says)."""
        from awere.base.protocol.connection import message_class
        from awere.base.protocol.framing import KIND_MESSAGE

        info = self.codec.info(kind)
        assert info is not None
        if instance is None:
            instance = (
                INSTANCE
                if info.scope == "instance" or (info.scope == "either" and re)
                else ""
            )
        identifier = self.next_id if id is None else id
        self.next_id = max(self.next_id, identifier) + 1
        message = message_class(kind)(
            id=identifier, instance=instance, re=re, body=body
        )
        await self.send_frame(KIND_MESSAGE, self.codec.encode(message))
        return identifier

    async def send_json(self, value: object) -> None:
        from awere.base.canonical import canonical_bytes
        from awere.base.protocol.framing import KIND_MESSAGE

        await self.send_frame(KIND_MESSAGE, canonical_bytes(value))

    async def send_chunk(self, digest: str, offset: int, data: bytes) -> None:
        from awere.base.protocol.framing import KIND_CHUNK

        payload = bytes.fromhex(digest[7:]) + offset.to_bytes(8, "big") + data
        await self.send_frame(KIND_CHUNK, payload)

    async def recv(self):  # type: ignore[no-untyped-def]
        """The next message, or None at the end of the stream. Chunks are returned
        as (digest, offset, data) tuples."""
        from awere.base.protocol.framing import KIND_CHUNK, read_frame

        limit = self.welcome.limits.frame_limit if self.welcome else 1 << 20
        frame = await read_frame(self.reader, limit=limit, chunks_allowed=True)
        if frame is None:
            return None
        if frame.kind == KIND_CHUNK:
            return (
                "sha256:" + frame.payload[:32].hex(),
                int.from_bytes(frame.payload[32:40], "big"),
                frame.payload[40:],
            )
        return self.codec.decode(frame.payload)

    async def recv_kind(self, *kinds: str):  # type: ignore[no-untyped-def]
        message = await self.recv()
        assert message is not None and message.kind in kinds, message
        return message

    async def hello(self, profile: HostProfile | None = None) -> int:
        return await self.send("hello", (profile or host_profile()).hello_body())

    async def handshake(self, profile: HostProfile | None = None) -> wire.WelcomeBody:
        hello_id = await self.hello(profile)
        message = await self.recv_kind("welcome")
        assert message.re == hello_id
        self.welcome = message.body
        self.codec.negotiated(message.body.version.minor, message.body.features)
        return message.body

    async def close(self) -> None:
        self.writer.close()
        try:
            await self.writer.wait_closed()
        except (ConnectionError, OSError):
            pass


async def raw_connect(
    *,
    profile: FrameworkProfile | None = None,
    hooks: FrameworkHooks | None = None,
    backend: MemoryObjectBackend | None = None,
    progress_seconds: float = 300.0,
    max_object_size: int = 1 << 32,
    handshake: bool = True,
    host: HostProfile | None = None,
) -> tuple[FrameworkConnection, RawHost, asyncio.Task[Handshake]]:
    """A framework end and a raw host over a socket pair. With handshake=True the
    raw host has said hello and received the welcome."""
    left, right = socket.socketpair()
    freader, fwriter = await open_socket_streams(left)
    hreader, hwriter = await open_socket_streams(right)
    framework = FrameworkConnection(
        freader,
        fwriter,
        profile or FrameworkProfile(expected_instance=INSTANCE),
        backend or MemoryObjectBackend(),
        hooks=hooks,
        progress_seconds=progress_seconds,
        max_object_size=max_object_size,
    )
    raw = RawHost(hreader, hwriter)
    accepting = asyncio.ensure_future(framework.accept())
    if handshake:
        await raw.handshake(host)
        await accepting
    return framework, raw, accepting


async def raw_start(framework: FrameworkConnection, raw: RawHost) -> None:
    """credentials, then initialize answered by the raw host."""
    await framework.send_credentials({})
    await raw.recv_kind("credentials")
    calling = asyncio.ensure_future(framework.initialize(initialize_body()))
    call = await raw.recv_kind("initialize")
    await raw.send("initialized", wire.InitializedBody(), re=call.id)
    assert not (await calling).failed
