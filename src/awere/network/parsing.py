"""The parsing process (spec S9 9.6.3): the only mediator process that faces a sandbox.

    python -I -m awere.network.parsing CONFIGURATION CONTROL RECORDS BROKER CREDENTIAL

It holds the route table and no real key, accepts on the listeners the framework hands
it (`listen`), and serves each connection in a thread of its own. The source of a
request is the listener that accepted it, never anything in the request (S9 9.6.6).

Each connection carries one request at a time, read whole by the parser
(`awere.network.http`) and answered before the next is read. The connection's thread owns
its state (`_ConnectionState`) and a fresh state for each request (`_RequestState`), and
passes them explicitly to the marking, the streaming, the settlement and the release of a
held settlement. A request is admitted only


while its source has an open execution (`begin` to `end`, step 1; `outside_execution`
otherwise), and `awere.network.policy.admit` runs steps 2 to 6. Past the route's
`limits` it is `route_limit` (step 7). On a credentialed route the effective request
crosses as an `exchange` to the credential process, whose sanitised reply is checked
like any input and released; on any other route this process connects through the
broker, sends the request built from the effective one, and decodes and filters the
response itself (steps 9 to 13). Bytes the parser refuses get a condition rendered by
the request's marking (9.10.6), and the connection is closed. A denial on a route
settles with the outcome `denied`, which costs nothing on a `declared` route (S4 4.5.6).

Connections and held bytes are bounded per source (`MAX_CONNECTIONS`, and
`serve.MAX_BUFFERED` over each exchange's request and response, a body of a known length
held whole once its head is read), so that one sandbox cannot starve another; a request is parsed as it arrives, each byte once
(`http.Progress`). The denials journaled before a request was read (a connection over
the bound, bytes the parser refuses, a request over the budget) keep a pace per source
(`serve.Pace`). Limits count per source and route, from the use that earlier attempts
recorded (`used` in the configuration). A `CONNECT` for a
name the source has a route to is answered 200 and TLS is terminated with a leaf of the
attempt's authority (`awere.network.tls`, S9 9.7.6); the requests inside the tunnel are
read like any other, with `Host` checked against the name. A name without a route, or a
termination that fails (a pinned client, bytes that are no TLS), is denied: a condition
rendered by the CONNECT's marking, or the close of the connection once the 200 is sent,
and it settles as `denied`.

**Records** (S7 7.7.1, S9 9.10). Every request this process answers is journaled through
the framework on RECORDS, a denial or a refusal of the parser too: a live request on an
uncredentialed route has an `intent` before the broker resolves or connects anything, and
each request one `settled` before the client gets anything. A credentialed exchange is
journaled by the credential process, and this one tells it `gone` when the client goes
or the execution ends. On `end` the execution admits nothing more and its clients are
closed; every exchange still open runs to its settlement, bounded by its route's
`timeout`, as `not_delivered` (its interval ending at `end`) or `timeout`, and only then
does `ended` answer.

**Streamed replies** (S9 9.6.8). A reply whose body
has no length is released in segments while it arrives, each journaled as a `segment`
before it is released, the client getting a chunked body; on a credentialed route the
segments come from the credential process, journaled there. A reply served again in
segments is released in them, at once. A WebSocket upgrade is refused by the parser
(`websocket_unsupported`).

**Network packages** (Architecture §7, Package launch and capture). A route to a package is served live through a socket of
the package's pool, which the broker lends and this process `release`s after the exchange;
plain HTTP goes to the package's port whatever the client's scheme, and no intent is
written. Such a request waits for the package's readiness, which this process polls on
`package` `wait` (a `GET` of the readiness path through the pool, until a 2xx answer); a
package `lost` fails its routes (`failed`, `package_lost`). A package that lists routes is
a source too, whose requests belong to no execution: the framework opens it once with the
execution `""`, which nothing ends. For each request of a package source this process
holds whether its reply may not have been read, from its arrival until a next request on
its connection or the connection's close; `requests` gives those sets (`held`).
"""

from __future__ import annotations

import base64
import dataclasses
import json
import os
import queue
import select
import socket
import ssl
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from awere.base.canonical import parse_json_bytes
from awere.network.channel import Channel
from awere.network.confine import Role, Unconfined, confine
from awere.network.http import (
    LAST_CHUNK,
    Headers,
    Incomplete,
    Progress,
    Refused,
    Request,
    Response,
    chunk,
    connection_options,
    parse_request,
    request_bytes,
    response_bytes,
    segmented,
    stream_head,
    valid_reply_head,
)
from awere.network.policy import (
    CONDITION_HEADER,
    MARK_HEADER,
    TAKE_METHOD,
    Counts,
    Denied,
    Effective,
    Tunnel,
    admit,
    authority,
    sanitise,
    streaming,
    task_tag,
    transient,
    tunnel_authority,
)
from awere.network.segments import SegmentBudget, Streamer
from awere.network.serve import (
    GRACE_SECONDS,
    OPEN_AT_ADVANCED,
    Asked,
    BrokerClient,
    Budget,
    Holding,
    Pace,
    Recorder,
    asked,
    counts_of,
    denial,
    descriptors,
    drain,
    effective_asked,
    fail,
    lost,
    pairs,
    read_document,
    record_of,
    resolved_by,
    serve_control,
    stream,
)
from awere.network.table import (
    DURATION_HEADER,
    MODEL_SECONDS,
    Route,
    RouteTable,
    computed_duration,
)
from awere.network.tls import Terminator, available
from awere.network.upstream import Pool, exchange, reserved, tls_context
from awere.network.upstream import verify_of as _verify
from awere.network.wire import (
    CONTROL,
    MAX_BODY,
    NO_ROUTE,
    RECORDS,
    STRUCTURED,
    Kind,
    Malformed,
    Message,
    record,
)

_CHUNK = 1 << 16
EXCHANGE_SECONDS = 300.0
"""The bound of an exchange whose route states no `timeout`."""


def readable() -> list[str]:
    """What the parsing process may read once confined: the interpreter, its libraries
    and the framework's code."""
    framework = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    places = {
        sys.prefix,
        sys.base_prefix,
        os.path.dirname(os.path.realpath(sys.executable)),
        framework,
        "/usr",
        "/lib",
        "/lib64",
        "/etc/ld.so.cache",
        "/etc/ssl",
    }
    return sorted(places | {os.path.realpath(place) for place in places})


def client_gone(client: socket.socket) -> bool:
    """Whether the client has closed or shut its side (S7 7.7.1 item 4)."""
    try:
        poller = select.poll()
        poller.register(client.fileno(), select.POLLRDHUP | select.POLLHUP)
        return any(
            mask
            & (select.POLLRDHUP | select.POLLHUP | select.POLLERR | select.POLLNVAL)
            for _, mask in poller.poll(0)
        )
    except (OSError, ValueError):
        return True


@dataclass
class _Execution:
    source: str
    name: str
    open: set[socket.socket] = field(default_factory=set)
    """The client connections with an exchange open."""
    pending: int = 0
    """Requests being answered: `end` waits until none is."""
    ended: bool = False
    ended_at: int = 0
    """When `end` arrived: an exchange open then has its interval end there."""
    cause: str = ""
    lookup: bool = False
    """Whether each request asks the framework for its answer source first (step 7)."""
    tags: dict[str, set[int]] = field(default_factory=dict)
    """The sequence numbers each task used in the execution (S9 9.6.8)."""


