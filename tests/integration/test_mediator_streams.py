"""Streamed replies through the mediator's confined processes (S9 9.6.8 step 15).
A reply without a length reaches its client in segments while
it arrives, each journaled as a `segment` record before it is released; on a
credentialed route each segment is scrubbed, a value split across two segments
included; a reply that ends within its first batch is released whole, as before."""

from __future__ import annotations

import socket
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from awere.network.confine import MINIMUM_ABI, Role, landlock_abi
from awere.network.mediator import Mediator
from awere.network.segments import BATCH_SECONDS
from awere.network.table import PROXY_PORT
from awere.network.wire import Message
from tests.integration.test_mediator import KEYED, PLAIN, SECRET, listeners, table
from tests.support.network_servers import Authority, Destination, Part, Receipts

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        sys.platform != "linux" or landlock_abi() < MINIMUM_ABI,
        reason=f"the mediator needs Landlock ABI {MINIMUM_ABI}",
    ),
]

EVENTS = [b"data: one\n\n", b"data: two\n\n", b"data: three\n\n"]
PAUSE = 0.6
HALF = len(SECRET) // 2
SPLIT = [
    b"data: " + b"x" * 100 + SECRET[:HALF].encode(),
    SECRET[HALF:].encode() + b"\n\n",
    b"data: " + b"y" * 100 + b"\n\n",
]
"""Three parts with a credential split across the first two."""


LONG = b"data: " + b"z" * 200 + b"\n\n"
"""An event longer than what the scrub holds back."""


def _abort() -> None:
    raise ConnectionError("the stream breaks off")


def events(
    seen: dict[str, object], receipts: Receipts
) -> tuple[int, list[tuple[str, str]], list[Part]]:
    """Server-sent events, `PAUSE` apart; on `/split` the secret is cut in two
    across them, each part sent once the client has the last; on `/fast` all at
    once; on `/close` ended by the close; on `/drain` the first event, and the
    others once the client's connection has ended."""
    headers = [("content-type", "text/event-stream")]
    path = str(seen["path"])
    if path == "/fast":
        return 200, headers, [(0.0, item) for item in EVENTS]
    if path == "/drain":
        rest: list[Part] = [(0.0, item) for item in EVENTS[1:]]
        return 200, headers, [(0.0, EVENTS[0]), (0.0, lambda: receipts.wait(2)), *rest]
    if path.startswith("/v1/broken"):
        raise ConnectionError("no answer")  # the server closes: a failure, no stream
    if path.startswith("/v1/cut"):
        return 200, headers, [(PAUSE, LONG), (PAUSE, _abort)]
    if path.startswith("/v1/split"):
        return 200, headers, receipts.after(SPLIT)
    if path == "/close":
        headers.append(("connection", "close"))
    return 200, headers, [(PAUSE, item) for item in EVENTS]


@pytest.fixture
def receipts() -> Receipts:
    return Receipts()


@pytest.fixture
def running(
    tmp_path: Path, receipts: Receipts
) -> Iterator[tuple[Mediator, dict[int, int], list]]:
    pytest.importorskip("cryptography")
    ca = Authority(tmp_path)

    def answer(
        seen: dict[str, object],
    ) -> tuple[int, list[tuple[str, str]], list[Part]]:
        return events(seen, receipts)

    plain = Destination(answer)
    keyed = Destination(answer, tls=ca, names=("key.test",))
    mediator = Mediator(table((plain.port, keyed.port)), {"k": SECRET}, trust=ca.pem)
    journaled: list[tuple[Role, Message]] = []

    def sink(role: Role, message: Message) -> None:
        journaled.append((role, message))

    mediator.sink = sink
    mediator.start()
    made, ports = listeners((PROXY_PORT, PLAIN, KEYED))
    mediator.listen("a", made)
    yield mediator, ports, journaled
    receipts.release()
    mediator.shutdown()
    plain.close()
    keyed.close()


def chunks(
    port: int, request: bytes, receipts: Receipts | None = None
) -> tuple[bytes, list[tuple[float, bytes]], bool]:
    """The head of the reply, each chunk with the seconds after the request when it
    was whole, and whether the body ended with its last chunk; a reply with a length
    is one chunk. Each chunk is counted in `receipts` when it is whole."""
    with socket.create_connection(("127.0.0.1", port), timeout=20) as client:
        began = time.monotonic()
        client.sendall(request)
        data = bytearray()
        found: list[tuple[float, bytes]] = []
        head = b""
        while True:
            piece = client.recv(65536)
            now = time.monotonic() - began
            data += piece
            if not head and b"\r\n\r\n" in data:
                head, _, rest = bytes(data).partition(b"\r\n\r\n")
                data = bytearray(rest)
                if b"content-length" in head.lower():
                    length = int(head.lower().split(b"content-length: ")[1].split()[0])
                    while len(data) < length:
                        data += client.recv(65536)
                    return head, [(time.monotonic() - began, bytes(data))], True
            while head:
                size, crlf, rest = bytes(data).partition(b"\r\n")
                if not crlf:
                    break
                length = int(size, 16)
                if len(rest) < length + 2:
                    break
                if length == 0:
                    return head, found, True
                found.append((now, rest[:length]))
                data = bytearray(rest[length + 2 :])
                if receipts is not None:
                    receipts.received(len(found))
            if not piece:
                return head, found, False


def phases(journaled: list, network: int | None = None) -> list[tuple[str, bytes]]:
    return [
        (m.text("phase"), m.data("response_body"))
        for _, m in journaled
        if network is None or m.integer("network") == network
    ]


