"""The mediator's HTTP/1.1 parser (spec S9 9.6.8): pure code, bytes to a structured
request or response, or a refusal. No I/O, no clock and no state beyond its arguments,
so that it runs and is fuzzed in the unit tier.

`parse_request` and `parse_response` take the bytes buffered so far and give the message
and the number of bytes it took, `Incomplete` while more are needed, or raise `Refused`
with a code. The next message starts after the bytes taken: one request at a time per
connection, read after the last is answered. An `Incomplete` holds the parse's
`Progress`; given back with the same buffer, grown, the parse resumes where it stopped
and reads nothing until the buffer reaches the length it waits for, so that the time a
message takes grows with its size, not with its square, however it is cut.

Refused: a request line or status line out of its grammar; any version but `HTTP/1.1`
for a request (`HTTP/1.0` and `HTTP/1.1` for a response); both `Content-Length` and
`Transfer-Encoding`; repeated or differing lengths; any transfer coding but exactly
`chunked`, chunk extensions, malformed chunk sizes and more than `MAX_CHUNKS` chunks;
obsolete folding; bare CR or LF; NUL and other control characters; invalid names; a
request without exactly one `Host`; lines, header sections and bodies over their limits; `Upgrade`, `HTTP2-Settings`, `PRI`
and `CONNECT` with a body, and a WebSocket upgrade with its own code. A body is read whole. A response without a length ends at the
close of its connection (`closed`); a response to `HEAD` and a status of 1xx, 204 or
304 has no body, and interim 1xx responses before the final one are skipped (101 is
refused).

Header names are kept in lower case; values keep their bytes, decoded as Latin-1.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field

MAX_LINE = 8 << 10
"""A request line, status line, header line or chunk-size line."""
MAX_HEAD = 64 << 10
"""A header section with its start line."""
MAX_HEADERS = 128
"""Header fields in one section, trailers included."""
MAX_CHUNKS = 1 << 20
"""Chunks in one body: past it the body is refused (`too_many_chunks`)."""

TOKEN = frozenset(
    b"!#$%&'*+-.^_`|~0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
)
_VALUE = frozenset(range(0x21, 0x7F)) | frozenset(range(0x80, 0x100)) | {0x20, 0x09}
_TARGET = frozenset(range(0x21, 0x7F))
_HEX = frozenset(b"0123456789abcdefABCDEF")
_DIGITS = frozenset(b"0123456789")

type Headers = tuple[tuple[str, str], ...]
type Buffer = bytes | bytearray


class Refused(ValueError):
    """Bytes the parser refuses; `code` says why."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code


@dataclass(frozen=True, slots=True)
class Incomplete:
    """More bytes are needed. `head` says whether the header section is complete, and
    `expects_continue` whether its client waits for a `100 Continue`; `progress` is
    where the next parse of the same buffer resumes."""

    head: bool = False
    expects_continue: bool = False
    progress: Progress | None = field(default=None, compare=False, repr=False)


@dataclass(frozen=True, slots=True)
class Request:
    method: str
    target: str
    headers: Headers
    body: bytes

    def values(self, name: str) -> list[str]:
        return [value for key, value in self.headers if key == name]

    def header(self, name: str) -> str | None:
        found = self.values(name)
        return found[0] if len(found) == 1 else None


@dataclass(frozen=True, slots=True)
class Response:
    status: int
    reason: str
    headers: Headers
    body: bytes

    def values(self, name: str) -> list[str]:
        return [value for key, value in self.headers if key == name]


def _line(data: Buffer, start: int, limit: int) -> tuple[bytes, int] | None:
    """The line at `start` without its CRLF and the offset after it; None if it is not
    complete yet."""
    end = data.find(b"\r\n", start, start + limit + 2)
    if end < 0:
        tail = bytes(data[start : start + limit + 2])
        _bare(tail, complete=False)
        if len(data) - start > limit + 1:
            raise Refused("line_too_long")
        return None
    line = bytes(data[start:end])
    _bare(line, complete=True)
    return line, end + 2


def _bare(part: bytes, *, complete: bool) -> None:
    """A CR or LF that is not part of a CRLF; an incomplete line may end in its CR."""
    carriage = part.find(b"\r")
    if b"\n" in part or (carriage >= 0 and (complete or carriage != len(part) - 1)):
        raise Refused("bare_line_break")


def _slice(data: Buffer, start: int, end: int) -> bytes:
    """`data[start:end]` as bytes, copied once."""
    with memoryview(data) as view:
        return bytes(view[start:end])


