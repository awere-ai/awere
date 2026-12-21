"""The credential process (spec S9 9.6.3): the only mediator process with real keys.

    python -I -m awere.network.credential CONFIGURATION KEYS CONTROL RECORDS PARSING BROKER

It holds the route table and the credential, substitution and substitution-key values,
read once at start from KEYS, which only this process inherits. It opens no file and
accepts no connection. From the parsing process it takes only structured messages, which
it reads with no room for a descriptor, and checks itself (`check`) before anything
leaves: the route is credentialed and granted to the source, the source has this
execution open (from the framework's `begin` and `end`, never from the message), no
syntax field holds CR, LF or NUL, and the body is within its bound. Anything else is
`refused` with `message_refused`. Then `awere.network.policy.place` checks the
message against the route's own lists and scope, finds the identity whose granted
placeholder is at the grant's position (the message names none), and puts the
credential there and each substitution's real value at its `request` positions, with
its own strict JSON reader for a body position. Past the route's `limits`, on counters
of its own per source and route that start from the use earlier attempts recorded
(`used`), the exchange is refused `route_limit`. Its request and response bytes are
held in the source's budget (`serve.MAX_BUFFERED`); past it the exchange is refused
`source_buffer`.

It then builds the request from the fields, with `Host`, SNI, scheme and port from its
own table, sends it on a connection from the broker over TLS with full verification
(`awere.network.upstream`), and sanitises the response before it crosses back: decoding,
`response_headers`, substitution and scrub (steps 12 to 14). It journals each exchange it
carries through the framework on RECORDS (S7 7.7.1): the `intent` before the broker
resolves or connects anything, and the `settled`, with the sanitised response and never a
value, before the reply crosses back; a refused exchange is journaled as a denial. On
`end`, and for an exchange that the parsing process says is `gone`, nothing more is
delivered; each exchange still open runs to its settlement within its route's `timeout`,
and `ended` answers after the last.
"""

from __future__ import annotations

import dataclasses
import os
import ssl
import sys
import threading
import time
from collections.abc import Callable, Mapping
from typing import Any

from awere.network.channel import Channel
from awere.network.confine import Role, Unconfined, confine
from awere.network.http import Response, request_bytes
from awere.network.policy import (
    Counts,
    Denied,
    Placed,
    place,
    sanitise,
    streaming,
    valid_tag,
)
from awere.network.segments import SegmentBudget, Streamer
from awere.network.serve import (
    OPEN_AT_ADVANCED,
    BrokerClient,
    Budget,
    Holding,
    Recorder,
    counts_of,
    descriptors,
    drain,
    fail,
    lost,
    read_document,
    record_of,
    resolved_by,
    serve_control,
    stream,
)
from awere.network.table import DEFAULT_PORTS, RouteTable
from awere.network.upstream import Pool, exchange, tls_context
from awere.network.upstream import verify_of as _verify
from awere.network.wire import (
    CONTROL,
    RECORDS,
    STRUCTURED,
    Kind,
    Malformed,
    Message,
)

_CHUNK = 1 << 16
THREAD_STACK = 2 << 20
"""The stack of each thread: the address space is bounded (`confine.MEMORY`)."""
EXCHANGE_SECONDS = 300.0
_FORBIDDEN = (b"\r", b"\n", b"\0")


def check(
    table: RouteTable, message: Message, open_executions: Mapping[str, str]
) -> str | None:
    """Why an `exchange` may not leave before its fields are read, or None. Pure: the
    table, the message and the open execution of each source are all it reads."""
    route = table.route(message.integer("route"))
    source = message.text("source")
    if route is None or not route.credentialed or not route.live:
        return "route not credentialed"
    if open_executions.get(source) != message.text("execution"):
        return "no such open execution of the source"
    if not table.granted(source, route.index):
        return "route not granted to the source"
    method, target = message.text("method"), message.text("target")
    if not method.isascii() or not target.isascii():
        return "the method and target must be ASCII"
    syntax = [method.encode("ascii"), target.encode("ascii")]
    for name, value in message.pairs("headers"):
        syntax += [name, value]
    if any(mark in item for item in syntax for mark in _FORBIDDEN):
        return "a syntax field holds CR, LF or NUL"
    if len(message.data("body")) > route.max_body:
        return "the body is over its bound"
    task, sent = message.text("task"), message.integer("sent")
    if (task or sent) and not valid_tag(task, sent):
        return "the task tag is malformed"
    return None