def test_a_stream_reaches_its_client_in_segments_each_journaled_first(
    running: tuple[Mediator, dict[int, int], list],
) -> None:
    mediator, ports, journaled = running
    mediator.begin("a", "e1")
    head, found, complete = chunks(
        ports[PLAIN], b"GET /sse HTTP/1.1\r\nHost: a\r\n\r\n"
    )
    assert complete and b"transfer-encoding: chunked" in head
    assert b"".join(part for _, part in found) == b"".join(EVENTS)
    assert [part for _, part in found] == EVENTS  # one segment an event
    # the first event long before the last
    assert found[-1][0] - found[0][0] > PAUSE * (len(EVENTS) - 1) * 0.8
    assert found[0][0] < PAUSE + BATCH_SECONDS + 0.4
    recorded = phases(journaled)
    assert [phase for phase, _ in recorded] == [
        "intent",
        "segment",
        "segment",
        "settled",
    ]
    settlement = journaled[-1][1]
    assert (
        0
        < settlement.integer("arrival")
        < settlement.integer("end")
        <= settlement.integer("released")
    )
    assert [body for _, body in recorded[1:3]] == EVENTS[:2]
    assert recorded[-1][1] == b"".join(EVENTS)  # the whole body, the last after it
    mediator.end("e1", "advanced")


def test_a_fast_stream_is_released_whole_and_a_close_ends_a_stream(
    running: tuple[Mediator, dict[int, int], list],
) -> None:
    mediator, ports, journaled = running
    mediator.begin("a", "e1")
    head, found, complete = chunks(
        ports[PLAIN], b"GET /fast HTTP/1.1\r\nHost: a\r\n\r\n"
    )
    assert complete and b"content-length" in head and len(found) == 1
    assert [phase for phase, _ in phases(journaled)] == ["intent", "settled"]
    journaled.clear()
    head, found, complete = chunks(
        ports[PLAIN], b"GET /close HTTP/1.1\r\nHost: a\r\n\r\n"
    )
    assert complete and [part for _, part in found] == EVENTS
    assert [phase for phase, _ in phases(journaled)].count(
        "segment"
    ) == 2  # the last after the settlement
    mediator.end("e1", "advanced")


def test_a_credential_split_across_segments_is_scrubbed(
    running: tuple[Mediator, dict[int, int], list], receipts: Receipts
) -> None:
    mediator, ports, journaled = running
    mediator.begin("a", "e1")
    request = (
        b"POST /v1/split HTTP/1.1\r\nHost: a\r\nAuthorization: Bearer ph-k\r\n"
        b"Content-Length: 0\r\n\r\n"
    )
    head, found, complete = chunks(ports[KEYED], request, receipts)
    assert complete and b"transfer-encoding: chunked" in head
    body = b"".join(part for _, part in found)
    assert body == b"".join(SPLIT).replace(SECRET.encode(), b"ph-k")
    # One segment a part, as the destination waits: the first released before the
    # value was whole.
    assert len(found) == 3
    recorded = phases(journaled)
    assert [phase for phase, _ in recorded].count("segment") >= 2
    for _, data in recorded:
        assert SECRET[:HALF].encode() not in data and SECRET[HALF:].encode() not in data
    mediator.end("e1", "advanced")


def test_the_end_of_an_execution_mid_stream_drains_it(
    running: tuple[Mediator, dict[int, int], list], receipts: Receipts
) -> None:
    """The execution ends once the client has the first event; the destination sends
    the others only after the end has closed the client's connection, so they reach
    the mediator during the drain, however late either side runs."""
    mediator, ports, journaled = running
    mediator.begin("a", "e1")
    got: list[tuple[bytes, list[tuple[float, bytes]], bool]] = []

    def read() -> None:
        try:
            got.append(
                chunks(
                    ports[PLAIN], b"GET /drain HTTP/1.1\r\nHost: a\r\n\r\n", receipts
                )
            )
        finally:
            receipts.release()  # the client's connection has ended

    reader = threading.Thread(target=read)
    reader.start()
    receipts.wait(1)
    settled = mediator.end("e1", "advanced")
    reader.join()
    assert [item.outcome for item in settled] == ["not_delivered"]
    _, found, complete = got[0]
    assert not complete and [part for _, part in found] == EVENTS[:1]
    recorded = phases(journaled)
    assert [phase for phase, _ in recorded] == ["intent", "segment", "settled"]
    assert recorded[-1][1] == b"".join(EVENTS)


def test_a_credentialed_failure_is_denied_and_a_broken_stream_ends_cut(
    running: tuple[Mediator, dict[int, int], list],
) -> None:
    mediator, ports, journaled = running
    mediator.begin("a", "e1")
    keyed = b"Host: a\r\nAuthorization: Bearer ph-k\r\nContent-Length: 0\r\n\r\n"
    head, found, complete = chunks(
        ports[KEYED], b"POST /v1/broken HTTP/1.1\r\n" + keyed
    )
    assert head == b"" and found == [] and not complete
    journaled.clear()
    head, found, complete = chunks(ports[KEYED], b"POST /v1/cut HTTP/1.1\r\n" + keyed)
    assert not complete and b"transfer-encoding: chunked" in head
    ((_, released),) = found  # all but what the scrub held back, then the cut
    assert LONG.startswith(released) and len(released) < len(LONG)
    settled = [m for _, m in journaled if m.text("phase") == "settled"]
    assert [m.text("outcome") for m in settled] == ["failed"]
    assert settled[0].data("response_body") == released
    assert settled[0].integer("resolved") == 0
    mediator.end("e1", "advanced")
