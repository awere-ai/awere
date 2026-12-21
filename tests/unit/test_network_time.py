"""Network time and request timing (spec S4 4.5.7, S9 9.6.8, S9 9.6.9):
the interval on the upstream socket, pooled connections, the SDK's in-call clock and
durations that a package or a latency model gives."""

from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import json
import socket
import threading
from fractions import Fraction
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, cast

import pytest

from awere.base.lock.netpackage import read_network_package
from awere.base.lock.reading import DeclarationError
from awere.network.attempt import NetworkAttempt
from awere.network.confine import Role
from awere.network.http import Response, request_bytes
from awere.network.policy import Denied, task_tag
from awere.network.replay import Entry, Occurrences, Sequence_
from awere.network.table import Route, computed_duration, from_lock
from awere.network.upstream import Pool, exchange
from awere.network.wire import record
from awere.schedule.network import Exchange, charge, critical_path

ROOT = Path(__file__).resolve().parents[2]
TOKENS = ROOT / "examples" / "network" / "latency-tokens"


def tagged(seconds: str, sent: int, taken: int | None, task: str = "1") -> Exchange:
    return Exchange(duration=Fraction(seconds), task=task, sent=sent, taken=taken)


def test_sequential_requests_add_and_parallel_ones_overlap() -> None:
    # send 1, take 1, send 3, take 4: 2 + 3
    assert critical_path([tagged("2", 1, 2), tagged("3", 3, 4)]) == 5
    # send 1, send 2, take 1, take 2: max(2, 3)
    assert critical_path([tagged("2", 1, 3), tagged("3", 2, 4)]) == 3
    # a reply taken out of order, then a request sent after both
    path = [tagged("5", 1, 4), tagged("1", 2, 3), tagged("2", 5, 6)]
    assert critical_path(path) == 7
    # tasks have clocks of their own; the charge is the latest
    assert critical_path([tagged("2", 1, 2), tagged("4", 1, 2, task="2")]) == 4
    # a reply that is not taken moves no clock, but the call lasts until it arrives
    assert critical_path([tagged("9", 1, None), tagged("1", 2, 3)]) == 9
    path = [tagged("1", 1, 2), tagged("3", 3, None), tagged("1", 4, 5)]
    assert critical_path(path) == 4  # sent at 1, arrives at 4; the clock ends at 2
    # a measured request takes its interval
    wall = Exchange(wall=(10, 10 + 5 * 10**8), task="1", sent=1, taken=2)
    assert critical_path([wall, tagged("1", 3, 4)]) == Fraction(3, 2)
    with pytest.raises(ValueError, match="twice"):
        critical_path([tagged("1", 1, 2), tagged("1", 2, 3)])


def test_tagged_requests_charge_their_path_and_untagged_ones_add() -> None:
    untagged = [Exchange(duration=Fraction(1)), Exchange(wall=(0, 10**9))]
    assert charge([tagged("2", 1, 3), tagged("3", 2, 4), *untagged], 10) == 50


def test_the_tag_grammar() -> None:
    assert task_tag((("awere-task", "12 3"),)) == ("12", 3)
    assert task_tag((("accept", "*/*"),)) is None
    for value in ("1", "1 0", "1 01", "a b 1", "x" * 65 + " 1", "1 99999999999"):
        assert task_tag((("awere-task", value),)) == Denied("task_tag_invalid")
    twice = (("awere-task", "1 1"), ("awere-task", "1 2"))
    assert task_tag(twice) == Denied("task_tag_invalid")


def test_computed_durations_are_bounded() -> None:
    assert computed_duration("3/2") == Fraction(3, 2)
    assert computed_duration("0") == 0
    assert computed_duration("86400") == 86400
    for text in ("86401", "-1", "1.5", "1/0", "1" * 65, ""):
        assert computed_duration(text) is None
    # whole nanoseconds only: sums of other denominators grow
    assert computed_duration("1/1000000000") == Fraction(1, 10**9)
    assert computed_duration("3/8") == Fraction(3, 8)
    for text in ("1/3", "1/" + "7" * 62, "1/2000000000"):
        assert computed_duration(text) is None


class _KeepAlive(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    peers: set[tuple[str, int]] = set()

    def do_GET(self) -> None:
        type(self).peers.add(self.client_address)
        self.send_response(200)
        self.send_header("content-length", "2")
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, format: str, *args: object) -> None:
        pass