@dataclass(slots=True)
class Progress:
    """Where a parse stopped, given back in `Incomplete` so that the next parse of the
    same buffer, grown, resumes there: no byte is read twice, and a buffer shorter than
    `need` is not read at all. It is the parse's own state, advanced in place."""

    line_at: int = 0
    """The start line of the message being read (after any interim responses)."""
    start: tuple[bytes, bytes, bytes] | None = None
    """The parts of the start line, once read."""
    offset: int = 0
    """Where the next line, chunk or body begins."""
    section: int = 0
    """Where the header section being read (or the trailers) began."""
    headers: list[tuple[str, str]] = field(default_factory=list)
    trailers: list[tuple[str, str]] = field(default_factory=list)
    head: Headers | None = None
    """The header section, once complete."""
    length: int | None = None
    """The body's length once the head is read: -1 for `chunked`, None for neither."""
    expects: bool = False
    chunk: int = -1
    """The length of the chunk whose data comes next; -1 before a chunk-size line, -2
    in the trailers."""
    chunks: int = 0
    body: bytearray = field(default_factory=bytearray)
    """The data of the chunks read so far."""
    need: int = 0
    """The length the buffer must reach before parsing can go further."""


def _fields(data: Buffer, progress: Progress, into: list[tuple[str, str]]) -> bool:
    """The header fields from `progress.offset` up to and including the empty line,
    appended to `into`: True once the empty line is read."""
    start = progress.section
    while True:
        found = _line(data, progress.offset, MAX_LINE)
        if found is None:
            if len(data) - start > MAX_HEAD:
                raise Refused("head_too_large")
            progress.need = len(data) + 1
            return False
        line, offset = found
        if offset - start > MAX_HEAD:
            raise Refused("head_too_large")
        progress.offset = offset
        if not line:
            return True
        if line[0] in (0x20, 0x09):
            raise Refused("obsolete_folding")
        colon = line.find(b":")
        if colon <= 0 or any(c not in TOKEN for c in line[:colon]):
            raise Refused("name_invalid")
        value = line[colon + 1 :].strip(b" \t")
        if any(c not in _VALUE for c in value):
            raise Refused("value_invalid")
        into.append((line[:colon].decode("ascii").lower(), value.decode("latin-1")))
        if len(into) > MAX_HEADERS:
            raise Refused("too_many_headers")


def _framing(headers: Headers, max_body: int) -> int | None:
    """The body's length, -1 for `chunked`, None for neither."""
    lengths = [v for k, v in headers if k == "content-length"]
    codings = [v for k, v in headers if k == "transfer-encoding"]
    if lengths and codings:
        raise Refused("length_and_coding")
    if len(codings) > 1:
        raise Refused("transfer_coding")
    if codings:
        if codings[0].lower() != "chunked":
            raise Refused("transfer_coding")
        return -1
    if len(lengths) > 1:
        raise Refused("repeated_length")
    if lengths:
        text = lengths[0].encode("latin-1")
        if not text or len(text) > 19 or any(c not in _DIGITS for c in text):
            raise Refused("length_invalid")
        length = int(text)
        if length > max_body:
            raise Refused("body_too_large")
        return length
    return None


def _chunked(data: Buffer, progress: Progress, max_body: int) -> bool:
    """The chunks from `progress.offset` and the trailers: True once all are read, the
    data in `progress.body` and the offset after the message in `progress.offset`."""
    while True:
        if progress.chunk == -1:
            found = _line(data, progress.offset, 64)
            if found is None:
                progress.need = len(data) + 1
                return False
            size, offset = found
            if not size or len(size) > 16 or any(c not in _HEX for c in size):
                raise Refused("chunk_invalid")
            length = int(size, 16)
            progress.offset = offset
            if length == 0:
                progress.chunk, progress.section = -2, offset
                continue
            if len(progress.body) + length > max_body:
                raise Refused("body_too_large")
            progress.chunks += 1
            if progress.chunks > MAX_CHUNKS:
                raise Refused("too_many_chunks")
            progress.chunk = length
        elif progress.chunk >= 0:
            end = progress.offset + progress.chunk
            if len(data) < end + 2:
                progress.need = end + 2
                return False
            if data[end : end + 2] != b"\r\n":
                raise Refused("chunk_invalid")
            with memoryview(data) as view:
                progress.body += view[progress.offset : end]
            progress.offset, progress.chunk = end + 2, -1
        else:
            return _fields(data, progress, progress.trailers)


def _upgrade(headers: Headers) -> None:
    """A request to change protocol: WebSocket (`websocket_unsupported`) or any
    other `Upgrade` (`upgrade_refused`)."""
    for name, value in headers:
        if name == "upgrade" and any(
            item.strip().lower().split("/")[0] == "websocket"
            for item in value.split(",")
        ):
            raise Refused("websocket_unsupported")
    if "upgrade" in connection_options(headers) or any(
        name in ("upgrade", "http2-settings") for name, _ in headers
    ):
        raise Refused("upgrade_refused")


