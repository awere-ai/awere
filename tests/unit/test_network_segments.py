"""Streamed replies in pure code (spec S9 9.6.8 step 15 and S7 7.7.1): the
scrub of a body that arrives in parts, which never releases a value in pieces; which
replies stream; the batch rule of a `Streamer`; the framing of a reply in segments; and
the framework's checks of `segment` records and of the settlement that follows them."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import random
import time
from fractions import Fraction
from pathlib import Path
from typing import Any, cast
from urllib.parse import quote

from awere.network.attempt import NetworkAttempt
from awere.network.confine import Role
from awere.network.http import (
    Response,
    parse_response,
    segmented,
)
from awere.network.policy import Scrubber, _replace, streaming
from awere.network.segments import BATCH_SECONDS, Streamer
from awere.network.table import Route, RouteTable, Substitution
from awere.network.wire import Message, record

KEY = "sk-live-" + "k7" * 12
FORMS = [
    KEY.encode(),
    base64.b64encode(KEY.encode()),
    quote(KEY, safe="").encode(),
]
PAIRS = [
    (KEY.encode(), b"ph"),
    (base64.b64encode(KEY.encode()), base64.b64encode(b"ph")),
]


def test_a_value_cut_anywhere_is_scrubbed_whole_and_never_released_in_pieces() -> None:
    chooser = random.Random(7)
    for _ in range(300):
        parts = [
            bytes(chooser.choice(b"abc \n") for _ in range(chooser.randrange(0, 40)))
            for _ in range(6)
        ]
        body = b"".join(
            part + (chooser.choice(FORMS[:2]) if chooser.random() < 0.5 else b"")
            for part in parts
        )
        cuts = sorted(chooser.sample(range(len(body) + 1), min(5, len(body) + 1)))
        scrubber = Scrubber(PAIRS)
        released = []
        last = 0
        for cut in [*cuts, len(body)]:
            released.append(scrubber.push(body[last:cut]))
            last = cut
        released.append(scrubber.flush())
        # a value cut between two parts would survive in the joined output
        assert b"".join(released) == _replace(body, [], PAIRS)
        assert all(KEY.encode() not in piece for piece in released)


def test_overlapping_forms_are_replaced_as_the_whole_body_pass_does() -> None:
    """With `ab` -> X and `bcd` -> Y, every split of `abcd` gives the
    whole-body result `aY`; random bodies of overlapping forms agree for any cuts."""
    pairs = [(b"ab", b"X"), (b"bcd", b"Y")]
    assert _replace(b"abcd", [], pairs) == b"aY"
    for cut in range(5):
        scrubber = Scrubber(pairs)
        parts = scrubber.push(b"abcd"[:cut]) + scrubber.push(b"abcd"[cut:])
        assert parts + scrubber.flush() == b"aY"
    overlapping = [(b"abc", b"1"), (b"cde", b"2"), (b"bcdef", b"3"), (b"fa", b"4")]
    chooser = random.Random(11)
    for _ in range(400):
        body = bytes(chooser.choice(b"abcdef") for _ in range(chooser.randrange(60)))
        cuts = sorted(chooser.sample(range(len(body) + 1), min(6, len(body) + 1)))
        scrubber = Scrubber(overlapping)
        released, last = [], 0
        for cut in [*cuts, len(body)]:
            released.append(scrubber.push(body[last:cut]))
            last = cut
        released.append(scrubber.flush())
        assert b"".join(released) == _replace(body, [], overlapping)


def test_which_replies_stream() -> None:
    plain = Route(0, "plain.test", response_headers=("content-type",))
    keyed = Route(1, "key.test", credentialed=True, identities=("k",))
    fielded = Route(
        2,
        "field.test",
        credentialed=True,
        substitutions=(Substitution(field="/id", key="ids", prefix="g-"),),
    )
    sse = (("content-type", "text/event-stream"), ("x-other", "1"))
    head = Response(200, "OK", sse, b"")
    found = streaming(plain, head)
    assert found is not None and found[1] is None
    assert found[0].headers == (("content-type", "text/event-stream"),)
    found = streaming(keyed, head, values={"k": KEY}, identities={"k": "ph"})
    assert found is not None and isinstance(found[1], Scrubber)
    binary = Response(200, "OK", (("content-type", "application/octet-stream"),), b"")
    found = streaming(keyed, binary, values={"k": KEY}, identities={"k": "ph"})
    assert found is not None and found[1] is None  # a body that is not text
    coded = Response(200, "OK", (*sse, ("content-encoding", "gzip")), b"")
    assert streaming(plain, coded) is None  # read whole, decoded as before
    assert streaming(fielded, head, values={"ids": KEY}) is None


def test_a_streamer_cuts_segments_by_time_and_keeps_the_rest_for_the_settlement() -> (
    None
):
    emitted: list[tuple[float, bytes]] = []
    began = time.monotonic()

    def emit(segment: Response) -> tuple[bool, bool]:
        emitted.append((time.monotonic() - began, segment.body))
        return True, True

    head = Response(200, "OK", (("content-type", "text/event-stream"),), b"")
    streamer = Streamer(head, emit, None)
    body = bytearray()
    for part in (b"one ", b"two ", b"three"):
        body += part
        streamer.feed(body)
        time.sleep(BATCH_SECONDS * 3)
    body += b" four"
    streamer.feed(body)
    streamer.finish()  # the last part is not released by the streamer
    assert [data for _, data in emitted] == [b"one ", b"two ", b"three"]
    assert all(at >= BATCH_SECONDS * 0.9 for at, _ in emitted)
    assert streamer.offsets == [0, 4, 8] and streamer.released == 13
    assert streamer.body(bytes(body) + b"!") == b"one two three four!"

    quiet = Streamer(head, emit, None)
    quiet.feed(b"all at once")
    quiet.finish()  # within its first batch: released whole, as before
    assert not quiet.streamed and quiet.body(b"all at once") == b"all at once"


def test_a_source_s_segments_are_paced_over_all_its_streams() -> None:
    """A drip on many streams journals no more segments a second than
    the source's budget allows; the bytes held back go into later segments."""
    from awere.network.segments import SegmentBudget

    budget = SegmentBudget(rate=4)
    emitted: list[bytes] = []
    lock = __import__("threading").Lock()

    def emit(segment: Response) -> tuple[bool, bool]:
        with lock:
            emitted.append(segment.body)
        return True, True

    head = Response(200, "OK", (("content-type", "text/event-stream"),), b"")
    streamers = [Streamer(head, emit, None, lambda: budget.wait("a")) for _ in range(3)]
    fed = [bytearray() for _ in streamers]
    started = time.monotonic()
    while time.monotonic() - started < 1.0:
        for data, streamer in zip(fed, streamers, strict=True):
            data += b"x"
            streamer.feed(data)
        time.sleep(0.01)
    for streamer in streamers:
        streamer.finish()
    # unpaced, three streams would give about 30 segments in the second
    assert 4 <= len(emitted) <= 4 + 4 + 2
    assert sum(len(body) for body in emitted) <= sum(len(data) for data in fed)


