"""The parsing process's `release` of a held settlement (Architecture §7, Mediator processes and record release), in process: a
computed duration is given only for a settlement that is not transient; a duration
that fails ends a reply released in segments, a take waits without an idle bound,
and each source gets a share of the latency model's pool. Its payload counts against
the source's budget."""

from __future__ import annotations

import socket
import threading
import time
from typing import Any, cast

import pytest

from awere.network import parsing as module
from awere.network.http import Request, Response
from awere.network.parsing import (
    Parsing,
    _ConnectionState,
    _Execution,
    _Held,
    _RequestState,
)
from awere.network.serve import Budget, Holding
from awere.network.table import from_lock
from awere.network.wire import Message

MODELS = {"m": ("sha256:" + "3" * 64, (8090, "/d", {}))}


class _Recorder:
    def __init__(self) -> None:
        self.records: list[Message] = []

    def record(self, message: Message) -> None:
        self.records.append(message)


def _parsing() -> tuple[Parsing, _Recorder]:
    table = from_lock(
        {
            "routes": {
                "m.test": {
                    "target": "real",
                    "duration_source": {"kind": "declared", "model": {"package": "m"}},
                }
            }
        },
        {"a": ["m.test"], "b": ["m.test"]},
        packages={"m": [8090]},
        models=MODELS,
    )
    recorder = _Recorder()
    found = Parsing(table, cast(Any, None), None, cast(Any, recorder))
    found.ready["m"].set()
    return found, recorder


ASKED = (("https", "m.test", 443), "GET", "/", (), b"")


def _connection(holding: Holding | None = None) -> _ConnectionState:
    return _ConnectionState(bytearray(), 1 << 20, holding or Holding(Budget(), "a"))


def _held(
    parsing: Parsing,
    execution: _Execution,
    response: Response | None,
    streamed: bool = False,
) -> _RequestState:
    route = parsing.table.routes[0]
    return _RequestState(
        _connection(),
        marked=True,
        network=7,
        held=_Held(7, execution, route, ASKED, response, False),
        streamed=streamed,
    )


def test_no_duration_is_computed_when_the_reply_is_not_delivered() -> None:
    """A declared exchange whose client left is transient, even with a 200 head."""
    parsing, recorder = _parsing()
    execution = _Execution("a", "a:1")

    def forbidden(*_: Any) -> Any:
        pytest.fail("a reply not delivered asked the latency model")

    parsing._model = forbidden  # ty: ignore[invalid-assignment]

    def answered(_: Any, state: _RequestState, *__: Any) -> bool:
        parsing._settle(
            state,
            7,
            "a",
            execution,
            parsing.table.routes[0],
            ASKED,
            1,
            "not_delivered",
            response=Response(200, "", (), b"x"),
        )
        return False  # the client went before its reply

    parsing._answered = answered  # ty: ignore[invalid-assignment]
    parsing.executions["a"] = execution
    left, right = socket.socketpair()
    try:
        request = Request("GET", "/", (), b"")
        connection = _connection()
        state = _RequestState(connection)
        assert parsing._serve(left, connection, state, "a", 0, request) is False
    finally:
        left.close()
        right.close()
    settled, release = recorder.records
    assert settled.text("outcome") == "not_delivered"
    assert release.text("phase") == "release" and release.text("duration") == ""
    assert execution.pending == 0


def test_a_streamed_reply_whose_duration_fails_ends_without_its_last_chunk() -> None:
    """No 502 inside the open chunked body; the connection ends."""
    parsing, recorder = _parsing()
    parsing._model = lambda *_: None  # ty: ignore[invalid-assignment]
    state = _held(parsing, _Execution("a", "a:1"), Response(200, "", (), b"x"), True)
    left, right = socket.socketpair()
    try:
        assert parsing._give(state, left, b"1\r\nx\r\n0\r\n\r\n", False) is False
        left.close()
        assert right.recv(100) == b""  # nothing more was sent
    finally:
        right.close()
    assert recorder.records[0].text("code") == "latency_model_failed"
    # not streamed: the client gets the 502
    state = _held(parsing, _Execution("a", "a:1"), Response(200, "", (), b"x"))
    left, right = socket.socketpair()
    try:
        parsing._give(state, left, b"ignored", True)
        assert b" 502 " in right.recv(1000)
    finally:
        left.close()
        right.close()