@dataclass
class _ConnectionState:
    """One client connection, owned by the thread that serves it (`_connection`)."""

    buffer: bytearray
    """The bytes read and not yet parsed into a request."""
    bound: int
    """The largest body a request of the source may have."""
    holding: Holding
    """The connection's share of the source's buffer budget."""
    received_at: int = 0
    """When the last chunk was read, including any bytes for the next request."""
    after: bool = False
    """Whether the client sent more, or closed, since its last request was read: it has
    its reply."""
    entry: dict[str, Any] | None = None
    """For a package source, the current request as `requests` reports it (`_track`)."""


@dataclass(frozen=True)
class _Held:
    """A settlement the framework holds until this request's `release` (`_give`)."""

    network: int
    execution: _Execution
    route: Route | None
    request: Asked | None
    response: Response | None
    known: bool
    """Whether the exchange is known to be transient already (no duration)."""


@dataclass
class _RequestState:
    """What answering one request carries from its marking to its release: the marking
    and `network` a condition is rendered with, the task tag, the held settlement, and
    what the release needs of the reply (streamed, the head with the package's duration).
    A fresh one for each request read on a connection; a take is read in one of its own,
    untagged (`_take`)."""

    connection: _ConnectionState | None = None
    """The connection; None for a denial journaled before one is served (`_accept`)."""
    arrival: int = 0
    marked: bool = False
    """Whether the request asked for AWERE conditions (`MARK_HEADER`, 9.10.6)."""
    network: int | None = None
    """The `network` number of the request's last record, which a condition names."""
    resolved: bool = True
    """Whether the external outcome is known (S9 9.10.7)."""
    tag: tuple[str, int] | None = None
    """The task tag of the request (S9 9.6.8)."""
    settlement: Callable[[int], None] | None = None
    """A plain live settlement to send in one message at reply release."""
    held: _Held | None = None
    """The settlement the framework holds for the request's `release`."""
    streamed: bool = False
    """Whether part of the reply was released in segments already."""
    duration_response: Response | None = None
    """The reply, or its head, whose `awere-duration` a package gave."""

    def condition(self, code: str, status: int = 403, detail: str = "") -> bytes:
        """An AWERE condition, rendered only for a marked request, after settlement."""
        if not self.marked:
            return b""
        return denial(code, status, self.network, self.resolved, detail)

    def tag_in(self, execution: _Execution | None) -> tuple[str, int] | None:
        """The request's tag, inside an execution."""
        return None if execution is None else self.tag


MAX_CONNECTIONS = 256
"""Open connections of one source."""
THREAD_STACK = 2 << 20
"""The stack of each thread: the address space is bounded (`confine.MEMORY`)."""
IDLE_SECONDS = 120.0
"""How long a connection may wait for its next request."""
HANDSHAKE_SECONDS = 10.0
"""How long a client may take to complete TLS in a tunnel."""
MODEL_SHARE = 1
"""The requests one source may have in a latency model's pool at once."""
MODEL_REPLY = 1 << 16
"""The largest answer of a latency model."""