def test_a_client_that_goes_stops_the_segments_not_the_body() -> None:
    calls: list[bytes] = []

    def emit(segment: Response) -> tuple[bool, bool]:
        calls.append(segment.body)
        return True, False  # journaled, then the client was gone

    streamer = Streamer(Response(200, "OK", (), b""), emit, None)
    streamer.feed(b"abc")
    time.sleep(BATCH_SECONDS * 3)
    streamer.feed(b"abcdef")
    time.sleep(BATCH_SECONDS * 3)
    streamer.finish()
    assert calls == [b"abc"] and streamer.gone and streamer.released == 3
    assert (
        streamer.released_body() == b"abc" and streamer.body(b"abcdefg") == b"abcdefg"
    )


def test_a_reply_in_segments_is_chunked_and_one_that_failed_has_no_last_chunk() -> None:
    data = segmented(200, (("content-type", "text/plain"),), b"onetwo", (0, 3))
    response, taken = cast(tuple[Response, int], parse_response(data, 1 << 20))
    assert response.body == b"onetwo" and taken == len(data)
    assert data.endswith(b"3\r\none\r\n3\r\ntwo\r\n0\r\n\r\n")
    cut = segmented(200, (), b"onetwo", (0, 3), complete=False)
    assert not cut.endswith(b"0\r\n\r\n")


class _Ends:
    def begin(self, source: str, execution: str, lookup: bool = False) -> None:
        pass

    def end(self, execution: str, cause: str) -> tuple[()]:
        return ()


def _segment(number: int, body: bytes, status: int = 200, **more: Any) -> Message:
    return record(
        network=number,
        phase="segment",
        source="a",
        execution="a:1",
        route=1,
        status=status,
        response_headers=((b"content-type", b"text/event-stream"),),
        response_body=body,
        start=1,
        **more,
    )


