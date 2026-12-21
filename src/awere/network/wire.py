"""The mediator's wire forms (Architecture §7, Mediator processes and record release): pure code, bytes to a message or a refusal.

One form serves the three kinds of channel. A frame is a 4-byte big-endian length and a
body: one byte of kind and the kind's fields in a fixed order, each a 4-byte big-endian
length and its bytes. An integer field is 8 bytes, unsigned; a text field is UTF-8; a
list field holds its items as fields again. Nothing is optional and nothing trails:
a frame with a field too many or too few, a length past its end, a text that is not
UTF-8 or a kind its channel does not take is `Malformed`, which the reader refuses.

- **The structured message** crosses between the parsing and the credential process:
  `exchange`, `reply`, `segment`, `refused` and `gone`. It carries no descriptor.
- **Control** crosses between `awere` and those two processes: `ready` once each is
  confined, `listen` with one listening socket, `begin` and `begun`, `end` and `ended`
  once the execution has drained, `shutdown`, and `trust` with its answer
  `trusted`, the attempt's CA certificate. It is private to the
  framework and not a format.
- **Records** cross from each of those two processes to `awere` on a channel of its own:
  `record`, one phase of an exchange (S7B 7B.4), which the
  process holds until `recorded` answers that the framework has journaled it
  (S7 7.7.1). One channel per process keeps each process's records in order.
- **The broker's form** is `connect` and its answer, `connected` with one connected
  socket, or `declined`.

The structured message and control have no version: the three processes and `awere` are
one framework and start together.
"""

from __future__ import annotations

import struct
from collections.abc import Sequence
from dataclasses import dataclass
from enum import IntEnum

MAX_BODY = 64 << 20
"""A body's bound: the default `max_body` of a route (S9 9.6.2 item 11)."""
MAX_FRAME = 2 * MAX_BODY + (1 << 20)
"""A frame's bound: two bodies (a record holds the request's and the response's) and
their fields."""
MAX_TEXT = 1 << 16
"""A text field's bound: a method, target, name or code."""

_LENGTH = struct.Struct(">I")
_INTEGER = struct.Struct(">Q")


class Malformed(ValueError):
    """Bytes that are no message of the channel."""


class Kind(IntEnum):
    EXCHANGE = 1
    REPLY = 2
    REFUSED = 3
    GONE = 4
    SEGMENT = 5
    READY = 16
    LISTEN = 17
    BEGIN = 18
    BEGUN = 19
    END = 20
    ENDED = 21
    SHUTDOWN = 22
    TRUST = 23
    TRUSTED = 24
    POOL = 25
    PACKAGE = 26
    PACKAGE_STATE = 27
    REQUESTS = 28
    HELD = 29
    RECORD = 40
    RECORDED = 41
    ANSWER = 42
    CONNECT = 32
    CONNECTED = 33
    DECLINED = 34
    RELEASE = 35


type Value = int | str | bytes | tuple[tuple[bytes, bytes], ...]

_INT, _TEXT, _BYTES, _PAIRS = "int", "text", "bytes", "pairs"

