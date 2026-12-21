"""The mediator's pure code (Architecture §7, Mediator processes and record release): the wire forms, the route table, the
filters as programs and the checks of the broker and the credential process."""

from __future__ import annotations

import errno
import hashlib
import os
import random
import socket
import struct
import threading
import time
from fractions import Fraction
from typing import Any, cast

import pytest

from awere.network import broker, credential
from awere.network.confine import (
    BROKER,
    CREDENTIAL,
    FILE_CALLS,
    PARSING,
    Role,
    digest,
    instructions,
    program,
)
from awere.network.serve import BrokerClient, Pace
from awere.network.table import PROXY_PORT, Route, RouteTable, from_lock
from awere.network.wire import (
    BROKER as BROKER_KINDS,
)
from awere.network.wire import (
    STRUCTURED,
    FrameReader,
    Kind,
    Malformed,
    Message,
    answer,
    decode,
    encode,
    record,
)

EXCHANGE = Message.of(
    Kind.EXCHANGE,
    marked=0,
    network=7,
    source="a",
    execution="a:1",
    route=1,
    method="POST",
    target="/v1/x?y=1",
    headers=((b"content-type", b"application/json"),),
    body=b'{"k": "\x00\xff"}',
    task="3",
    sent=1,
)


def test_every_kind_round_trips() -> None:
    messages = [
        EXCHANGE,
        Message.of(Kind.REPLY, network=7, resolved=1, status=200, headers=(), body=b""),
        Message.of(Kind.REFUSED, network=7, resolved=0, code="message_refused"),
        Message.of(Kind.GONE, network=7),
        Message.of(
            Kind.SEGMENT, network=7, status=200, headers=((b"a", b"b"),), body=b"x"
        ),
        Message.of(Kind.READY),
        Message.of(Kind.LISTEN, source="a", port=18080),
        Message.of(Kind.BEGIN, source="a", execution="a:1", lookup=0),
        Message.of(Kind.BEGUN, execution="a:1"),
        Message.of(
            Kind.END,
            execution="a:1",
            cause="advanced",
            deadline=time.monotonic_ns() + 10**10,
        ),
        Message.of(Kind.ENDED, execution="a:1"),
        record(network=3, phase="intent", source="a", route=1, start=5),
        record(
            network=3,
            phase="settled",
            source="a",
            execution="a:1",
            route=1,
            method="GET",
            target="/x",
            headers=((b"accept", b"*/*"),),
            outcome="ok",
            resolved=1,
            status=200,
            response_body=b"hi",
            start=5,
            end=9,
        ),
        Message.of(Kind.RECORDED, network=3, phase="settled"),
        answer(3, "serve", status=200, headers=((b"a", b"b"),), body=b"x"),
        Message.of(Kind.SHUTDOWN),
        Message.of(Kind.TRUST),
        Message.of(Kind.TRUSTED, pem="-----BEGIN CERTIFICATE-----\n"),
        Message.of(
            Kind.CONNECT, request=1, route=0, scheme="https", host="x.test", port=443
        ),
        Message.of(Kind.CONNECTED, request=1, address="127.0.0.1", port=9),
        Message.of(Kind.DECLINED, request=1, code="route_unknown", detail=""),
        Message.of(Kind.RELEASE, request=1),
        Message.of(Kind.POOL, package="site"),
        Message.of(
            Kind.PACKAGE, package="site", state="wait", port=8080, path="/", timeout=1
        ),
        Message.of(Kind.PACKAGE_STATE, package="site", state="ready"),
        Message.of(Kind.REQUESTS),
        Message.of(Kind.HELD, entries=b"{}"),
    ]
    assert {message.kind for message in messages} == set(Kind)
    for message in messages:
        assert decode(encode(message)) == message


def test_a_message_is_checked_when_it_is_made() -> None:
    with pytest.raises(Malformed):
        Message.of(Kind.GONE)
    with pytest.raises(Malformed):
        Message.of(Kind.GONE, network=-1)
    with pytest.raises(Malformed):
        Message.of(Kind.GONE, network=1 << 64)
    with pytest.raises(Malformed):
        Message.of(Kind.REFUSED, network=1, resolved=1, code=cast(Any, b"bytes"))
    with pytest.raises(Malformed):
        Message.of(Kind.GONE, network=1, extra=2)


def test_bytes_that_are_no_message_are_malformed() -> None:
    frame = encode(EXCHANGE)
    cases = [
        b"",
        frame[:-1],
        frame + b"x",
        b"\x00\x00\x00\x01\x63",  # no kind 99
        b"\x00\x00\x00\x01\x01",  # an exchange with no fields
        encode(Message.of(Kind.GONE, network=1))[:-2] + b"\x00",
    ]
    for case in cases:
        with pytest.raises(Malformed):
            decode(case)
    with pytest.raises(Malformed):
        decode(frame, BROKER_KINDS)
    text = bytearray(encode(Message.of(Kind.REFUSED, network=1, resolved=1, code="ab")))
    text[-1] = 0xFF
    with pytest.raises(Malformed, match="UTF-8"):
        decode(bytes(text))


def test_random_changes_to_a_frame_give_a_message_or_malformed_and_nothing_else() -> (
    None
):
    frame = encode(EXCHANGE)
    generator = random.Random(9)
    for _ in range(5000):
        changed = bytearray(frame)
        for _ in range(generator.randint(1, 4)):
            changed[generator.randrange(len(changed))] = generator.randrange(256)
        cut = changed[: generator.randint(0, len(changed))]
        for case in (bytes(changed), bytes(cut)):
            try:
                decode(case, STRUCTURED)
            except Malformed:
                pass


def test_frames_complete_across_reads_and_a_huge_length_breaks_the_stream() -> None:
    data = encode(EXCHANGE) * 3
    reader = FrameReader()
    bodies = []
    for position in range(0, len(data), 7):
        bodies += reader.feed(data[position : position + 7])
    assert len(bodies) == 3 and not reader.pending
    with pytest.raises(Malformed):
        FrameReader(limit=100).feed(b"\x00\x01\x00\x00")
    with pytest.raises(Malformed):
        FrameReader().feed(b"\x00\x00\x00\x00")


def test_the_table_of_a_lock_and_its_listeners() -> None:
    network = {
        "routes": {
            "API.Example.com.": {
                "target": "real",
                "credentials": ["k"],
                "base": {"port": 18100},
                "duration_source": {"kind": "declared", "duration": "1/2"},
                "timeout": 30,
            },
            "plain.test": {
                "target": "real",
                "scheme": "http",
                "duration_source": {"kind": "measured"},
            },
            "*": {"target": "deny"},
        }
    }
    table = from_lock(
        network,
        {"a": ["API.Example.com.", "plain.test"], "b": ["*"]},
        {"plain.test": ("127.0.0.1", 9)},
    )
    keyed = table.routes[1]
    assert [route.key for route in table.routes] == [
        "*",
        "API.Example.com.",
        "plain.test",
    ]
    assert keyed.authority == ("https", "api.example.com", 443)
    assert (
        keyed.credentialed and keyed.duration == Fraction(1, 2) and keyed.timeout == 30
    )
    assert table.routes[2].authority == ("http", "plain.test", 80)
    assert table.routes[2].duration is None and table.routes[2].address == (
        "127.0.0.1",
        9,
    )
    assert table.listeners("a") == (PROXY_PORT, 18100)
    assert table.listeners("b") == (PROXY_PORT,)
    assert table.listeners("c") == ()
    assert table.on_port("a", 18100) == keyed and table.on_port("b", 18100) is None
    assert table.ports() == (9, 53, 80, 443)
    assert RouteTable.from_document(table.document()) == table
    with pytest.raises(ValueError, match="lacks"):
        from_lock(network, {"a": ["other"]})


