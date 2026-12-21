"""What the mediator's processes share: the start of a process, the broker's client and
the framework's own answers to a client (spec S9 9.6.3, 9.10.6).

Every process is started by `awere` with `exec`, a cleared environment and only its own
descriptors, whose numbers are its arguments. It reads its configuration from the first
to its end, confines itself, says it is ready, and serves. A process that cannot go on
writes one line to standard error and ends with status `FAILED`; one that loses a peer
ends with status `PEER_LOST`, and `awere` finds the mediator lost either way.

`Recorder` sends a process's records to the framework and holds each until the framework
answers that it has journaled it (S7 7.7.1): an intent before anything is resolved or
sent, a settlement before the client gets anything. Its channel closing means the
framework is gone, and the process ends, closing what is open (item 5).
"""

from __future__ import annotations

import json
import os
import socket
import sys
import threading
import time
from collections.abc import Callable
from typing import NoReturn

from awere.base.canonical import parse_json_bytes
from awere.network.channel import Channel
from awere.network.http import Request, Response
from awere.network.policy import Counts, Effective
from awere.network.table import Route, RouteTable
from awere.network.wire import NO_ROUTE, Kind, Malformed, Message, Value, record

FAILED = 70
PEER_LOST = 71
GRACE_SECONDS = 5.0
"""What an exchange may take past its bound to settle."""
OPEN_AT_ADVANCED = "open_at_advanced"
"""The code of a `not_delivered` settlement of a request still open when its call
answered: the component's R1 fault, counted in `network_outside_execution`."""


def drain(
    condition: threading.Condition, ready: Callable[[], bool], deadline: int
) -> None:
    """All stages of the fence share the framework's monotonic deadline."""
    remaining = (deadline - time.monotonic_ns()) / 10**9
    if remaining <= 0 or not condition.wait_for(ready, remaining):
        raise TimeoutError("the execution drain did not complete")


def fail(text: str) -> NoReturn:
    sys.stderr.write(f"awere mediator: {text}\n")
    sys.stderr.flush()
    os._exit(FAILED)


def lost(text: str) -> NoReturn:
    sys.stderr.write(f"awere mediator: {text}\n")
    sys.stderr.flush()
    os._exit(PEER_LOST)


def descriptors(count: int) -> list[int]:
    """The process's descriptors, from its arguments; -1 stands for none."""
    try:
        numbers = [int(item) for item in sys.argv[1:]]
    except ValueError:
        fail("the arguments are descriptor numbers")
    if len(numbers) != count:
        fail(f"{count} descriptors are expected")
    return numbers


def read_document(descriptor: int) -> dict[str, object]:
    """A JSON object read to the end of `descriptor`, which is closed."""
    data = b""
    with os.fdopen(descriptor, "rb") as source:
        data = source.read()
    try:
        value = parse_json_bytes(data)
    except ValueError:
        fail("the configuration is not JSON")
    if not isinstance(value, dict):
        fail("the configuration is an object")
    return value


def stream(descriptor: int) -> socket.socket:
    return socket.socket(fileno=descriptor)


def denial(
    code: str, status: int, network: int | None, resolved: bool, detail: str = ""
) -> bytes:
    """A denial or failure of the mediator, as the client gets it (S9 9.10.6)."""
    reason = {403: "Forbidden", 502: "Bad Gateway", 504: "Gateway Timeout"}[status]
    payload = {"code": code, "network": network, "resolved": resolved}
    if detail:
        payload["detail"] = detail
    body = json.dumps(payload).encode()
    return (
        f"HTTP/1.1 {status} {reason}\r\nx-awere-network: {code}\r\n"
        "content-type: application/json\r\nconnection: close\r\n"
        f"content-length: {len(body)}\r\n\r\n"
    ).encode() + body


MAX_BUFFERED = 256 << 20
"""Bytes one source's exchanges hold at once in a process, requests and responses."""
DENIALS_PER_SECOND = 50.0
"""The pace of the denials journaled before a request was read, per source."""
DENIAL_BURST = 100
"""Denials of a source journaled at once before its pace applies."""


class Budget:
    """The bytes each source's exchanges hold, bounded by `limit` per source, so that
    one sandbox cannot take the memory of a process that serves them all."""

    def __init__(self, limit: int = MAX_BUFFERED) -> None:
        self.limit = limit
        self.held: dict[str, int] = {}
        self._lock = threading.Lock()

    def take(self, source: str, size: int) -> bool:
        with self._lock:
            total = self.held.get(source, 0) + size
            if total > self.limit:
                return False
            self.held[source] = total
            return True

    def give(self, source: str, size: int) -> None:
        with self._lock:
            self.held[source] = self.held.get(source, 0) - size


class Holding:
    """What one exchange holds of its source's `Budget`, given back at its end."""

    def __init__(self, budget: Budget, source: str) -> None:
        self.budget, self.source, self.size = budget, source, 0

    def take(self, size: int) -> bool:
        if not self.budget.take(self.source, size):
            return False
        self.size += size
        return True

    def release(self, keep: int = 0) -> None:
        """Give back all but `keep` bytes, which stay held (a next request's)."""
        kept = min(keep, self.size)
        self.budget.give(self.source, self.size - kept)
        self.size = kept