def _settled(number: int, body: bytes, outcome: str = "ok") -> Message:
    return record(
        network=number,
        phase="settled",
        source="a",
        execution="a:1",
        route=1,
        scheme="http",
        host="plain.test",
        port=80,
        method="GET",
        target="/",
        outcome=outcome,
        status=200,
        response_headers=((b"content-type", b"text/event-stream"),),
        response_body=body,
        start=1,
        end=2,
    )


def test_the_framework_journals_segments_and_their_offsets_in_the_settlement(
    tmp_path: Path,
) -> None:
    from awere.attempt.bodies import NetworkBodies
    from awere.attempt.records import NETWORK, Record
    from awere.attempt.replay_checks import ReplayChecks
    from awere.storage.objects.store import LocalObjectStore

    objects = LocalObjectStore(tmp_path)
    bodies = NetworkBodies(objects, full=True)
    table = RouteTable(
        (Route(0, "plain.test", "http", "plain.test", 80, duration=Fraction(1)),),
        {"a": (0,)},
    )
    written: list[tuple[dict[str, object], bool]] = []
    puts: list[bytes] = []

    def put(data: bytes) -> dict[str, object]:
        puts.append(data)
        return dict(bodies.body(data))

    async def intent(number: int) -> None:
        await network._journal(
            Role.PARSING,
            record(
                network=number,
                phase="intent",
                source="a",
                execution="a:1",
                route=1,
                scheme="http",
                host="plain.test",
                port=80,
                method="GET",
                target="/",
                start=1,
            ),
        )

    network = NetworkAttempt(table, 10, cast(Any, _Ends()))
    network.attach(lambda payload, durable: written.append((payload, durable)), put)

    async def run() -> list[str]:
        network._loop = asyncio.get_running_loop()
        await network.begin("a", "a:1", 3)
        await intent(1)
        await network._journal(Role.PARSING, _segment(1, b"one "))
        await network._journal(Role.PARSING, _segment(1, b"two "))
        await network._journal(Role.PARSING, _settled(1, b"one two three"))
        await intent(2)
        await network._journal(Role.PARSING, _segment(2, b"abc"))
        await network._journal(Role.PARSING, _settled(2, b"abcdef", "not_delivered"))
        await intent(3)
        problems = []
        for role, message in (
            (Role.CREDENTIAL, _segment(3, b"x")),  # not its route
            (Role.PARSING, _segment(3, b"")),  # no bytes
        ):
            try:
                network._accept(role, message)
            except ValueError as error:
                problems.append(str(error))
        await intent(4)
        await network._journal(Role.PARSING, _segment(4, b"abc"))
        for message in (
            _segment(4, b"d", status=201),  # another head
            _settled(4, b"xbcdef"),  # does not begin with its segments
        ):
            try:
                network._accept(Role.PARSING, message)
            except ValueError as error:
                problems.append(str(error))
        return problems

    problems = asyncio.run(run())
    assert len(problems) == 4
    payloads = [payload for payload, _ in written]
    segments = [p for p in payloads if p["phase"] == "segment"]
    assert [(p["network"], p["offset"]) for p in segments] == [
        (1, 0),
        (1, 4),
        (2, 0),
        (4, 0),
    ]
    assert segments[0]["t"] == 3 and segments[0]["route"] == "plain.test"
    # the head once, in the first segment; the bytes once, as the body
    assert segments[0]["response"] == {
        "status": 200,
        "headers": [["content-type", "text/event-stream"]],
    }
    assert "response" not in segments[1] and segments[1]["size"] == 4
    assert segments[1]["digest"] == "sha256:" + hashlib.sha256(b"two ").hexdigest()
    assert puts == [b"one two three", b"abcdef"]
    settled = [p for p in payloads if p["phase"] == "settled"]
    responses = [cast(dict[str, Any], p["response"]) for p in settled]
    assert responses[0]["segments"] == [0, 4, 8]  # the rest released after it
    assert responses[0]["body"]["size"] == 13
    assert responses[1]["segments"] == [0]  # not delivered: those journaled
    assert settled[0]["charge"] == {"duration": "1"}
    checks = ReplayChecks(
        lambda: 10, lambda _: None, lambda _: None, None, objects=objects
    )
    for i, payload in enumerate(payloads, 1):
        checks.apply(i, Record(NETWORK, payload), None)