def test_the_filters_hold_the_measured_lists() -> None:
    assert len(PARSING) == 72 and len(set(PARSING)) == 72
    assert not {"fcntl", "ioctl"} & set(PARSING)  # checked with their arguments
    assert set(CREDENTIAL) == set(PARSING) - FILE_CALLS - {"accept", "accept4"}
    assert len(CREDENTIAL) == 58
    assert set(BROKER) == set(CREDENTIAL) | {"connect"}
    forbidden = {
        "socket",
        "socketpair",
        "connect",
        "bind",
        "listen",
        "sendmmsg",
        "execve",
    }
    assert not forbidden & set(PARSING)
    digests = {digest(role) for role in Role}
    assert len(digests) == 3 and digest(Role.PARSING) == digest(Role.PARSING)
    for role in Role:
        assert len(program(role)) == 8 * len(instructions(role)) < 8 * 4096
        assert program(role, 1234) != program(role)
        for code, then, otherwise, _ in instructions(role):
            if code in (0x15, 0x45):
                assert then < 256 and otherwise < 256


def decide(role: Role, number: int, *arguments: int) -> str:
    """What the filter of `role` answers a call on x86-64: a classic BPF machine with
    the five instructions the filters use."""
    data = struct.pack("<iI", number, 0xC000003E) + b"\0" * 8
    data += b"".join(struct.pack("<Q", a & (2**64 - 1)) for a in arguments)
    data += b"\0" * (64 - len(data))
    program_ = instructions(role, 4321)
    accumulator = at = 0
    while True:
        code, then, otherwise, value = program_[at]
        at += 1
        if code == 0x20:
            (accumulator,) = struct.unpack_from("<I", data, value)
        elif code == 0x54:
            accumulator &= value
        elif code == 0x15:
            at += then if accumulator == value else otherwise
        elif code == 0x45:
            at += then if accumulator & value else otherwise
        else:
            assert code == 0x06
            if value == 0x7FFF0000:
                return "allow"
            if value & 0xFFFF0000 == 0x00050000:
                return errno.errorcode[value & 0xFFFF]
            return "kill"


def test_no_filter_lets_a_descriptor_signal_another_process() -> None:
    """`fcntl` and `ioctl` pass but for the commands that name an owner, which the
    kernel signals."""
    for role in Role:
        for command in (8, 10, 15):
            assert decide(role, 72, 3, command, 1234) == "EPERM", (role, command)
        for command in (1, 2, 3, 4, 1030):  # F_GETFD, F_SETFD, F_GETFL, F_SETFL
            assert decide(role, 72, 3, command, 0) == "allow"
        for command in (0x8901, 0x8902):
            assert decide(role, 16, 3, command, 0) == "EPERM"
        assert decide(role, 16, 3, 0x541B, 0) == "allow"  # FIONREAD
        assert decide(role, 62, 1234, 15) == "EPERM"  # kill
        assert decide(role, 234, 1234, 1234, 15) == "EPERM"  # tgkill
        assert decide(role, 234, 4321, 4322, 0) == "allow"


def test_the_broker_makes_tcp_sockets_only() -> None:
    """A stream socket of another protocol (MPTCP, SCTP) is refused, so that
    Landlock's TCP port rule holds every connect."""
    stream = socket.SOCK_STREAM | socket.SOCK_NONBLOCK
    for family in (socket.AF_INET, socket.AF_INET6):
        assert decide(Role.BROKER, 41, family, stream, 0) == "allow"
        assert decide(Role.BROKER, 41, family, socket.SOCK_STREAM, 6) == "allow"
        for protocol in (262, 132, 17, 1):
            assert decide(Role.BROKER, 41, family, stream, protocol) == "EPERM"
        assert decide(Role.BROKER, 41, family, socket.SOCK_DGRAM, 0) == "EPERM"
    assert decide(Role.BROKER, 41, socket.AF_UNIX, stream, 0) == "EAFNOSUPPORT"
    assert decide(Role.PARSING, 41, socket.AF_INET, stream, 0) == "EPERM"


def test_the_broker_connects_to_resolvers_only_to_resolve() -> None:
    """Port 53 is open to the broker only when a route has a name."""
    pinned = RouteTable((Route(0, "plain.test", address=("127.0.0.1", 9)),))
    resolvers = [("127.0.0.53", 53), ("127.0.0.1", 5353)]
    assert broker.broker_ports(pinned, resolvers) == [9, 443]
    named = RouteTable((Route(0, "a.test", host="a.test"),))
    assert broker.broker_ports(named, resolvers) == [53, 443, 5353]


ROUTES = RouteTable(
    (
        Route(0, "plain.test", address=("127.0.0.1", 9)),
        Route(1, "key.test", credentialed=True, address=("127.0.0.1", 9)),
        Route(2, "*", host=""),
        Route(3, "unpinned.test", host="unpinned.test"),
    ),
    {"a": (0, 1)},
)


def connect(route: int, host: str = "", port: int = 443) -> Message:
    return Message.of(
        Kind.CONNECT, request=1, route=route, scheme="https", host=host, port=port
    )


def test_the_broker_serves_each_side_its_own_routes_and_pinned_addresses() -> None:
    plain = Route(0, "plain.test", host="plain.test", address=("127.0.0.1", 9))
    keyed = Route(
        1, "key.test", host="key.test", credentialed=True, address=("10.0.0.1", 7)
    )
    table = RouteTable(
        (plain, keyed, Route(2, "*", host=""), Route(3, "u.test", host="u.test"))
    )
    assert broker.check(table, connect(0, "plain.test"), False) == ("127.0.0.1", 9)
    assert (
        broker.check(table, connect(0, "plain.test"), True) == "route_not_served_here"
    )
    assert broker.check(table, connect(1, "key.test"), True) == "address_refused"
    assert broker.check(table, connect(1, "key.test"), False) == "route_not_served_here"
    assert broker.check(table, connect(0, "other.test"), False) == "authority_mismatch"
    assert (
        broker.check(table, connect(0, "plain.test", 444), False)
        == "authority_mismatch"
    )
    assert broker.check(table, connect(2, "any.test"), False) == (
        "any.test",
        443,
        "resolve",
    )
    assert broker.check(table, connect(2, "u.test"), False) == "authority_mismatch"
    assert broker.check(table, connect(2, "10.0.0.1"), False) == "authority_mismatch"
    assert broker.check(table, connect(2, "any.test", 8443), False) == (
        "authority_mismatch"
    )
    assert broker.check(table, connect(3, "u.test"), False) == (
        "u.test",
        443,
        "resolve",
    )
    private = RouteTable(
        (
            Route(0, "10.20.0.5", host="10.20.0.5", private=True),
            Route(1, "127.0.0.1", host="127.0.0.1", private=True),
            Route(2, "gone.test", host="gone.test", target="deny"),
        )
    )
    assert broker.check(private, connect(0, "10.20.0.5"), False) == ("10.20.0.5", 443)
    assert broker.check(private, connect(1, "127.0.0.1"), False) == "address_refused"
    assert broker.check(private, connect(2, "gone.test"), False) == "route_not_live"
    assert broker.check(table, connect(9), False) == "route_unknown"