class Pace:
    """At most `rate` events a second per source after a burst of `burst`: a caller
    past it waits for its turn, so that what it journals cannot flood the journal."""

    def __init__(
        self, rate: float = DENIALS_PER_SECOND, burst: int = DENIAL_BURST
    ) -> None:
        self.step, self.window = 1.0 / rate, burst / rate
        self._turns: dict[str, float] = {}
        self._lock = threading.Lock()

    def wait(self, source: str) -> float:
        """Wait for the turn of `source`; the seconds waited."""
        now = time.monotonic()
        with self._lock:
            turn = max(now, self._turns.get(source, 0.0)) + self.step
            self._turns[source] = turn
        delay = max(0.0, turn - now - self.window)
        if delay:
            time.sleep(delay)
        return delay


def counts_of(table: RouteTable, document: object) -> dict[tuple[str, int], Counts]:
    """The live use of each route by each source that earlier attempts recorded, from
    the configuration's `used` (`awere.network.mediator.used_of`; S9 9.6.2 item 7), by
    source and route index."""
    found: dict[tuple[str, int], Counts] = {}
    keys = {route.key: route.index for route in table.routes}
    for item in document if isinstance(document, list) else []:
        source, key, requests, size = item
        if key in keys:
            found[(str(source), keys[key])] = Counts(int(requests), int(size))
    return found


class ConnectFailure(str):
    """A broker condition code with its diagnostic text."""

    def __new__(cls, code: str, detail: str) -> ConnectFailure:
        value = super().__new__(cls, code)
        value.detail = detail
        return value

    detail: str


class BrokerClient:
    """Connections through the broker: one `connect` per request, its answer matched by
    request number. The broker's end of the channel closing ends the process."""

    def __init__(self, channel: Channel, name: str) -> None:
        self.channel = channel
        self.name = name
        self._next = 1
        self._waiting: dict[int, tuple[threading.Event, list[object]]] = {}
        self._pooled: dict[int, int] = {}
        """The request of each pooled socket held, by the socket's `id`."""
        self._lock = threading.Lock()

    def start(self) -> None:
        threading.Thread(target=self._read, name="broker", daemon=True).start()

    def connect(
        self,
        route: Route,
        timeout: float,
        abandoned: Callable[[], bool],
        *,
        authority: tuple[str, str, int] | None = None,
    ) -> socket.socket | str:
        """A connected socket to the route's destination, or the broker's code;
        `not_delivered` once `abandoned` says so. `authority` is the request's canonical
        one, which on `*` is the client's. A socket of a package's pool goes back with
        `release`."""
        scheme, host, port = authority or route.authority
        return self._ask(route.index, scheme, host, port, timeout, abandoned)

    def connect_package(
        self, package: str, port: int, timeout: float
    ) -> socket.socket | str:
        """A socket of the pool of `package`, connected to its declared `port`."""
        return self._ask(0, "package", package, port, timeout, lambda: False)

    def release(self, sock: socket.socket) -> None:
        """Give a pooled socket back to the broker (closed here first)."""
        sock.close()
        with self._lock:
            request = self._pooled.pop(id(sock), None)
        if request is not None:
            self.channel.send(Message.of(Kind.RELEASE, request=request))

    def _ask(
        self,
        index: int,
        scheme: str,
        host: str,
        port: int,
        timeout: float,
        abandoned: Callable[[], bool],
    ) -> socket.socket | str:
        with self._lock:
            request = self._next
            self._next += 1
            event = threading.Event()
            box: list[object] = []
            self._waiting[request] = (event, box)
        self.channel.send(
            Message.of(
                Kind.CONNECT,
                request=request,
                route=index,
                scheme=scheme,
                host=host,
                port=port,
            )
        )
        deadline = time.monotonic() + timeout
        while not event.wait(max(0.0, min(0.05, deadline - time.monotonic()))):
            if abandoned() or time.monotonic() > deadline:
                with self._lock:  # an answer arrives under the lock, or not at all
                    self._waiting.pop(request, None)
                    late = box[0] if box else None
                if isinstance(late, socket.socket):
                    self.release(late)
                return "not_delivered" if abandoned() else "timeout"
        answer = box[0]
        assert isinstance(answer, (socket.socket, str))
        return answer

    def _read(self) -> None:
        while True:
            try:
                received = self.channel.receive()
            except (Malformed, OSError) as error:
                lost(f"{self.name}: the broker's channel failed: {error}")
            if received is None:
                lost(f"{self.name}: the broker is gone")
            message, descriptor = received
            request = message.integer("request")
            answer: object
            if message.kind is Kind.CONNECTED and descriptor is not None:
                answer = socket.socket(fileno=descriptor)
                if message.text("address") == "pool":
                    with self._lock:
                        self._pooled[id(answer)] = request
            else:
                answer = ConnectFailure(message.text("code"), message.text("detail"))
            with self._lock:  # one step, so that a request that gives up finds it
                waiting = self._waiting.pop(request, None)
                if waiting is not None:
                    waiting[1].append(answer)
                    waiting[0].set()
            if waiting is None and isinstance(answer, socket.socket):
                self.release(answer)