FIELDS: dict[Kind, tuple[tuple[str, str], ...]] = {
    Kind.EXCHANGE: (
        ("marked", _INT),
        ("network", _INT),
        ("source", _TEXT),
        ("execution", _TEXT),
        ("route", _INT),
        ("method", _TEXT),
        ("target", _TEXT),
        ("headers", _PAIRS),
        ("body", _BYTES),
        ("task", _TEXT),
        ("sent", _INT),
        ("arrival", _INT),
    ),
    Kind.REPLY: (
        ("network", _INT),
        ("resolved", _INT),
        ("status", _INT),
        ("headers", _PAIRS),
        ("body", _BYTES),
    ),
    Kind.REFUSED: (("network", _INT), ("resolved", _INT), ("code", _TEXT)),
    Kind.GONE: (("network", _INT),),
    Kind.SEGMENT: (
        ("network", _INT),
        ("status", _INT),
        ("headers", _PAIRS),
        ("body", _BYTES),
    ),
    Kind.READY: (),
    Kind.LISTEN: (("source", _TEXT), ("port", _INT)),
    Kind.BEGIN: (("source", _TEXT), ("execution", _TEXT), ("lookup", _INT)),
    Kind.BEGUN: (("execution", _TEXT),),
    Kind.END: (("execution", _TEXT), ("cause", _TEXT), ("deadline", _INT)),
    Kind.ENDED: (("execution", _TEXT),),
    Kind.SHUTDOWN: (),
    Kind.TRUST: (),
    Kind.TRUSTED: (("pem", _TEXT),),
    Kind.POOL: (("package", _TEXT),),
    Kind.PACKAGE: (
        ("package", _TEXT),
        ("state", _TEXT),
        ("port", _INT),
        ("path", _TEXT),
        ("timeout", _INT),
    ),
    Kind.PACKAGE_STATE: (("package", _TEXT), ("state", _TEXT)),
    Kind.REQUESTS: (),
    Kind.HELD: (("entries", _BYTES),),
    Kind.CONNECT: (
        ("request", _INT),
        ("route", _INT),
        ("scheme", _TEXT),
        ("host", _TEXT),
        ("port", _INT),
    ),
    Kind.CONNECTED: (("request", _INT), ("address", _TEXT), ("port", _INT)),
    Kind.DECLINED: (("request", _INT), ("code", _TEXT), ("detail", _TEXT)),
    Kind.RELEASE: (("request", _INT),),
    Kind.RECORD: (
        ("network", _INT),
        ("phase", _TEXT),
        ("source", _TEXT),
        ("execution", _TEXT),
        ("route", _INT),
        ("credential", _TEXT),
        ("scheme", _TEXT),
        ("host", _TEXT),
        ("port", _INT),
        ("method", _TEXT),
        ("target", _TEXT),
        ("headers", _PAIRS),
        ("body", _BYTES),
        ("outcome", _TEXT),
        ("code", _TEXT),
        ("detail", _TEXT),
        ("resolved", _INT),
        ("status", _INT),
        ("response_headers", _PAIRS),
        ("response_body", _BYTES),
        ("address", _TEXT),
        ("start", _INT),
        ("end", _INT),
        ("arrival", _INT),
        ("released", _INT),
        ("first", _INT),
        ("last", _INT),
        ("task", _TEXT),
        ("sent", _INT),
        ("taken", _INT),
        ("duration", _TEXT),
    ),
    Kind.RECORDED: (("network", _INT), ("phase", _TEXT)),
    Kind.ANSWER: (
        ("network", _INT),
        ("phase", _TEXT),
        ("verdict", _TEXT),
        ("code", _TEXT),
        ("status", _INT),
        ("headers", _PAIRS),
        ("body", _BYTES),
        ("known", _INT),
        ("condition_status", _INT),
        ("condition_resolved", _INT),
        ("segments", _TEXT),
    ),
}
"""The fields of each kind, in their order."""

CARRIES_DESCRIPTOR = frozenset({Kind.LISTEN, Kind.CONNECTED, Kind.POOL})
"""The kinds that arrive with exactly one descriptor (`SCM_RIGHTS`)."""

STRUCTURED = frozenset(
    {Kind.EXCHANGE, Kind.REPLY, Kind.REFUSED, Kind.GONE, Kind.ENDED, Kind.SEGMENT}
)
"""A streamed reply crosses as its `segment`s, each journaled before it crosses, then
its `reply` with the rest of the body, or `refused` when it failed after a segment
(S9 9.6.8). `ended` follows the last `exchange` and `gone` of an execution the parsing process
has drained, so that the credential process reads all of them before its own `end`."""
CONTROL = frozenset(
    {
        Kind.READY,
        Kind.LISTEN,
        Kind.BEGIN,
        Kind.BEGUN,
        Kind.END,
        Kind.ENDED,
        Kind.SHUTDOWN,
        Kind.TRUST,
        Kind.TRUSTED,
        Kind.PACKAGE,
        Kind.PACKAGE_STATE,
        Kind.REQUESTS,
        Kind.HELD,
    }
)
"""`package` tells the parsing process a network package's state (S9 9.6.9): `wait`
polls its readiness and is answered `ready` or `not_ready`; `lost` makes its routes
fail. `requests` is answered by `held`, the package requests that may repeat at its
startup, as JSON."""
BROKER = frozenset({Kind.CONNECT, Kind.CONNECTED, Kind.DECLINED, Kind.RELEASE})
"""A `connect` with the scheme `package` asks for a socket of a package's pool to
its port, for readiness; a pooled socket comes back with the address `pool`, and the
parsing process gives it back by `release`."""
POOLS = frozenset({Kind.POOL})
"""The framework's channel to the broker: each `pool` hands over one socket of a
package's pool (Architecture §7, Package launch and capture)."""
RECORDS = frozenset({Kind.RECORD, Kind.RECORDED, Kind.ANSWER})
"""A `record` of phase `lookup` asks for the answer source of a request (S9 9.6.8 step
7) and is answered by `answer`: `serve` with the answer to release, `deny` with its
code, or `live`. Any other `record` is answered by `recorded`.

A plain live settlement carries its release time in `released`. An internal
`record` of phase `release` completes a settlement the framework holds (Architecture §7, Mediator processes and record release),
including the release time when the credential process sent the settlement:
that of a tagged request (`task`, `sent`), until its reply is taken (`taken`,
0 when it was not), and that of a route whose durations are computed, with the
`duration` (or a `code` saying why there is none). `first` and `last` bound the
interval of a measured request on the upstream socket (S4 4.5.7 item 1). An `answer`
that serves says in `known` whether the framework holds the duration already, and in
`segments` the offsets of a reply released in segments, comma-separated, empty for one
released whole. A `code` with segments means the reply failed after its last segment.
A marked client gets `condition_status` for that failure. An unmarked client gets the
upstream `status` and the segments.

A `record` of phase `segment` journals one segment of a streamed reply before it is
released (S9 9.6.8): the head in `status` and `response_headers`, the segment's
bytes in `response_body`. Its offset is the length of the segments before it."""