def _begun(progress: Progress | None, data: Buffer) -> Progress | None:
    """The progress to resume, or None when the buffer is still too short for it."""
    if progress is None:
        return Progress()
    return None if len(data) < progress.need else progress


def parse_request(
    data: Buffer, max_body: int, progress: Progress | None = None
) -> tuple[Request, int] | Incomplete:
    """The request at the start of `data` and the bytes it took, or `Incomplete`.
    `progress` is that of the last `Incomplete` for the same buffer, now longer.

    Raises:
        Refused: the bytes are no request the mediator serves.
    """
    resumed = _begun(progress, data)
    if resumed is None:
        assert progress is not None
        return Incomplete(progress.head is not None, progress.expects, progress)
    p = resumed
    if p.start is None:
        found = _line(data, 0, MAX_LINE)
        if found is None:
            p.need = len(data) + 1
            return Incomplete(progress=p)
        line, offset = found
        parts = line.split(b" ")
        if len(parts) != 3:
            raise Refused("request_line_invalid")
        method, target, version = parts
        if not method or any(c not in TOKEN for c in method):
            raise Refused("method_invalid")
        if not target or any(c not in _TARGET for c in target):
            raise Refused("target_invalid")
        if version != b"HTTP/1.1":
            raise Refused("version_refused")
        if method == b"PRI":
            raise Refused("upgrade_refused")
        p.start, p.offset, p.section = (method, target, version), offset, offset
    method, target, _ = p.start
    if p.head is None:
        if not _fields(data, p, p.headers):
            return Incomplete(progress=p)
        headers = tuple(p.headers)
        _upgrade(headers)
        if sum(1 for name, _ in headers if name == "host") != 1:
            raise Refused("host_required")
        p.length = _framing(headers, max_body)
        p.expects = any(
            k == "expect" and v.lower() == "100-continue" for k, v in headers
        )
        if method == b"CONNECT" and p.length not in (None, 0):
            raise Refused("connect_with_body")
        p.head = headers
    request = (method.decode("ascii"), target.decode("ascii"), p.head)
    if p.length is None or p.length == 0:
        return Request(*request, b""), p.offset
    if p.length < 0:
        if not _chunked(data, p, max_body):
            return Incomplete(True, p.expects, p)
        return Request(*request, bytes(p.body)), p.offset
    end = p.offset + p.length
    if len(data) < end:
        p.need = end
        return Incomplete(True, p.expects, p)
    return Request(*request, _slice(data, p.offset, end)), end


def bodyless(method: object, status: object) -> bool:
    """A final reply to HEAD or with status 204 or 304 ends at its head."""
    return method == "HEAD" or status in (204, 304)


def parse_response(
    data: Buffer,
    max_body: int,
    *,
    method: str = "GET",
    closed: bool = False,
    progress: Progress | None = None,
) -> tuple[Response, int] | Incomplete:
    """The final response at the start of `data` and the bytes it took, or
    `Incomplete`; `closed` says that the peer has closed, so that a response without a
    length ends here. `progress` is that of the last `Incomplete` for the same buffer.

    Raises:
        Refused: the bytes are no response the mediator accepts.
    """
    p = Progress() if progress is None else progress
    if not closed and len(data) < p.need:
        return Incomplete(p.head is not None, progress=p)

    def incomplete() -> Incomplete:
        if closed:
            raise Refused("response_truncated")
        return Incomplete(p.head is not None, progress=p)

    while p.head is None:
        if p.start is None:
            found = _line(data, p.line_at, MAX_LINE)
            if found is None:
                p.need = len(data) + 1
                return incomplete()
            line, after = found
            parts = line.split(b" ", 2)
            if (
                len(parts) < 2
                or parts[0] not in (b"HTTP/1.1", b"HTTP/1.0")
                or len(parts[1]) != 3
                or any(c not in _DIGITS for c in parts[1])
                or parts[1][0] == 0x30
            ):
                raise Refused("status_line_invalid")
            reason = parts[2] if len(parts) == 3 else b""
            if any(c not in _VALUE for c in reason):
                raise Refused("status_line_invalid")
            p.start, p.offset, p.section = (parts[0], parts[1], reason), after, after
        if not _fields(data, p, p.headers):
            return incomplete()
        status = int(p.start[1])
        if status == 101:
            raise Refused("upgrade_refused")
        if 100 <= status < 200:  # an interim response: the next one starts here
            p.line_at, p.start, p.headers = p.offset, None, []
            continue
        p.head = tuple(p.headers)
        p.length = _framing(p.head, max_body)
    assert p.start is not None
    status = int(p.start[1])
    head = (status, p.start[2].decode("latin-1"), p.head)
    after = p.offset
    if bodyless(method, status):
        return Response(*head, b""), after
    if p.length is None:
        if len(data) - after > max_body:
            raise Refused("body_too_large")
        if not closed:
            p.need = len(data) + 1
            return Incomplete(True, progress=p)
        return Response(*head, _slice(data, after, len(data))), len(data)
    if p.length < 0:
        if not _chunked(data, p, max_body):
            return incomplete()
        return Response(*head, bytes(p.body)), p.offset
    end = after + p.length
    if len(data) < end:
        p.need = end
        return incomplete()
    return Response(*head, _slice(data, after, end)), end