class Parsing:
    def __init__(
        self,
        table: RouteTable,
        broker: BrokerClient,
        credential: Channel | None,
        recorder: Recorder,
        context: ssl.SSLContext | None = None,
        terminator: Terminator | None = None,
        used: object = None,
        budget: Budget | None = None,
    ) -> None:
        self.table = table
        self.terminator = terminator
        self.broker = broker
        self.credential = credential
        self.recorder = recorder
        self.context = context
        self.lock = threading.Lock()
        self.drained = threading.Condition(self.lock)
        self.executions: dict[str, _Execution] = {}
        """The open execution of each source."""
        self.network = 0
        self.replies: dict[int, queue.SimpleQueue[Message]] = {}
        """The messages of the credential process for each exchange it carries."""
        self.counts: dict[tuple[str, int], Counts] = counts_of(table, used)
        """The use of each route by each source, by source and route index."""
        self.connections: dict[str, int] = {}
        self.budget = budget or Budget()
        self.pace = Pace()
        self.ready = {key: threading.Event() for key in table.packages}
        """Set once a package answered its readiness poll, or was lost."""
        self.lost: set[str] = set()
        self.held: dict[str, dict[int, dict[str, Any]]] = {}
        """Per package source, the last request of each of its connections whose reply
        it may not have read (S9 9.6.9 item 6)."""
        self.pool = Pool()
        """Idle upstream connections (`upstream.Pool`)."""
        self.segments = SegmentBudget()
        """The journal segment budget for each source (S9 9.6.8 step 15)."""
        self.shares: dict[tuple[str, str], threading.Semaphore] = {}
        """Each source's share of each latency model's pool (`_share`)."""

    # Control ---------------------------------------------------------------------

    def control(self, message: Message, descriptor: int | None) -> Message:
        if message.kind is Kind.LISTEN:
            assert descriptor is not None
            listener = socket.socket(fileno=descriptor)
            source, port = message.text("source"), message.integer("port")
            threading.Thread(
                target=self._accept, args=(listener, source, port), daemon=True
            ).start()
            return Message.of(Kind.READY)
        if message.kind is Kind.BEGIN:
            source, name = message.text("source"), message.text("execution")
            lookup = bool(message.integer("lookup"))
            with self.lock:
                self.executions[source] = _Execution(source, name, lookup=lookup)
            return Message.of(Kind.BEGUN, execution=name)
        if message.kind is Kind.TRUST:
            pem = "" if self.terminator is None else self.terminator.pem
            return Message.of(Kind.TRUSTED, pem=pem)
        if message.kind is Kind.PACKAGE:
            key, state = message.text("package"), message.text("state")
            if key not in self.ready:
                lost(f"no package {key!r}")
            if state == "lost":
                with self.lock:
                    self.lost.add(key)
                self.ready[key].set()
            elif state == "wait":
                state = self._poll_ready(
                    key,
                    message.integer("port"),
                    message.text("path"),
                    message.integer("timeout") / 1000,
                )
            else:
                lost(f"no package state {state!r}")
            return Message.of(Kind.PACKAGE_STATE, package=key, state=state)
        if message.kind is Kind.REQUESTS:
            return Message.of(Kind.HELD, entries=self._held_requests())
        if message.kind is Kind.END:
            name = message.text("execution")
            self._end(name, message.text("cause"), message.integer("deadline"))
            return Message.of(Kind.ENDED, execution=name)
        lost(f"no control message {message.kind.name} is answered here")

    def _end(self, name: str, cause: str, deadline: int) -> None:
        """The drain (S7 7.7.1 item 4): admit nothing more, close the clients, and let
        every exchange still open run to its settlement, which its route's `timeout`
        bounds."""
        with self.lock:
            found = [e for e in self.executions.values() if e.name == name]
            for execution in found:
                del self.executions[execution.source]
                execution.ended = True
                execution.ended_at = time.monotonic_ns()
                execution.cause = cause
                for sock in execution.open:
                    _shut(sock)
            drain(self.drained, lambda: all(e.pending == 0 for e in found), deadline)
        if self.credential is not None:
            # after every `exchange` and `gone` of the execution (S7 7.7.1 item 3)
            self.credential.send(Message.of(Kind.ENDED, execution=name))

    # Packages --------------------------------------------------------------------

    def _poll_ready(self, key: str, port: int, path: str, seconds: float) -> str:
        """Poll the package's readiness path through its pool until a 2xx answer, the
        package is lost, or `seconds` pass."""
        deadline = time.monotonic() + seconds
        asked = request_bytes(
            "GET", path, (("host", "localhost"), ("connection", "close")), b""
        )
        while time.monotonic() < deadline:
            if key in self.lost:
                return "lost"
            left = deadline - time.monotonic()
            sock = self.broker.connect_package(key, port, left)
            if isinstance(sock, socket.socket):
                try:
                    answer = exchange(
                        sock,
                        scheme="http",
                        host="localhost",
                        request=asked,
                        method="GET",
                        max_body=MAX_BODY,
                        deadline=min(deadline, time.monotonic() + 5.0),
                        context=None,
                    )
                finally:
                    self.broker.release(sock)
                if isinstance(answer, Response) and 200 <= answer.status < 300:
                    self.ready[key].set()
                    return "ready"
            time.sleep(min(0.1, max(0.0, deadline - time.monotonic())))
        return "not_ready"

    def _track(
        self,
        connection: _ConnectionState | None,
        route: Route | None,
        network: int,
        settled: bool,
        **more: Any,
    ) -> None:
        """Note a package request of `connection` (`_connection`)."""
        entry = None if connection is None else connection.entry
        if entry is None or entry.get("network") not in (None, network):
            return
        with self.lock:
            entry.update(
                network=network,
                route=None if route is None else route.key,
                settled=settled,
                **more,
            )

    def _held_requests(self) -> bytes:
        """The package requests that may repeat at startup, by package: `open`, with no
        settlement yet, and `unconsumed`, settled and their reply perhaps unread."""
        found: dict[str, dict[str, list[dict[str, Any]]]] = {}
        with self.lock:
            for source, entries in sorted(self.held.items()):
                sets: dict[str, list[dict[str, Any]]] = {"open": [], "unconsumed": []}
                for entry in entries.values():
                    if entry.get("network") is None or entry.get("route") is None:
                        continue
                    item = {"network": entry["network"], "route": entry["route"]}
                    if entry["settled"]:
                        item["resolved"] = entry.get("resolved", True)
                        sets["unconsumed"].append(item)
                    else:
                        sets["open"].append(item)
                for items in sets.values():
                    items.sort(key=lambda item: item["network"])
                found[source] = sets
        return json.dumps(found, sort_keys=True).encode()

    # Records ---------------------------------------------------------------------

    def _next(self) -> int:
        with self.lock:
            self.network += 1
            return self.network

    def _settle(
        self,
        state: _RequestState,
        network: int,
        source: str,
        execution: _Execution | None,
        route: Route | None,
        request: Asked | None,
        start: int,
        outcome: str,
        code: str = "",
        *,
        detail: str = "",
        resolved: bool = True,
        response: Response | None = None,
        address: str = "",
        first: int = 0,
        last: int = 0,
    ) -> None:
        """Send the settlement to the framework before releasing the reply (step 15)."""
        state.network = network
        state.resolved = resolved
        end = time.monotonic_ns()
        if execution is not None and execution.ended_at:
            end = min(end, max(start, execution.ended_at))
            if outcome == "not_delivered" and execution.cause == "advanced":
                code = code or OPEN_AT_ADVANCED
        arrival = (
            state.arrival
            if execution is not None
            and execution.name
            and (outcome != "denied" or code == "route_limit")
            else 0
        )

        def journal(released: int = 0) -> None:
            self.recorder.record(
                record_of(
                    network,
                    "settled",
                    source,
                    "" if execution is None else execution.name,
                    route,
                    request,
                    start=start,
                    end=end,
                    arrival=arrival,
                    released=released,
                    outcome=outcome,
                    code=code,
                    detail=detail,
                    resolved=resolved,
                    response=response,
                    address=address,
                    first=first,
                    last=min(last, end) if first else 0,
                    tag=state.tag_in(execution),
                )
            )

        if arrival and not self._holds(state, execution, route):
            state.settlement = journal
        else:
            journal()
            self._hold(
                state,
                network,
                execution,
                route,
                request,
                response,
                known=transient(outcome, None if response is None else response.status),
            )
        if source in self.table.packages:
            self._track(state.connection, route, network, True, resolved=resolved)
        if route is not None and request is not None and outcome != "denied":
            size = len(request[4]) + (0 if response is None else len(response.body))
            with self.lock:
                self._counts(source, route).bytes += size

    def _holds(
        self, state: _RequestState, execution: _Execution | None, route: Route | None
    ) -> bool:
        """Whether the framework holds the settlement until a `release` (Architecture §7, Mediator processes and record release):
        that of a tagged request, or of a route whose durations are computed."""
        if execution is None:
            return False
        return state.tag_in(execution) is not None or (
            route is not None and route.computed is not None and route.target != "deny"
        )

    def _hold(
        self,
        state: _RequestState,
        network: int,
        execution: _Execution | None,
        route: Route | None,
        request: Asked | None,
        response: Response | None,
        known: bool = False,
        *,
        live: bool = False,
    ) -> None:
        """Note the settlement the framework holds for the request's `_give`."""
        if live or self._holds(state, execution, route):
            assert execution is not None
            state.held = _Held(network, execution, route, request, response, known)

    def _counts(self, source: str, route: Route) -> Counts:
        """The use of `route` by `source`; called with the lock held."""
        return self.counts.setdefault((source, route.index), Counts())

    def _deny(
        self,
        state: _RequestState,
        source: str,
        execution: _Execution | None,
        route: Route | None,
        request: Asked | None,
        code: str,
        *,
        detail: str = "",
    ) -> None:
        """Journal a denial (S9 9.10.2 item 2)."""
        start = time.monotonic_ns()
        self._settle(
            state,
            self._next(),
            source,
            execution,
            route,
            request,
            start,
            "denied",
            code,
            detail=detail,
        )

    def _enter(self, source: str) -> _Execution | None:
        """The open execution of `source`, with one more request being answered in it
        (`_leave` ends it); None outside an execution."""
        with self.lock:
            execution = self.executions.get(source)
            if execution is None or execution.ended:
                return None
            execution.pending += 1
            return execution

    def _leave(self, execution: _Execution | None) -> None:
        if execution is not None:
            with self.lock:
                execution.pending -= 1
                self.drained.notify_all()

    def _deny_in(self, state: _RequestState, source: str, code: str) -> None:
        """Journal a denial before a request was read, in the open execution if any,
        at the source's pace."""
        self.pace.wait(source)
        execution = self._enter(source)
        try:
            self._deny(state, source, execution, None, None, code)
        finally:
            self._leave(execution)

    # Connections -----------------------------------------------------------------

    def _accept(self, listener: socket.socket, source: str, port: int) -> None:
        while True:
            try:
                client, _ = listener.accept()
            except OSError:
                return
            with self.lock:
                count = self.connections.get(source, 0)
                if count < MAX_CONNECTIONS:
                    self.connections[source] = count + 1
            if count >= MAX_CONNECTIONS:
                _send_and_close(client, b"")
                # no thread: paced here, with no connection or request
                self._deny_in(_RequestState(), source, "source_connections")
                continue
            try:
                threading.Thread(
                    target=self._connection, args=(client, source, port), daemon=True
                ).start()
            except RuntimeError:  # no thread can start: the address space is spent
                with self.lock:
                    self.connections[source] -= 1
                _send_and_close(client, b"")

    def _connection(self, client: socket.socket, source: str, port: int) -> None:
        bound = max(
            (self.table.routes[i].max_body for i in self.table.grants_of(source) or ()),
            default=MAX_BODY,
        )
        tunnel: Tunnel | None = None
        held = (
            self.held.setdefault(source, {}) if source in self.table.packages else None
        )
        token = threading.get_ident()  # one connection per thread
        connection = _ConnectionState(bytearray(), bound, Holding(self.budget, source))
        try:
            while True:
                state = _RequestState(connection)
                request = self._read(client, source, connection, state)
                if held is not None and (request is not None or connection.after):
                    with self.lock:  # a next request: the last reply was read
                        held.pop(token, None)
                        connection.entry = None
                        if request is not None:
                            connection.entry = held[token] = {"network": None}
                if request is None:
                    return
                if request.method == "CONNECT" and tunnel is None:
                    opened = self._connect(
                        client, connection, state, source, port, request
                    )
                    if opened is None:
                        return
                    client, tunnel = opened
                    continue
                keep = self._serve(
                    client, connection, state, source, port, request, tunnel
                )
                connection.after = False
                connection.holding.release(len(connection.buffer))
                if not keep:
                    return
        finally:
            connection.holding.release()
            _close_notify(client)
            if held is not None and token in held and not connection.after:
                _linger(client)  # its reply may be unread until the package closes
            with self.lock:
                self.connections[source] -= 1
                if held is not None:
                    held.pop(token, None)
                connection.entry = None
            client.close()

    def _read(
        self,
        client: socket.socket,
        source: str,
        connection: _ConnectionState,
        state: _RequestState,
        idle: float | None = IDLE_SECONDS,
    ) -> Request | None:
        """The next request on `client`, its bytes held in the connection's holding;
        None once it is closed or refused, or after `idle` seconds without it. A
        refusal is journaled and rendered by the marking read so far (`state`). Each
        read is parsed from where the last stopped (`Progress`)."""
        buffer, bound, holding = connection.buffer, connection.bound, connection.holding
        continued = False
        client.settimeout(idle)
        progress = Progress()
        state.marked = False
        state.network = None
        if buffer:
            state.arrival = connection.received_at
        covered = holding.size  # bytes of `buffer` held already
        try:
            while True:
                try:
                    parsed = parse_request(buffer, bound, progress)
                except Refused as refused:
                    state.marked = any(k == MARK_HEADER for k, _ in progress.headers)
                    self._deny_in(state, source, refused.code)
                    _send_and_close(client, state.condition(refused.code), close=False)
                    return None
                if not isinstance(parsed, Incomplete):
                    request, taken = parsed
                    del buffer[:taken]
                    return request
                progress = parsed.progress
                assert progress is not None
                state.marked = any(k == MARK_HEADER for k, _ in progress.headers)
                whole = reserved(progress)
                if whole > covered:  # the whole body of a known length, at once
                    if not holding.take(whole - covered):
                        self._deny_in(state, source, "source_buffer")
                        _send_and_close(
                            client, state.condition("source_buffer"), close=False
                        )
                        return None
                    covered = whole
                if parsed.expects_continue and not continued:
                    continued = True
                    client.sendall(b"HTTP/1.1 100 Continue\r\n\r\n")
                try:
                    chunk = client.recv(_CHUNK)
                except ConnectionResetError:
                    connection.after = True
                    return None
                except (OSError, TimeoutError):
                    return None
                connection.after = True
                if not chunk:
                    return None
                connection.received_at = time.monotonic_ns()
                if not state.arrival:
                    state.arrival = connection.received_at
                buffer += chunk
                if len(buffer) > covered:
                    if not holding.take(len(buffer) - covered):
                        # The first read can exceed the budget before its head was
                        # parsed. Read its marking with the same strict parser; the
                        # refusal remains source_buffer, with no request recorded.
                        try:
                            parse_request(buffer, bound, progress)
                        except Refused:
                            pass
                        state.marked = any(
                            k == MARK_HEADER for k, _ in progress.headers
                        )
                        self._deny_in(state, source, "source_buffer")
                        _send_and_close(
                            client, state.condition("source_buffer"), close=False
                        )
                        return None
                    covered = len(buffer)
        except OSError:
            return None

    def _connect(
        self,
        client: socket.socket,
        connection: _ConnectionState,
        state: _RequestState,
        source: str,
        port: int,
        request: Request,
    ) -> tuple[socket.socket, Tunnel] | None:
        """Open a tunnel (S9 9.7.6 item 1): answer 200 and complete TLS as the name. None
        when the `CONNECT` is denied or the termination fails; the connection is then
        closed. Each denial is journaled."""
        request = _marked(state, request)
        execution = self._enter(source)
        try:
            return self._tunnel(
                client, state, source, port, request, connection.buffer, execution
            )
        finally:
            self._leave(execution)

    def _tunnel(
        self,
        client: socket.socket,
        state: _RequestState,
        source: str,
        port: int,
        request: Request,
        buffer: bytearray,
        execution: _Execution | None,
    ) -> tuple[socket.socket, Tunnel] | None:
        if execution is None:
            self._deny(state, source, None, None, asked(request), "outside_execution")
            _send_and_close(client, state.condition("outside_execution"), close=False)
            return None
        found = tunnel_authority(self.table, source, port, request)
        if isinstance(found, Denied):
            self._deny(state, source, execution, None, asked(request), found.code)
            _send_and_close(
                client, state.condition(found.code, found.status), close=False
            )
            return None
        where, tunnel = found
        if self.terminator is None or buffer:
            code = "tls_unavailable" if self.terminator is None else "tunnel_early_data"
            self._deny(state, source, execution, where.route, asked(request), code)
            _send_and_close(client, state.condition(code), close=False)
            return None
        try:
            client.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
            secured = self.terminator.terminate(
                client, tunnel[0], tunnel[1], HANDSHAKE_SECONDS
            )
        except (OSError, ValueError):  # `ssl.SSLError` is an `OSError`
            self._deny(
                state,
                source,
                execution,
                where.route,
                asked(request),
                "tls_termination_failed",
            )
            return None
        return secured, tunnel

    def _serve(
        self,
        client: socket.socket,
        connection: _ConnectionState,
        state: _RequestState,
        source: str,
        port: int,
        request: Request,
        tunnel: Tunnel | None = None,
    ) -> bool:
        """Answer one request; whether the connection stays open."""
        request = _marked(state, request)
        close = "close" in connection_options(request.headers)
        execution = self._enter(source)
        try:
            if execution is not None and source not in self.table.packages:
                tag = task_tag(request.headers)
                if isinstance(tag, Denied):
                    self._deny(state, source, execution, None, asked(request), tag.code)
                    return _answer(client, state.condition(tag.code), True)
                if tag is not None:
                    with self.lock:
                        used = execution.tags.setdefault(tag[0], set())
                        repeated = tag[1] in used
                        used.add(tag[1])
                    if repeated:
                        code = "task_tag_repeated"
                        self._deny(state, source, execution, None, asked(request), code)
                        return _answer(client, state.condition(code), True)
                    state.tag = tag
            return self._answered(
                client,
                state,
                source,
                port,
                request,
                tunnel,
                close,
                execution,
                connection.holding,
            )
        finally:
            if state.held is not None or state.settlement is not None:
                self._give(
                    state, None, b"", True
                )  # settle the held reply even if the client left
            self._leave(execution)

    def _answered(
        self,
        client: socket.socket,
        state: _RequestState,
        source: str,
        port: int,
        request: Request,
        tunnel: Tunnel | None,
        close: bool,
        execution: _Execution | None,
        holding: Holding,
    ) -> bool:
        if execution is None:
            self._deny(state, source, None, None, asked(request), "outside_execution")
            return self._give(
                state, client, state.condition("outside_execution"), close
            )
        effective = admit(self.table, source, port, request, tunnel)
        if isinstance(effective, Denied):
            found = authority(self.table, source, port, request, tunnel)
            route = None if isinstance(found, Denied) else found.route
            self._deny(
                state,
                source,
                execution,
                route,
                asked(request),
                effective.code,
                detail=effective.detail,
            )
            return self._give(
                state,
                client,
                state.condition(effective.code, effective.status),
                close,
            )
        route = effective.route
        looked = execution.lookup and route.target in ("real", "recording", "package")
        if route.target not in ("real", "package") and not looked:
            self._deny(
                state,
                source,
                execution,
                route,
                effective_asked(effective),
                "route_denied",
            )
            return self._give(state, client, state.condition("route_denied"), close)
        network = 0
        if looked:  # step 7: a replay list or a recorded route may answer
            network = self._next()
            state.network = network
            lookup = record_of(
                network,
                "lookup",
                source,
                execution.name,
                route,
                effective_asked(effective),
                start=time.monotonic_ns(),
                tag=state.tag_in(execution),
            )
            asked_for = self.recorder.ask(lookup)
            verdict = asked_for.text("verdict")
            if verdict == "abort":
                return False
            if verdict != "live" and source in self.table.packages:
                self._track(state.connection, route, network, True, resolved=True)
            served = None
            if verdict == "serve":
                head = _head(asked_for)
                if head is None:
                    return self._give(
                        state, client, state.condition("reply_malformed", 502), True
                    )
                served = Response(head[0], "", head[1], asked_for.data("body"))
            if verdict != "live":
                self._hold(
                    state,
                    network,
                    execution,
                    route,
                    effective_asked(effective),
                    served,
                    known=bool(asked_for.integer("known")),
                )
            if served is not None:
                status = served.status
                if asked_for.text("code") and state.marked:
                    state.resolved = bool(asked_for.integer("condition_resolved"))
                    return self._give(
                        state,
                        client,
                        state.condition(
                            asked_for.text("code"),
                            asked_for.integer("condition_status"),
                        ),
                        close,
                    )
                headers = tuple(
                    (k, v) for k, v in served.headers if k.lower() != CONDITION_HEADER
                )
                body = asked_for.data("body")
                offsets = _offsets(asked_for.text("segments"), len(body))
                if not offsets:
                    return self._give(
                        state, client, response_bytes(status, headers, body), close
                    )
                # a streamed reply, in its segments; one that failed after its last
                # segment ends there, as it did (S9 9.6.8)
                complete = not asked_for.text("code")
                data = segmented(status, headers, body, offsets, complete=complete)
                return self._give(state, client, data, close or not complete)
            if verdict != "live":
                code = asked_for.text("code")
                status = asked_for.integer("status") or 403
                state.resolved = bool(asked_for.integer("condition_resolved"))
                return self._give(
                    state,
                    client,
                    state.condition(code, status, asked_for.data("body").decode()),
                    close,
                )
        with self.lock:
            counts = self._counts(source, route)
            denial = (
                "outside_execution"
                if execution.ended
                else "route_limit"
                if not counts.admits(route)
                else None
            )
            if denial is None:
                counts.requests += 1
                if not network:
                    self.network += 1
                    network = self.network
                execution.open.add(client)
        if denial is not None:
            self._deny(
                state, source, execution, route, effective_asked(effective), denial
            )
            return self._give(state, client, state.condition(denial), close)
        try:
            if route.credentialed:
                answer = self._credentialed(
                    client, state, execution, effective, network, holding
                )
            else:
                answer = self._live(
                    client, state, execution, effective, network, holding
                )
        finally:
            with self.lock:
                execution.open.discard(client)
        if answer is None or execution.ended:
            return False
        return self._give(state, client, answer, close)

    def _live(
        self,
        client: socket.socket,
        state: _RequestState,
        execution: _Execution,
        effective: Effective,
        network: int,
        holding: Holding,
    ) -> bytes | None:
        """Steps 8 to 15 on an uncredentialed route: the intent, the exchange, the
        settlement; the bytes for the client, or None when it gets nothing."""
        route = effective.route
        source = execution.source
        request = effective_asked(effective)
        start = time.monotonic_ns()
        package = route.package if route.target == "package" else ""
        seconds = route.timeout_seconds(EXCHANGE_SECONDS)
        timing: list[int] = []
        deadline = time.monotonic() + seconds

        settled = False
        streamers: list[Streamer] = []

        def settle(outcome: str, code: str = "", **more: Any) -> None:
            nonlocal settled
            if timing:
                more.update(first=timing[0], last=timing[-1])
            self._settle(
                state,
                network,
                source,
                execution,
                route,
                request,
                start,
                outcome,
                code,
                **more,
            )
            settled = True

        if not package:  # a package holds no external effect: no intent (S9 9.10.1)
            self.recorder.record(
                record_of(
                    network,
                    "intent",
                    source,
                    execution.name,
                    route,
                    request,
                    start=start,
                    tag=state.tag_in(execution),
                )
            )
        try:
            if source in self.table.packages:
                self._track(state.connection, route, network, False)
            return self._carry_live(
                client,
                state,
                execution,
                effective,
                network,
                holding,
                start,
                deadline,
                package,
                timing,
                streamers,
                settle,
            )
        except Exception as error:
            sys.stderr.write(f"awere mediator: parsing: {type(error).__name__}\n")
            response = streamers[0].partial_response() if streamers else None
            state.streamed = response is not None
            if not settled:
                settle("failed", "failed", resolved=False, response=response)
            return None if state.streamed else state.condition("failed", 502)

    def _carry_live(
        self,
        client: socket.socket,
        state: _RequestState,
        execution: _Execution,
        effective: Effective,
        network: int,
        holding: Holding,
        start: int,
        deadline: float,
        package: str,
        timing: list[int],
        streamers: list[Streamer],
        settle: Callable[..., None],
    ) -> bytes | None:
        source, route = execution.source, effective.route
        if package:
            ready = self.ready[package]
            while not ready.wait(max(0.0, min(0.05, deadline - time.monotonic()))):
                if execution.ended or client_gone(client):
                    settle("not_delivered")
                    return None
                if time.monotonic() > deadline:
                    settle("timeout", "timeout")
                    return state.condition("timeout", 504)
            if package in self.lost:
                settle("failed", "package_lost")
                return state.condition("package_lost", 502)
        outbound = request_bytes(
            effective.method, effective.target, effective.upstream(), effective.body
        )
        key = (
            source,
            route.index,
            effective.scheme,
            effective.host,
            effective.port,
            "",
        )
        pooled = None if package else self.pool.take(key)
        upstream: socket.socket | str = (
            pooled[0]
            if pooled is not None
            else self.broker.connect(
                route,
                max(0.0, deadline - time.monotonic()),
                lambda: execution.ended,
                authority=(effective.scheme, effective.host, effective.port),
            )
        )
        if isinstance(upstream, str) and package and package in self.lost:
            upstream = "package_lost"
        if isinstance(upstream, str):
            if upstream == "not_delivered":
                settle("not_delivered")
                return None
            status = 504 if upstream == "timeout" else 502
            settle(
                "timeout" if status == 504 else "failed",
                upstream,
                detail=getattr(upstream, "detail", ""),
            )
            return state.condition(upstream, status)
        try:
            address = "{}:{}".format(*upstream.getpeername()[:2])
        except OSError:
            address = "" if pooled is None else pooled[1]
        if execution.ended or client_gone(client):
            if package:
                self.broker.release(upstream)
            else:
                upstream.close()
            settle("not_delivered", address=address)
            return None
        sent: list[bool] = []
        held = holding.size  # the request's bytes; a failed response frees the rest
        begun = self._stream(client, state, execution, route, network, start)
        try:
            response = exchange(
                upstream,
                scheme="http" if package else effective.scheme,
                host=effective.host,
                request=outbound,
                method=effective.method,
                max_body=route.max_body,
                deadline=deadline,
                context=self.context,
                sent=sent,
                charge=holding.take,
                timing=timing,
                keep=None
                if package
                else lambda channel: self.pool.give(key, channel, address),
                stream=None if begun is None else lambda head: begun(head, streamers),
            )
        finally:
            if package:
                self.broker.release(upstream)
            for streamer in streamers:
                streamer.finish()
        streamer = streamers[0] if streamers and streamers[0].streamed else None
        state.streamed = streamer is not None
        if (
            isinstance(response, Response)
            and route.computed is not None
            and route.computed.kind == "package"
        ):
            state.duration_response = response
            response = dataclasses.replace(
                response,
                headers=tuple(
                    (k, v) for k, v in response.headers if k != DURATION_HEADER
                ),
            )
        if isinstance(response, Denied) and package and package in self.lost:
            response = Denied("package_lost", 502)
        if isinstance(response, Denied):
            holding.release(held)
            outcome = "timeout" if response.status == 504 else "failed"
            gone = execution.ended or client_gone(client)
            if streamer is not None:  # what was released, and the client's reply ends
                settle(
                    "not_delivered" if gone and outcome != "timeout" else outcome,
                    response.code,
                    resolved=False,
                    response=dataclasses.replace(
                        streamer.head, body=streamer.released_body()
                    ),
                    address=address,
                )
                return None
            settle(
                "not_delivered" if gone and outcome != "timeout" else outcome,
                response.code,
                resolved=not sent,
                address=address,
            )
            return None if gone else state.condition(response.code, response.status)
        resolved = resolved_by(route, response)
        if streamer is not None:
            clean = dataclasses.replace(
                streamer.head, body=streamer.body(response.body)
            )
            gone = execution.ended or client_gone(client) or streamer.gone
            settle(
                "not_delivered" if gone else "ok",
                resolved=resolved,
                response=clean,
                address=address,
            )
            if gone:
                return None
            return chunk(clean.body[streamer.released :]) + LAST_CHUNK
        clean = sanitise(route, response)
        if isinstance(clean, Denied):
            gone = execution.ended or client_gone(client)
            settle(
                "not_delivered" if gone else "failed",
                clean.code,
                resolved=resolved,
                address=address,
            )
            return None if gone else state.condition(clean.code, clean.status)
        gone = execution.ended or client_gone(client)
        settle(
            "not_delivered" if gone else "ok",
            resolved=resolved,
            response=clean,
            address=address,
        )
        if gone:
            return None
        return response_bytes(clean.status, clean.headers, clean.body)

    def _stream(
        self,
        client: socket.socket,
        state: _RequestState,
        execution: _Execution,
        route: Route,
        network: int,
        start: int,
    ) -> Callable[[Response, list[Streamer]], Streamer | None] | None:
        """How a reply without a length is released in segments on an uncredentialed
        route (S9 9.6.8): each segment is journaled, then released, the first
        with the head. None for a tagged request, whose reply waits for its take."""
        if state.tag_in(execution) is not None or state.marked:
            return None
        released: list[bool] = []

        def emit(segment: Response) -> tuple[bool, bool]:
            if execution.ended or client_gone(client):
                return False, False
            self.recorder.record(
                record_of(
                    network,
                    "segment",
                    execution.source,
                    execution.name,
                    route,
                    None,
                    start=start,
                    response=segment,
                )
            )
            head = b"" if released else stream_head(segment.status, segment.headers)
            released.append(True)
            try:
                client.sendall(head + chunk(segment.body))
            except OSError:
                return True, False
            return True, True

        def begin(head: Response, made: list[Streamer]) -> Streamer | None:
            if route.computed is not None and route.computed.kind == "package":
                # The header is private. A reply that is not transient and has no
                # valid duration is not streamed: read whole, it fails at settlement
                # before any of it is released. A transient reply needs none.
                given = head.values(DURATION_HEADER)
                if not transient("ok", head.status) and (
                    len(given) != 1 or computed_duration(given[0]) is None
                ):
                    return None
                state.duration_response = head
                head = dataclasses.replace(
                    head,
                    headers=tuple(
                        (k, v) for k, v in head.headers if k != DURATION_HEADER
                    ),
                )
            found = streaming(route, head)
            if found is None:
                return None
            pace = lambda: self.segments.wait(execution.source)  # noqa: E731
            made.append(Streamer(found[0], emit, found[1], pace))
            return made[-1]

        return begin

    def _credentialed(
        self,
        client: socket.socket,
        state: _RequestState,
        execution: _Execution,
        effective: Effective,
        network: int,
        holding: Holding,
    ) -> bytes | None:
        """Steps 8 to 14 run in the credential process, which journals the exchange;
        its sanitised reply is checked here and released. A client that goes, or an
        execution that ends, is `gone` to the credential process. A streamed reply
        arrives as segments, each journaled already, released as they come, then
        its `reply` with the rest of the body (S9 9.6.8)."""
        assert self.credential is not None
        state.network = network
        tag = state.tag_in(execution)
        route = effective.route
        waiting: queue.SimpleQueue[Message] = queue.SimpleQueue()
        with self.lock:
            self.replies[network] = waiting
        self.credential.send(
            Message.of(
                Kind.EXCHANGE,
                marked=int(state.marked),
                network=network,
                source=execution.source,
                execution=execution.name,
                route=route.index,
                method=effective.method,
                target=effective.target,
                headers=pairs(effective.headers),
                body=effective.body,
                task="" if tag is None else tag[0],
                sent=0 if tag is None else tag[1],
                arrival=state.arrival if execution.name else 0,
            )
        )
        seconds = route.timeout_seconds(EXCHANGE_SECONDS)
        deadline = time.monotonic() + seconds + GRACE_SECONDS
        head: tuple[int, Headers] | None = None
        released = bytearray()

        def gone() -> None:
            with self.lock:
                self.replies.pop(network, None)
            assert self.credential is not None
            self.credential.send(Message.of(Kind.GONE, network=network))

        while True:
            try:
                reply = waiting.get(timeout=0.05)
            except queue.Empty:
                if (
                    execution.ended
                    or client_gone(client)
                    or time.monotonic() > deadline
                ):
                    gone()
                    return None
                continue
            if reply.kind is not Kind.SEGMENT:
                break
            body = reply.data("body")
            found = _head(reply)
            if (
                found is None
                or (head is not None and found != head)
                or not body
                or not holding.take(len(body))
            ):
                gone()
                return None
            data = (
                chunk(body) if head is not None else stream_head(*found) + chunk(body)
            )
            head = found
            state.streamed = True
            released += body
            try:
                client.sendall(data)
            except OSError:
                gone()
                return None
        if head is not None and (reply.kind is not Kind.REPLY or _head(reply) != head):
            self._hold(
                state,
                network,
                execution,
                route,
                effective_asked(effective),
                Response(head[0], "", head[1], bytes(released)),
                known=True,  # the partial reply settled as a failure
                live=bool(state.arrival and execution.name),
            )
            return None  # failed after a segment: the client's reply ends there
        if reply.kind in (Kind.REPLY, Kind.REFUSED):
            state.resolved = bool(reply.integer("resolved"))
        whole = bytes(released) + (
            reply.data("body") if reply.kind is Kind.REPLY else b""
        )
        self._hold(
            state,
            network,
            execution,
            route,
            effective_asked(effective),
            Response(
                reply.integer("status"),
                "",
                tuple(
                    (k.decode("latin-1"), v.decode("latin-1"))
                    for k, v in reply.pairs("headers")
                ),
                whole,
            )
            if reply.kind is Kind.REPLY
            else None,
            live=bool(state.arrival and execution.name),
        )
        if reply.kind is Kind.REPLY:
            body = len(reply.data("body"))
            with self.lock:
                self._counts(execution.source, route).bytes += len(
                    effective.body
                ) + len(whole)
            if not holding.take(body):
                return state.condition("source_buffer", 502)
            if head is not None:
                return chunk(reply.data("body")) + LAST_CHUNK
            released_reply = _release(reply)
            if released_reply is None:
                return state.condition("reply_malformed", 502)
            return released_reply
        if reply.kind is Kind.REFUSED:
            code = reply.text("code")
            status = 504 if code == "timeout" else 502 if code != "route_limit" else 403
            if code in ("message_refused", "route_limit"):
                status = 403
            return state.condition(code, status)
        return None

    # Taking a reply and computed durations (S4 4.5.7, S9 9.6.8) ---------------------

    def _give(
        self,
        state: _RequestState,
        client: socket.socket | None,
        data: bytes,
        close: bool,
    ) -> bool:
        """Give the client its answer. A settlement the framework holds is completed
        first by a `release`: on a route whose durations are computed, with the
        duration, unless the exchange is transient; for a tagged
        request, with the sequence number of the take, once the client takes the
        reply (`_take`). A tagged reply that is not taken is not given, and with
        `client` None nothing is: the fence or the drain has the client. A duration
        that fails gives the client a 502, or ends a reply released in segments
        without its last chunk (S9 9.6.8 step 15)."""
        settle, state.settlement = state.settlement, None
        if settle is not None:
            settle(time.monotonic_ns() if client is not None else 0)
        held, state.held = state.held, None
        duration_response, state.duration_response = state.duration_response, None
        if held is None:
            return client is not None and _answer(client, data, close)
        execution, route, response = held.execution, held.route, held.response
        holding = None if state.connection is None else state.connection.holding
        duration, code = "", ""
        if (
            route is not None
            and route.computed is not None
            and not held.known
            and not transient("ok", None if response is None else response.status)
        ):
            given = ""
            if duration_response is not None:
                values = duration_response.values(DURATION_HEADER)
                given = values[0] if len(values) == 1 else ""
            duration, code = self._duration(
                route, held.request, response, given, execution.source, holding
            )
        tag = state.tag
        taken = 0
        if tag is not None and client is not None:
            assert state.connection is not None
            taken = self._take(client, state.connection, execution, tag)
        self.recorder.record(
            record(
                network=held.network,
                phase="release",
                source=execution.source,
                execution=execution.name,
                route=route.index + 1 if route is not None else NO_ROUTE,
                start=0,
                end=time.monotonic_ns()
                if client is not None and (tag is None or taken)
                else 0,
                taken=taken,
                duration=duration,
                code=code,
            )
        )
        if client is None or (tag is not None and not taken):
            return False
        if code:
            if state.streamed:
                return False  # the reply ends there, without its last chunk
            data = state.condition(code, 502)
        return _answer(client, data, close)

    def _take(
        self,
        client: socket.socket,
        connection: _ConnectionState,
        execution: _Execution,
        tag: tuple[str, int],
    ) -> int:
        """Wait for the client to take the reply of its tagged request: the request
        `TAKE * HTTP/1.1` with the tag of the same task and a new sequence number
        after the send's. The sequence number of the take, or 0 when the client
        went, the execution ended or the take is malformed. The wait has no idle
        bound because the end of the execution closes the client. The take has its
        own untagged request and journal record, so the original request keeps
        its marking and `network`."""
        with self.lock:
            if execution.ended:
                return 0
            execution.open.add(client)
        try:
            taking = self._read(
                client,
                execution.source,
                connection,
                _RequestState(connection),
                idle=None,
            )
        finally:
            with self.lock:
                execution.open.discard(client)
        if taking is None or taking.method != TAKE_METHOD or taking.body:
            return 0
        found = task_tag(taking.headers)
        if not isinstance(found, tuple) or found[0] != tag[0] or found[1] <= tag[1]:
            return 0
        with self.lock:
            used = execution.tags.setdefault(tag[0], set())
            if found[1] in used or execution.ended:
                return 0
            used.add(found[1])
        return found[1]

    def _duration(
        self,
        route: Route,
        request: Asked | None,
        response: Response | None,
        given: str,
        source: str,
        holding: Holding | None,
    ) -> tuple[str, str]:
        """The computed duration of an exchange on `route` and the code of a failure:
        the one its package gave (`awere-duration`), or its latency model's."""
        assert route.computed is not None
        if route.computed.kind == "package":
            if response is None:
                return "0", ""  # no reply of the package, no duration from it
            if computed_duration(given) is None:
                return "", "duration_invalid"
            return given, ""
        found = self._model(route, request, response, source, holding)
        if found is None:
            return "", "latency_model_failed"
        return found, ""

    def _share(self, package: str, source: str) -> threading.Semaphore:
        """Limit each source to its share of the latency model pool so its requests
        queue behind its own calls."""
        with self.lock:
            return self.shares.setdefault(
                (package, source), threading.Semaphore(MODEL_SHARE)
            )

    def _model(
        self,
        route: Route,
        request: Asked | None,
        response: Response | None,
        source: str,
        holding: Holding | None,
    ) -> str | None:
        """Ask the route's latency model for a duration (S9 9.6.9): `POST` its path
        with the parameters, the request and the reply as JSON, bodies in base64, and
        read `{"duration": TEXT}` back. None when it does not answer so within
        `MODEL_SECONDS` in all, its readiness, the source's share of its pool and
        the exchange included, or when the source's budget (`holding`, the
        connection's) cannot hold the payload."""
        model = route.computed
        assert model is not None and request is not None
        deadline = time.monotonic() + MODEL_SECONDS

        def left() -> float:
            return max(0.0, deadline - time.monotonic())

        ready = self.ready.get(model.package)
        if ready is None or not ready.wait(left()) or model.package in self.lost:
            return None
        authority, method, target, headers, body = request
        document = {
            "parameters": parse_json_bytes(model.parameters.encode()),
            "request": {
                "authority": None
                if authority is None
                else "{}://{}:{}".format(*authority),
                "method": method,
                "target": target,
                "headers": [list(item) for item in headers],
                "body": base64.b64encode(body).decode(),
            },
            "response": None
            if response is None
            else {
                "status": response.status,
                "headers": [list(item) for item in response.headers],
                "body": base64.b64encode(response.body).decode(),
            },
        }
        payload = json.dumps(document, sort_keys=True).encode()
        before = 0 if holding is None else holding.size
        if holding is not None and not holding.take(len(payload)):
            return None  # the payload is the source's too
        share = self._share(model.package, source)
        try:
            if not share.acquire(timeout=left()):
                return None
            try:
                answer = self._ask_model(
                    model.package, model.port, model.path, payload, deadline
                )
            finally:
                share.release()
        finally:
            if holding is not None:
                holding.release(before)
        if not isinstance(answer, Response) or answer.status != 200:
            return None
        try:
            found = parse_json_bytes(answer.body)
        except ValueError:
            return None
        text = found.get("duration") if isinstance(found, dict) else None
        if not isinstance(text, str) or computed_duration(text) is None:
            return None
        return text

    def _ask_model(
        self, package: str, port: int, path: str, payload: bytes, deadline: float
    ) -> Response | Denied | None:
        sock = self.broker.connect_package(
            package, port, max(0.0, deadline - time.monotonic())
        )
        if not isinstance(sock, socket.socket):
            return None
        try:
            return exchange(
                sock,
                scheme="http",
                host="localhost",
                request=request_bytes(
                    "POST",
                    path,
                    (("host", "localhost"), ("content-type", "application/json")),
                    payload,
                ),
                method="POST",
                max_body=MODEL_REPLY,
                deadline=deadline,
                context=None,
            )
        finally:
            self.broker.release(sock)

    def read_replies(self) -> None:
        assert self.credential is not None
        while True:
            try:
                received = self.credential.receive()
            except (Malformed, OSError) as error:
                lost(f"the credential process's channel failed: {error}")
            if received is None:
                lost("the credential process is gone")
            message = received[0]
            number = message.integer("network")
            with self.lock:
                if message.kind is Kind.SEGMENT:  # more follow
                    waiting = self.replies.get(number)
                else:
                    waiting = self.replies.pop(number, None)
                if waiting is not None:
                    waiting.put(message)