NO_ROUTE = 0
"""`route` of a record with no route; any other value is the route's index plus one."""
_EMPTY: dict[str, Value] = {_INT: 0, _TEXT: "", _BYTES: b"", _PAIRS: ()}
RECORD_DEFAULTS: dict[str, Value] = {
    name: _EMPTY[kind]
    for name, kind in FIELDS[Kind.RECORD]
    if name not in ("network", "phase", "source", "start")
}
"""The fields a `record` leaves empty: no execution, no route, no request (a parser
refusal), no response (`status` 0), and for an intent no outcome and no end."""


def answer(
    network: int,
    verdict: str,
    code: str = "",
    status: int = 0,
    headers: tuple[tuple[bytes, bytes], ...] = (),
    body: bytes = b"",
    known: bool = False,
    segments: tuple[int, ...] = (),
    *,
    condition_status: int = 0,
    condition_resolved: bool = True,
) -> Message:
    """The framework's `answer` to a `lookup`: `serve`, `deny` or `live`."""
    return Message.of(
        Kind.ANSWER,
        network=network,
        phase="lookup",
        verdict=verdict,
        code=code,
        status=status,
        headers=headers,
        body=body,
        known=int(known),
        condition_status=condition_status,
        condition_resolved=int(condition_resolved),
        segments=",".join(str(offset) for offset in segments),
    )


def record(**values: Value) -> Message:
    """A `record` message, the fields it does not name empty (`RECORD_DEFAULTS`)."""
    return Message.of(Kind.RECORD, **{**RECORD_DEFAULTS, **values})


@dataclass(frozen=True, slots=True)
class Settled:
    """One exchange of an execution, closed: what its call's charge needs (S4 4.5.6).
    `start` and `end` are on the machine's monotonic clock, in nanoseconds."""

    network: int
    route: int
    start: int
    end: int
    outcome: str


@dataclass(frozen=True, slots=True)
class Message:
    kind: Kind
    values: tuple[Value, ...]

    @classmethod
    def of(cls, kind: Kind, **values: Value) -> Message:
        """A message of `kind` with its fields by name, checked as the reader checks.

        Raises:
            Malformed: a field is missing, extra or of the wrong type.
        """
        if kind is Kind.EXCHANGE:
            values.setdefault("arrival", 0)
        names = [name for name, _ in FIELDS[kind]]
        if sorted(values) != sorted(names):
            raise Malformed(f"{kind.name} has the fields {names}")
        message = cls(kind, tuple(values[name] for name in names))
        decode(encode(message))  # the same rules on both sides
        return message

    def _get(self, name: str) -> Value:
        for (field, _), value in zip(FIELDS[self.kind], self.values, strict=True):
            if field == name:
                return value
        raise KeyError(name)

    def integer(self, name: str) -> int:
        value = self._get(name)
        assert isinstance(value, int)
        return value

    def text(self, name: str) -> str:
        value = self._get(name)
        assert isinstance(value, str)
        return value

    def data(self, name: str) -> bytes:
        value = self._get(name)
        assert isinstance(value, bytes)
        return value

    def pairs(self, name: str) -> tuple[tuple[bytes, bytes], ...]:
        value = self._get(name)
        assert isinstance(value, tuple)
        return value


def _field(data: bytes) -> bytes:
    return _LENGTH.pack(len(data)) + data


def _fields(data: bytes, limit: int = MAX_FRAME) -> list[bytes]:
    """The length-prefixed fields that make up `data` exactly."""
    result: list[bytes] = []
    position = 0
    while position < len(data):
        if len(data) - position < _LENGTH.size:
            raise Malformed("a field length is cut short")
        (length,) = _LENGTH.unpack_from(data, position)
        position += _LENGTH.size
        if length > limit or length > len(data) - position:
            raise Malformed("a field runs past the frame")
        result.append(data[position : position + length])
        position += length
    return result


