"""The mediator's pure code (spec S9 9.6.8, 9.8): the HTTP parser, the strict JSON
reader, the policy steps, the credential process's placement, sanitising, and DNS, with
a mutation fuzzer of our own for each reader of hostile bytes."""

from __future__ import annotations

import base64
import gzip
import ipaddress
import json
import random
import struct
import time
from collections.abc import Iterator
from typing import Any

import pytest

from awere.launch.probes.network import EMBEDDED, MALFORMED, hostile
from awere.network import dns, jsonread, policy
from awere.network.http import (
    MAX_CHUNKS,
    Incomplete,
    Refused,
    Request,
    Response,
    parse_request,
    parse_response,
    request_bytes,
    response_bytes,
)
from awere.network.policy import (
    Denied,
    Effective,
    Placed,
    admit,
    canonical_target,
    derived,
    place,
    sanitise,
    substitution_check,
    tunnel_authority,
)
from awere.network.table import (
    PROXY_PORT,
    Grant,
    Identity,
    Route,
    RouteTable,
    Substitution,
    below,
    from_lock,
)
from tests.support.cost import relative_cost

MAX = 1 << 16

# The HTTP parser ---------------------------------------------------------------------


def request(data: bytes, max_body: int = MAX) -> Request:
    parsed = parse_request(data, max_body)
    assert not isinstance(parsed, Incomplete)
    return parsed[0]


def refused(data: bytes, max_body: int = MAX) -> str:
    with pytest.raises(Refused) as caught:
        parse_request(data, max_body)
    return caught.value.code


def test_requests_parse_whole_one_at_a_time() -> None:
    data = b"POST /a?b=1 HTTP/1.1\r\nHost: x\r\nContent-Length: 3\r\n\r\nabcGET"
    parsed = parse_request(data, MAX)
    assert not isinstance(parsed, Incomplete)
    assert parsed[0] == Request(
        "POST", "/a?b=1", (("host", "x"), ("content-length", "3")), b"abc"
    )
    assert data[parsed[1] :] == b"GET"
    chunked = (
        b"PUT / HTTP/1.1\r\nHost: x\r\nTransfer-Encoding: Chunked\r\n\r\n"
        b"3\r\nabc\r\n1\r\nd\r\n0\r\nx-trailer: 1\r\n\r\n"
    )
    assert request(chunked).body == b"abcd"
    head = b"POST / HTTP/1.1\r\nHost: x\r\nExpect: 100-continue\r\nContent-Length: 5\r\n\r\nab"
    assert parse_request(head, MAX) == Incomplete(True, True)
    assert parse_request(b"GET / HTTP/1.1\r\nHost: x\r", MAX) == Incomplete()


@pytest.mark.parametrize(
    ("data", "code"),
    [
        (b"GET / HTTP/1.1\nHost: x\r\n\r\n", "bare_line_break"),
        (b"GET / HTTP/1.1\r\nHost: x\rY\r\n\r\n", "bare_line_break"),
        (b"GET / HTTP/1.1\r\nHost: x\r\n y\r\n\r\n", "obsolete_folding"),
        (b"GET / HTTP/1.1\r\nHo st: x\r\n\r\n", "name_invalid"),
        (b"GET / HTTP/1.1\r\nHost : x\r\n\r\n", "name_invalid"),
        (b"GET / HTTP/1.1\r\nHost: x\x00\r\n\r\n", "value_invalid"),
        (b"GET / HTTP/1.0\r\nHost: x\r\n\r\n", "version_refused"),
        (b"PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n", "version_refused"),
        (b"GET  / HTTP/1.1\r\nHost: x\r\n\r\n", "request_line_invalid"),
        (b"G@T / HTTP/1.1\r\nHost: x\r\n\r\n", "method_invalid"),
        (b"GET /\x7f HTTP/1.1\r\nHost: x\r\n\r\n", "target_invalid"),
        (b"GET / HTTP/1.1\r\n\r\n", "host_required"),
        (b"GET / HTTP/1.1\r\nHost: x\r\nHost: y\r\n\r\n", "host_required"),
        (
            b"GET / HTTP/1.1\r\nHost: x\r\nContent-Length: 1\r\nTransfer-Encoding: chunked\r\n\r\n",
            "length_and_coding",
        ),
        (
            b"GET / HTTP/1.1\r\nHost: x\r\nContent-Length: 1\r\nContent-Length: 1\r\n\r\na",
            "repeated_length",
        ),
        (
            b"GET / HTTP/1.1\r\nHost: x\r\nContent-Length: 1, 1\r\n\r\na",
            "length_invalid",
        ),
        (b"GET / HTTP/1.1\r\nHost: x\r\nContent-Length: +1\r\n\r\na", "length_invalid"),
        (
            b"GET / HTTP/1.1\r\nHost: x\r\nTransfer-Encoding: gzip, chunked\r\n\r\n",
            "transfer_coding",
        ),
        (
            b"GET / HTTP/1.1\r\nHost: x\r\nTransfer-Encoding: chunked\r\nTransfer-Encoding: chunked\r\n\r\n",
            "transfer_coding",
        ),
        (
            b"GET / HTTP/1.1\r\nHost: x\r\nTransfer-Encoding: chunked\r\n\r\n3;x=1\r\nabc\r\n0\r\n\r\n",
            "chunk_invalid",
        ),
        (
            b"GET / HTTP/1.1\r\nHost: x\r\nTransfer-Encoding: chunked\r\n\r\n3\r\nabcd\r\n0\r\n\r\n",
            "chunk_invalid",
        ),
        (
            b"GET / HTTP/1.1\r\nHost: x\r\nUpgrade: websocket\r\n\r\n",
            "websocket_unsupported",
        ),
        (
            b"GET / HTTP/1.1\r\nHost: x\r\nConnection: Upgrade\r\n"
            b"Upgrade: h2c, WebSocket/13\r\n\r\n",
            "websocket_unsupported",
        ),
        (b"GET / HTTP/1.1\r\nHost: x\r\nUpgrade: h2c\r\n\r\n", "upgrade_refused"),
        (
            b"GET / HTTP/1.1\r\nHost: x\r\nConnection: Upgrade, HTTP2-Settings\r\n\r\n",
            "upgrade_refused",
        ),
        (
            b"GET / HTTP/1.1\r\nHost: x\r\nContent-Length: 70000\r\n\r\n",
            "body_too_large",
        ),
        (
            b"CONNECT a:443 HTTP/1.1\r\nHost: a:443\r\nContent-Length: 1\r\n\r\nx",
            "connect_with_body",
        ),
        (b"GET /" + b"a" * 9000 + b" HTTP/1.1\r\n", "line_too_long"),
    ],
)
def test_the_parser_refuses(data: bytes, code: str) -> None:
    assert refused(data) == code


def test_limits_on_heads_and_header_counts() -> None:
    many = b"GET / HTTP/1.1\r\nHost: x\r\n" + b"a: b\r\n" * 200 + b"\r\n"
    assert refused(many) == "too_many_headers"
    big = b"GET / HTTP/1.1\r\nHost: x\r\n" + (b"a: " + b"b" * 8000 + b"\r\n") * 9
    assert refused(big) == "head_too_large"
    assert refused(b"POST / HTTP/1.1\r\nHost: x\r\nContent-Length: 11\r\n\r\n", 10) == (
        "body_too_large"
    )