def _head(reply: Message) -> tuple[int, Headers] | None:
    """The status and headers of a credential process's `reply` or `segment`,
    checked like any input; None when they are not valid."""
    status = reply.integer("status")
    headers = tuple(
        (name.decode("latin-1"), value.decode("latin-1"))
        for name, value in reply.pairs("headers")
    )
    return (status, headers) if valid_reply_head(status, headers) else None


def _release(reply: Message) -> bytes | None:
    """A credential process's reply, checked like any input, framed for the client."""
    found = _head(reply)
    if found is None:
        return None
    return response_bytes(*found, reply.data("body"))


def _offsets(text: str, size: int) -> tuple[int, ...]:
    """The segment offsets of an `answer`; none unless they start at 0 and rise
    within the body."""
    if not text:
        return ()
    try:
        found = tuple(int(item) for item in text.split(","))
    except ValueError:
        return ()
    rising = all(a < b for a, b in zip(found, found[1:], strict=False))
    if found[0] != 0 or not rising or found[-1] >= max(size, 1):
        return ()
    return found


def _marked(state: _RequestState, request: Request) -> Request:
    """Note whether `request` asks for AWERE conditions (9.10.6), and the request
    without its marking."""
    state.marked = any(k == MARK_HEADER for k, _ in request.headers)
    state.network = None
    return dataclasses.replace(
        request,
        headers=tuple((k, v) for k, v in request.headers if k != MARK_HEADER),
    )


