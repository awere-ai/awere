"""The framework end of one connection to a host under test (spec S5).

`Peer` starts the host program as S5 5.2.2 says (one argument, the bootstrap file), holds
the framework's end of the connection and speaks frames and messages. It checks every
message that the host sends with the reference codec (framing, envelope, schema, scope,
`re` policy, direction, features), so a host that breaks the wire rules fails here. What
the suite sends is built by the tests; the peer sends exactly the bytes it is given.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import shutil
import signal
import socket
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from awere.base.canonical import JsonValue, canonical_bytes
from awere.base.digest import sha256_text
from awere.base.generated import host_protocol_1 as wire
from awere.base.launch.bootstrap import Bootstrap, Connection, write_bootstrap
from awere.base.protocol.codec import MessageCodec
from awere.base.protocol.connection import open_socket_streams
from awere.base.protocol.constants import MAJOR, SUPPORTED_MINOR_MAX
from awere.base.protocol.errors import FramingError, MessageError
from awere.base.protocol.framing import (
    KIND_CHUNK,
    KIND_MESSAGE,
    Frame,
    encode_frame,
    read_frame,
)

PROBE_DIRECTORY = Path(__file__).resolve().parent / "probe"
"""The probe's manifest (`spec/conformance/probe.md`): the declarations that a host
serving the probe restates in `hello`. Each host implementation brings the probe's
code in its own bundle."""
PROBE_ENTRY = "awere_probe:Probe"


@dataclass
class Timing:
    """How long the suite waits (seconds). Slow hosts raise it, tests lower it."""

    receive: float = 20.0
    """For a message that must come."""
    call: float = 30.0
    """For the answer to a call, which includes the component's work."""
    quiet: float = 0.4
    """Silence that counts as 'nothing happens'."""
    exit_grace: float = 10.0
    """For a host to exit after its connection ended (S5 5.13)."""


TIMING = Timing()

KINDS_SEEN: set[str] = set()
"""Every message kind sent or received since the last reset (for the report)."""
PRE_WELCOME_LIMIT = 1 << 20

type Value = dict[str, Any]


def build(type_name: str, value: JsonValue) -> Any:
    """A generated binding of the schema type `type_name` from a wire value."""
    return wire.BINDING.build(type_name, value)


class Fail(Exception):
    """A case failed: the host broke a rule of the standard."""


class Skip(Exception):
    """A case does not apply to this host (an optional feature it does not offer)."""


class HostMisbehaved(Fail):
    """The host sent something that breaks the wire rules."""


@dataclass(frozen=True)
class HostSetup:
    """How to start the host under test.

    `command` is the host program; the suite appends the path of the bootstrap file as
    its one argument (or `-`, with `stdin_bootstrap`, and writes the file to its
    standard input). `bundle` is the directory that holds the host implementation's
    probe component (its code); the host finds it as the bootstrap file's `bundle` and
    as `AWERE_PROBE_BUNDLE`. `entry` goes into the bootstrap file. There is no default
    host. The suite passes the caller's `PATH`. Use `environment`
    (`--environment NAME=VALUE`) to supply explicit variables or override `PATH`.
    """

    command: tuple[str, ...]
    bundle: Path
    entry: str = PROBE_ENTRY
    environment: Mapping[str, str] = field(default_factory=dict)
    connection: str = "fd"
    """`fd` (an inherited socket) or `unix` (a socket path)."""
    stdin_bootstrap: bool = False


def reference(data: bytes, media_type: str = "application/octet-stream") -> Value:
    """The `ref` of an object."""
    return {"digest": sha256_text(data), "media_type": media_type, "size": len(data)}


def chunk_payload(data: bytes, offset: int, digest: str) -> bytes:
    """The bytes of an object chunk frame after its kind byte (S5 5.10.3)."""
    return (
        bytes.fromhex(digest.removeprefix("sha256:")) + offset.to_bytes(8, "big") + data
    )


@dataclass
class Received:
    """One frame from the host, decoded: a validated message, a chunk, or the end."""

    kind: str
    """A message kind, ``chunk`` or ``eof``."""
    message: Value | None = None
    digest: str | None = None
    offset: int = 0
    data: bytes = b""

    @property
    def body(self) -> Value:
        assert self.message is not None
        return self.message["body"]

    @property
    def re(self) -> int | None:
        assert self.message is not None
        return self.message.get("re")


EOF = Received("eof")