def placed(
    table: RouteTable,
    message: Message,
    open_executions: Mapping[str, str],
    values: Mapping[str, str],
) -> Placed | str:
    """`check`, then the route's lists, the position and the replacement. Pure."""
    problem = check(table, message, open_executions)
    if problem is not None:
        return problem
    route = table.route(message.integer("route"))
    assert route is not None
    try:
        headers = tuple(
            (name.decode("ascii"), value.decode("latin-1"))
            for name, value in message.pairs("headers")
        )
    except UnicodeDecodeError:
        return "a header name is not ASCII"
    return place(
        table,
        route,
        message.text("source"),
        message.text("method"),
        message.text("target"),
        headers,
        message.data("body"),
        values,
    )


class Credential:
    def __init__(
        self,
        table: RouteTable,
        keys: Mapping[str, str],
        parsing: Channel,
        broker: BrokerClient,
        recorder: Recorder,
        context: ssl.SSLContext | None = None,
        used: object = None,
        budget: Budget | None = None,
    ) -> None:
        self.table = table
        self.keys = dict(keys)
        self.parsing = parsing
        self.broker = broker
        self.recorder = recorder
        self.lock = threading.Lock()
        self.drained = threading.Condition(self.lock)
        self.executions: dict[str, str] = {}
        """The open execution of each source."""
        self.pending: dict[str, int] = {}
        """Exchanges being carried or refused, by execution: `end` waits for none."""
        self.ended: dict[str, tuple[int, str]] = {}
        """When `end` arrived and its cause, by execution."""
        self.gone: set[int] = set()
        """Exchanges whose client went (`gone`)."""
        self.ending: set[str] = set()
        """Executions whose `end` waits for the parsing process's `ended`."""
        self.marked: set[str] = set()
        """Executions whose `ended` the parsing process has sent."""
        self.context = context
        self.pool = Pool()
        """Idle upstream connections (`upstream.Pool`)."""
        self.segments = SegmentBudget()
        """The journal segment budget for each source (S9 9.6.8 step 15)."""
        self.counts: dict[tuple[str, int], Counts] = counts_of(table, used)
        """The use of each route by each source, by source and route index."""
        self.budget = budget or Budget()

    def control(self, message: Message, descriptor: int | None) -> Message:
        if descriptor is not None:
            os.close(descriptor)
        if message.kind is Kind.BEGIN:
            source, name = message.text("source"), message.text("execution")
            with self.lock:
                self.executions[source] = name
            return Message.of(Kind.BEGUN, execution=name)
        if message.kind is Kind.END:
            name = message.text("execution")
            with self.lock:
                # Every exchange the parsing process sent in the execution is read
                # first, so that none is refused outside it (its `ended` follows them).
                self.ended[name] = (time.monotonic_ns(), message.text("cause"))
                self.ending.add(name)
                deadline = message.integer("deadline")
                drain(self.drained, lambda: name in self.marked, deadline)
                self.ending.discard(name)
                self.marked.discard(name)
                for source, value in list(self.executions.items()):
                    if value == name:
                        del self.executions[source]
                # the drain: each exchange is bounded by its route's timeout
                drain(self.drained, lambda: self.pending.get(name, 0) == 0, deadline)
                self.pending.pop(name, None)
            return Message.of(Kind.ENDED, execution=name)
        lost(f"no control message {message.kind.name} is answered here")

    def read_exchanges(self) -> None:
        while True:
            try:
                received = self.parsing.receive()
            except Malformed:
                lost("the parsing process's channel is broken")
            except OSError as error:
                lost(f"the parsing process's channel failed: {type(error).__name__}")
            if received is None:
                lost("the parsing process is gone")
            message = received[0]
            if message.kind is Kind.GONE:
                with self.lock:
                    self.gone.add(message.integer("network"))
                continue
            if message.kind is Kind.ENDED:
                with self.lock:
                    self.marked.add(message.text("execution"))
                    self.drained.notify_all()
                continue
            if message.kind is not Kind.EXCHANGE:
                self._reply(message.integer("network"), "message_refused")
                continue
            limited = False
            holding = Holding(self.budget, message.text("source"))
            spent = not holding.take(len(message.data("body")))
            with self.lock:
                ready = placed(self.table, message, self.executions, self.keys)
                name = message.text("execution")
                inside = self.executions.get(message.text("source")) == name
                if inside:
                    self.pending[name] = self.pending.get(name, 0) + 1
                closing = inside and name in self.ending
                if not isinstance(ready, str) and not closing and not spent:
                    source, index = message.text("source"), message.integer("route")
                    counts = self.counts.setdefault((source, index), Counts())
                    limited = not counts.admits(self.table.routes[index])
                    if not limited:
                        counts.requests += 1
            if closing:
                holding.release()
                # its client went with the execution's end in the parsing process
                work = threading.Thread(target=self._drop, args=(message,), daemon=True)
            elif isinstance(ready, str) or limited or spent:
                holding.release()
                code = "route_limit" if limited else "message_refused"
                if spent and not isinstance(ready, str):
                    code = "source_buffer"
                work = threading.Thread(
                    target=self._refuse, args=(message, code, inside), daemon=True
                )
            else:
                work = threading.Thread(
                    target=self._exchange, args=(message, ready, holding), daemon=True
                )
            work.start()

    def _done(self, name: str) -> None:
        with self.lock:
            if name in self.pending:
                self.pending[name] -= 1
                self.drained.notify_all()

    def _refuse(self, message: Message, code: str, inside: bool) -> None:
        """A refused exchange is journaled, then answered (S9 9.10.2 item 2); outside
        its execution it is journaled without one."""
        try:
            route = self.table.route(message.integer("route"))
            if route is not None and self.table.grants_of(message.text("source")):
                start = time.monotonic_ns()
                self._settle(
                    message, None, start, "denied", code, inside=inside
                )  # fmt: skip
            self._reply(message.integer("network"), code)
        finally:
            if inside:
                self._done(message.text("execution"))

    def _drop(self, message: Message) -> None:
        """An exchange read after its execution's `end`: settled `not_delivered` in
        the execution, and not carried."""
        try:
            self._settle(message, None, time.monotonic_ns(), "not_delivered")
        finally:
            self._done(message.text("execution"))

    def _reply(self, network: int, code: str, *, resolved: bool = True) -> None:
        with self.lock:
            if network in self.gone:
                self.gone.discard(network)
                return
        self.parsing.send(
            Message.of(Kind.REFUSED, network=network, code=code, resolved=int(resolved))
        )

    def _exchange(self, message: Message, ready: Placed, holding: Holding) -> None:
        start = time.monotonic_ns()
        settled = False
        streamers: list[Streamer] = []

        def settle(outcome: str, code: str = "", **more: Any) -> None:
            nonlocal settled
            self._settle(message, ready, start, outcome, code, **more)
            settled = True

        try:
            self._carry(message, ready, holding, start, streamers, settle)
        except Exception as error:  # a defect: the exchange fails, the process goes on
            _report_error(type(error))
            if not settled:
                response = streamers[0].partial_response() if streamers else None
                settle("failed", "failed", resolved=False, response=response)
            self._reply(message.integer("network"), "failed", resolved=False)
        finally:
            holding.release()
            self._done(message.text("execution"))

    def _record(
        self,
        message: Message,
        phase: str,
        start: int,
        identity: str,
        *,
        inside: bool = True,
        **more: Any,
    ) -> None:
        route = self.table.route(message.integer("route"))
        name = message.text("execution") if inside else ""
        if phase == "settled":
            end = time.monotonic_ns()
            with self.lock:
                ended, cause = self.ended.get(name, (0, ""))
            more["end"] = min(end, max(start, ended)) if ended else end
            if more.get("first"):
                more["last"] = min(more.get("last", 0), more["end"])
            if more.get("outcome") == "not_delivered" and cause == "advanced":
                more["code"] = more.get("code") or OPEN_AT_ADVANCED
        self.recorder.record(
            record_of(
                message.integer("network"),
                phase,
                message.text("source"),
                name,
                route,
                (
                    None if route is None else route.authority,
                    message.text("method"),
                    message.text("target"),
                    tuple(
                        (k.decode("latin-1"), v.decode("latin-1"))
                        for k, v in message.pairs("headers")
                    ),
                    message.data("body"),
                ),
                start=start,
                arrival=message.integer("arrival"),
                credential=identity,
                tag=(message.text("task"), message.integer("sent"))
                if message.text("task") and name
                else None,
                **more,
            )
        )

    def _settle(
        self,
        message: Message,
        ready: Placed | None,
        start: int,
        outcome: str,
        code: str = "",
        **more: Any,
    ) -> None:
        identity = "" if ready is None else ready.identity
        self._record(
            message, "settled", start, identity, outcome=outcome, code=code, **more
        )
        route = self.table.route(message.integer("route"))
        if route is not None and outcome != "denied":
            response = more.get("response")
            size = len(message.data("body")) + (
                0 if response is None else len(response.body)
            )
            with self.lock:
                key = (message.text("source"), route.index)
                self.counts.setdefault(key, Counts()).bytes += size

    def _left(self, message: Message) -> bool:
        """Whether the client went or the execution ended: the reply is not delivered."""
        with self.lock:
            return (
                message.integer("network") in self.gone
                or message.text("execution") in self.ended
            )

    def _carry(
        self,
        message: Message,
        ready: Placed,
        holding: Holding,
        start: int,
        streamers: list[Streamer],
        settle: Callable[..., None],
    ) -> None:
        route = self.table.route(message.integer("route"))
        assert route is not None
        network = message.integer("network")
        self._record(message, "intent", start, ready.identity)
        seconds = route.timeout_seconds(EXCHANGE_SECONDS)
        deadline = time.monotonic() + seconds
        key = (message.text("source"), route.index, *route.authority, ready.identity)
        host = (
            route.host
            if route.port == DEFAULT_PORTS[route.scheme]
            else (f"{route.host}:{route.port}")
        )
        request = request_bytes(
            message.text("method"),
            ready.target,
            (("host", host), *ready.headers, ("accept-encoding", "identity")),
            ready.body,
        )
        pooled = self.pool.take(key)
        upstream = (
            pooled[0]
            if pooled is not None
            else self.broker.connect(
                route,
                max(0.0, deadline - time.monotonic()),
                lambda: self._left(message),
            )
        )
        if isinstance(upstream, str):
            outcome = {"timeout": "timeout", "not_delivered": "not_delivered"}.get(
                upstream, "failed"
            )
            settle(
                outcome,
                upstream,
                detail=getattr(upstream, "detail", ""),
            )
            self._reply(network, upstream)
            return
        try:
            address = "{}:{}".format(*upstream.getpeername()[:2])
        except OSError:
            address = "" if pooled is None else pooled[1]
        if self._left(message):
            upstream.close()
            settle("not_delivered", address=address)
            self._reply(network, "not_delivered")
            return
        sent: list[bool] = []
        timing: list[int] = []
        held = holding.size  # the request's bytes; a failed response frees the rest
        identities = {i: self.table.identities[i].placeholder for i in route.identities}
        try:
            response = exchange(
                upstream,
                scheme=route.scheme,
                host=route.host,
                request=request,
                method=message.text("method"),
                max_body=route.max_body,
                deadline=deadline,
                context=self.context,
                sent=sent,
                charge=holding.take,
                timing=timing,
                keep=lambda channel: self.pool.give(key, channel, address),
                stream=lambda head: self._stream(
                    message, ready, start, head, streamers
                ),
            )
        finally:
            for made in streamers:
                made.finish()
        streamer = streamers[0] if streamers and streamers[0].streamed else None
        interval = {"first": timing[0], "last": timing[-1]} if timing else {}
        clean: Response | Denied
        resolved = (
            not sent if isinstance(response, Denied) else resolved_by(route, response)
        )
        if isinstance(response, Denied):
            clean = response
        elif streamer is not None:
            clean = dataclasses.replace(
                streamer.head, body=streamer.body(response.body)
            )
        else:
            clean = sanitise(route, response, values=self.keys, identities=identities)
        left = self._left(message) or (streamer is not None and streamer.gone)
        if isinstance(response, Denied):
            holding.release(held)
        if isinstance(clean, Denied) and streamer is not None:
            # failed after a segment: what was released, and the reply ends there
            outcome = "timeout" if clean.status == 504 else "failed"
            if left and outcome != "timeout":
                outcome = "not_delivered"
            settle(outcome, clean.code, resolved=False,
                response=dataclasses.replace(
                    streamer.head, body=streamer.released_body()
                ),
                address=address, **interval,
            )  # fmt: skip
            self._reply(network, clean.code, resolved=False)
        elif isinstance(clean, Denied):
            outcome = "timeout" if clean.status == 504 else "failed"
            if left and outcome != "timeout":
                outcome = "not_delivered"
            settle(outcome, clean.code,
                resolved=resolved, address=address, **interval,
            )  # fmt: skip
            self._reply(network, clean.code, resolved=resolved)
        else:
            settle(
                "not_delivered" if left else "ok",
                resolved=resolved,
                response=clean,
                address=address,
                **interval,
            )
            with self.lock:
                if network in self.gone:
                    self.gone.discard(network)
                    left = True
            if not left:
                rest = (
                    clean.body if streamer is None else clean.body[streamer.released :]
                )
                self.parsing.send(
                    Message.of(
                        Kind.REPLY,
                        network=network,
                        resolved=int(resolved),
                        status=clean.status,
                        headers=_pairs(clean.headers),
                        body=rest,
                    )
                )

    def _stream(
        self,
        message: Message,
        ready: Placed,
        start: int,
        head: Response,
        made: list[Streamer],
    ) -> Streamer | None:
        """The `Streamer` of a reply without a length (S9 9.6.8), its head
        and each segment scrubbed with this route's values: each segment is
        journaled, then crosses as a `segment`. None for a tagged request, whose
        reply waits for its take, and where `policy.streaming` reads it whole."""
        route = self.table.route(message.integer("route"))
        assert route is not None
        if message.text("task") or message.integer("marked"):
            return None
        found = streaming(
            route,
            head,
            values=self.keys,
            identities={
                i: self.table.identities[i].placeholder for i in route.identities
            },
        )
        if found is None:
            return None
        network = message.integer("network")

        def emit(segment: Response) -> tuple[bool, bool]:
            if self._left(message):
                return False, False
            self.recorder.record(
                record_of(
                    network,
                    "segment",
                    message.text("source"),
                    message.text("execution"),
                    route,
                    None,
                    start=start,
                    credential=ready.identity,
                    response=segment,
                )
            )
            self.parsing.send(
                Message.of(
                    Kind.SEGMENT,
                    network=network,
                    status=segment.status,
                    headers=_pairs(segment.headers),
                    body=segment.body,
                )
            )
            return True, not self._left(message)

        source = message.text("source")
        made.append(
            Streamer(found[0], emit, found[1], lambda: self.segments.wait(source))
        )
        return made[-1]