def _answer(client: socket.socket, data: bytes, close: bool) -> bool:

    if not data:
        return False
    try:
        client.sendall(data)
    except OSError:
        return False
    return not close


def _close_notify(client: socket.socket) -> None:
    """Send TLS close_notify without waiting for the peer's reciprocal alert."""
    if isinstance(client, ssl.SSLSocket):
        try:
            client.setblocking(False)
            plain = client.unwrap()
            plain.close()
        except (OSError, ValueError):
            pass


def _shut(sock: socket.socket) -> None:
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass


LINGER_SECONDS = 1.0
"""How often a lingering connection looks again whether its package has closed."""


def _linger(client: socket.socket) -> None:
    """Hold a package's connection that this process ends until the package has
    closed it or sent more (S9 9.6.9 item 6): its last reply stays
    held as perhaps unread until then, even while the package is stopped at a cut."""
    try:
        client.shutdown(socket.SHUT_WR)
        client.settimeout(LINGER_SECONDS)
        while True:
            try:
                client.recv(_CHUNK)  # closed, or bytes after the reply: it was read
                return
            except TimeoutError:
                continue
    except OSError:
        return


def _send_and_close(client: socket.socket, data: bytes, *, close: bool = True) -> None:
    try:
        if data:
            client.sendall(data)
        if not isinstance(client, ssl.SSLSocket):
            client.shutdown(socket.SHUT_WR)
    except OSError:
        pass
    if close:
        _close_notify(client)
        client.close()