class Peer:
    """A started host and the framework's end of its connection."""

    def __init__(
        self,
        setup: HostSetup,
        process: asyncio.subprocess.Process,
        directory: Path,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        instance: str,
        timebase: int,
    ) -> None:
        self.setup = setup
        self.process = process
        self.directory = directory
        self.reader = reader
        self.writer = writer
        self.instance = instance
        self.timebase = timebase
        self.codec = MessageCodec("framework")
        self.welcomed = False
        self.limit = PRE_WELCOME_LIMIT
        """The largest frame that may be sent and received (S5 5.3)."""
        self.sent_ids = 0
        self.sent_kinds: dict[int, str] = {}
        self.chunk_size = 1 << 20
        self._eof = False
        self.log: list[str] = []

    # Start and end -----------------------------------------------------------------

    @classmethod
    async def start(
        cls,
        setup: HostSetup,
        *,
        instance: str = "probe-1",
        timebase: int = 10**9,
        frame_limit: int = 16 << 20,
    ) -> Peer:
        directory = Path(tempfile.mkdtemp(prefix="awere-protocol-"))
        scratch = directory / "scratch"
        bootstrap_path = directory / "bootstrap.json"
        sock: socket.socket | None = None
        host_end: socket.socket | None = None
        server: asyncio.AbstractServer | None = None
        writer: asyncio.StreamWriter | None = None
        starting: asyncio.Task[asyncio.subprocess.Process] | None = None
        connected: asyncio.Future[tuple[asyncio.StreamReader, asyncio.StreamWriter]]
        connected = asyncio.get_running_loop().create_future()
        pass_fds: tuple[int, ...] = ()
        try:
            os.chmod(directory, 0o700)
            scratch.mkdir()
            environment = _environment(setup, scratch)
            if setup.connection == "unix":
                path = directory / "host.sock"

                def accept(
                    reader: asyncio.StreamReader, writer: asyncio.StreamWriter
                ) -> None:
                    if not connected.done():
                        connected.set_result((reader, writer))
                    else:
                        writer.transport.abort()

                server = await asyncio.start_unix_server(accept, str(path))
                connection = Connection("unix", path=str(path))
            else:
                sock, host_end = socket.socketpair()
                host_end.set_inheritable(True)
                connection = Connection("fd", fd=host_end.fileno())
                pass_fds = (host_end.fileno(),)
            bootstrap = Bootstrap(
                MAJOR,
                0,
                SUPPORTED_MINOR_MAX,
                connection,
                frame_limit,
                instance,
                setup.entry,
                timebase,
                str(setup.bundle.resolve()),
            )
            if setup.stdin_bootstrap:
                data = canonical_bytes(bootstrap.to_document())
                argument = "-"
            else:
                write_bootstrap(bootstrap_path, bootstrap)
                data = b""
                argument = str(bootstrap_path)

            async def launch() -> asyncio.subprocess.Process:
                with (
                    (directory / "stdout.log").open("wb") as stdout,
                    (directory / "stderr.log").open("wb") as stderr,
                ):
                    return await asyncio.create_subprocess_exec(
                        *setup.command,
                        argument,
                        stdin=asyncio.subprocess.PIPE
                        if setup.stdin_bootstrap
                        else asyncio.subprocess.DEVNULL,
                        stdout=stdout,
                        stderr=stderr,
                        cwd=scratch,
                        env=environment,
                        pass_fds=pass_fds,
                        start_new_session=True,
                    )

            # Cancellation can land after the child is created and before asyncio
            # returns its process handle. Keep the spawn task until it hands it over.
            starting = asyncio.create_task(launch())
            process = await asyncio.shield(starting)
            if host_end is not None:
                host_end.close()
                host_end = None
            if setup.stdin_bootstrap:
                assert process.stdin is not None
                process.stdin.write(data)
                await process.stdin.drain()
                process.stdin.close()
            if setup.connection == "unix":
                reader, writer = await asyncio.wait_for(connected, TIMING.receive)
            else:
                assert sock is not None
                reader, writer = await open_socket_streams(sock)
                sock = None  # the stream owns the socket
            return cls(setup, process, directory, reader, writer, instance, timebase)
        except BaseException:
            if server is not None:
                server.close()
                server = None
            if writer is None and connected.done() and not connected.cancelled():
                _, writer = connected.result()
            connected.cancel()
            if writer is not None:
                writer.transport.abort()
            if sock is not None:
                sock.close()

            async def discard_start() -> None:
                try:
                    if starting is not None:
                        with contextlib.suppress(Exception):
                            process = await starting
                            with contextlib.suppress(
                                ProcessLookupError, PermissionError
                            ):
                                os.killpg(process.pid, signal.SIGKILL)
                            await process.wait()
                finally:
                    if host_end is not None:
                        host_end.close()
                    shutil.rmtree(directory, ignore_errors=True)

            await asyncio.shield(discard_start())
            raise
        finally:
            if server is not None:
                server.close()

    async def close(self) -> None:
        """End the connection and the host; wipe the directory."""
        with contextlib.suppress(Exception):
            self.writer.transport.abort()
        if self.process.returncode is None:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(self.process.pid, 15)
            try:
                await asyncio.wait_for(self.process.wait(), 3)
            except TimeoutError:
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.killpg(self.process.pid, 9)
                await self.process.wait()
        else:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(self.process.pid, 9)
        shutil.rmtree(self.directory, ignore_errors=True)

    def stderr_tail(self, limit: int = 600) -> str:
        try:
            text = (self.directory / "stderr.log").read_text("utf-8", "replace")
        except OSError:
            return ""
        return text[-limit:].strip()

    async def exit_status(self, timeout: float | None = None) -> int | None:
        """The host's exit status, or None if it has not exited within `timeout`."""
        try:
            return await asyncio.wait_for(
                self.process.wait(), TIMING.exit_grace if timeout is None else timeout
            )
        except TimeoutError:
            return None

    # Sending -----------------------------------------------------------------------

    def envelope(
        self,
        kind: str,
        body: Mapping[str, Any],
        *,
        instance: str | None = None,
        re: int | None = None,
        identifier: int | None = None,
    ) -> Value:
        info = self.codec.info(kind)
        if instance is None:
            if info is not None and (
                info.scope == "instance" or (info.scope == "either" and re is not None)
            ):
                instance = self.instance
            else:
                instance = ""
        if identifier is None:
            identifier = self.sent_ids + 1
        message: Value = {
            "id": identifier,
            "instance": instance,
            "kind": kind,
            "body": dict(body),
        }
        if re is not None:
            message["re"] = re
        return message

    async def send(
        self,
        kind: str,
        body: Mapping[str, Any] | None = None,
        *,
        instance: str | None = None,
        re: int | None = None,
        identifier: int | None = None,
    ) -> int:
        """Send one message in canonical encoding; returns its id."""
        message = self.envelope(
            kind, body or {}, instance=instance, re=re, identifier=identifier
        )
        await self.send_raw(encode_frame(KIND_MESSAGE, canonical_bytes(message)))
        self.sent_ids = max(self.sent_ids, message["id"])
        self.sent_kinds[message["id"]] = kind
        KINDS_SEEN.add(kind)
        self.log.append(f"-> {kind} #{message['id']}")
        return message["id"]

    async def send_raw(self, data: bytes) -> None:
        """Send bytes exactly as given (frames, or garbage)."""
        try:
            self.writer.write(data)
            await self.writer.drain()
        except (ConnectionError, OSError):
            pass  # the host closed: the next receive says so

    async def send_chunk(self, data: bytes, offset: int, digest: str) -> None:
        await self.send_raw(
            encode_frame(KIND_CHUNK, chunk_payload(data, offset, digest))
        )

    async def serve_object(self, data: bytes, digest: str | None = None) -> None:
        """Send an object as contiguous chunks of at most the negotiated size (5.10.3)."""
        digest = digest or sha256_text(data)
        size = max(1, min(self.chunk_size, self.limit - 41))
        for offset in range(0, len(data), size):
            await self.send_chunk(data[offset : offset + size], offset, digest)

    # Receiving ---------------------------------------------------------------------

    async def receive(self, timeout: float | None = None) -> Received:
        """The next frame from the host, checked: a message, a chunk, or EOF.

        Raises `HostMisbehaved` for a frame or message that breaks the wire rules and
        `Fail` when nothing arrives within `timeout`.
        """
        if self._eof:
            return EOF
        timeout = TIMING.receive if timeout is None else timeout
        try:
            frame = await asyncio.wait_for(
                read_frame(self.reader, limit=self.limit, chunks_allowed=self.welcomed),
                timeout,
            )
        except TimeoutError:
            raise Fail(
                f"the host sent nothing for {timeout:g} s; "
                f"messages so far: {self.recent()}"
            ) from None
        except FramingError as error:
            raise HostMisbehaved(f"framing: {error.code}: {error}") from None
        except (ConnectionError, OSError):
            frame = None
        if frame is None:
            self._eof = True
            self.log.append("<- EOF")
            return EOF
        return self._decode(frame)

    async def poll(self, timeout: float | None = None) -> Received | None:
        """The next frame if one arrives within `timeout`, else None."""
        try:
            return await self.receive(TIMING.quiet if timeout is None else timeout)
        except HostMisbehaved:
            raise
        except Fail:
            return None

    def _decode(self, frame: Frame) -> Received:
        if frame.kind == KIND_CHUNK:
            if len(frame.payload) < 40:
                raise HostMisbehaved("a chunk frame shorter than its 40-byte header")
            digest = "sha256:" + frame.payload[:32].hex()
            offset = int.from_bytes(frame.payload[32:40], "big")
            self.log.append(f"<- chunk {digest[7:15]}@{offset}")
            return Received(
                "chunk", digest=digest, offset=offset, data=frame.payload[40:]
            )
        try:
            value = self.codec.decode_value(frame.payload)
        except MessageError as error:
            raise HostMisbehaved(f"message: {error.code}: {error}") from None
        kind = str(value["kind"])
        answered = value.get("re")
        if answered is not None:
            sent = self.sent_kinds.get(answered)
            info = self.codec.info(kind)
            if sent is None:
                raise HostMisbehaved(f"{kind} answers message {answered}, never sent")
            if info is not None and info.answers and sent not in info.answers:
                raise HostMisbehaved(
                    f"{kind} answers message {answered}, a {sent}; "
                    f"expected one of {sorted(info.answers)}"
                )
        KINDS_SEEN.add(kind)
        self.log.append(f"<- {kind} #{value['id']}")
        return Received(kind, value)

    def recent(self) -> str:
        return ", ".join(self.log[-6:]) or "none"

    def negotiated(self, minor: int, features: frozenset[str], limit: int) -> None:
        self.codec.negotiated(minor, features)
        self.welcomed = True
        self.limit = limit

    # Expectations ------------------------------------------------------------------

    async def expect(
        self, kind: str, *, re: int | None = None, timeout: float | None = None
    ) -> Value:
        """The next message must be `kind` (answering `re` when given); returns it."""
        received = await self.receive(timeout)
        if received.kind != kind or (re is not None and received.re != re):
            what = (
                "the connection closed"
                if received.kind == "eof"
                else f"{received.kind}"
                + (f" (re {received.re})" if received.message else "")
            )
            raise Fail(
                f"expected {kind}"
                + (f" answering {re}" if re else "")
                + f", got {what}"
                + stderr_suffix(self)
            )
        assert received.message is not None
        return received.message

    async def expect_ended(
        self,
        what: str,
        timeout: float | None = None,
        allow: tuple[str, ...] = ("failure",),
    ) -> list[Value]:
        """The host must end the connection, after at most one message of a kind in
        `allow` (a `failure`, S5 5.12). Returns the messages it sent before the end.
        """
        sent: list[Value] = []
        while True:
            received = await self._next_or_fail(timeout, what)
            if received.kind == "eof":
                return sent
            if sent or received.kind not in allow:
                raise Fail(
                    f"{what}: the host went on with {received.kind} instead of "
                    "stopping" + stderr_suffix(self)
                )
            assert received.message is not None
            sent.append(received.message)

    async def _next_or_fail(self, timeout: float | None, what: str) -> Received:
        timeout = TIMING.receive if timeout is None else timeout
        try:
            return await self.receive(timeout)
        except Fail as error:
            if isinstance(error, HostMisbehaved):
                raise
            raise Fail(
                f"{what}: the host neither stopped nor reported a failure"
                f" within {timeout:g} s" + stderr_suffix(self)
            ) from None

    async def expect_silence(self, seconds: float | None = None) -> None:
        """Nothing may arrive within `seconds`."""
        received = await self.poll(seconds)
        if received is not None:
            raise Fail(
                f"the host sent {received.kind} when nothing was due"
                + stderr_suffix(self)
            )


def stderr_suffix(peer: Peer) -> str:
    tail = peer.stderr_tail()
    return f"\n  host stderr: {tail}" if tail else ""


def _environment(setup: HostSetup, scratch: Path) -> dict[str, str]:
    environment = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(scratch),
        "TMPDIR": str(scratch),
        "LC_ALL": "C.UTF-8",
        "AWERE_PROBE_BUNDLE": str(setup.bundle),
    }
    for name in ("LD_LIBRARY_PATH", "SYSTEMROOT"):
        if name in os.environ:
            environment[name] = os.environ[name]
    environment.update(setup.environment)
    return environment