def test_responses() -> None:
    data = b"HTTP/1.1 103 Early\r\nlink: x\r\n\r\nHTTP/1.1 200 OK\r\nX: y\r\n\r\nhello"
    assert parse_response(data, MAX) == Incomplete(True)
    parsed = parse_response(data, MAX, closed=True)
    assert not isinstance(parsed, Incomplete)
    assert parsed[0] == Response(200, "OK", (("x", "y"),), b"hello")
    head = b"HTTP/1.1 200 OK\r\nContent-Length: 4\r\n\r\n"
    assert parse_response(head, MAX, method="HEAD") == (
        Response(200, "OK", (("content-length", "4"),), b""),
        len(head),
    )
    no_content = parse_response(b"HTTP/1.0 204\r\n\r\n", MAX)
    assert not isinstance(no_content, Incomplete) and no_content[1] == 16
    for bad, code in [
        (b"HTTP/1.1 101 Switching\r\nUpgrade: h2c\r\n\r\n", "upgrade_refused"),
        (b"HTTP/2 200 OK\r\n\r\n", "status_line_invalid"),
        (b"HTTP/1.1 099 x\r\n\r\n", "status_line_invalid"),
    ]:
        with pytest.raises(Refused) as caught:
            parse_response(bad, MAX)
        assert caught.value.code == code
    with pytest.raises(Refused, match="truncated"):
        parse_response(
            b"HTTP/1.1 200 OK\r\nContent-Length: 9\r\n\r\nab", MAX, closed=True
        )
    with pytest.raises(Refused, match="too_large"):
        parse_response(b"HTTP/1.1 200 OK\r\n\r\n" + b"a" * 20, 10, closed=True)


def test_framing_is_regenerated() -> None:
    built = request_bytes("POST", "/p", (("host", "h"), ("a", "b")), b"xyz")
    assert request(built) == Request(
        "POST", "/p", (("host", "h"), ("a", "b"), ("content-length", "3")), b"xyz"
    )
    answer = response_bytes(200, (("transfer-encoding", "chunked"), ("a", "b")), b"q")
    assert answer == b"HTTP/1.1 200 OK\r\na: b\r\ncontent-length: 1\r\n\r\nq"


# The mutation fuzzer -------------------------------------------------------------------

TOKENS = [
    b"\r\n",
    b"\r",
    b"\n",
    b"\x00",
    b" ",
    b"\t",
    b":",
    b"0",
    b"ffffffffffffffffff",
    b"Content-Length: 5\r\n",
    b"Transfer-Encoding: chunked\r\n",
    b"Host: h\r\n",
    b"Upgrade: x\r\n",
    b"\r\n\r\n",
    b"0\r\n\r\n",
    b"%2f",
    b"%00",
    b"/../",
    b"\xff",
    b"99999999999999999999",
    b"-1",
    b";",
    b",",
    b"\\",
    b"#",
]


def mutations(seeds: list[bytes], count: int, seed: int) -> Iterator[bytes]:
    """`count` mutants of the seeds: flips, insertions of tokens, deletions,
    duplications and splices, one to four each."""
    rng = random.Random(seed)
    for _ in range(count):
        data = bytearray(rng.choice(seeds))
        for _ in range(rng.randint(1, 4)):
            at = rng.randint(0, len(data))
            step = rng.randrange(6)
            if step == 0 and data:
                data[min(at, len(data) - 1)] ^= 1 << rng.randrange(8)
            elif step == 1:
                data[at:at] = rng.choice(TOKENS)
            elif step == 2:
                del data[at : at + rng.randint(1, 8)]
            elif step == 3:
                data[at:at] = data[at : at + rng.randint(1, 16)]
            elif step == 4:
                other = rng.choice(seeds)
                data[at:] = other[rng.randint(0, len(other)) :]
            else:
                data[at : at + 1] = bytes([rng.randrange(256)])
        yield bytes(data)


REQUEST_SEEDS = [
    b"GET http://a.test/x?y=1 HTTP/1.1\r\nHost: a.test\r\nAccept: */*\r\n\r\n",
    b'POST /v1/chat HTTP/1.1\r\nHost: a\r\nAuthorization: Bearer ph\r\nContent-Length: 13\r\n\r\n{"model":"m"}',
    b"PUT / HTTP/1.1\r\nHost: a\r\nTransfer-Encoding: chunked\r\n\r\n4\r\nabcd\r\n0\r\n\r\n",
    b"CONNECT a.test:443 HTTP/1.1\r\nHost: a.test:443\r\n\r\n",
]