def _pairs(headers: tuple[tuple[str, str], ...]) -> tuple[tuple[bytes, bytes], ...]:
    return tuple((k.encode("ascii"), v.encode("latin-1")) for k, v in headers)


def _report_error(error: type[BaseException]) -> None:
    sys.stderr.write(f"awere mediator: credential: {error.__name__}\n")


def main() -> None:
    sys.excepthook = lambda kind, _, __: _report_error(kind)
    threading.excepthook = lambda args: _report_error(args.exc_type)
    configuration, keys, control, records, parsing, broker = descriptors(6)
    document = read_document(configuration)
    table = RouteTable.from_document(document["table"])
    held = read_document(keys)
    values = {str(name): str(value) for name, value in held.items()}
    channel = Channel(stream(control), CONTROL, descriptors=False)
    structured = Channel(stream(parsing), STRUCTURED)
    client = BrokerClient(
        Channel(
            stream(broker), frozenset({Kind.CONNECTED, Kind.DECLINED}), descriptors=True
        ),
        "credential",
    )
    trust = document.get("trust")
    roots = document.get("roots")
    context = tls_context(
        trust if isinstance(trust, str) else None,
        _verify(document),
        roots=roots if isinstance(roots, str) else None,
    )
    recorder = Recorder(Channel(stream(records), RECORDS))
    budget = document.get("budget")
    credential = Credential(
        table,
        values,
        structured,
        client,
        recorder,
        context,
        used=document.get("used"),
        budget=Budget(budget) if isinstance(budget, int) else None,
    )
    threading.stack_size(THREAD_STACK)
    try:
        confine(
            Role.CREDENTIAL,
            without_landlock=bool(document.get("without_landlock", False)),
        )
    except (Unconfined, ValueError) as error:
        fail(f"the credential process cannot be confined: {type(error).__name__}")
    client.start()
    recorder.start()
    threading.Thread(target=credential.read_exchanges, daemon=True).start()
    channel.send(Message.of(Kind.READY))
    serve_control(channel, credential.control)


if __name__ == "__main__":
    main()