def test_the_interval_lies_on_the_upstream_socket_and_connections_are_pooled() -> None:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _KeepAlive)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        pool = Pool()
        key = ("a", 0, "http", "127.0.0.1", server.server_address[1], "")
        asked = request_bytes("GET", "/", (("host", "x"),), b"")
        for _ in range(3):
            found = pool.take(key)
            sock = (
                found[0]
                if found is not None
                else socket.create_connection(("127.0.0.1", server.server_address[1]))
            )
            timing: list[int] = []
            answer = exchange(
                sock, scheme="http", host="x", request=asked, method="GET",
                max_body=100, deadline=__import__("time").monotonic() + 5,
                context=None, timing=timing,
                keep=lambda channel: pool.give(key, channel, "127.0.0.1:1"),
            )  # fmt: skip
            assert isinstance(answer, Response) and answer.body == b"ok"
            assert len(timing) == 2 and timing[0] <= timing[1]
        assert len(_KeepAlive.peers) == 1  # one connection carried all three
        assert pool.take(("b", *key[1:])) is None  # by source
        # by identity too: one identity's connection is not another's
        assert pool.take((*key[:5], "other")) is None and pool.take(key) is not None
        pool.close()
    finally:
        server.shutdown()
        server.server_close()


def test_the_measured_end_is_the_last_read_not_after_parsing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A read that returns at 200 followed by 500 units of parsing
    ends the interval at 200."""
    import time as real

    from awere.network import upstream

    clock = [100]

    class _Clock:
        monotonic = staticmethod(real.monotonic)

        @staticmethod
        def monotonic_ns() -> int:
            return clock[0]

    parse = upstream.parse_response

    def slow_parse(*args: Any, **kwargs: Any) -> Any:
        clock[0] += 500
        return parse(*args, **kwargs)

    class _Socket:
        def __init__(self) -> None:
            self.sent = b""

        def settimeout(self, _: float) -> None:
            pass

        def sendall(self, data: bytes) -> None:
            self.sent += data

        def recv(self, _: int) -> bytes:
            clock[0] = 200
            return b"HTTP/1.1 200 OK\r\ncontent-length: 2\r\n\r\nok"

        def close(self) -> None:
            pass

    monkeypatch.setattr(upstream, "time", _Clock)
    monkeypatch.setattr(upstream, "parse_response", slow_parse)
    timing: list[int] = []
    answer = exchange(
        cast(socket.socket, _Socket()), scheme="http", host="x",
        request=request_bytes("GET", "/", (("host", "x"),), b""), method="GET",
        max_body=100, deadline=real.monotonic() + 5, context=None, timing=timing,
    )  # fmt: skip
    assert isinstance(answer, Response) and answer.body == b"ok"
    assert timing == [100, 200]


def _tokens() -> Any:
    found = importlib.util.spec_from_file_location(
        "tokens", TOKENS / "bundle/tokens.py"
    )
    assert found is not None and found.loader is not None
    module = importlib.util.module_from_spec(found)
    found.loader.exec_module(module)
    return module


def test_the_token_latency_model() -> None:
    model = _tokens()
    parameters = {
        "base": "1/2",
        "per_input_token": "1/1000",
        "per_output_token": "1/50",
    }

    def reply(document: object) -> dict[str, object]:
        body = json.dumps(document).encode()
        import base64

        return {"status": 200, "headers": [], "body": base64.b64encode(body).decode()}

    usage = {"usage": {"prompt_tokens": 1000, "completion_tokens": 100}}
    assert model.duration(parameters, reply(usage)) == Fraction(1, 2) + 1 + 2
    other = {"usage": {"input_tokens": 0, "output_tokens": 50}}
    assert model.duration(parameters, reply(other)) == Fraction(3, 2)
    assert model.duration(parameters, reply({"choices": []})) == Fraction(1, 2)
    assert model.duration(parameters, None) == Fraction(1, 2)
    assert model.text_of(Fraction(7, 2)) == "7/2"
    assert model.text_of(Fraction(1, 3)) == "166666667/500000000"  # rounded up to ns
    manifest = read_network_package(json.loads((TOKENS / "manifest.json").read_text()))
    assert manifest.names == () and manifest.duration is not None
    assert set(manifest.duration.parameters) == set(model.PARAMS)


def test_a_duration_interface_is_declared_on_a_port_of_the_package() -> None:
    document = json.loads((TOKENS / "manifest.json").read_text())
    document["duration"]["port"] = 9999
    with pytest.raises(DeclarationError, match="declared port"):
        read_network_package(document)
    del document["duration"]
    with pytest.raises(DeclarationError, match="at least one name"):
        read_network_package(document)


def test_routes_take_computed_durations_from_a_package_or_a_model() -> None:
    interface = (8090, "/duration", {"base": "1", "scale": "2"})
    models = {
        "tokens": ("sha256:" + "1" * 64, interface),
        "site": ("sha256:" + "2" * 64, None),
    }
    network = {
        "routes": {
            "api.test": {
                "target": "real",
                "duration_source": {
                    "kind": "declared",
                    "model": {"package": "tokens", "parameters": {"scale": "3"}},
                },
            },
            "site.test": {
                "target": {"package": "site"},
                "duration_source": {"kind": "declared", "from": "package"},
            },
        }
    }
    table = from_lock(
        network,
        {"a": ["api.test", "site.test"]},
        packages={"site": [8080], "tokens": [8090]},
        models=models,
    )
    api, site = table.routes
    assert api.duration is None and api.computed is not None
    assert (api.computed.kind, api.computed.package, api.computed.port) == (
        "model",
        "tokens",
        8090,
    )
    assert json.loads(api.computed.parameters) == {"base": "1", "scale": "3"}
    assert site.computed is not None and site.computed.kind == "package"
    assert Route.from_document(api.document()) == api
    again = from_lock(
        network, {"a": ["api.test"]}, packages={"site": [8080]}, models=models
    )
    assert again.routes[0].computed == api.computed  # the identity is stable


class _Ends:
    def begin(self, source: str, execution: str, lookup: bool = False) -> None:
        pass

    def end(self, execution: str, cause: str) -> tuple[()]:
        return ()


def test_held_settlements_are_released_with_their_take_and_duration() -> None:
    models = {"m": ("sha256:" + "3" * 64, (8090, "/d", {}))}
    network = {
        "routes": {
            "d.test": {
                "target": "real",
                "duration_source": {"kind": "declared", "duration": "2"},
            },
            "m.test": {
                "target": "real",
                "duration_source": {"kind": "declared", "model": {"package": "m"}},
            },
        }
    }
    table = from_lock(
        network, {"a": ["d.test", "m.test"]}, packages={"m": [8090]}, models=models
    )
    written: list[dict[str, object]] = []

    def put(data: bytes) -> dict[str, object]:
        return {
            "digest": "sha256:" + hashlib.sha256(data).hexdigest(),
            "size": len(data),
            "media_type": "x",
        }

    attempt = NetworkAttempt(table, 10, cast(Any, _Ends()))
    attempt.attach(lambda payload, durable: written.append(payload), put)

    def settled(number: int, route: int, **more: Any) -> Any:
        return record(
            network=number,
            phase="settled",
            source="a",
            execution="a:1",
            route=route + 1,
            outcome="ok",
            status=200,
            start=1,
            end=2,
            **more,
        )

    def release(number: int, **more: Any) -> Any:
        return record(
            network=number,
            phase="release",
            source="a",
            execution="a:1",
            route=1,
            start=0,
            **more,
        )

    async def run() -> int:
        attempt._loop = asyncio.get_running_loop()
        await attempt.begin("a", "a:1", 0)
        # two tagged requests sent alongside on the constant route, taken in turn
        await attempt._journal(Role.PARSING, settled(1, 0, task="1", sent=1))
        await attempt._journal(Role.PARSING, settled(2, 0, task="1", sent=2))
        assert written == []  # held until released
        await attempt._release(Role.PARSING, release(1, taken=3))
        await attempt._release(Role.PARSING, release(2, taken=4))
        # an untagged request on the model's route: its duration comes at release
        await attempt._journal(Role.PARSING, settled(3, 1))
        await attempt._release(Role.PARSING, release(3, duration="3/2"))
        # a tagged request whose reply is never taken: journaled by the fence
        await attempt._journal(Role.PARSING, settled(4, 0, task="2", sent=1))
        with pytest.raises(ValueError, match="duration"):
            await attempt._release(Role.PARSING, release(4, duration="2"))
        return await attempt.end("a", "a:1", "advanced")

    assert asyncio.run(run()) == 35  # max(2, 2) + 3/2, at ten ticks a second
    tasks = [p.get("task") for p in written]
    assert tasks == [
        {"id": "1", "sent": 1, "taken": 3},
        {"id": "1", "sent": 2, "taken": 4},
        None,
        {"id": "2", "sent": 1, "taken": None},
    ]
    computed = table.routes[1].computed
    assert computed is not None
    assert written[2]["charge"] == {"duration": "3/2", "by": computed.by}


def test_tagged_requests_match_their_own_entries() -> None:
    def entry(name: str, tag: tuple[str, int] | None) -> Entry:
        return Entry(name, "a", "r", "x", "same", "ok", None, None, None, True, tag=tag)

    listed = Occurrences.of([entry("1", ("1", 1)), entry("2", ("2", 1))])
    assert cast(Entry, listed.take("same", ("2", 1))).network == "2"
    assert listed.take("same", ("9", 9)) is None  # reserved for its own tag
    assert listed.take("same") is None
    ordered = Sequence_(
        __import__("collections").deque([entry("1", ("1", 1)), entry("2", ("1", 2))])
    )
    assert cast(Entry, ordered.take("same", ("1", 2))).network == "2"
    assert ordered.take("other", ("1", 1)) is None


def test_an_untagged_request_never_takes_a_tagged_reply() -> None:
    """With replies [tagged A, untagged B], the untagged request
    replayed first gets B, and the tagged one still gets A, in either order."""

    def entry(name: str, tag: tuple[str, int] | None) -> Entry:
        return Entry(name, "a", "r", "x", "same", "ok", None, None, None, True, tag=tag)

    for first in (None, ("1", 1)):
        listed = Occurrences.of([entry("A", ("1", 1)), entry("B", None)])
        second = ("1", 1) if first is None else None
        got = [cast(Entry, listed.take("same", t)).network for t in (first, second)]
        assert got == (["B", "A"] if first is None else ["A", "B"])
        ordered = Sequence_(
            __import__("collections").deque([entry("A", ("1", 1)), entry("B", None)])
        )
        got = [cast(Entry, ordered.take("same", t)).network for t in (first, second)]
        assert got == (["B", "A"] if first is None else ["A", "B"])
    # a tagged request whose tag is not listed may take an untagged reply only
    listed = Occurrences.of([entry("A", ("1", 1)), entry("B", None)])
    assert cast(Entry, listed.take("same", ("2", 1))).network == "B"
    assert listed.take("same", ("2", 2)) is None


def test_the_upstream_interval_is_kept_for_every_route() -> None:
    """A declared route's settlement keeps its socket interval, and a
    recording of it serves that interval, not the wider wall, to a measured route."""
    from awere.network.attempt import payload_of
    from awere.network.replay import entry_of
    from awere.network.table import RouteTable

    table = RouteTable(
        (Route(0, "d.test", "http", "d.test", 80, duration=Fraction(2)),), {"a": (0,)}
    )
    message = record(
        network=1, phase="settled", source="a", execution="a:1", route=1,
        scheme="http", host="d.test", port=80, method="GET", target="/",
        outcome="ok", status=200, start=100, end=900, first=300, last=500,
    )  # fmt: skip
    payload = payload_of(message, table, lambda data: {}, t=0)
    assert payload["charge"] == {"duration": "2"} and payload["interval"] == [300, 500]
    entry = entry_of(payload, "1", lambda ref: b"")
    assert entry is not None and entry.interval == (300, 500)


def test_replay_match_vectors() -> None:
    from awere.base.canonical import JsonValue, canonical_json_bytes
    from awere.network.replay import content, ignore_of
    from tests.support.vectors import load_vector_cases

    for case in load_vector_cases("network-1-match.json"):
        ignore = ignore_of({"match_ignore": case.input})
        actual = content(
            None,
            "POST",
            "/",
            (),
            canonical_json_bytes(cast(JsonValue, case.input["body"])),
            ignore,
        )
        assert actual == content(
            None, "POST", "/", (), canonical_json_bytes(cast(JsonValue, case.expected))
        ), case.name


def test_expired_exchange_never_sends(monkeypatch: pytest.MonkeyPatch) -> None:
    from unittest.mock import Mock

    from awere.network import upstream

    sock = Mock()
    monkeypatch.setattr(upstream.time, "monotonic", lambda: 10.0)
    assert exchange(
        sock,
        scheme="http",
        host="test",
        request=b"GET /",
        method="GET",
        max_body=10,
        deadline=10.0,
        context=None,
    ) == Denied("timeout", 504)
    sock.sendall.assert_not_called()
