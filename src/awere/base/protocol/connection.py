"""What the framework end and the host end of a connection share (spec S5 5.3, 5.8).

An end owns a socket (asyncio streams), the codec, the write path and the object
exchange. Rules that hold for both ends:

- The reader task never writes and never waits for a peer: it reads frames, decodes
  and checks them, and hands every piece of work that writes or waits (answers to
  `want`, evidence, call completion) to other tasks. Two ends whose readers wrote
  could deadlock on full socket buffers.
- Writes are serialised by one lock that also assigns the message id, so ids
  increase in the order of the bytes.
- After the write buffer limit is set to zero, `drain()` returns only when the last
  byte has left for the socket; the dispatch timestamp of a call is taken then
  (5.8 item 4).
- There is no timeout of any kind in this module (5.8 item 5).
"""

from __future__ import annotations

import asyncio
import socket
import time
from collections.abc import Awaitable, Callable, Coroutine
from typing import Any

from awere.base.generated import host_protocol_1 as wire
from awere.base.protocol.codec import Message, MessageCodec
from awere.base.protocol.constants import CHUNK_HEADER_SIZE, PRE_WELCOME_FRAME_LIMIT
from awere.base.protocol.errors import FrameTooLarge, ProtocolViolation
from awere.base.protocol.framing import KIND_CHUNK, KIND_MESSAGE, encode_frame
from awere.base.protocol.objects import ObjectExchange


async def open_socket_streams(
    sock: socket.socket,
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    """Streams over a connected socket, e.g. one end of `socket.socketpair()`."""
    reader, writer = await asyncio.open_connection(sock=sock)
    transport = writer.transport
    transport.set_write_buffer_limits(high=0, low=0)
    return reader, writer


def message_class(kind: str) -> type:
    """The generated class of a message kind."""
    return wire.BINDING.classes[f"/types/Message/variants/{kind}"]


class Endpoint:
    """Base of `FrameworkConnection` and `HostConnection`."""

    def __init__(
        self,
        role: str,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        codec: MessageCodec,
    ) -> None:
        self.role = role
        self.reader = reader
        self.writer = writer
        self.codec = codec
        self.instance = ""
        self.exchange: ObjectExchange | None = None
        self.frame_limit = PRE_WELCOME_FRAME_LIMIT
        self.welcomed = False
        self.failure: wire.FailureBody | None = None
        self.finished = asyncio.Event()
        """Set when the connection is over, gracefully or not."""
        self._write_lock = asyncio.Lock()
        self._tasks: set[asyncio.Task[None]] = set()
        self._over = False
        self.reader_task: asyncio.Task[None] | None = None

    # Writing -----------------------------------------------------------------------

    async def _write(self, kind: int, payload: bytes) -> None:
        try:
            frame = encode_frame(kind, payload, limit=self.frame_limit)
        except ValueError as error:
            raise FrameTooLarge(str(error)) from None
        self.writer.write(frame)
        await self.writer.drain()

    async def send_message(
        self,
        kind: str,
        body: object,
        *,
        re: int | None = None,
        instance: str | None = None,
        assigned: Any = None,
    ) -> tuple[int, int]:
        """Send one message; returns its id and the monotonic time at which its
        last byte was written to the socket. `assigned(id)` runs before the write."""
        info = self.codec.info(kind)
        assert info is not None
        if instance is None:
            named = info.scope == "instance" or (
                info.scope == "either" and re is not None
            )
            instance = self.instance if named else ""
        async with self._write_lock:
            self._check_open()
            message: Message = message_class(kind)(
                id=self.codec.next_id(), instance=instance, re=re, body=body
            )
            payload = self.codec.encode(message)
            if assigned is not None:
                assigned(message.id)
            await self._write(KIND_MESSAGE, payload)
            return message.id, time.monotonic_ns()

    async def send_body(
        self,
        kind: str,
        body: object,
        *,
        re: int | None = None,
        assigned: Callable[[int], None] | None = None,
    ) -> int:
        """`ObjectLink`: send a connection-level body."""
        identifier, _ = await self.send_message(kind, body, re=re, assigned=assigned)
        return identifier

    async def send_chunk(self, digest: str, offset: int, data: bytes) -> None:
        """`ObjectLink`: send one chunk frame (5.10.3)."""
        assert data and len(data) + CHUNK_HEADER_SIZE <= self.frame_limit
        payload = (
            bytes.fromhex(digest.removeprefix("sha256:"))
            + offset.to_bytes(8, "big")
            + data
        )
        async with self._write_lock:
            self._check_open()
            await self._write(KIND_CHUNK, payload)

    @staticmethod
    async def _under(lock: asyncio.Lock, work: Callable[[], Awaitable[None]]) -> None:
        """Run work after the earlier work of the same lock (FIFO). The coroutine is
        made late, so that a cancelled task leaves none un-awaited."""
        async with lock:
            await work()

    def _check_open(self) -> None:
        if self._over:
            raise ConnectionError("the connection is over")

    # Tasks -------------------------------------------------------------------------

    def spawn(self, work: Coroutine[Any, Any, None]) -> asyncio.Task[None]:
        """Run work in the background; a failure ends the connection."""
        task = asyncio.get_running_loop().create_task(work)
        self._tasks.add(task)
        task.add_done_callback(self._task_done)
        return task

    def _task_done(self, task: asyncio.Task[None]) -> None:
        self._tasks.discard(task)
        if task.cancelled():
            return
        error = task.exception()
        if error is None or self._over:
            return
        asyncio.get_running_loop().create_task(self._handle_error(error))

    async def _handle_error(self, error: BaseException) -> None:
        if isinstance(error, ProtocolViolation):
            await self.on_violation(error)
        elif isinstance(error, (ConnectionError, OSError)):
            await self.on_connection_lost(error)
        else:
            await self.on_internal_error(error)

    # To be defined by the ends -----------------------------------------------------

    async def on_violation(self, violation: ProtocolViolation) -> None:
        raise NotImplementedError

    async def on_connection_lost(self, error: BaseException | None) -> None:
        raise NotImplementedError

    async def on_internal_error(self, error: BaseException) -> None:
        raise NotImplementedError

    # End ---------------------------------------------------------------------------

    async def _release(
        self, error: BaseException | None = None, *, graceful: bool = True
    ) -> None:
        """Stop all work and close the socket. Idempotent. A failed connection is
        aborted: waiting for a peer that no longer reads could hang."""
        if self._over:
            return
        self._over = True
        if self.exchange is not None:
            self.exchange.fail(error or ConnectionError("the connection is over"))
        current = asyncio.current_task()
        for task in [*self._tasks, self.reader_task]:
            if task is not None and task is not current:
                task.cancel()
        try:
            if graceful:
                self.writer.close()
                await self.writer.wait_closed()
            else:
                self.writer.transport.abort()
        except (ConnectionError, OSError):
            pass
        self.finished.set()