def check_request(data: bytes) -> None:
    try:
        parsed = parse_request(data, 64)
    except Refused as error:
        assert error.code
        return
    if isinstance(parsed, Incomplete):
        return
    found, taken = parsed
    assert 0 < taken <= len(data)
    assert len(found.body) <= 64
    for name, value in found.headers:
        assert name == name.lower() and name and ":" not in name
        assert not set(value) & {"\r", "\n", "\0"}
    assert not set(found.target) & {" ", "\r", "\n", "\0"}
    framed = [
        (k, v)
        for k, v in found.headers
        if k not in ("content-length", "transfer-encoding")
    ]
    again = parse_request(
        request_bytes(found.method, found.target, tuple(framed), found.body), 64
    )
    assert not isinstance(again, Incomplete)
    assert (again[0].method, again[0].target, again[0].body) == (
        found.method,
        found.target,
        found.body,
    )
    for cut in range(0, taken, max(1, taken // 7)):
        assert isinstance(parse_request(data[:cut], 64), Incomplete)


def test_fuzz_the_request_parser() -> None:
    for data in mutations(REQUEST_SEEDS, 20000, 1):
        check_request(data)


RESPONSE_SEEDS = [
    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 2\r\n\r\n{}",
    b"HTTP/1.1 100 Continue\r\n\r\nHTTP/1.1 404 Not Found\r\nTransfer-Encoding: chunked\r\n\r\n2\r\nno\r\n0\r\n\r\n",
    b"HTTP/1.0 200 OK\r\nX: y\r\n\r\nto the close",
]


def test_fuzz_the_response_parser() -> None:
    for data in mutations(RESPONSE_SEEDS, 20000, 2):
        for closed in (False, True):
            try:
                parsed = parse_response(data, 64, closed=closed)
            except Refused:
                continue
            if not isinstance(parsed, Incomplete):
                assert len(parsed[0].body) <= 64 and parsed[1] <= len(data)
                assert 200 <= parsed[0].status < 1000


def outcome(parse: Any) -> object:
    try:
        parsed = parse()
    except Refused as error:
        return ("refused", error.code)
    if isinstance(parsed, Incomplete):
        return ("incomplete", parsed.head)
    return ("parsed", parsed)


def test_a_resumed_parse_is_the_parse_of_the_whole_buffer() -> None:
    """Fed in random pieces with its progress, each parse gives what a parse of the
    buffer so far from the start gives."""
    rng = random.Random(7)
    seeds = REQUEST_SEEDS + RESPONSE_SEEDS
    for data in mutations(seeds, 4000, 3):
        response = data.startswith(b"HTTP/")
        buffer = bytearray()
        progress = None
        at = 0
        while at < len(data):
            at = min(len(data), at + rng.randint(1, 9))
            buffer[:] = data[:at]
            if response:
                whole = outcome(lambda: parse_response(bytes(buffer), 64))
                found = parse_response
            else:
                whole = outcome(lambda: parse_request(bytes(buffer), 64))
                found = parse_request
            try:
                if response:
                    parsed = parse_response(buffer, 64, progress=progress)
                else:
                    parsed = parse_request(buffer, 64, progress)
            except Refused as error:
                assert whole == ("refused", error.code), (data, at)
                break
            if isinstance(parsed, Incomplete):
                assert whole == ("incomplete", parsed.head), (data, at)
                progress = parsed.progress
                continue
            assert whole == ("parsed", parsed), (data, at, found)
            break


class _Watched(bytearray):
    """A buffer that counts what a parse reads of it: the bytes a search or a slice
    covers, and each export of its memory (a copy of a part of it)."""

    def __init__(self) -> None:
        super().__init__()
        self.read = 0
        self.exports = 0

    def find(self, sub: Any, start: Any = 0, end: Any = None, /) -> int:
        found = super().find(sub, start, end)
        stop = len(self) if end is None else min(end, len(self))
        self.read += (found + len(sub) if found >= 0 else stop) - start
        return found

    def __getitem__(self, key: Any) -> Any:
        item = super().__getitem__(key)
        self.read += len(item) if isinstance(key, slice) else 1
        return item

    def __buffer__(self, flags: int, /) -> memoryview:
        self.exports += 1
        return super().__buffer__(flags)


OVERHANG = 2 + 2
"""What a parse may read again of the bytes before its own: the start of a chunk-size
line the last read cut (`1` and its CR), and the CRLF after a chunk's data. A line is
searched, then copied: a parse reads each of its bytes at most twice."""


def test_the_parse_time_grows_with_the_size_of_the_message() -> None:
    """A body of 1-byte chunks and a long body, read 64 KiB at a time: the work of
    each read is that of its own bytes. Counted, not
    timed: each parse reads its own bytes and at most `OVERHANG` before them, at
    most twice each (a line is searched and copied); a chunk's data is copied once; and a body with a length is neither searched nor
    copied before it is whole."""

    def fed(
        wire: bytes, buffer: bytearray, step: int = 1 << 16
    ) -> tuple[int, int, list[tuple[int, int, int]]]:
        """The body's length, its chunks, and for each parse the bytes it was given,
        the bytes it read and the copies it made."""
        progress = None
        parses: list[tuple[int, int, int]] = []
        watched = buffer if isinstance(buffer, _Watched) else None
        for at in range(0, len(wire), step):
            buffer += wire[at : at + step]
            if watched is not None:
                watched.read = watched.exports = 0
            parsed = parse_request(buffer, 64 << 20, progress)
            if watched is not None:
                parses.append(
                    (len(wire[at : at + step]), watched.read, watched.exports)
                )
            if not isinstance(parsed, Incomplete):
                return (
                    len(parsed[0].body),
                    0 if progress is None else progress.chunks,
                    parses,
                )
            progress = parsed.progress
            assert progress is not None
        raise AssertionError("incomplete")

    head = b"POST /x HTTP/1.1\r\nhost: a\r\ntransfer-encoding: chunked\r\n\r\n"

    def chunked(count: int) -> bytes:
        return head + b"1\r\nx\r\n" * count + b"0\r\n\r\n"

    chunks = MAX_CHUNKS
    length, counted, parses = fed(chunked(chunks), _Watched())
    assert length == counted == chunks
    assert len(parses) > 50
    for given, read, _ in parses:
        assert read <= 2 * (given + OVERHANG), (given, read)
    assert sum(exports for _, _, exports in parses) == chunks  # each chunk copied once
    with pytest.raises(Refused, match="too_many_chunks"):
        fed(chunked(chunks + 1), bytearray())

    # The work besides reading the buffer (the chunks' records, the body they make),
    # in plain Python passes measured beside it: a quarter of the chunks costs about a
    # quarter. Linear work grows four times here, quadratic work sixteen times.
    quarter, whole = chunked(chunks // 4), chunked(chunks)
    costs = [
        (
            relative_cost(lambda: fed(quarter, bytearray())),
            relative_cost(lambda: fed(whole, bytearray())),
        )
        for _ in range(3)
    ]
    small, large = min(c for c, _ in costs), min(c for _, c in costs)
    assert large < 8 * small, costs

    length = b"POST /x HTTP/1.1\r\nhost: a\r\ncontent-length: %d\r\n\r\n"
    size = 32 << 20
    body, counted, parses = fed(length % size + b"x" * size, _Watched())
    assert body == size and counted == 0 and len(parses) > 500
    # The head is read once; the body is copied once, when it is whole, and not
    # searched: the parses between read nothing.
    head_read = parses[0][1]
    assert 0 < head_read < 256
    assert all(read == 0 for _, read, _ in parses[1:])
    assert [exports for _, _, exports in parses] == [0] * (len(parses) - 1) + [1]


def test_a_byte_at_a_time_head_is_read_once() -> None:
    """A head sent one byte at a time costs each byte once, not the head each time."""
    head = b"GET / HTTP/1.1\r\nhost: a\r\n" + b"x-a: b\r\n" * 120 + b"\r\n"
    buffer = bytearray()
    progress = None
    for at in range(len(head)):
        buffer.append(head[at])
        parsed = parse_request(buffer, 64, progress)
        if not isinstance(parsed, Incomplete):
            assert at == len(head) - 1 and len(parsed[0].headers) == 121
            break
        progress = parsed.progress
        assert progress is not None and progress.offset >= buffer.rfind(b"\n") + 1


# The strict JSON reader ----------------------------------------------------------------


def test_the_reader_keeps_spans_and_refuses_what_is_not_strict() -> None:
    data = b'{"a": [1, "x\\u00e9\\ud83d\\ude00"], "b": {"c": "q\\/"}}'
    value = jsonread.read(data, MAX)
    found = list(jsonread.resolve(value, "/a/1"))
    assert found == ["xé😀"]
    text = found[0]
    assert isinstance(text, jsonread.Text)
    assert json.loads(data[text.start : text.end]) == "xé😀"
    assert list(jsonread.resolve(value, "/b/c")) == ["q/"]
    assert list(jsonread.resolve(value, "/missing")) == []
    assert list(
        jsonread.resolve(
            jsonread.read(b'{"a": [{"i": "1"}, {"i": "2"}]}', MAX),
            "/a/*/i",
            wildcard=True,
        )
    ) == ["1", "2"]
    for bad in [
        b'{"a": 1, "a": 2}',
        b'{"a": 1} x',
        b"[01]",
        b"[1.]",
        b"NaN",
        b'"\\ud800"',
        b'"\x01"',
        b'"\xff"',
        b"[" * 100 + b"]" * 100,
        b"",
        b'{"a" 1}',
        b"[1,]",
        b'"\\x"',
    ]:
        with pytest.raises(jsonread.Unreadable):
            jsonread.read(bad, MAX)
    with pytest.raises(jsonread.Unreadable, match="large"):
        jsonread.read(b"[1]", 2)
    assert jsonread.escape('a"\\\n') == '"a\\"\\\\\\u000a"'


def test_the_reader_refuses_a_pointer_that_rfc_6901_refuses() -> None:
    """A `~` must be followed by `0` or `1`, read left to right: `~~01` is no
    pointer, though removing `~0` and `~1` first leaves no `~` (S9 9.6.8)."""
    value = jsonread.read(b'{"~~1": "a", "~/": "b", "~1": "c", "x": "d"}', MAX)
    assert list(jsonread.resolve(value, "/~0~01")) == ["a"]
    assert list(jsonread.resolve(value, "/~0~1")) == ["b"]
    assert list(jsonread.resolve(value, "/~01")) == ["c"]
    for bad in ["/~~01", "/~", "/x~2", "x", "~0"]:
        with pytest.raises(ValueError):
            jsonread.pointer_tokens(bad)
        with pytest.raises(ValueError):
            list(jsonread.resolve(value, bad))
    body = b'{"~~1": "ph"}'  # what `/~~01` was decoded to when it passed
    assert policy.body_string(body, "/~~01", MAX) is None
    assert policy.body_string(body, "/~0~01", MAX) == "ph"


def no_repeats(pairs: list[tuple[str, object]]) -> dict[str, object]:
    names = [name for name, _ in pairs]
    if len(set(names)) != len(names):
        raise ValueError("repeated")
    return dict(pairs)


def test_fuzz_the_reader_against_the_standard_library() -> None:
    seeds = [
        b'{"model": "m", "messages": [{"role": "user", "content": "hi\\n"}], "n": -1.5e3}',
        b'[true, false, null, "\\u20ac", {"k": []}]',
    ]
    for data in mutations(seeds, 20000, 3):
        try:
            ours = jsonread.read(data, MAX)
        except jsonread.Unreadable:
            continue
        assert ours == json.loads(data, object_pairs_hook=no_repeats)
        for found in _strings(ours):
            assert json.loads(data[found.start : found.end]) == found


def _strings(value: jsonread.Value) -> Iterator[jsonread.Text]:
    if isinstance(value, jsonread.Text):
        yield value
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)


# Policy: steps 2 to 6 ------------------------------------------------------------------

KEY = "sk-real-secret-0123456789"
SUB = "Alice Example"
HMAC_KEY = "k" * 32


def table() -> RouteTable:
    keyed = Route(
        0,
        "api.test",
        host="api.test",
        credentialed=True,
        base=18100,
        methods=("POST",),
        paths=("/v1/chat",),
        query=("q",),
        request_headers=("content-type", "accept"),
        response_headers=("content-type",),
        identities=("main", "other"),
        substitutions=(
            Substitution(
                value="customer", placeholder="cust-1", request=(("body", "/user", ""),)
            ),
            Substitution(field="/id", key="ids", prefix="gen-"),
        ),
    )
    body_route = Route(
        1,
        "body.test",
        host="body.test",
        credentialed=True,
        base=18101,
        methods=("POST",),
        paths=("/",),
        query=(),
        request_headers=("content-type",),
        response_headers=("content-type",),
        identities=("bodykey",),
    )
    plain = Route(2, "plain.test", scheme="http", host="plain.test", port=80)
    private = Route(
        3, "10.20.0.5", scheme="http", host="10.20.0.5", port=8000, private=True
    )
    wildcard = Route(4, "*", host="")
    denied = Route(5, "deny.test", host="deny.test", target="deny")
    return RouteTable(
        (keyed, body_route, plain, private, wildcard, denied),
        {"a": (0, 1, 2, 3, 4, 5), "b": (2,)},
        {
            "main": Identity("main", "ph-main", "api.test", "/v1/"),
            "other": Identity("other", "ph-other", "api.test", "/v2/"),
            "bodykey": Identity("bodykey", "ph-body", "body.test", "/"),
        },
        {
            "a": {
                0: Grant(("header", "authorization", "Bearer "), ("main", "other")),
                1: Grant(("body", "/key", ""), ("bodykey",)),
            }
        },
    )


def ask(
    method: str, target: str, headers: list[tuple[str, str]], body: bytes = b""
) -> Request:
    return Request(method, target, tuple(headers), body)


def test_authority_on_the_proxy_and_base_routes() -> None:
    routes = table()
    plain = admit(
        routes,
        "a",
        PROXY_PORT,
        ask("GET", "http://Plain.Test./x?a=1", [("host", "plain.test")]),
    )
    assert isinstance(plain, Effective)
    assert (plain.host, plain.port, plain.target) == ("plain.test", 80, "/x?a=1")
    assert plain.upstream()[0] == ("host", "plain.test")
    cases = [
        (
            "b",
            PROXY_PORT,
            ask("GET", "http://plain.test/", [("host", "other.test")]),
            "authority_mismatch",
        ),
        (
            "b",
            PROXY_PORT,
            ask("GET", "http://plain.test:81/", [("host", "plain.test:81")]),
            "authority_mismatch",
        ),
        (
            "b",
            PROXY_PORT,
            ask("GET", "/x", [("host", "plain.test")]),
            "authority_missing",
        ),
        (
            "b",
            PROXY_PORT,
            ask("GET", "http://u@plain.test/", [("host", "plain.test")]),
            "authority_invalid",
        ),
        (
            "b",
            PROXY_PORT,
            ask("GET", "http://api.test/", [("host", "api.test")]),
            "no_route",
        ),
        (
            "c",
            PROXY_PORT,
            ask("GET", "http://plain.test/", [("host", "plain.test")]),
            "no_route",
        ),
        (
            "a",
            PROXY_PORT,
            ask("GET", "http://93.184.216.34/", [("host", "93.184.216.34")]),
            "address_literal",
        ),
        (
            "a",
            PROXY_PORT,
            ask("GET", "https://deny.test/", [("host", "deny.test")]),
            "route_denied",
        ),
        (
            "a",
            PROXY_PORT,
            ask("GET", "http://any.test:8080/", [("host", "any.test:8080")]),
            "authority_mismatch",
        ),
        (
            "a",
            PROXY_PORT,
            ask("CONNECT", "any.test:443", [("host", "any.test:443")]),
            "tunnel_required",
        ),
        (
            "b",
            PROXY_PORT,
            ask("CONNECT", "any.test:443", [("host", "any.test:443")]),
            "tunnel_required",
        ),
        (
            "a",
            18100,
            ask("POST", "http://api.test/v1/chat", [("host", "x")]),
            "absolute_form_on_base",
        ),
    ]
    for source, port, asked, code in cases:
        result = admit(routes, source, port, asked)
        assert result == Denied(code), (asked, result)
    private = admit(
        routes,
        "a",
        PROXY_PORT,
        ask("GET", "http://10.20.0.5:8000/", [("host", "10.20.0.5:8000")]),
    )
    assert isinstance(private, Effective) and private.route.key == "10.20.0.5"
    wildcard = admit(
        routes, "a", PROXY_PORT, ask("GET", "https://Any.Test/", [("host", "any.test")])
    )
    assert isinstance(wildcard, Effective) and wildcard.route.key == "*"
    assert (wildcard.scheme, wildcard.port) == ("https", 443)


def test_a_connect_names_a_route_and_the_requests_in_the_tunnel_must_agree() -> None:
    """S9 9.7.6 item 1, 9.6.8 step 2: no `CONNECT` for a name without a route; inside the
    tunnel the request is in origin form and `Host` is the authority that was named."""
    routes = table()
    connect = ask("CONNECT", "api.test:443", [("host", "api.test:443")])
    found = tunnel_authority(routes, "a", PROXY_PORT, connect)
    assert not isinstance(found, Denied)
    where, tunnel = found
    assert tunnel == ("api.test", False, 443) and where.route.key == "api.test"
    refused = {
        ("b", "api.test:443"): "no_route",
        ("a", "plain.test:80"): "authority_mismatch",  # an http route has no tunnel
        ("a", "api.test:8443"): "authority_mismatch",
        ("a", "api.test:99999"): "authority_invalid",
        ("a", "10.20.0.5:8000"): "authority_mismatch",
        ("a", "8.8.8.8:443"): "address_literal",
    }
    for (source, target), code in refused.items():
        asked = ask("CONNECT", target, [("host", target)])
        result = tunnel_authority(routes, source, PROXY_PORT, asked)
        assert result == Denied(code), (target, result)
    star = tunnel_authority(
        routes, "a", PROXY_PORT, ask("CONNECT", "other.test:443", [("host", "x")])
    )
    assert not isinstance(star, Denied) and star[0].route.key == "*"
    assert tunnel_authority(routes, "a", 18100, connect) == Denied("no_route")
    wild = tunnel_authority(
        routes, "a", PROXY_PORT, ask("CONNECT", "x.test:8443", [("host", "x")])
    )
    assert wild == Denied("authority_mismatch")

    def inside(target: str, host: str | None) -> object:
        headers = [] if host is None else [("host", host)]
        return admit(
            routes, "a", PROXY_PORT, ask("POST", target, headers, b"{}"), tunnel
        )

    # the authority passes; this route then wants its credential's placeholder
    assert inside("/v1/chat", "api.test") == Denied("credential_placeholder_required")
    assert inside("/v1/chat", "api.test:443") == inside("/v1/chat", "API.test")
    for target, host, code in [
        ("/v1/chat", "other.test", "authority_mismatch"),
        ("/v1/chat", "api.test:444", "authority_mismatch"),
        ("/v1/chat", None, "authority_mismatch"),
        ("http://api.test/v1/chat", "api.test", "authority_invalid"),
        ("api.test:443", "api.test", "authority_invalid"),
    ]:
        assert inside(target, host) == Denied(code), (target, host)


@pytest.mark.parametrize(
    ("target", "result"),
    [
        ("/a/%7euser/%41?b=%2f&c", ("/a/~user/A", ("b=%2F", "c"))),
        ("/a/./b", "dot_segment"),
        ("/a/%2e%2E/b", "dot_segment"),
        ("/a%2fb", "encoded_separator"),
        ("/a%5Cb", "encoded_separator"),
        ("/a%00", "encoded_nul"),
        ("/a?b=%00", "encoded_nul"),
        ("/a\\b", "path_invalid"),
        ("/a%zz", "bad_escape"),
        ("/a#f", "path_invalid"),
        ("/a?b&&c", "query_invalid"),
    ],
)
def test_the_canonical_path(target: str, result: object) -> None:
    if isinstance(result, str):
        from awere.network.policy import _Deny

        with pytest.raises(_Deny) as caught:
            canonical_target(target)
        assert caught.value.denied.code == result
    else:
        assert canonical_target(target) == result


def chat(
    auth: str | None,
    *,
    extra: list[tuple[str, str]] | None = None,
    target: str = "/v1/chat?q=1",
) -> Request:
    headers = [
        ("host", "ignored"),
        ("content-type", "application/json"),
        ("x-drop", "1"),
    ]
    if auth is not None:
        headers.append(("authorization", auth))
    return ask("POST", target, headers + (extra or []), b'{"user": "cust-1"}')


def test_authentication_at_the_position() -> None:
    routes = table()
    good = admit(routes, "a", 18100, chat("Bearer ph-main"))
    assert isinstance(good, Effective)
    assert good.headers == (
        ("content-type", "application/json"),
        ("authorization", "Bearer ph-main"),
    )
    assert good.target == "/v1/chat?q=1"
    for auth, code in [
        (None, "credential_placeholder_required"),
        ("Bearer sk-attacker", "credential_placeholder_required"),
        ("ph-main", "credential_placeholder_required"),
        ("Bearer ph-other", "credential_placeholder_required"),  # its scope is /v2/
    ]:
        assert admit(routes, "a", 18100, chat(auth)) == Denied(code)
    twice = chat("Bearer ph-main", extra=[("authorization", "Bearer ph-main")])
    assert admit(routes, "a", 18100, twice) == Denied("credential_placeholder_required")
    cookie = chat("Bearer ph-main", extra=[("cookie", "s=1")])
    assert admit(routes, "a", 18100, cookie) == Denied("credential_channel_refused")
    keyed_query = chat("Bearer ph-main", target="/v1/chat?api_key=x")
    assert admit(routes, "a", 18100, keyed_query) == Denied(
        "credential_channel_refused"
    )
    assert admit(
        routes, "a", 18100, chat("Bearer ph-main", target="/v1/other")
    ) == Denied("path_not_allowed")
    plain = ask(
        "GET",
        "http://plain.test/",
        [("host", "plain.test"), ("authorization", "Bearer mine")],
    )
    assert isinstance(admit(routes, "b", PROXY_PORT, plain), Effective)
    leaked = ask("GET", "http://plain.test/?token=ph-main", [("host", "plain.test")])
    assert admit(routes, "b", PROXY_PORT, leaked) == Denied("placeholder_out_of_scope")


def test_a_body_position() -> None:
    routes = table()

    def body(data: bytes) -> Effective | Denied:
        return admit(routes, "a", 18101, ask("POST", "/", [("host", "h")], data))

    assert isinstance(body(b'{"key": "ph-body", "x": 1}'), Effective)
    assert isinstance(body(b'{"key": "ph-\\u0062ody"}'), Effective)
    for data in [
        b'{"key": "ph-body", "key": "ph-body"}',
        b'{"key": 1}',
        b"{",
        b'{"k": "ph-body"}',
    ]:
        assert body(data) == Denied("credential_placeholder_required")


def message(
    target: str, headers: tuple[tuple[str, str], ...], data: bytes, route: int = 0
) -> Placed | str:
    routes = table()
    values = {
        "main": KEY,
        "other": "sk-other",
        "bodykey": 'k"\\v',
        "customer": SUB,
        "ids": HMAC_KEY,
    }
    return place(
        routes, routes.routes[route], "a", "POST", target, headers, data, values
    )


def test_the_credential_process_places_values_where_declared() -> None:
    done = message(
        "/v1/chat?q=1",
        (("content-type", "application/json"), ("authorization", "Bearer ph-main")),
        b'{"user": "cust-1", "note": "cust-1"}',
    )
    assert isinstance(done, Placed) and done.identity == "main"
    assert done.headers[1] == ("authorization", f"Bearer {KEY}")
    assert done.body == b'{"user": "Alice Example", "note": "cust-1"}'
    body = message("/", (("content-type", "x"),), b'{"key" : "ph-body" }', route=1)
    assert isinstance(body, Placed) and body.body == b'{"key" : "k\\"\\\\v" }'
    auth = (("authorization", "Bearer ph-main"),)
    refusals = [
        message("/v1/chat?q=1", (("authorization", "Bearer ph-x"),), b""),
        message(
            "/v1/chat?q=1", (("authorization", "Bearer ph-main"), ("x-other", "1")), b""
        ),
        message("/v1/chat?q=1", (*auth, ("cookie", "c")), b""),
        message("/v1/chat?other=1", auth, b""),
        message("/v1/./chat", auth, b""),
        message("/v1/chat?q=%7e", auth, b""),
        message("/elsewhere", auth, b""),
        message("/v1/chat", (*auth, ("connection", "close")), b""),
        message(
            "/", (("content-type", "x"),), b'{"key": "ph-body", "key": "x"}', route=1
        ),
    ]
    assert all(isinstance(item, str) for item in refusals), refusals


def test_fuzz_the_credential_check() -> None:
    seeds = [
        b'{"user": "cust-1", "key": "ph-body"}',
        b"Bearer ph-main",
        b"/v1/chat?q=1",
    ]
    rng = random.Random(5)
    for data in mutations(seeds, 5000, 4):
        text = data.decode("latin-1")
        result = message(
            rng.choice(["/v1/chat?q=1", "/" + text]),
            (("authorization", rng.choice(["Bearer ph-main", text])),),
            data,
            route=rng.choice([0, 1]),
        )
        if isinstance(result, Placed):
            assert (
                KEY.encode() in result.body
                or any(KEY in v for _, v in result.headers)
                or result.identity == "bodykey"
            )


def test_fuzz_admission() -> None:
    routes = table()
    for data in mutations(REQUEST_SEEDS, 10000, 6):
        try:
            parsed = parse_request(data, MAX)
        except Refused:
            continue
        if isinstance(parsed, Incomplete):
            continue
        for port in (PROXY_PORT, 18100, 18101):
            result = admit(routes, "a", port, parsed[0])
            assert isinstance(result, (Effective, Denied))


# Steps 12 to 14 -------------------------------------------------------------------------


def test_substitute_and_scrub_in_one_pass() -> None:
    route = table().routes[0]
    values = {"main": KEY, "customer": SUB, "ids": HMAC_KEY}
    leaked = {
        "id": "gen-raw-77",
        "text": f"{SUB} uses {KEY} and {base64.b64encode(KEY.encode()).decode()}",
        "url": "x?" + SUB.replace(" ", "%20"),
    }
    raw = json.dumps(leaked).encode()
    response = Response(
        200,
        "OK",
        (
            ("content-type", "application/json"),
            ("x-key", KEY),
            ("content-encoding", "gzip"),
        ),
        gzip.compress(raw),
    )
    clean = sanitise(route, response, values=values, identities={"main": "ph-main"})
    assert isinstance(clean, Response)
    assert clean.headers == (("content-type", "application/json"),)
    text = json.loads(clean.body)
    assert text["id"] == derived(HMAC_KEY, "gen-raw-77", "gen-")
    assert text["id"].startswith("gen-") and len(text["id"]) == 30
    assert (
        text["text"]
        == f"cust-1 uses ph-main and {base64.b64encode(b'ph-main').decode()}"
    )
    assert text["url"] == "x?cust-1"
    assert KEY.encode() not in clean.body and SUB.encode() not in clean.body
    not_json = Response(200, "OK", (("content-type", "text/plain"),), b"plain")
    assert sanitise(route, not_json, values=values) == Denied(
        "substitution_not_json", 502
    )
    wrong = Response(200, "OK", (("content-type", "application/json"),), b'{"id": 3}')
    assert sanitise(route, wrong, values=values) == Denied("substitution_type", 502)
    odd = Response(200, "OK", (("content-encoding", "br"),), b"x")
    assert sanitise(route, odd, values=values) == Denied("encoding_unsupported", 502)
    plain = table().routes[2]
    assert sanitise(plain, odd) == odd
    assert len(substitution_check(HMAC_KEY)) == 64


# DNS --------------------------------------------------------------------------------------


def reply(
    identifier: int,
    host: str,
    records: list[tuple[str, int, bytes]],
    flags: int = 0x8180,
) -> bytes:
    question = dns.query(identifier, host, dns.A)[12:]
    out = struct.pack(">HHHHHH", identifier, flags, 1, len(records), 0, 0) + question
    for owner, kind, data in records:
        out += dns._name(owner) + struct.pack(">HHIH", kind, 1, 60, len(data)) + data
    return out


def test_dns_answers_and_refused_addresses() -> None:
    data = reply(
        7,
        "a.test",
        [
            ("a.test", dns.CNAME, b"\x01b\x04test\x00"),
            ("b.test", dns.A, bytes([93, 184, 216, 34])),
        ],
    )
    assert dns.answer(data, 7, "A.test.", dns.A) == ["93.184.216.34"]
    for bad in [
        reply(8, "a.test", []),
        reply(7, "a.test", [], 0x8183),
        reply(7, "a.test", [], 0x8380),
        b"\0" * 5,
    ]:
        with pytest.raises(dns.Unanswered):
            dns.answer(bad, 7, "a.test", dns.A)
    for address in [
        "127.0.0.1",
        "10.1.2.3",
        "172.16.0.1",
        "192.168.1.1",
        "169.254.169.254",
        "100.64.0.1",
        "0.0.0.0",
        "224.0.0.1",
        "192.0.2.1",
        "::1",
        "fe80::1",
        "fd00:ec2::254",
        "::ffff:10.0.0.1",
        "64:ff9b::a9fe:a9fe",
        "2002:a9fe:a9fe::1",
        "not an address",
    ]:
        assert not dns.public(address), address
    assert dns.public("93.184.216.34") and dns.public("2606:2800:220:1::1")
    assert dns.private("10.20.0.5") and dns.private("fd12::1")
    assert not dns.private("fd00:ec2::254") and not dns.private("127.0.0.1")
    assert dns.resolvers(
        "# x\nnameserver 127.0.0.53\nnameserver fe80::1%eth0\nsearch y\n"
    ) == [
        "127.0.0.53",
        "fe80::1",
    ]


def test_dns_replies_out_of_bounds_resolve_nothing() -> None:
    """The hostile resolver's replies of the probes: each malformed one resolves
    nothing (the five that would give `TRAP` otherwise among them), and each embedded
    loopback address is refused."""
    for name in MALFORMED:
        if name == "length.test":  # well formed; its length prefix is the fault
            continue
        query = dns.query(7, name, dns.A)
        data = hostile(query, name)[2:]
        with pytest.raises(dns.Unanswered):
            dns.answer(data, 7, name, dns.A)
    for name, address in EMBEDDED.items():
        with pytest.raises(dns.Unanswered):
            dns.answer(hostile(dns.query(7, name, dns.A), name)[2:], 7, name, dns.A)
        data = hostile(dns.query(7, name, dns.AAAA), name)[2:]
        found = dns.answer(data, 7, name, dns.AAAA)
        assert found == [str(ipaddress.ip_address(address))]
        assert not dns.public(found[0]) and dns.first_public(found) is None


def test_a_name_is_255_bytes_at_most_and_its_pointers_lead_back() -> None:
    label = b"\x3fa" + b"x" * 62  # 64 bytes on the wire
    host = ".".join(["a" + "x" * 62] * 3 + ["b" * 61])  # 3 * 64 + 62 + 1 = 255
    data = reply(7, host, [(host, dns.A, bytes([93, 184, 216, 34]))])
    assert dns.answer(data, 7, host, dns.A) == ["93.184.216.34"]
    longer = host + "c"
    with pytest.raises(dns.Unanswered, match="255"):
        dns.answer(reply(7, longer, []), 7, longer, dns.A)
    question = dns.query(7, "a.test", dns.A)
    end = len(question)
    head = struct.pack(">HHHHHH", 7, 0x8180, 1, 1, 0, 0) + question[12:]
    record = struct.pack(">HHIH", 1, 1, 60, 4) + bytes(4)
    for owner in (
        struct.pack(">H", 0xC000 | end),  # to itself
        b"\x01a" + struct.pack(">H", 0xC000 | end),  # to the start of its part
        struct.pack(">H", 0xC000 | (end + 2 + 10 + 4)),  # forward
    ):
        with pytest.raises(dns.Unanswered, match="back"):
            dns.answer(head + owner + record + question[12:-4], 7, "a.test", dns.A)
    assert label  # the reply above is built from labels of this size


def test_a_hostile_reply_costs_the_broker_little() -> None:
    """A reply of 2,957 records, each naming a 30 KB name (0.25 s), is
    refused at its count and its name without reading them."""
    host = "a.example"
    body = bytearray(dns.query(7, host, dns.A))
    body[2:4] = struct.pack(">H", 0x8180)
    long_at = len(body)
    labels = b""
    while len(labels) < 30000:
        labels += bytes([63]) + b"x" * 63
    body += labels + b"\0" + struct.pack(">HHIH", 99, 1, 0, 0)
    count = 1
    while len(body) + 12 <= 65535:
        body += struct.pack(">H", 0xC000 | long_at) + struct.pack(">HHIH", 99, 1, 0, 0)
        count += 1
    for answers in (count, dns.MAX_RECORDS):
        body[6:8] = struct.pack(">H", answers)
        started = time.perf_counter()
        with pytest.raises(dns.Unanswered):
            dns.answer(bytes(body), 7, host, dns.A)
        assert time.perf_counter() - started < 0.01


def test_fuzz_dns_answers() -> None:
    seeds = [
        reply(
            7, "a.test", [("a.test", dns.A, bytes(4)), ("a.test", dns.AAAA, bytes(16))]
        )
    ]
    for data in mutations(seeds, 10000, 7):
        try:
            found = dns.answer(data, 7, "a.test", dns.A)
        except dns.Unanswered:
            continue
        assert found and all("." in item for item in found)


# The table of a lock ------------------------------------------------------------------


def test_policy_members_of_a_lock() -> None:
    network = {
        "routes": {
            "openrouter.ai": {
                "target": "real",
                "credentials": ["main"],
                "base": {"port": 18100},
                "duration_source": {"kind": "declared", "duration": "2"},
                "timeout": "300",
                "limits": {"requests": 20000, "bytes": "none"},
                "max_body": 1024,
                "methods": ["POST"],
                "paths": ["/api/v1/chat/completions"],
                "request_headers": ["Content-Type"],
                "query": [],
                "response_headers": ["content-type"],
                "substitutions": [
                    {
                        "value": "customer",
                        "placeholder": "cust-1",
                        "request": [{"body": "/user"}],
                    },
                    {"field": "/id", "derived": {"key": "ids", "prefix": "gen-"}},
                ],
            },
            "*": {"target": "deny"},
        }
    }
    routes = from_lock(
        network,
        {"agent": ["openrouter.ai", "*"]},
        identities={
            "main": {
                "use": "mediated",
                "scope": "openrouter.ai/api/v1/",
                "placeholder": "sk-or-1",
            },
            "customer": {"use": "substitution"},
        },
        needs={
            "agent": {
                "openrouter.ai": (
                    {"header": "Authorization", "prefix": "Bearer "},
                    ["main"],
                )
            }
        },
    )
    route = routes.routes[1]
    assert (route.max_body, route.requests, route.bytes, route.timeout) == (
        1024,
        20000,
        None,
        300,
    )
    assert route.request_headers == ("content-type",) and route.query == ()
    assert route.substitutions[1] == Substitution(field="/id", key="ids", prefix="gen-")
    assert routes.grant("agent-3", 1) == routes.grant("agent", 1)
    assert routes.grant("other", 1) is None
    assert routes.grant("agent", 1) == Grant(
        ("header", "authorization", "Bearer "), ("main",)
    )
    assert routes.identities["main"].covers("openrouter.ai", "/api/v1/chat/completions")
    assert routes.placeholders() == {"sk-or-1": "main", "cust-1": "customer"}
    assert RouteTable.from_document(routes.document()) == routes
    assert routes.routes[0].max_body == 64 << 20
    assert below("/a/b", "/a") and below("/a", "/a") and not below("/ab", "/a")
    assert below("/a/b", "/a/") and not below("/a", "/a/")


def test_a_destination_cannot_send_the_framework_condition_header() -> None:
    """Only the mediator names an AWERE condition; a reply's own
    `x-awere-network` is dropped at step 13, whole or streamed, so it can never pass
    for the framework's to a marked request."""
    from awere.network.policy import streaming
    from awere.network.table import Route

    route = Route(0, "plain.test", scheme="http")
    forged = Response(
        403,
        "Forbidden",
        (("x-awere-network", "route_denied"), ("content-type", "text/html")),
        b"<html>",
    )
    clean = sanitise(route, forged)
    assert isinstance(clean, Response)
    assert clean.headers == (("content-type", "text/html"),)
    head = Response(
        200,
        "OK",
        (("x-awere-network", "x"), ("content-type", "text/event-stream")),
        b"",
    )
    found = streaming(route, head)
    assert found is not None
    assert all(name != "x-awere-network" for name, _ in found[0].headers)


def _query_cases() -> list[dict[str, Any]]:
    from pathlib import Path

    vector = Path(__file__).parents[2] / "spec/vectors/network-1-query.json"
    return json.loads(vector.read_bytes())["cases"]


@pytest.mark.parametrize("case", _query_cases(), ids=lambda case: case["name"])
def test_query_allow_list_agrees_in_both_mediator_processes(
    case: dict[str, Any],
) -> None:
    given, expected = case["input"], case["expected"]
    credential = given.get("credential")
    request_positions = tuple(
        ("query", name, "") for name in given.get("substitutions", [])
    )
    route = Route(
        0,
        "api.test",
        host="api.test",
        credentialed=bool(credential or request_positions),
        methods=("GET",),
        paths=("/",),
        query=None if given["list"] is None else tuple(given["list"]),
        request_headers=(),
        identities=("k",) if credential else (),
        substitutions=(
            (
                Substitution(
                    value="sub", placeholder="placeholder", request=request_positions
                ),
            )
            if request_positions
            else ()
        ),
    )
    routes = RouteTable(
        (route,),
        {"a": (0,)},
        {"k": Identity("k", "placeholder", "api.test", "/")},
        {"a": {0: Grant(("query", credential, ""), ("k",))}} if credential else {},
    )
    target = "/?" + "&".join(given["items"])
    request = ask("GET", "https://api.test" + target, [("host", "api.test")])
    result = admit(routes, "a", PROXY_PORT, request)
    placed = place(
        routes, route, "a", "GET", target, (), b"", {"k": "real", "sub": "real"}
    )
    if "code" in expected:
        assert result == Denied(expected["code"], detail=expected["detail"])
        assert placed == "a query parameter is off the route's list"
    else:
        assert isinstance(result, Effective) and result.query == tuple(
            expected["items"]
        )
        assert isinstance(placed, Placed)


def test_query_denial_detail_reaches_the_journal_payload() -> None:
    from unittest.mock import Mock

    from awere.network.attempt import payload_of
    from awere.network.parsing import Parsing, _Execution, _RequestState
    from awere.network.serve import Holding

    recorder = Mock()
    mediator = Parsing(table(), Mock(), None, recorder)
    client = Mock()
    marker = _RequestState(marked=True)
    request = ask(
        "POST",
        "/v1/chat?q=1&unlisted=2",
        [("host", "ignored"), ("authorization", "Bearer ph-main")],
    )
    mediator._answered(
        client,
        marker,
        "a",
        18100,
        request,
        None,
        True,
        _Execution("a", "e1"),
        Holding(mediator.budget, "a"),
    )
    record = recorder.record.call_args.args[0]
    payload = payload_of(record, mediator.table, Mock(), t=0)
    assert payload["outcome"] == "denied"
    assert payload["code"] == "query_not_allowed"
    assert payload["detail"] == "unlisted"
    assert b"403" in client.sendall.call_args.args[0]


@pytest.mark.parametrize(
    "types",
    [
        ("text/plain",),
        ("application/json",),
        ("text/event-stream",),
        (),
        ("",),
        ("invalid",),
        ("application/octet-stream", "text/plain"),
        ("image/jpeg, text/plain",),
        ("image/*",),
        ("image/jpeg; broken",),
    ],
)
def test_scrub_uses_original_type_before_filtering(types: tuple[str, ...]) -> None:
    route = Route(1, "key.test", credentialed=True, response_headers=())
    keys = {"values": {"k": "blueberry"}, "identities": {"k": "fruit"}}
    response = Response(
        200, "OK", tuple(("content-type", t) for t in types), b'"blueberry"'
    )
    assert sanitise(route, response, **keys) == Response(200, "OK", (), b'"fruit"')
    found = policy.streaming(route, response, **keys)
    assert found and not found[0].headers and found[1] is not None
    scrubber = found[1]
    assert (
        scrubber.push(b"blue") + scrubber.push(b"berry") + scrubber.flush() == b"fruit"
    )


@pytest.mark.parametrize("window", [-15, *range(8, 16)])
def test_decode_deflate_windows_and_limits(window: int) -> None:
    import zlib

    def decoded(data: bytes, limit: int = 5) -> Response | Denied:
        return policy.decode(
            Response(200, "OK", (("content-encoding", "deflate"),), data), limit, True
        )

    compressor = zlib.compressobj(wbits=window if window != 8 else 9)
    data = compressor.compress(b"short") + compressor.flush()
    if window == 8:
        # zlib's compressor promotes 8 to 9. This tiny stream needs no history.
        data = b"\x08\x1d" + data[2:]
    if window == -15:
        # A raw stored block may have 0x78 as its first byte too.
        assert decoded(b"\x78\x05\x00\xfa\xffshort\x03\x00") == Response(
            200, "OK", (), b"short"
        )
    assert decoded(data) == Response(200, "OK", (), b"short")
    assert decoded(data, 4) == Denied("body_too_large", 502)
    for broken in (data[:-1], data + b"junk", data + data):
        assert decoded(broken) == Denied("decoding_failed", 502)


def test_decode_consumes_all_members_under_one_limit() -> None:
    def decoded(data: bytes, limit: int = 11) -> Response | Denied:
        return policy.decode(
            Response(200, "OK", (("content-encoding", "gzip"),), data), limit, True
        )

    first, second = gzip.compress(b"first"), gzip.compress(b"second")
    assert decoded(first + second) == Response(200, "OK", (), b"firstsecond")
    assert decoded(first + second, 10) == Denied("body_too_large", 502)
    for tail in (b"junk", second[:-1]):
        assert decoded(first + tail) == Denied("decoding_failed", 502)


def test_field_array_indices_are_ascii_and_bounded() -> None:
    for token in ("٠", "²", "00", "1" * 5000):
        assert not list(jsonread.resolve([1], "/" + token))


def test_binary_decision_survives_header_removal_and_substitution() -> None:
    route = Route(1, "key.test", credentialed=True, response_headers=())
    keys = {"values": {"k": "blueberry"}, "identities": {"k": "fruit"}}
    binary = Response(
        200, "OK", (("content-type", 'image/png; name="sample"'),), b"blueberry"
    )
    assert sanitise(route, binary, **keys) == Response(200, "OK", (), binary.body)
    assert policy.streaming(route, binary, **keys) == (
        Response(200, "OK", (), b""),
        None,
    )
    # Scrubbing the type itself must not reclassify the stream.
    rewriting = Route(1, "key.test", credentialed=True)
    response = Response(200, "OK", (("content-type", "text/plain"),), b"text")
    found = policy.streaming(
        rewriting, response, values={"k": "text"}, identities={"k": "image"}
    )
    assert found and found[0].headers == (("content-type", "image/plain"),)
    assert found[1] is not None
    assert found[1].push(b"text") + found[1].flush() == b"image"


def test_connection_nominations_override_header_policy() -> None:
    from awere.network.policy import streaming

    route = Route(
        0,
        "api.test",
        host="api.test",
        request_headers=("x-remove", "x-retain"),
        response_headers=("x-remove", "x-retain"),
    )
    routes = RouteTable((route,), {"a": (0,)})
    headers = (
        ("connection", "close, X-Remove"),
        ("x-remove", "local"),
        ("x-retain", "end-to-end"),
    )
    effective = admit(
        routes,
        "a",
        PROXY_PORT,
        ask("GET", "https://api.test/", [("host", "api.test"), *headers]),
    )
    assert isinstance(effective, Effective)
    assert effective.headers == (("x-retain", "end-to-end"),)
    reply = Response(200, "", headers, b"")
    clean = sanitise(route, reply)
    assert isinstance(clean, Response)
    streamed = streaming(route, reply)
    assert streamed is not None
    assert clean.headers == streamed[0].headers == effective.headers


def test_connection_nominated_authentication_header_cannot_supply_a_placeholder() -> (
    None
):
    effective = admit(
        table(),
        "a",
        18100,
        chat("Bearer ph-main", extra=[("connection", "authorization")]),
    )
    assert isinstance(effective, Denied)
    assert effective.code == "credential_placeholder_required"


@pytest.mark.parametrize("nominated", [False, True])
def test_substitution_only_header_placement_uses_its_declared_position(
    nominated: bool,
) -> None:
    route = Route(
        0,
        "api.test",
        host="api.test",
        methods=("POST",),
        paths=("/",),
        request_headers=(),
        credentialed=True,
        substitutions=(
            Substitution(
                value="customer",
                placeholder="cust-1",
                request=(("header", "x-customer", ""),),
            ),
        ),
    )
    routes = RouteTable((route,), {"a": (0,)})
    headers = [("host", "api.test"), ("x-customer", "cust-1")]
    if nominated:
        headers.append(("connection", "X-Customer"))
    effective = admit(
        routes, "a", PROXY_PORT, ask("POST", "https://api.test/", headers)
    )
    assert isinstance(effective, Effective)
    placed = place(
        routes, route, "a", "POST", "/", effective.headers, b"", {"customer": SUB}
    )
    if nominated:
        assert effective.headers == ()
        assert isinstance(placed, Placed) and placed.headers == ()
    else:
        assert isinstance(placed, Placed) and placed.headers == (("x-customer", SUB),)


@pytest.mark.parametrize("nominated", [False, True])
def test_unsupported_content_coding_requires_its_header(nominated: bool) -> None:
    route = Route(0, "api.test")
    headers = (("content-encoding", "unknown"),)
    if nominated:
        headers += (("connection", "CoNtEnT-EnCoDiNg"),)
    reply = Response(200, "", headers, b"encoded")
    clean = sanitise(route, reply)
    if nominated:
        assert clean == Denied("encoding_unsupported", 502)
    else:
        assert clean == reply


@pytest.mark.parametrize(
    ("option", "upgrade", "close"),
    [
        ("x-upgrade, x-close", False, False),
        ("x-option, UpGrAdE", True, False),
        (" x-close,\tCLOSE ", False, True),
    ],
)
def test_connection_decisions_use_options_not_substrings(
    monkeypatch: pytest.MonkeyPatch, option: str, upgrade: bool, close: bool
) -> None:
    from unittest.mock import Mock

    from awere.network import parsing
    from awere.network.upstream import _reusable

    raw = f"GET / HTTP/1.1\r\nHost: api.test\r\nConnection: {option}\r\n\r\n".encode()
    if upgrade:
        assert refused(raw) == "upgrade_refused"
    else:
        request(raw)
    headers = (("connection", option),)
    assert _reusable(Response(200, "", headers, b""), False, 0) is not close
    process = parsing.Parsing(RouteTable(()), Mock(), None, Mock())
    answered = Mock(return_value=True)
    monkeypatch.setattr(process, "_answered", answered)
    assert process._serve(
        Mock(),
        Mock(),
        parsing._RequestState(),
        "a",
        PROXY_PORT,
        Request("GET", "/", headers, b""),
    )
    assert answered.call_args.args[6] is close