def exchange(**changes: object) -> Message:
    fields: dict[str, object] = dict(
        network=1, source="a", execution="a:1", route=1, method="GET", target="/",
        headers=((b"accept", b"*/*"),), body=b"\r\n\x00 any bytes",
        task="", sent=0, marked=0,
    )  # fmt: skip
    fields.update(changes)
    return Message.of(Kind.EXCHANGE, **cast(Any, fields))


def test_the_credential_process_checks_a_message_against_its_own_state() -> None:
    open_executions = {"a": "a:1"}
    assert credential.check(ROUTES, exchange(), open_executions) is None
    refused = [
        exchange(route=0),
        exchange(route=9),
        exchange(execution="a:2"),
        exchange(source="b"),
        exchange(method="GET\r\n"),
        exchange(method="GÉT"),
        exchange(target="/λ"),
        exchange(target="/\nHost: x"),
        exchange(headers=((b"x\0", b"v"),)),
        exchange(headers=((b"x", b"v\r\nInjected: 1"),)),
    ]
    for message in refused:
        assert credential.check(ROUTES, message, open_executions) is not None
    assert credential.check(ROUTES, exchange(), {}) is not None
    other = RouteTable(ROUTES.routes, {"a": (0,)})
    assert credential.check(other, exchange(), open_executions) is not None


class _Ends:
    """A mediator that only takes `begin` and `end`."""

    def __init__(self) -> None:
        self.ended: list[tuple[str, str]] = []

    def begin(self, source: str, execution: str, lookup: bool = False) -> None:
        pass

    def end(self, execution: str, cause: str) -> tuple[()]:
        self.ended.append((execution, cause))
        return ()


def _settled(
    number: int, execution: str, route: int, start: int, end: int, **more: Any
) -> Message:
    source = execution.split(":")[0]
    return record(
        network=number,
        phase="settled",
        source=source,
        execution=execution,
        route=route + 1,
        outcome=more.pop("outcome", "ok"),
        status=more.pop("status", 200),
        start=start,
        end=end,
        **more,
    )


def test_the_charge_comes_from_the_framework_s_records_and_a_failed_call_s_is_void() -> (
    None
):
    import asyncio

    from awere.network.attempt import NetworkAttempt
    from awere.network.confine import Role

    table = RouteTable(
        (
            Route(0, "declared.test", duration=Fraction(1, 4)),
            Route(1, "measured.test"),
        ),
        {"a": (0, 1), "m": (1,)},
    )
    written: list[tuple[dict[str, object], bool]] = []
    bodies: dict[str, bytes] = {}

    def put(data: bytes) -> dict[str, object]:
        digest = "sha256:" + hashlib.sha256(data).hexdigest()
        bodies[digest] = data
        return {
            "digest": digest,
            "media_type": "application/octet-stream",
            "size": len(data),
        }

    mediator = _Ends()
    network = NetworkAttempt(table, 100, cast(Any, mediator), measured=frozenset({"m"}))
    network.attach(lambda payload, durable: written.append((payload, durable)), put)

    async def run() -> list[int]:
        network._loop = asyncio.get_running_loop()
        charges = []
        await network.begin("a", "a:1", 7)
        for item in (
            _settled(1, "a:1", 0, 0, 10**9),  # its wall time is not what it costs
            # a measured request costs its interval on the upstream socket
            _settled(2, "a:1", 1, 0, 4 * 10**8, first=1, last=3 * 10**8),
            _settled(
                3,
                "a:1",
                1,
                0,
                6 * 10**8,
                first=2 * 10**8,
                last=5 * 10**8,
                outcome="not_delivered",
            ),  # fmt: skip
        ):
            await network._journal(Role.PARSING, item)
        charges.append(await network.end("a", "a:1", "advanced"))
        await network.begin("a", "a:2", 8)
        await network._journal(Role.PARSING, _settled(4, "a:2", 0, 0, 1))
        charges.append(await network.end("a", "a:2", "failed"))
        await network.begin("m", "m:1", 9)
        await network._journal(
            Role.PARSING, _settled(5, "m:1", 1, 0, 10**8, first=1, last=10**8)
        )
        charges.append(await network.end("m", "m:1", "advanced"))
        return charges

    assert asyncio.run(run()) == [25 + 50, 0, 0]  # R: a measured call has no live group
    assert mediator.ended == [
        ("a:1", "advanced"),
        ("a:2", "failed"),
        ("m:1", "advanced"),
    ]
    first = written[0][0]
    assert first["t"] == 7 and first["route"] == "declared.test"
    assert first["charge"] == {"duration": "1/4"} and written[1][0]["charge"] == {
        "interval": [1, 3 * 10**8]
    }
    assert not any(durable for _, durable in written)  # no intent: no live request
    assert network.serves("a") and network.serves("b") is False
    grouped = NetworkAttempt(
        RouteTable(table.routes, {"crowd": (0,)}), 1, cast(Any, mediator)
    )
    assert grouped.serves("crowd-3") and grouped.listeners("crowd-12") == (18080,)