HOP_BY_HOP = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-connection",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
        "content-length",
        "host",
        "expect",
        "http2-settings",
    }
)
"""Framing and hop-by-hop headers: they never pass, and each side frames its own."""


def connection_options(headers: Headers) -> frozenset[str]:
    """The lowercase, comma-separated options of all Connection fields."""
    return frozenset(
        option.strip(" \t").lower()
        for name, value in headers
        if name.lower() == "connection"
        for option in value.split(",")
    )


def hop_by_hop(headers: Headers) -> frozenset[str]:
    """Include the fields nominated by this message's Connection header."""
    return HOP_BY_HOP | connection_options(headers)


def content_codings(headers: Headers) -> tuple[str, ...]:
    """The ordered non-identity content codings carried by the message."""
    return tuple(
        coding
        for name, value in headers
        if name.lower() == "content-encoding"
        for option in value.split(",")
        if (coding := option.strip().lower()) and coding != "identity"
    )


def request_bytes(method: str, target: str, headers: Headers, body: bytes) -> bytes:
    """A request with framing of its own: `headers` must hold no framing header, and
    `Host` comes first. Names and values must already be valid."""
    lines = [f"{method} {target} HTTP/1.1"]
    lines += [f"{name}: {value}" for name, value in headers]
    if body or method in ("POST", "PUT", "PATCH"):
        lines.append(f"content-length: {len(body)}")
    return ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1") + body


_REASONS = {
    200: "OK",
    403: "Forbidden",
    502: "Bad Gateway",
    503: "Service Unavailable",
    504: "Gateway Timeout",
}


def response_bytes(
    status: int, headers: Headers, body: bytes, *, close: bool = False
) -> bytes:
    """A response with framing of its own, regenerated from its fields."""
    excluded = hop_by_hop(headers)
    lines = [f"HTTP/1.1 {status} {_REASONS.get(status, 'Status')}"]
    lines += [
        f"{name}: {value}" for name, value in headers if name.lower() not in excluded
    ]
    if status >= 200 and status not in (204, 304):
        lines.append(f"content-length: {len(body)}")
    if close:
        lines.append("connection: close")
    payload = b"" if status in (204, 304) else body
    return ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1") + payload


def stream_head(status: int, headers: Headers) -> bytes:
    """The head of a reply released in segments (S9 9.6.8): its fields and
    `transfer-encoding: chunked`, each segment a chunk (`chunk`) and `LAST_CHUNK`
    at its end."""
    excluded = hop_by_hop(headers)
    lines = [f"HTTP/1.1 {status} {_REASONS.get(status, 'Status')}"]
    lines += [
        f"{name}: {value}" for name, value in headers if name.lower() not in excluded
    ]
    lines.append("transfer-encoding: chunked")
    return ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")


def chunk(data: bytes) -> bytes:
    """One segment as a chunk; nothing for no bytes, which would end the body."""
    return f"{len(data):x}\r\n".encode() + data + b"\r\n" if data else b""


LAST_CHUNK = b"0\r\n\r\n"


def segmented(
    status: int,
    headers: Headers,
    body: bytes,
    offsets: Sequence[int],
    *,
    complete: bool = True,
) -> bytes:
    """A reply released in the segments that start at `offsets`, one chunk each;
    without `LAST_CHUNK` when the reply was not `complete` (its stream failed)."""
    ends = [*offsets[1:], len(body)]
    data = stream_head(status, headers) + b"".join(
        chunk(body[start:end]) for start, end in zip(offsets, ends, strict=True)
    )
    return data + LAST_CHUNK if complete else data


def valid_name(name: str) -> bool:
    return bool(name) and all(ord(c) < 128 and ord(c) in TOKEN for c in name)


def valid_value(value: str) -> bool:
    return all(ord(c) < 256 and ord(c) in _VALUE for c in value)


def valid_reply_head(status: object, headers: Headers) -> bool:
    """Whether a final response can be framed without changing its headers."""
    return (
        type(status) is int
        and 200 <= status < 600
        and all(valid_name(name) and valid_value(value) for name, value in headers)
    )