def main() -> None:
    configuration, control, records, broker, credential = descriptors(5)
    document = read_document(configuration)
    table = RouteTable.from_document(document["table"])
    channel = Channel(stream(control), CONTROL, descriptors=True)
    structured = None if credential < 0 else Channel(stream(credential), STRUCTURED)
    client = BrokerClient(
        Channel(
            stream(broker), frozenset({Kind.CONNECTED, Kind.DECLINED}), descriptors=True
        ),
        "parsing",
    )
    trust = document.get("trust")
    roots = document.get("roots")
    context = tls_context(
        trust if isinstance(trust, str) else None,
        _verify(document),
        roots=roots if isinstance(roots, str) else None,
    )
    scratch = document.get("scratch")
    terminator = None
    if isinstance(scratch, str) and table.terminates() and available():
        terminator = Terminator(scratch)
        terminator.context("warm.up.test")  # imports and loads what a leaf needs
        for item in os.listdir(scratch):
            os.unlink(os.path.join(scratch, item))
    recorder = Recorder(Channel(stream(records), RECORDS))
    budget = document.get("budget")
    parsing = Parsing(
        table,
        client,
        structured,
        recorder,
        context,
        terminator,
        used=document.get("used"),
        budget=Budget(budget) if isinstance(budget, int) else None,
    )
    threading.stack_size(THREAD_STACK)
    try:
        confine(
            Role.PARSING,
            without_landlock=bool(document.get("without_landlock", False)),
            read=readable(),
            write=[scratch] if isinstance(scratch, str) and terminator else [],
        )
    except (Unconfined, ValueError) as error:
        fail(f"the parsing process cannot be confined: {error}")
    client.start()
    recorder.start()
    if structured is not None:
        threading.Thread(target=parsing.read_replies, daemon=True).start()
    channel.send(Message.of(Kind.READY))
    serve_control(channel, parsing.control)


if __name__ == "__main__":
    main()