def test_a_record_a_process_may_not_send_loses_the_mediator_and_lost_intents_settle() -> (
    None
):
    """S7 7.7.1: the framework checks each record against its own table and
    executions; a lost mediator settles every open intent as `mediator_lost`."""
    import asyncio

    from awere.network.attempt import NetworkAttempt
    from awere.network.confine import Role

    table = RouteTable(
        (
            Route(0, "plain.test", "http", "plain.test", 80, duration=Fraction(1)),
            Route(1, "keyed.test", credentialed=True, duration=Fraction(1)),
            Route(2, "off.test", target="deny", duration=Fraction(1)),
        ),
        {"a": (0, 1, 2)},
    )
    written: list[tuple[dict[str, object], bool]] = []
    network = NetworkAttempt(table, 10, cast(Any, _Ends()))
    network.attach(
        lambda payload, durable: written.append((payload, durable)),
        lambda data: {
            "digest": "sha256:" + "0" * 64,
            "media_type": "x",
            "size": len(data),
        },
    )

    def intent(number: int, route: int, execution: str = "a:1") -> Message:
        return record(
            network=number, phase="intent", source="a", execution=execution,
            route=route + 1, scheme="http", host="plain.test", port=80,
            method="POST", target="/", body=b"payload", start=1,
        )  # fmt: skip

    async def run() -> list[str]:
        network._loop = asyncio.get_running_loop()
        await network.begin("a", "a:1", 3)
        problems = []
        for role, message in (
            (Role.PARSING, intent(1, 1)),  # a credentialed route's intent
            (Role.CREDENTIAL, intent(1, 0)),  # an uncredentialed one's
            (Role.PARSING, intent(1, 2)),  # a route that is not `real`
            (Role.PARSING, intent(1, 0, "a:9")),  # an execution never begun
            (Role.PARSING, _settled(1, "a:1", 0, 1, 2, outcome="fine")),
            (Role.PARSING, record(network=1, phase="later", source="a", start=1)),
            (Role.PARSING, record(network=1, phase="settled", source="b", start=1)),
        ):
            try:
                network._accept(role, message)
            except ValueError as error:
                problems.append(str(error))
        await network._journal(Role.PARSING, intent(1, 0))
        await network._journal(Role.CREDENTIAL, intent(2, 1))
        try:
            network._accept(Role.CREDENTIAL, _settled(1, "a:1", 1, 1, 2))
        except ValueError as error:
            problems.append(str(error))
        assert network.settle_lost() == 2
        return problems

    problems = asyncio.run(run())
    assert len(problems) == 8
    intents = [payload for payload, durable in written if payload["phase"] == "intent"]
    assert len(intents) == 2 and all(durable for _, durable in written)
    request = intents[0]["request"]
    assert isinstance(request, dict) and request["digest"].startswith("sha256:")
    assert intents[0]["authority"] == "http://plain.test:80"
    lost = [payload for payload, _ in written if payload["phase"] == "settled"]
    assert [item["outcome"] for item in lost] == ["mediator_lost"] * 2
    assert all(item["resolved"] is False and item["network"] in (1, 2) for item in lost)


def test_a_deny_route_costs_nothing_and_a_served_reply_keeps_its_interval() -> None:
    """S4 4.5.6: a route with target `deny` costs nothing, whatever it declares; a
    reply served again costs its original interval, grouped by the execution that
    first received it; a dynamic instance of a measured group is charged R."""
    import asyncio

    from awere.network.attempt import NetworkAttempt, Serving
    from awere.network.confine import Role
    from awere.network.replay import Entry, Occurrences, content

    table = RouteTable(
        (
            Route(0, "off.test", target="deny"),
            Route(1, "measured.test", "http", "measured.test", 80),
            Route(2, "declared-off.test", target="deny", duration=Fraction(1)),
        ),
        {"a": (0, 1, 2), "crowd": (1,)},
    )
    written: list[dict[str, object]] = []
    network = NetworkAttempt(
        table, 10**9, cast(Any, _Ends()), measured=frozenset({"crowd"})
    )
    network.attach(
        lambda payload, durable: written.append(payload),
        lambda data: {"digest": "sha256:" + "0" * 64, "media_type": "x", "size": 1},
    )
    request = ("GET", "/x", (), b"")
    entry = Entry(
        "1/9", "a", "measured.test", "a:0/retry-1",
        content(("http", "measured.test", 80), *request),
        "ok", None, {"status": 200, "headers": [], "body": None}, (10, 30), True,
        origin="a:0",
    )  # fmt: skip
    lookup = record(
        network=4, phase="lookup", source="a", execution="a:2", route=2,
        scheme="http", host="measured.test", port=80, method="GET", target="/x",
        start=500,
    )  # fmt: skip

    async def run() -> list[int]:
        network._loop = asyncio.get_running_loop()
        charges = []
        await network.begin("a", "a:1", 3)
        for number, route in ((1, 0), (2, 2)):
            await network._journal(
                Role.PARSING,
                _settled(number, "a:1", route, 0, 1, outcome="denied", code="denied"),
            )
        charges.append(await network.end("a", "a:1", "advanced"))
        serving = Serving("retry", Occurrences.of([entry]), lambda ref: b"")
        await network.begin("a", "a:2", 4, serving)
        assert await network._answer(Role.PARSING, lookup) is not None
        charges.append(await network.end("a", "a:2", "advanced"))
        await network.begin("crowd-1", "crowd-1:1", 5)
        await network._journal(
            Role.PARSING,
            record(
                network=5, phase="settled", source="crowd-1", execution="crowd-1:1",
                route=2, outcome="ok", start=0, end=10**8,
            ),
        )  # fmt: skip
        charges.append(await network.end("crowd-1", "crowd-1:1", "advanced"))
        return charges

    assert asyncio.run(run()) == [0, 20, 0]
    assert written[0]["charge"] is None
    assert written[1]["charge"] is None
    served = written[2]
    assert (served["source_execution"], served["charge"]) == (
        "a:0",
        {"interval": [10, 30]},
    )


class _Records:
    def __init__(self) -> None:
        self.records: list[Message] = []

    def record(self, message: Message) -> None:
        self.records.append(message)


