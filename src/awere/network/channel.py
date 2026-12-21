"""One end of a mediator channel: frames of `wire` over a Unix stream socket.

A channel that takes descriptors reads with room for one per `recvmsg`, and gives each
to the next message of a kind that carries one (`wire.CARRIES_DESCRIPTOR`); a message of
such a kind without one is `Malformed`, and a descriptor that no message claims is
closed. A channel that takes none reads with no room at all, so the kernel installs no
descriptor that the peer sends: the credential process takes nothing from the parsing
process but bytes.
"""

from __future__ import annotations

import array
import os
import socket
import threading
from collections import deque

from awere.network.wire import (
    CARRIES_DESCRIPTOR,
    MAX_FRAME,
    FrameReader,
    Kind,
    Malformed,
    Message,
    decode_body,
    encode,
)

_CHUNK = 1 << 20
_ROOM = socket.CMSG_SPACE(array.array("i", [0]).itemsize * 4)


class Channel:
    """Thread-safe sending; reading belongs to one thread."""

    def __init__(
        self,
        sock: socket.socket,
        allowed: frozenset[Kind],
        *,
        descriptors: bool = False,
        limit: int = MAX_FRAME,
    ) -> None:
        self.sock = sock
        self.allowed = allowed
        self.descriptors = descriptors
        self._reader = FrameReader(limit)
        self._bodies: deque[bytes] = deque()
        self._received: deque[int] = deque()
        self._lock = threading.Lock()

    def fileno(self) -> int:
        return self.sock.fileno()

    def send(self, message: Message, descriptor: int | None = None) -> None:
        """Send one message, with its descriptor when its kind carries one.

        Raises:
            OSError: the peer is gone.
        """
        data = encode(message)
        with self._lock:
            if descriptor is None:
                self.sock.sendall(data)
                return
            rights = array.array("i", [descriptor]).tobytes()
            sent = self.sock.sendmsg(
                [data], [(socket.SOL_SOCKET, socket.SCM_RIGHTS, rights)]
            )
            if sent < len(data):
                self.sock.sendall(data[sent:])

    def receive(self) -> tuple[Message, int | None] | None:
        """The next message and its descriptor; None once the peer has closed.

        Raises:
            Malformed: bytes that are no message of this channel; the channel is
                unusable from there.
            OSError: the socket failed.
        """
        while not self._bodies:
            if not self._read():
                if self._reader.pending:
                    raise Malformed("the peer closed inside a frame")
                return None
        message = decode_body(self._bodies.popleft(), self.allowed)
        if message.kind not in CARRIES_DESCRIPTOR:
            return message, None
        if not self._received:
            raise Malformed(f"{message.kind.name} came without its descriptor")
        return message, self._received.popleft()

    def read_available(self) -> list[tuple[Message | Malformed, int | None]] | None:
        """One read, and every message it completes, for a reader that may not block
        on a peer's partial frame (the broker). A frame that decodes to no message of
        the channel is given as its `Malformed`; None once the peer has closed.

        Raises:
            Malformed: the framing itself is broken; the channel is unusable.
        """
        if not self._read():
            return None
        result: list[tuple[Message | Malformed, int | None]] = []
        while self._bodies:
            try:
                message = decode_body(self._bodies.popleft(), self.allowed)
            except Malformed as error:
                result.append((error, None))
                continue
            descriptor = None
            if message.kind in CARRIES_DESCRIPTOR:
                if not self._received:
                    result.append((Malformed("no descriptor"), None))
                    continue
                descriptor = self._received.popleft()
            result.append((message, descriptor))
        return result

    def _read(self) -> bool:
        if self.descriptors:
            data, ancillary, _, _ = self.sock.recvmsg(_CHUNK, _ROOM)
            for level, kind, payload in ancillary:
                if level == socket.SOL_SOCKET and kind == socket.SCM_RIGHTS:
                    numbers = array.array("i")
                    numbers.frombytes(payload[: len(payload) - len(payload) % 4])
                    self._received.extend(numbers)
        else:
            data = self.sock.recv(_CHUNK)
        if not data:
            return False
        self._bodies.extend(self._reader.feed(data))
        return True

    def close(self) -> None:
        while self._received:
            os.close(self._received.popleft())
        self.sock.close()