def _encode_value(kind: str, value: Value) -> bytes:
    if kind == _INT:
        if not isinstance(value, int) or isinstance(value, bool):
            raise Malformed("an integer field holds an integer")
        if not 0 <= value < 1 << 64:
            raise Malformed("an integer field is unsigned and of 64 bits")
        return _INTEGER.pack(value)
    if kind == _TEXT:
        if not isinstance(value, str):
            raise Malformed("a text field holds text")
        return value.encode("utf-8")
    if kind == _BYTES:
        if not isinstance(value, bytes):
            raise Malformed("a bytes field holds bytes")
        return value
    if kind == _PAIRS:
        if not isinstance(value, tuple):
            raise Malformed("a pairs field holds a tuple of pairs")
        out = b""
        for pair in value:
            if (
                not isinstance(pair, tuple)
                or len(pair) != 2
                or not all(isinstance(item, bytes) for item in pair)
            ):
                raise Malformed("a pair is two byte strings")
            out += _field(_field(pair[0]) + _field(pair[1]))
        return out
    raise Malformed(f"no field type {kind}")


def _decode_value(kind: str, data: bytes) -> Value:
    if kind == _INT:
        if len(data) != _INTEGER.size:
            raise Malformed("an integer field is 8 bytes")
        return _INTEGER.unpack(data)[0]
    if kind == _TEXT:
        if len(data) > MAX_TEXT:
            raise Malformed("a text field is too long")
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError:
            raise Malformed("a text field is not UTF-8") from None
    if kind == _BYTES:
        if len(data) > MAX_BODY:
            raise Malformed("a body is over its bound")
        return data
    if kind == _PAIRS:
        pairs: list[tuple[bytes, bytes]] = []
        for item in _fields(data):
            parts = _fields(item)
            if len(parts) != 2 or any(len(part) > MAX_TEXT for part in parts):
                raise Malformed("a pair is two bounded byte strings")
            pairs.append((parts[0], parts[1]))
        return tuple(pairs)
    raise Malformed(f"no field type {kind}")


def encode(message: Message) -> bytes:
    """The frame of `message`, its length first."""
    layout = FIELDS[message.kind]
    if len(layout) != len(message.values):
        raise Malformed(f"{message.kind.name} has {len(layout)} fields")
    body = bytes([message.kind]) + b"".join(
        _field(_encode_value(kind, value))
        for (_, kind), value in zip(layout, message.values, strict=True)
    )
    if len(body) > MAX_FRAME:
        raise Malformed("a frame is over its bound")
    return _LENGTH.pack(len(body)) + body


def decode(frame: bytes, allowed: frozenset[Kind] | None = None) -> Message:
    """The message of one whole frame, its length first.

    Raises:
        Malformed: anything but one frame of a kind in `allowed` with exactly its fields.
    """
    if len(frame) < _LENGTH.size + 1:
        raise Malformed("a frame is cut short")
    (length,) = _LENGTH.unpack_from(frame)
    if length != len(frame) - _LENGTH.size:
        raise Malformed("a frame's length is not its size")
    return decode_body(frame[_LENGTH.size :], allowed)


def decode_body(body: bytes, allowed: frozenset[Kind] | None = None) -> Message:
    """`decode` of a frame without its length."""
    if not body:
        raise Malformed("a frame has a kind")
    try:
        kind = Kind(body[0])
    except ValueError:
        raise Malformed(f"no kind {body[0]}") from None
    if allowed is not None and kind not in allowed:
        raise Malformed(f"{kind.name} does not cross this channel")
    layout = FIELDS[kind]
    parts = _fields(body[1:])
    if len(parts) != len(layout):
        raise Malformed(f"{kind.name} has {len(layout)} fields, not {len(parts)}")
    return Message(
        kind,
        tuple(
            _decode_value(t, part) for (_, t), part in zip(layout, parts, strict=True)
        ),
    )


class FrameReader:
    """Frames out of a byte stream, as they complete. A length over `limit` cannot be
    read past, so it is `Malformed` and the stream is unusable from there."""

    def __init__(self, limit: int = MAX_FRAME) -> None:
        self.limit = limit
        self._buffer = bytearray()

    def feed(self, data: bytes) -> list[bytes]:
        """The bodies of the frames that `data` completes."""
        self._buffer += data
        bodies: list[bytes] = []
        while len(self._buffer) >= _LENGTH.size:
            (length,) = _LENGTH.unpack_from(self._buffer)
            if length > self.limit or length == 0:
                raise Malformed("a frame length is out of bounds")
            if len(self._buffer) < _LENGTH.size + length:
                break
            bodies.append(bytes(self._buffer[_LENGTH.size : _LENGTH.size + length]))
            del self._buffer[: _LENGTH.size + length]
        return bodies

    @property
    def pending(self) -> bool:
        return bool(self._buffer)


def frames(messages: Sequence[Message]) -> bytes:
    return b"".join(encode(message) for message in messages)