def test_an_exchange_read_after_end_reached_the_credential_process_keeps_its_execution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The parsing process drained and sent `ended` after the exchange and its `gone`;
    the credential process's `end` waits for it, so the exchange is settled inside its
    execution, not refused outside it."""
    import socket
    import threading

    from awere.network.channel import Channel
    from awere.network.wire import STRUCTURED

    def gone(why: str) -> None:
        raise SystemExit(why)  # ends the reading thread, not the test's process

    monkeypatch.setattr(credential, "lost", gone)
    here, there = socket.socketpair()
    records = _Records()
    process = credential.Credential(
        ROUTES,
        {},
        Channel(there, STRUCTURED),
        cast(Any, None),
        cast(Any, records),
    )
    begin = Message.of(Kind.BEGIN, source="a", execution="a:1", lookup=0)
    assert process.control(begin, None).kind is Kind.BEGUN
    answers: list[Message] = []
    ending = threading.Thread(
        target=lambda: answers.append(
            process.control(
                Message.of(
                    Kind.END,
                    execution="a:1",
                    cause="advanced",
                    deadline=time.monotonic_ns() + 10**10,
                ),
                None,
            )
        )
    )
    ending.start()  # `end` reaches the credential process before the exchange is read
    parsing = Channel(here, STRUCTURED)
    parsing.send(exchange())
    parsing.send(Message.of(Kind.GONE, network=1))
    parsing.send(Message.of(Kind.ENDED, execution="a:1"))

    def read() -> None:
        try:
            process.read_exchanges()
        except SystemExit:
            pass

    reading = threading.Thread(target=read, daemon=True)
    reading.start()
    ending.join(10)
    assert answers and answers[0].kind is Kind.ENDED
    (settled,) = records.records
    assert settled.text("phase") == "settled"
    assert settled.text("execution") == "a:1"
    assert settled.text("outcome") == "not_delivered"
    assert settled.text("code") == "open_at_advanced"
    here.close()
    reading.join(10)


class _Channel:
    """A broker channel in memory: what is sent, and one answer to read."""

    def __init__(self) -> None:
        self.sent: list[Message] = []
        self.answers: list[tuple[Message, int | None]] = []
        self.ready = threading.Event()

    def send(self, message: Message) -> None:
        self.sent.append(message)
        if message.kind is Kind.CONNECT:
            self.ready.set()

    def receive(self) -> tuple[Message, int | None] | None:
        self.ready.wait()
        if self.answers:
            return self.answers.pop()
        threading.Event().wait()  # the reader waits for ever
        return None


class _SlowLock:
    """A lock whose second release by the reader thread waits for the request that
    gave up, so the reader finishes after the caller stops waiting."""

    def __init__(self, gave_up: threading.Event) -> None:
        self.lock = threading.Lock()
        self.gave_up = gave_up
        self.exits = 0

    def __enter__(self) -> None:
        self.lock.acquire()

    def __exit__(self, *_: object) -> None:
        self.lock.release()
        if threading.current_thread().name == "broker":
            self.exits += 1
            if self.exits == 2:  # the first notes the pooled socket, the second finds
                self.gave_up.wait(2)


def test_a_socket_that_arrives_as_its_request_gives_up_is_released() -> None:
    """The reader takes the request's place while the request gives up: the socket
    reaches the request, or goes back to the broker, and is never lost."""
    channel = _Channel()
    client = BrokerClient(cast(Any, channel), "test")
    gave_up = threading.Event()
    client._lock = cast(Any, _SlowLock(gave_up))
    left, right = socket.socketpair()
    right.close()
    channel.answers.append(
        (
            Message.of(Kind.CONNECTED, request=1, address="pool", port=0),
            os.dup(left.fileno()),
        )
    )
    left.close()
    threading.Thread(target=client._read, name="broker", daemon=True).start()
    route = Route(0, "plain.test", address=("127.0.0.1", 9))
    found = client.connect(route, 0.2, lambda: False)
    gave_up.set()
    if isinstance(found, socket.socket):  # it came in time: the request has it
        client.release(found)
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline and not any(
        m.kind is Kind.RELEASE for m in channel.sent
    ):
        time.sleep(0.01)
    assert [m.integer("request") for m in channel.sent if m.kind is Kind.RELEASE] == [1]


def test_denials_keep_a_pace_per_source() -> None:
    pace = Pace(rate=100.0, burst=5)
    waited = [pace.wait("a") for _ in range(8)]
    assert waited[:5] == [0.0] * 5 and all(item > 0 for item in waited[5:])
    assert pace.wait("b") == 0.0  # another source has its own


@pytest.mark.parametrize(
    "source", ["catch_up", "retry", "restore", "recorded", "recording"]
)
@pytest.mark.parametrize(
    ("outcome", "code", "status", "resolved"),
    [
        ("denied", "route_limit", 403, True),
        ("failed", "decoding_failed", 502, False),
        ("timeout", "timeout", 504, False),
    ],
)
def test_every_replay_source_keeps_conditions_unrendered(
    source: str, outcome: str, code: str, status: int, resolved: bool
) -> None:
    import asyncio
    import json
    from collections import deque

    from awere.network.attempt import NetworkAttempt, Serving, payload_of
    from awere.network.replay import (
        NO_IGNORE,
        Occurrences,
        Sequence_,
        TaskList,
        entry_of,
        entry_of_exchange,
        list_document,
        lists_of,
        restore_sequence,
    )
    from awere.schemas.documents import REPLAY_LIST_FORMAT, read_document

    table = RouteTable(
        (
            Route(
                0,
                "api.test",
                "http",
                "api.test",
                80,
                target="recording" if source == "recording" else "real",
            ),
        ),
        {"a": (0,)},
    )

    # The settled condition is stored without an HTTP response or body object.
    def put(data: bytes) -> dict[str, object]:
        pytest.fail(f"a condition stored rendered bytes: {data!r}")

    settled = record(
        network=1,
        phase="settled",
        source="a",
        execution="a:1",
        route=1,
        scheme="http",
        host="api.test",
        port=80,
        method="GET",
        target="/x",
        start=10,
        end=20,
        outcome=outcome,
        code=code,
        resolved=int(resolved),
    )
    payload = payload_of(settled, table, put, t=0)
    assert payload["response"] is None
    entry = entry_of(payload, "attempt-1", lambda ref: b"")
    assert entry is not None
    exchange = entry.exchange()  # replay lists and exported recording targets
    assert (
        exchange["response"] is None
        and exchange["outcome"] == outcome
        and exchange["code"] == code
    )
    reread = entry_of_exchange(exchange, lambda ref: b"")
    written: list[dict[str, object]] = []
    network = NetworkAttempt(table, 100, cast(Any, _Ends()))
    network.attach(lambda p, durable: written.append(p), put)
    serving = None
    if source in ("recording", "recorded"):
        from awere.network.replay import Recording

        network.modes = {"api.test": "recorded"}
        network.recordings["api.test"] = Recording((reread,), lambda ref: b"")
    elif source == "restore":
        saved = list_document([TaskList("test-task", (exchange,))])
        read_document(REPLAY_LIST_FORMAT, saved)
        restored = restore_sequence(
            lists_of(saved).values(), lambda ref: b"", lambda route: NO_IGNORE
        )
        serving = Serving(source, Sequence_(deque(restored)), lambda ref: b"")
    else:
        serving = Serving(source, Occurrences.of([entry]), lambda ref: b"")

    async def replay() -> Message | None:
        network._loop = asyncio.get_running_loop()
        await network.begin("a", "a:2", 0, serving)
        reply = await network._answer(
            Role.PARSING,
            record(
                network=2,
                phase="lookup",
                source="a",
                execution="a:2",
                route=1,
                scheme="http",
                host="api.test",
                port=80,
                method="GET",
                target="/x",
                start=30,
            ),
        )
        assert reply is None or isinstance(reply, Message)
        return reply

    got = asyncio.run(replay())
    assert got is not None and got.text("verdict") == "deny"
    assert got.integer("status") == status and got.text("code") == code
    assert got.data("body") == b"" and got.pairs("headers") == ()
    assert written[0]["outcome"] == outcome and written[0]["code"] == code
    assert written[0]["response"] is None
    assert written[0]["resolved"] is True
    data = _deliver_replay_answer(table, got, marked=True)
    assert json.loads(data.partition(b"\r\n\r\n")[2])["resolved"] is resolved
    again = entry_of(written[0], "attempt-2", lambda ref: b"")
    assert again is not None
    assert (
        entry_of_exchange(again.exchange(), lambda ref: b"").condition_resolved
        is resolved
    )


def _deliver_replay_answer(table: RouteTable, reply: Message, *, marked: bool) -> bytes:
    from unittest.mock import Mock

    from awere.network import parsing
    from awere.network.http import Request
    from awere.network.serve import Holding

    recorder = Mock()
    recorder.ask.return_value = reply
    process = parsing.Parsing(table, Mock(), None, recorder)
    process.network = reply.integer("network") - 1
    client = Mock()
    process._answered(
        client,
        parsing._RequestState(marked=marked),
        "a",
        PROXY_PORT,
        Request("GET", "http://api.test/x", (("host", "api.test"),), b""),
        None,
        False,
        parsing._Execution("a", "a:2", lookup=True),
        Holding(process.budget, "a"),
    )
    return client.sendall.call_args.args[0]


@pytest.mark.parametrize(
    ("streamed", "failure_status"),
    [(False, None), (True, None), (True, 200), (True, 403), (True, 503)],
)
def test_playback_settlement_records_the_delivered_reply_head(
    streamed: bool, failure_status: int | None
) -> None:
    from awere.base.canonical import canonical_bytes
    from awere.network.attempt import NetworkAttempt, _Open
    from awere.network.replay import entry_of_exchange

    route = Route(0, "api.test", "http", "api.test", 80)
    table = RouteTable((route,), {"a": (0,)})
    written: list[dict[str, Any]] = []
    network = NetworkAttempt(table, 100, cast(Any, _Ends()))
    ref = {"digest": "sha256:" + "0" * 64, "size": 1, "media_type": "text/plain"}
    network.attach(lambda payload, durable: written.append(payload), lambda data: ref)
    headers = [
        ["Connection", "X-Local"],
        ["X-Local", "local"],
        ["Content-Length", "1"],
        ["x-awere-network", "forged"],
        ["x-keep", "yes"],
    ]
    response: dict[str, Any] = {"status": 200, "headers": headers, "body": ref}
    if streamed:
        response["segments"] = [0]
    exchange_doc = {
        "network": "1/1",
        "source": "a",
        "route": "api.test",
        "outcome": "ok",
        "request": {"digest": "sha256:" + "1" * 64},
        "response": response,
    }
    if failure_status is not None:
        response["status"] = failure_status
        exchange_doc.update(
            outcome="timeout", code="upstream_timeout", condition_resolved=False
        )
    saved = canonical_bytes(exchange_doc)
    entry = entry_of_exchange(exchange_doc, lambda ref: b"x")
    lookup = record(
        network=2,
        phase="lookup",
        source="a",
        execution="a:2",
        route=1,
        scheme="http",
        host="api.test",
        port=80,
        method="GET",
        target="/x",
        start=30,
    )
    reply = network._serve(
        lookup, _Open("a", 0), route, entry, lambda ref: b"x", request_bytes=0
    )
    assert canonical_bytes(exchange_doc) == saved
    delivered = _deliver_replay_answer(table, reply, marked=False)
    assert b"x-local" not in delivered.lower() and b"x-keep: yes" in delivered
    assert written[0]["response"]["headers"] == [["x-keep", "yes"]]
    assert reply.pairs("headers") == ((b"x-keep", b"yes"),)
    if failure_status is not None:
        import json

        assert delivered.startswith(f"HTTP/1.1 {failure_status} ".encode())
        marked = _deliver_replay_answer(table, reply, marked=True)
        assert marked.startswith(b"HTTP/1.1 504 ")
        assert json.loads(marked.split(b"\r\n\r\n")[1]) == {
            "code": "upstream_timeout",
            "network": 2,
            "resolved": False,
        }
        assert written[0]["resolved"] is True


@pytest.mark.parametrize("number", [errno.ECONNREFUSED, errno.ENETUNREACH])
def test_broker_connect_errors_keep_errno_out_of_the_condition_code(
    monkeypatch: pytest.MonkeyPatch, number: int
) -> None:
    from types import SimpleNamespace

    replies: list[tuple[str, str]] = []
    broker_ = broker.Broker(RouteTable(()), {})
    monkeypatch.setattr(
        broker_,
        "_answer",
        lambda channel, request, code, *, detail="": replies.append((code, detail)),
    )
    sock = SimpleNamespace(connect_ex=lambda target: number, close=lambda: None)
    monkeypatch.setattr(socket, "socket", lambda *args: sock)
    try:
        broker_._connect(cast(Any, None), 1, ("127.0.0.1", 12345), time.monotonic() + 1)
    finally:
        broker_.selector.close()
    assert replies == [
        (
            "address_refused" if number == errno.ECONNREFUSED else "upstream_failed",
            errno.errorcode[number],
        )
    ]


@pytest.mark.parametrize("limit", ["1/1000", "11/10", "1/3"])
def test_fractional_route_timeout_survives_private_table(limit: str) -> None:
    table = from_lock(
        {"routes": {"example.org": {"target": "real", "timeout": limit}}},
        {"a": ["example.org"]},
    )
    assert table.routes[0].timeout == Fraction(limit)
    assert RouteTable.from_document(table.document()).routes[0].timeout == Fraction(
        limit
    )


def test_cancelled_fence_reports_late_drain_failure() -> None:
    import asyncio

    from awere.network.attempt import NetworkAttempt
    from awere.network.mediator import MediatorLost

    release = threading.Event()
    entered = threading.Event()

    class Delayed(_Ends):
        def end(self, execution: str, cause: str) -> tuple[()]:
            entered.set()
            assert release.wait(5)
            raise MediatorLost("drain expired")

    async def scenario() -> None:
        network = NetworkAttempt(ROUTES, 10, cast(Any, Delayed()))
        await network.begin("a", "a:1")
        task = asyncio.create_task(network.end("a", "a:1", "advanced"))
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            release.set()
        with pytest.raises(MediatorLost, match="drain expired"):
            await network.fence_open("stop")
        assert "a:1" not in network.fenced

    asyncio.run(scenario())


def test_partial_drain_cannot_produce_a_charge() -> None:
    import asyncio

    from awere.network.attempt import NetworkAttempt
    from awere.network.mediator import MediatorLost

    table = RouteTable(
        (Route(0, "plain.test", "http", "plain.test", 80, duration=Fraction(1)),),
        {"a": (0,)},
    )
    written = []
    network = NetworkAttempt(table, 10, cast(Any, _Ends()))
    network.attach(lambda payload, durable: written.append(payload), lambda data: {})

    async def scenario() -> None:
        await network.begin("a", "a:1")
        for number in (1, 2):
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
        await network._journal(Role.PARSING, _settled(1, "a:1", 0, 1, 2))
        with pytest.raises(MediatorLost):
            await network.end("a", "a:1", "advanced")
        assert "a:1" not in network.fenced
        assert network.settle_lost() == 1
        assert written[-1]["outcome"] == "mediator_lost"

    asyncio.run(scenario())


def test_both_processes_share_the_fence_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import Mock

    from awere.network import mediator

    clock = Mock()
    clock.monotonic_ns.side_effect = [0, 0, 10**9, 10**9, 40 * 10**9]
    monkeypatch.setattr(mediator, "time", clock)
    route = Route(0, "test", timeout=Fraction(11, 10))
    control = mediator.Mediator(RouteTable((route,), {"a": (0,)}), resolvers=[])
    control.control = {Role.PARSING: Mock(), Role.CREDENTIAL: Mock()}
    ask = Mock(return_value=Message.of(Kind.ENDED, execution="e"))
    monkeypatch.setattr(control, "_ask", ask)
    with pytest.raises(mediator.MediatorLost):
        control.end("e", "advanced")
    first, second = ask.call_args_list
    assert first.args[1] == second.args[1]
    assert first.kwargs["seconds"] == 31.1 and second.kwargs["seconds"] == 30.1
    assert control.lost


def test_credential_failure_settles_without_leaking_child_diagnostics(
    capsys: pytest.CaptureFixture[str],
) -> None:
    from io import BytesIO
    from unittest.mock import Mock

    from awere.network.mediator import Mediator
    from awere.network.policy import Placed
    from awere.network.serve import Holding

    secret = "sample-value-should-not-leave"
    recorder, parsing, broker_client = Mock(), Mock(), Mock()
    broker_client.connect.side_effect = RuntimeError(secret)
    process = credential.Credential(ROUTES, {}, parsing, broker_client, recorder)
    holding = Holding(process.budget, "a")
    process.pending["a:1"] = 1
    assert holding.take(4)
    process._exchange(exchange(), Placed("", "/", (), b""), holding)
    messages = [invocation.args[0] for invocation in recorder.record.call_args_list]
    assert [m.text("phase") for m in messages] == ["intent", "settled"]
    assert messages[-1].text("outcome") == "failed"
    assert parsing.send.call_args.args[0].text("code") == "failed"
    assert process.pending["a:1"] == 0 and holding.size == 0
    assert capsys.readouterr().err == "awere mediator: credential: RuntimeError\n"

    framework = Mediator(ROUTES, resolvers=[])
    framework.logs[Role.CREDENTIAL] = BytesIO(secret.encode())
    framework._lose("the credential process stopped")
    assert framework._reason() == "the credential process stopped"


def test_overlong_reply_integer_is_a_settled_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import Mock

    from awere.network import jsonread
    from awere.network.http import Response
    from awere.network.policy import Placed
    from awere.network.serve import Holding
    from awere.network.table import Substitution

    body = b'{"a":' + b"9" * 5000 + b"}"
    with pytest.raises(jsonread.Unreadable):
        jsonread.read(body, 1 << 20)
    route = Route(
        1,
        "api.test",
        credentialed=True,
        substitutions=(Substitution(field="/a", key="form-key", prefix="id-"),),
    )
    table = RouteTable((ROUTES.routes[0], route), {"a": (1,)})
    recorder, parsing, broker_client = Mock(), Mock(), Mock()
    broker_client.connect.return_value.getpeername.return_value = ("127.0.0.1", 1)
    replies = iter(
        Response(200, "", (("content-type", "application/json"),), data)
        for data in (body, b'{"a":"value"}')
    )
    monkeypatch.setattr(credential, "exchange", lambda *args, **kwargs: next(replies))
    process = credential.Credential(
        table, {"form-key": "k" * 32}, parsing, broker_client, recorder
    )
    for network in (1, 2):
        process._exchange(
            exchange(network=network),
            Placed("", "/", (), b""),
            Holding(process.budget, "a"),
        )
    messages = [call.args[0] for call in recorder.record.call_args_list]
    assert [m.text("phase") for m in messages] == ["intent", "settled"] * 2
    assert [m.text("outcome") for m in messages[1::2]] == ["failed", "ok"]
    assert messages[1].text("code") == "substitution_not_json"
    assert parsing.send.call_args.args[0].kind is Kind.REPLY


def test_parsing_settles_an_intent_after_an_unexpected_failure() -> None:
    from unittest.mock import Mock

    from awere.network import parsing
    from awere.network.policy import Effective
    from awere.network.serve import Holding

    route = Route(0, "api.test", host="api.test")
    recorder, connector = Mock(), Mock()
    connector.connect.side_effect = RuntimeError("internal detail")
    process = parsing.Parsing(RouteTable((route,)), connector, None, recorder)
    effective = Effective(route, *route.authority, "GET", "/", (), (), b"")
    process._live(
        Mock(),
        parsing._RequestState(),
        parsing._Execution("a", "a:1"),
        effective,
        1,
        Holding(process.budget, "a"),
    )
    messages = [call.args[0] for call in recorder.record.call_args_list]
    assert [m.text("phase") for m in messages] == ["intent", "settled"]
    assert messages[-1].text("outcome") == "failed"
    assert messages[-1].text("detail") == ""


def test_a_fenced_request_is_outside_execution_and_keeps_only_its_body_digest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import Mock

    from awere.base.digest import sha256_text
    from awere.network import parsing
    from awere.network.attempt import payload_of
    from awere.network.http import Request
    from awere.network.policy import Effective
    from awere.network.replay import BODY_DIGEST, DENIED_BODY_LIMIT
    from awere.network.serve import Holding

    route = Route(0, "plain.test", host="plain.test")
    recorder = Mock()
    table = RouteTable((route,), {"a": (0,)})
    process = parsing.Parsing(table, Mock(), None, recorder)
    body = b"x" * (DENIED_BODY_LIMIT + 1)
    request = Request("POST", "/", (), body)
    execution = parsing._Execution("a", "a:1")

    def admit(*args: object) -> Effective:
        execution.ended = True  # the fence ran after _enter
        return Effective(route, *route.authority, "POST", "/", (), (), body)

    monkeypatch.setattr(parsing, "admit", admit)
    process._answered(
        Mock(),
        parsing._RequestState(),
        "a",
        0,
        request,
        None,
        True,
        execution,
        Holding(process.budget, "a"),
    )
    message = recorder.record.call_args.args[0]
    assert message.text("code") == "outside_execution"
    store = Mock(side_effect=AssertionError("denied body was stored"))
    payload = payload_of(message, table, store, t=0)
    assert cast(dict, payload["request"])["body"] == {BODY_DIGEST: sha256_text(body)}
    store.assert_not_called()


@pytest.mark.parametrize("credentialed", [False, True])
@pytest.mark.parametrize(("status", "resolved"), [(200, True), (503, False)])
def test_complete_reply_keeps_resolution_when_sanitisation_fails(
    monkeypatch: pytest.MonkeyPatch, credentialed: bool, status: int, resolved: bool
) -> None:
    import json
    from unittest.mock import Mock

    from awere.network import parsing
    from awere.network.http import Response
    from awere.network.policy import CONDITION_HEADER, Effective, Placed
    from awere.network.serve import Holding

    route = Route(
        1,
        "api.test",
        host="api.test",
        credentialed=credentialed,
        response_headers=(),
        side_effects=True,
    )
    table = RouteTable((ROUTES.routes[0], route), {"a": (1,)})
    recorder, client, connector = Mock(), Mock(), Mock()
    connector.connect.return_value.getpeername.return_value = ("127.0.0.1", 1)
    reply = Response(status, "", (("content-encoding", "gzip"),), b"invalid")
    if credentialed:
        monkeypatch.setattr(credential, "exchange", lambda *_a, **_kw: reply)
        process = credential.Credential(table, {}, client, connector, recorder)
        process._exchange(
            exchange(network=1), Placed("", "/", (), b""), Holding(process.budget, "a")
        )
        condition = client.send.call_args.args[0]
        assert condition.text("code") == "decoding_failed"
        assert condition.integer("resolved") == int(resolved)
    else:
        monkeypatch.setattr(parsing, "exchange", lambda *_a, **_kw: reply)
        monkeypatch.setattr(parsing, "client_gone", lambda _: False)
        parser = parsing.Parsing(table, connector, None, recorder)
        state = parsing._RequestState(marked=True)
        result = parser._live(
            client,
            state,
            parsing._Execution("a", "a:1"),
            Effective(route, *route.authority, "POST", "/", (), (), b""),
            1,
            Holding(parser.budget, "a"),
        )
        assert result is not None
        head, _, body = result.partition(b"\r\n\r\n")
        assert CONDITION_HEADER.encode() in head.lower()
        assert json.loads(body)["resolved"] is resolved
    settled = recorder.record.call_args.args[0]
    assert settled.text("code") == "decoding_failed"
    assert settled.integer("resolved") == int(resolved)


def test_credential_echo_uses_the_header_bytes(monkeypatch: pytest.MonkeyPatch) -> None:
    from unittest.mock import Mock

    from awere.network.http import Response
    from awere.network.serve import Holding
    from awere.network.table import Grant, Identity

    route = Route(
        0,
        "api.test",
        host="api.test",
        credentialed=True,
        methods=("GET",),
        paths=("/",),
        identities=("key",),
        response_headers=("x-echo",),
    )
    table = RouteTable(
        (route,),
        {"a": (0,)},
        {"key": Identity("key", "placeholder", "api.test")},
        {"a": {0: Grant(("header", "authorization", ""), ("key",))}},
    )
    replies, upstream, records = Mock(), Mock(), _Records()
    upstream.connect.return_value.getpeername.return_value = ("localhost", 443)
    process = credential.Credential(
        table, {"key": "tést"}, replies, upstream, cast(Any, records)
    )
    message = exchange(route=0, headers=((b"authorization", b"placeholder"),), body=b"")
    placed = credential.placed(table, message, {"a": "a:1"}, process.keys)
    assert not isinstance(placed, str)

    def echo(sock, *, request, **kwargs):
        raw = request.split(b"authorization: ")[1].split(b"\r\n")[0]
        assert raw == b"t\xe9st"
        return Response(200, "OK", (("x-echo", raw.decode("latin-1")),), raw)

    monkeypatch.setattr(credential, "exchange", echo)
    process._carry(
        message,
        placed,
        Holding(process.budget, "a"),
        1,
        [],
        lambda outcome, *args, **kwargs: process._settle(
            message, placed, 1, outcome, *args, **kwargs
        ),
    )
    reply = replies.send.call_args.args[0]
    for item, prefix in ((records.records[-1], "response_"), (reply, "")):
        assert item.pairs(prefix + "headers") == ((b"x-echo", b"placeholder"),)
        assert item.data(prefix + "body") == b"placeholder"


def test_interrupted_credential_stream_skips_latency_model() -> None:
    import asyncio
    from unittest.mock import Mock

    from awere.network import parsing
    from awere.network.attempt import NetworkAttempt
    from awere.network.policy import Effective
    from awere.network.serve import Holding
    from awere.network.table import Computed
    from tests.support.run_recordings import body_ref

    route = Route(
        0, "api.test", host="api.test", credentialed=True, computed=Computed("model")
    )
    table = RouteTable((route,), {"a": (0,)})
    written: list[dict[str, Any]] = []
    attempt = NetworkAttempt(table, 100, cast(Any, _Ends()))
    attempt.attach(lambda p, durable: written.append(p), body_ref)
    channel, recorder, client = Mock(), Mock(), Mock()
    process = parsing.Parsing(table, Mock(), channel, recorder)
    duration = Mock(return_value=("1", ""))
    process._duration = duration
    effective = Effective(route, "https", "api.test", 443, "GET", "/", (), (), b"")

    def interrupt(message):
        queue = process.replies[message.integer("network")]
        queue.put(
            Message.of(Kind.SEGMENT, network=1, status=200, headers=(), body=b"part")
        )
        queue.put(Message.of(Kind.REFUSED, network=1, code="timeout", resolved=0))

    channel.send.side_effect = interrupt

    async def run():
        await attempt.begin("a", "a:1")
        for phase in ("intent", "segment", "settled"):
            await attempt._journal(
                Role.CREDENTIAL,
                record(
                    network=1,
                    source="a",
                    execution="a:1",
                    phase=phase,
                    route=1,
                    start=1,
                    end=2,
                    method="" if phase == "segment" else "GET",
                    target="" if phase == "segment" else "/",
                    status=0 if phase == "intent" else 200,
                    response_body=b"" if phase == "intent" else b"part",
                    outcome="timeout" if phase == "settled" else "",
                ),
            )
        state = parsing._RequestState()
        assert (
            process._credentialed(
                client,
                state,
                parsing._Execution("a", "a:1"),
                effective,
                1,
                Holding(process.budget, "a"),
            )
            is None
        )
        assert b"part" in client.sendall.call_args.args[0]
        process._give(state, None, b"", True)
        duration.assert_not_called()
        await attempt._release(Role.PARSING, recorder.record.call_args.args[0])
        assert written[-1]["outcome"] == "timeout"
        assert written[-1]["response"]["segments"] == [0]
        assert written[-1]["charge"] is None
        await attempt.end("a", "a:1", "advanced")
        await attempt.begin("a", "a:2")

    asyncio.run(run())


def test_plaintext_expansion_is_denied_before_going_live(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio

    from awere.network import policy
    from awere.network.attempt import NetworkAttempt

    monkeypatch.setattr(policy, "MAX_BODY", 32)
    route = Route(0, "api.test", host="api.test")
    table = RouteTable((route,), {"a": (0,)})
    written: list[dict[str, Any]] = []
    stored = []
    network = NetworkAttempt(
        table,
        100,
        cast(Any, _Ends()),
        request_scrubs={"a": policy.RequestScrub({"demo": "Q"})},
    )
    network.attach(
        lambda p, durable: written.append(p), lambda data: stored.append(data) or {}
    )

    def request(number, body, phase="lookup"):
        return record(
            network=number,
            source="a",
            execution="a:1",
            phase=phase,
            route=1,
            start=1,
            method="POST",
            target="/",
            body=body,
            outcome="denied" if phase == "settled" else "",
        )

    async def run():
        await network.begin("a", "a:1")
        answer = await network._answer(Role.PARSING, request(1, b"QQQ"))
        assert answer is not None and answer.text("verdict") == "deny"
        assert answer.text("code") == "source_buffer"
        assert network._looks_up("a")
        await network._journal(Role.PARSING, request(2, b"QQQ", "settled"))
        assert [p["request"] for p in written] == [None, None]
        assert not stored and "QQQ" not in repr(written)
        assert await network._answer(Role.PARSING, request(3, b"ok")) is None

    asyncio.run(run())


@pytest.mark.parametrize("field", ["target", "detail", "headers"])
def test_redaction_limits_text_and_the_whole_header_list(monkeypatch, field):
    from awere.network import policy

    scrub = policy.RequestScrub({"demo": "Q"})
    monkeypatch.setattr(policy, "MAX_TEXT", 32)
    value = ((b"x", b"Q"), (b"y", b"Q")) if field == "headers" else "QQ"
    with pytest.raises(policy.ScrubLimit):
        scrub.message(
            record(network=1, phase="lookup", source="a", start=1, **{field: value})
        )