def test_a_take_has_no_idle_bound(monkeypatch: pytest.MonkeyPatch) -> None:
    """A reply awaited after the idle bound is still taken."""
    monkeypatch.setattr(module, "IDLE_SECONDS", 0.2)
    parsing, _ = _parsing()
    execution = _Execution("a", "a:1")
    left, right = socket.socketpair()

    def later() -> None:
        time.sleep(0.6)
        right.sendall(b"TAKE * HTTP/1.1\r\nhost: x\r\nawere-task: 1 2\r\n\r\n")

    threading.Thread(target=later, daemon=True).start()
    try:
        assert parsing._take(left, _connection(), execution, ("1", 1)) == 2
    finally:
        left.close()
        right.close()


def test_a_latency_model_is_shared_fairly_and_its_payload_charged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One source's calls in the model's pool do not hold another's;
    the whole call is bounded; the payload counts against the source's budget."""
    monkeypatch.setattr(module, "MODEL_SECONDS", 0.3)
    parsing, _ = _parsing()
    route = parsing.table.routes[0]
    answer = Response(200, "", (), b'{"duration": "1"}')
    parsing._ask_model = lambda *_: answer  # ty: ignore[invalid-assignment]
    holding = Holding(Budget(), "a")
    flood = parsing._share("m", "a")
    assert flood.acquire(timeout=1)  # source a's share is in use
    started = time.monotonic()
    assert parsing._model(route, ASKED, None, "a", holding) is None  # waits for itself
    assert time.monotonic() - started < 2
    assert parsing._model(route, ASKED, None, "b", holding) == "1"  # b is not held up
    flood.release()
    holding = Holding(Budget(limit=800), "a")
    big = Response(200, "", (), b"x" * 1000)
    assert parsing._model(route, ASKED, big, "a", holding) is None  # over the budget
    assert parsing._model(route, ASKED, None, "a", holding) == "1"
    assert holding.size == 0


@pytest.mark.parametrize("status", [408, 429, 502, 503, 504])
def test_a_transient_reply_never_asks_the_latency_model(status: int) -> None:
    parsing, recorder = _parsing()

    def forbidden(*_: Any) -> None:
        pytest.fail("a transient reply asked the latency model for a duration")

    parsing._model = forbidden  # ty: ignore[invalid-assignment]
    state = _held(parsing, _Execution("a", "a:1"), Response(status, "", (), b"retry"))
    assert parsing._give(state, None, b"", True) is False
    assert recorder.records[0].text("duration") == ""
    assert recorder.records[0].text("code") == ""


@pytest.mark.parametrize("kind", ["package", "model"])
@pytest.mark.parametrize(
    ("outcome", "status"),
    [
        ("ok", 429),
        ("denied", 0),
        ("failed", 0),
        ("timeout", 0),
        ("not_delivered", 200),
    ],
)
def test_a_void_settlement_reads_no_package_duration_header(
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    outcome: str,
    status: int,
) -> None:
    from dataclasses import replace

    parsing, recorder = _parsing()
    route = parsing.table.routes[0]
    assert route.computed is not None
    route = replace(route, computed=replace(route.computed, kind=kind))
    execution = _Execution("a", "a:1")
    response = (
        Response(status, "", (("awere-duration", "invalid"),), b"retry")
        if status
        else None
    )

    def forbidden(*_: Any) -> Any:
        pytest.fail("a void settlement read a duration header or asked its model")

    monkeypatch.setattr(Response, "values", forbidden)
    parsing._model = forbidden  # ty: ignore[invalid-assignment]
    state = _RequestState(_connection(), duration_response=response)
    parsing._settle(
        state, 7, "a", execution, route, ASKED, 1, outcome, response=response
    )
    parsing._give(state, None, b"", True)
    assert recorder.records[-1].text("phase") == "release"
    assert (
        recorder.records[-1].text("duration") == recorder.records[-1].text("code") == ""
    )