type Asked = tuple[
    tuple[str, str, int] | None, str, str, tuple[tuple[str, str], ...], bytes
]
"""A request as its record holds it: authority (None before step 2 gave one), method,
target, headers and body. An effective request holds placeholders and no value."""


def asked(request: Request) -> Asked:
    return (None, request.method, request.target, request.headers, request.body)


def effective_asked(effective: Effective) -> Asked:
    return (
        (effective.scheme, effective.host, effective.port),
        effective.method,
        effective.target,
        effective.headers,
        effective.body,
    )


def pairs(headers: tuple[tuple[str, str], ...]) -> tuple[tuple[bytes, bytes], ...]:
    return tuple(
        (k.encode("latin-1", "replace"), v.encode("latin-1", "replace"))
        for k, v in headers
    )


def record_of(
    network: int,
    phase: str,
    source: str,
    execution: str,
    route: Route | None,
    request: Asked | None,
    *,
    start: int,
    end: int = 0,
    arrival: int = 0,
    released: int = 0,
    outcome: str = "",
    code: str = "",
    detail: str = "",
    resolved: bool = True,
    response: Response | None = None,
    address: str = "",
    credential: str = "",
    first: int = 0,
    last: int = 0,
    tag: tuple[str, int] | None = None,
) -> Message:
    """The `record` of one phase of an exchange (S7B 7B.4); `first` and `last` bound
    its interval on the upstream socket, and `tag` is the request's task and sequence
    number of the request."""
    values: dict[str, Value] = {}
    if request is not None:
        authority, method, target, headers, body = request
        if authority is not None:
            values.update(scheme=authority[0], host=authority[1], port=authority[2])
        values.update(method=method, target=target, headers=pairs(headers), body=body)
    if response is not None:
        values.update(
            status=response.status,
            response_headers=pairs(response.headers),
            response_body=response.body,
        )
    return record(
        network=network,
        phase=phase,
        source=source,
        execution=execution,
        route=NO_ROUTE if route is None else route.index + 1,
        credential=credential,
        outcome=outcome,
        code=code,
        detail=detail,
        resolved=int(resolved),
        address=address,
        start=start,
        end=end,
        arrival=arrival,
        released=released,
        first=first,
        last=max(first, last) if first else 0,
        task="" if tag is None else tag[0],
        sent=0 if tag is None else tag[1],
        **values,
    )


def resolved_by(route: Route, response: Response) -> bool:
    """Whether a complete response makes the outcome known: not a 5xx on a route with
    side effects, where a gateway can fail after the effect (S9 9.10.7)."""
    return not (route.side_effects and response.status >= 500)


class Recorder:
    """Records to the framework, each held until `recorded` answers (S7 7.7.1)."""

    def __init__(self, channel: Channel) -> None:
        self.channel = channel
        self._waiting: dict[tuple[int, str], threading.Event] = {}
        self._answers: dict[tuple[int, str], Message] = {}
        self._lock = threading.Lock()

    def start(self) -> None:
        threading.Thread(target=self._read, name="records", daemon=True).start()

    def record(self, message: Message) -> None:
        """Send one `record` and return once the framework has journaled it."""
        key = (message.integer("network"), message.text("phase"))
        event = threading.Event()
        with self._lock:
            self._waiting[key] = event
        try:
            self.channel.send(message)
        except OSError:
            lost("the framework is gone")
        event.wait()

    def ask(self, message: Message) -> Message:
        """Get the framework's answer to an immediate lookup."""
        self.record(message)
        key = (message.integer("network"), "lookup")
        with self._lock:
            return self._answers.pop(key)

    def _read(self) -> None:
        while True:
            try:
                received = self.channel.receive()
            except (Malformed, OSError) as error:
                lost(f"the record channel failed: {error}")
            if received is None:
                lost("the framework is gone")
            message = received[0]
            key = (message.integer("network"), message.text("phase"))
            with self._lock:
                event = self._waiting.pop(key, None)
                if message.kind is Kind.ANSWER:
                    self._answers[key] = message
            if event is not None:
                event.set()


def serve_control(
    channel: Channel, handle: Callable[[Message, int | None], Message | None]
) -> NoReturn:
    """Answer the framework's control messages until `shutdown` or its end of the
    channel closing; `handle` gives each answer."""
    while True:
        try:
            received = channel.receive()
        except (Malformed, OSError) as error:
            lost(f"the control channel failed: {error}")
        if received is None:
            lost("the framework is gone")
        message, descriptor = received
        if message.kind is Kind.SHUTDOWN:
            channel.send(Message.of(Kind.READY))
            os._exit(0)
        try:
            answer = handle(message, descriptor)
        except TimeoutError as error:
            lost(str(error))
        if answer is not None:
            channel.send(answer)