def test_a_duration_that_fails_is_recorded_as_the_client_saw_it_and_reused() -> None:
    """A latency model that fails gives the client a 502, so
    the settlement holds no response, and a streamed reply ends after its segments,
    so it holds those only; replay serves the failure again, uncomputed."""
    from awere.network.attempt import Serving
    from awere.network.replay import Occurrences, entry_of
    from awere.network.table import from_lock

    table = from_lock(
        {
            "routes": {
                "m.test": {
                    "target": "real",
                    "duration_source": {"kind": "declared", "model": {"package": "m"}},
                }
            }
        },
        {"a": ["m.test"]},
        packages={"m": [8090]},
        models={"m": ("sha256:" + "3" * 64, (8090, "/d", {}))},
    )
    written: list[dict[str, object]] = []
    puts: list[bytes] = []

    def put(data: bytes) -> dict[str, object]:
        puts.append(data)
        digest = "sha256:" + hashlib.sha256(data).hexdigest()
        return {"digest": digest, "media_type": "x", "size": len(data)}

    attempt = NetworkAttempt(table, 10, cast(Any, _Ends()))
    attempt.attach(lambda payload, durable: written.append(payload), put)
    asked: dict[str, Any] = {
        "scheme": "https",
        "host": "m.test",
        "port": 443,
        "method": "GET",
        "target": "/",
    }

    def one(number: int, phase: str, execution: str = "a:1", **more: Any) -> Message:
        return record(
            network=number,
            phase=phase,
            source="a",
            execution=execution,
            route=1,
            start=1,
            **more,
        )

    head: dict[str, Any] = {
        "status": 200,
        "response_headers": ((b"content-type", b"text/plain"),),
    }
    failed = "latency_model_failed"

    async def run() -> Message | None:
        attempt._loop = asyncio.get_running_loop()
        await attempt.begin("a", "a:1", 0)
        await attempt._journal(Role.PARSING, one(1, "intent", **asked))
        await attempt._journal(
            Role.PARSING,
            one(1, "settled", outcome="ok", end=2, response_body=b"r", **asked, **head),
        )
        await attempt._release(Role.PARSING, one(1, "release", code=failed))
        await attempt._journal(Role.PARSING, one(2, "intent", **asked))
        await attempt._journal(
            Role.PARSING, one(2, "segment", response_body=b"one ", **head)
        )
        await attempt._journal(
            Role.PARSING,
            one(2, "settled", outcome="ok", end=2, response_body=b"one two", **asked, **head),
        )  # fmt: skip
        await attempt._release(Role.PARSING, one(2, "release", code=failed))
        await attempt.end("a", "a:1", "advanced")
        listed = [entry_of(written[1], "1", lambda ref: b"")]
        served = Serving(
            "retry", Occurrences.of([e for e in listed if e]), lambda r: b""
        )
        await attempt.begin("a", "a:2", 5, serving=served)
        answer = await attempt._answer(Role.PARSING, one(3, "lookup", "a:2", **asked))
        await attempt._release(Role.PARSING, one(3, "release", "a:2"))
        assert answer is None or isinstance(answer, Message)
        return answer

    answer = asyncio.run(run())
    plain, streamed, again = [p for p in written if p["phase"] == "settled"]
    assert plain["outcome"] == "failed" and plain["code"] == failed
    assert plain["response"] is None and plain["charge"] is None
    response = cast(dict[str, Any], streamed["response"])
    assert streamed["outcome"] == "failed" and response["segments"] == [0]
    assert cast(dict[str, int], streamed["bytes"])["response"] == 4
    assert response["body"]["size"] == 4 and b"one " in puts  # the released prefix
    assert b"one two" not in puts
    assert answer is not None and answer.text("verdict") == "deny"
    assert answer.integer("known") == 1 and answer.text("code") == failed
    assert again["outcome"] == "failed" and again["charge"] is None


def test_a_packages_live_and_recorded_requests_use_the_attempts_last_commit() -> None:
    from awere.network.attempt import _Open

    table = RouteTable(
        (Route(0, "out.test", target="deny", scheme="http"),),
        {"site": (0,)},
        packages={"site": (8080,)},
    )
    network = NetworkAttempt(table, 10, cast(Any, None))
    network.attach(lambda payload, durable: None, lambda data: {})
    network.last_commit = 37
    message = record(
        network=1,
        source="site",
        execution="",
        route=1,
        phase="settled",
        outcome="denied",
        code="route_denied",
        start=1,
        end=1,
    )
    live, _ = network._accept(Role.PARSING, message)
    recorded = network._base(message, _Open("site", None))
    assert live["execution"] is recorded["execution"] is None
    assert live["t"] == recorded["t"] == 37
