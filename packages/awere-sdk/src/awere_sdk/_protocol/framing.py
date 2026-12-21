"""Frames (spec S5 5.3).

A frame is a 4-byte unsigned big-endian length L, then L bytes: the kind byte and
the payload. `0x00` is a message (one UTF-8 JSON envelope), `0x01` an object chunk.
A receiver refuses L = 0, an L above the frame limit (before reading the body), an
unknown kind byte and, until `welcome`, any chunk. Before `welcome` the limit is
1 MiB.
"""

from __future__ import annotations

import asyncio
import struct
import time
from dataclasses import dataclass

from awere_sdk._protocol.errors import FramingError

KIND_MESSAGE = 0x00
KIND_CHUNK = 0x01
_KINDS = frozenset({KIND_MESSAGE, KIND_CHUNK})
_LENGTH = struct.Struct(">I")


@dataclass(frozen=True)
class Frame:
    """One frame: its kind byte and payload (without the kind byte)."""

    kind: int
    payload: bytes
    received_ns: int = 0
    """Monotonic time at which the last byte was read (5.8 item 4); 0 if unread."""


def encode_frame(kind: int, payload: bytes, *, limit: int | None = None) -> bytes:
    """The bytes of a frame. `limit` refuses a frame that the peer would refuse."""
    if kind not in _KINDS:
        raise ValueError(f"unknown frame kind {kind}")
    length = 1 + len(payload)
    if length >= 1 << 32 or (limit is not None and length > limit):
        raise ValueError(f"frame of {length} bytes exceeds the limit")
    return _LENGTH.pack(length) + bytes((kind,)) + payload


def check_length(length: int, *, limit: int) -> None:
    """Refuse a zero or oversized length; this happens before any body is read."""
    if length == 0:
        raise FramingError("frame_empty", "a frame of length 0")
    if length > limit:
        raise FramingError(
            "frame_oversized", f"frame of {length} bytes exceeds the limit {limit}"
        )


def check_kind(kind: int, *, chunks_allowed: bool) -> None:
    """Refuse an unknown kind byte and a chunk before `welcome`."""
    if kind not in _KINDS:
        raise FramingError("frame_kind_unknown", f"frame kind byte 0x{kind:02x}")
    if kind == KIND_CHUNK and not chunks_allowed:
        raise FramingError("chunk_before_welcome", "a chunk before welcome")


class FrameParser:
    """Incremental parser for tests, vectors and byte-stream consumers.

    `limit` and `chunks_allowed` may change between calls to `feed` (they change at
    `welcome`). A refusal leaves the parser unusable, as it ends the connection.
    """

    def __init__(self, *, limit: int, chunks_allowed: bool) -> None:
        self.limit = limit
        self.chunks_allowed = chunks_allowed
        self._buffer = bytearray()

    def feed(self, data: bytes) -> list[Frame]:
        """Add bytes; return the frames that are now complete."""
        self._buffer += data
        frames: list[Frame] = []
        while len(self._buffer) >= 4:
            (length,) = _LENGTH.unpack_from(self._buffer)
            check_length(length, limit=self.limit)
            if len(self._buffer) < 5:
                break
            check_kind(self._buffer[4], chunks_allowed=self.chunks_allowed)
            if len(self._buffer) < 4 + length:
                break
            frames.append(Frame(self._buffer[4], bytes(self._buffer[5 : 4 + length])))
            del self._buffer[: 4 + length]
        return frames

    @property
    def buffered(self) -> int:
        """Bytes received that do not yet make a whole frame."""
        return len(self._buffer)

    def finish(self) -> None:
        """The stream ended: bytes left over are a truncated frame."""
        if self._buffer:
            raise FramingError("frame_truncated", "the stream ended inside a frame")


async def read_frame(
    reader: asyncio.StreamReader, *, limit: int, chunks_allowed: bool
) -> Frame | None:
    """Read one frame; None at a clean end of stream between frames.

    The length is checked before the kind byte is read, and the kind before the
    body, so a refused frame's body is never read.
    """
    try:
        header = await reader.readexactly(4)
    except asyncio.IncompleteReadError as error:
        if not error.partial:
            return None
        raise FramingError(
            "frame_truncated", "the stream ended inside a frame"
        ) from None
    (length,) = _LENGTH.unpack(header)
    check_length(length, limit=limit)
    try:
        kind = (await reader.readexactly(1))[0]
        check_kind(kind, chunks_allowed=chunks_allowed)
        payload = await reader.readexactly(length - 1)
    except asyncio.IncompleteReadError:
        raise FramingError(
            "frame_truncated", "the stream ended inside a frame"
        ) from None
    return Frame(kind, payload, time.monotonic_ns())