def test_a_streamed_package_reply_without_a_valid_duration_is_read_whole() -> None:
    """A reply that is not transient and has no valid
    duration header is not streamed, so it fails at settlement before any of it is
    released; a transient reply needs no duration and streams."""
    table = from_lock(
        {
            "routes": {
                "p.test": {
                    "target": {"package": "p"},
                    "duration_source": {"kind": "declared", "from": "package"},
                }
            }
        },
        {"a": ["p.test"]},
        packages={"p": [8090]},
        models={"p": ("sha256:" + "4" * 64, None)},
    )
    parsing = Parsing(table, cast(Any, None), None, cast(Any, _Recorder()))
    route = table.routes[0]
    sse = (("content-type", "text/event-stream"),)
    left, right = socket.socketpair()
    try:
        begin = parsing._stream(
            left, _RequestState(), _Execution("a", "a:1"), route, 7, 0
        )
        assert begin is not None
        for status, given, streams in (
            (200, (), False),
            (200, (("awere-duration", "invalid"),), False),
            (200, (("awere-duration", "1"),), True),
            (429, (), True),
        ):
            made: list[Any] = []
            found = begin(Response(status, "", (*sse, *given), b""), made)
            assert (found is not None) is streams, (status, given)
    finally:
        left.close()
        right.close()


@pytest.mark.parametrize("marked", [False, True])
def test_a_first_read_over_the_source_budget_still_reads_its_marking(
    marked: bool,
) -> None:
    parsing, recorder = _parsing()
    left, right = socket.socketpair()
    holding = Holding(Budget(limit=1), "a")
    wire = (
        b"GET / HTTP/1.1\r\nhost: x\r\n"
        + (b"awere-mark: 1\r\n" if marked else b"")
        + b"\r\n"
    )
    right.sendall(wire)
    try:
        connection = _ConnectionState(bytearray(), 1024, holding)
        state = _RequestState(connection)
        assert parsing._read(left, "a", connection, state) is None
        data = right.recv(4096)
        if marked:
            assert b"x-awere-network: source_buffer" in data
            assert b'"network": 1' in data
        else:
            assert data == b""
        assert recorder.records[0].text("code") == "source_buffer"
    finally:
        left.close()
        right.close()


@pytest.mark.parametrize("stage", ["parsing", "marker", "credential"])
def test_drain_timeout_never_acknowledges_partial_settlements(
    monkeypatch, stage: str
) -> None:
    from unittest.mock import Mock

    from awere.network.credential import Credential
    from awere.network.wire import Kind

    parsing, recorder = _parsing()
    channel = Mock()
    parsing.credential = channel
    keyed = Credential(parsing.table, {}, channel, cast(Any, None), cast(Any, recorder))
    parsing.executions["a"] = _Execution("a", "e", pending=1)
    keyed.pending["e"] = 1
    if stage == "credential":
        keyed.marked.add("e")
    process = parsing if stage == "parsing" else keyed
    waits = []

    def simulated(predicate, timeout):
        waits.append(timeout)
        return predicate()

    monkeypatch.setattr(process.drained, "wait_for", simulated)
    deadline = time.monotonic_ns() + 7200 * 10**9
    with pytest.raises(TimeoutError):
        message = Message.of(
            Kind.END, execution="e", cause="advanced", deadline=deadline
        )
        process.control(message, None)
    assert keyed.pending["e"] == 1
    assert waits and all(7190 < wait <= 7200 for wait in waits)
    channel.send.assert_not_called()
