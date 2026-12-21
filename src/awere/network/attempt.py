"""The network as one attempt drives it (spec S9 9.6.3, 9.10, S7 7.7.1, S4 4.5.6): the
mediator, its route table, the `run.network` records and the charge of each call.

The attempt starts the mediator before its hosts, hands it each host's listeners,
opens an execution in it before an `advance` with a batch of an instance with routes,
and fences it when the call ends, on every end. The framework is the only journal
writer: each record a mediator process sends (`awere.network.mediator`) is checked
against the framework's own table and executions, its bodies are stored as objects,
identical ones once, and it is journaled as `run.network` before the process may go on.
An intent, and the settlement of a live request to a `real` route, are flushed at once
(S7 7.7 rule 3); every other settlement follows the ordinary commit rule.

The charge of a call is computed here, by the framework, from the records it journaled
for the execution and its own table: a transient exchange on a `declared` route costs
nothing; every other delivered reply costs its locked duration, or
the duration its package or latency model gave, and a `measured` one its interval on
the upstream socket (`awere.schedule.network`); tagged requests are charged by
their tasks' clocks (S4 4.5.7). A failed call's charge is void. No mediator process
states a charge, and a record with no route costs nothing.

**Held settlements** (Architecture §7, Mediator processes and record release). The parsing process sends a plain live
settlement at reply release. The framework holds a credential-process, tagged
or computed settlement when a later internal `release` supplies its timestamp,
take sequence number or duration. It journals one settlement before delivery.
The fence journals any settlement still held.

**Streamed replies** (S9 9.6.8). Each `segment` record is journaled before its
segment is released, flushed at once when its request has an intent; each must continue
the reply from the same process, route and head. The settlement that follows must begin
with the segments' bytes, and gains `segments` in its response: the offsets of those
journaled and, for a reply delivered whole, of the rest released after it.

Calls into the mediator block, so they run in a thread. A lost mediator raises
`MediatorLost` from any of them; `settle_lost` then journals a `mediator_lost`
settlement for every open intent and stream, before the hold `lost_refusal` (S10 10.3) is recorded.
"""

from __future__ import annotations

import asyncio
import hashlib
import socket
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from fractions import Fraction
from typing import Any, Protocol, cast

from awere.base.canonical import canonical_json_bytes
from awere.base.digest import sha256_text
from awere.base.refusal import Refusal, RefusalClass
from awere.network.confine import Role
from awere.network.http import Headers, hop_by_hop
from awere.network.mediator import Mediator, MediatorLost
from awere.network.policy import (
    CONDITION_HEADER,
    RequestScrub,
    ScrubLimit,
    request_document,
    transient,
    valid_tag,
)
from awere.network.replay import (
    BODY_DIGEST,
    DENIED_BODY_LIMIT,
    NO_IGNORE,
    STATUS,
    Body,
    Entry,
    Ignore,
    Occurrences,
    Recording,
    Sequence_,
    content,
    difference,
    unrecorded,
)
from awere.network.table import Route, RouteTable, computed_duration
from awere.network.wire import NO_ROUTE, Message, answer, record
from awere.schedule.network import Exchange, charge, cost_of, recorded_charge

BODY_MEDIA_TYPE = "application/octet-stream"
"""The media type of every body object of `run.network`."""
OUTCOMES = frozenset(
    {"ok", "denied", "failed", "timeout", "not_delivered", "mediator_lost"}
)
DURATION_FAULTS = frozenset({"duration_invalid", "latency_model_failed"})
"""The codes of a `release` whose computed duration is missing: the exchange fails."""
"""The outcome classes of a settlement (S9 9.10.6)."""

type Payload = dict[str, object]
type Writer = Callable[[Payload, bool], None]
"""Journals one `run.network` payload, durably when the flag says so."""
type Put = Callable[[bytes], Mapping[str, object]]
"""Stores one body and gives its `{digest, size, media_type}` reference."""


class Spool(Protocol):
    """One body object written as it arrives, a streamed reply's (S9 9.6.8):
    its segments are written and made durable before each is released, and the
    rest at the settlement, so that its bytes are stored once, as the body."""

    def write(self, data: bytes) -> None: ...

    def sync(self) -> None:
        """Make the bytes written so far durable."""
        ...

    def commit(self) -> Mapping[str, object]:
        """The body's reference, as `Put` gives it."""
        ...

    def abort(self) -> None: ...


type Spooler = Callable[[], Spool]


class _MemorySpool:
    """A spool in memory, stored by `Put` at its commit: with no object store (a
    digest recording, the test harness) nothing is durable before the settlement."""

    def __init__(self, put: Put) -> None:
        self._put = put
        self._data = bytearray()

    def write(self, data: bytes) -> None:
        self._data += data

    def sync(self) -> None:
        pass

    def commit(self) -> Mapping[str, object]:
        return self._put(bytes(self._data))

    def abort(self) -> None:
        self._data.clear()


def lost_refusal(lost: MediatorLost) -> Refusal:
    return Refusal(
        "mediator_lost",
        "the mediator of the attempt",
        f"a mediator process ended, so the executions in flight fail: {lost}",
        "restore or derive the run from a checkpoint; the hold cannot be resumed, "
        "because the sockets handed to the mediator went with it",
        RefusalClass.ENGINEERING,
    )


def charged(
    route: Route, interval: tuple[int, int], outcome: str, status: int | None
) -> Payload | None:
    """The `charge` member of a settlement on `route` (S4 4.5.6): its constant
    duration, or the interval of a `measured` route; None on a route with target
    `deny`, which costs nothing, and on one whose duration is computed, which its
    `release` gives. A transient declared exchange costs nothing."""
    if (
        route.target == "deny"
        or route.computed is not None
        or (route.duration is not None and transient(outcome, status))
    ):
        return None
    if route.duration is not None:
        return {"duration": str(route.duration)}
    return {"interval": [interval[0], max(interval[0], interval[1])]}


def _void(route: Route, outcome: str, response: object) -> bool:
    return (route.duration is not None or route.computed is not None) and transient(
        outcome, int(str(response["status"])) if isinstance(response, Mapping) else None
    )


def _text_pairs(pairs: Sequence[tuple[bytes, bytes]]) -> list[list[str]]:
    return [[k.decode("latin-1"), v.decode("latin-1")] for k, v in pairs]


def _without_request(message: Message) -> Message:
    """Keep the exchange identity and outcome when the request cannot be stored."""
    return record(
        network=message.integer("network"),
        phase=message.text("phase"),
        source=message.text("source"),
        execution=message.text("execution"),
        route=message.integer("route"),
        start=message.integer("start"),
        end=message.integer("end"),
        task=message.text("task"),
        sent=message.integer("sent"),
        outcome=message.text("outcome"),
        code=message.text("code"),
        resolved=message.integer("resolved"),
    )


def payload_of(
    message: Message,
    table: RouteTable,
    put: Put,
    *,
    t: int | None,
    streamed: bool = False,
    denied: bool = False,
    request_bytes: int | None = None,
) -> Payload:
    """The `run.network` payload of one `record` (S7B 7B.4), its bodies stored by
    `put`; with `streamed`, the response body is left for its spool. The record is
    checked before (`NetworkAttempt`)."""
    phase = message.text("phase")
    index = message.integer("route")
    route = None if index == NO_ROUTE else table.routes[index - 1]
    scheme, host = message.text("scheme"), message.text("host")
    port = message.integer("port")
    authority = (scheme, host, port) if scheme else None
    method, target = message.text("method"), message.text("target")
    body = message.data("body")
    size = len(body) if request_bytes is None else request_bytes
    request: Payload | None = None
    if method:
        headers = tuple(
            (k.decode("latin-1"), v.decode("latin-1"))
            for k, v in message.pairs("headers")
        )
        document = request_document(authority, method, target, headers, body)
        digest_only = denied or message.text("outcome") == "denied"
        body_ref = (
            {BODY_DIGEST: f"sha256:{document['body']}"}
            if digest_only and size > DENIED_BODY_LIMIT
            else dict(put(body))
            if body
            else None
        )
        request = {
            "digest": sha256_text(canonical_json_bytes(document)),
            "method": method,
            "target": target,
            "headers": [list(item) for item in headers],
            "body": body_ref,
        }
    status = message.integer("status")
    answer = message.data("response_body")
    response: Payload | None = None
    if status:
        response = {
            "status": status,
            "headers": _text_pairs(message.pairs("response_headers")),
            "body": dict(put(answer)) if answer and not streamed else None,
        }
    start, end = message.integer("start"), message.integer("end")
    arrival = message.integer("arrival")
    released = message.integer("released") or end
    first = message.integer("first")
    settled = phase == "settled"
    cost: Payload | None = None
    if settled and route is not None and t is not None and message.text("execution"):
        cost = charged(
            route,
            (first, message.integer("last")) if first else (start, start),
            message.text("outcome"),
            status,
        )
    # the interval on the upstream socket, kept for every route whose charge does
    # not hold it already, so that a recording serves it to a measured route
    # (S7B 7B.4).
    upstream: Payload = {}
    if settled and first and not (cost is not None and "interval" in cost):
        upstream = {"interval": [first, max(first, message.integer("last"))]}
    tagged: Payload = {}
    if message.text("task") and message.text("execution"):
        tagged = {
            "task": {
                "id": message.text("task"),
                "sent": message.integer("sent"),
                "taken": None,
            }
        }
    return {
        "network": message.integer("network"),
        "phase": phase,
        **({"recording_entry": None} if settled else {}),
        "source": message.text("source"),
        "execution": message.text("execution") or None,
        "source_execution": None,
        "t": t,
        "route": None if route is None else route.key,
        "authority": None if authority is None else f"{scheme}://{host}:{port}",
        "source_mode": "live",
        "credential": message.text("credential") or None,
        "visibility": "full",
        "request": request,
        "response": response,
        "outcome": message.text("outcome") if settled else None,
        "code": (message.text("code") or None) if settled else None,
        "resolved": bool(message.integer("resolved")) if settled else None,
        "address": message.text("address") or None,
        "wall": [start, max(start, end) if settled else None],
        "bytes": {"request": size, "response": len(answer)},
        "charge": cost,
        **upstream,
        **(
            {"order_interval": [arrival, max(arrival, released)]}
            if settled and arrival
            else {}
        ),
        **({"detail": message.text("detail")} if message.text("detail") else {}),
        **tagged,
    }


def segment_payload(
    message: Message, table: RouteTable, *, t: int | None, offset: int
) -> Payload:
    """The `run.network` payload for one segment of a streamed reply (S9 9.6.8).
    It records the offset, size, and digest of the segment bytes,
    which are in the body object (`Spool`); the first holds the head of the reply."""
    route = table.routes[message.integer("route") - 1]
    body = message.data("response_body")
    head: Payload = {}
    if not offset:
        head = {
            "response": {
                "status": message.integer("status"),
                "headers": _text_pairs(message.pairs("response_headers")),
            }
        }
    return {
        "network": message.integer("network"),
        "phase": "segment",
        "source": message.text("source"),
        "execution": message.text("execution") or None,
        "t": t,
        "route": route.key,
        "offset": offset,
        "size": len(body),
        "digest": sha256_text(body),
        **head,
    }


@dataclass
class _Stream:
    """The segments of a streamed reply journaled so far (S9 9.6.8)."""

    role: Role
    execution: str
    route: int
    head: tuple[int, tuple[tuple[bytes, bytes], ...]]
    spool: Spool
    """The body object, written as the segments are journaled."""
    request: Payload
    """Phase facts retained for a package stream, which has no intent."""
    offsets: list[int] = field(default_factory=list)
    size: int = 0
    digest: Any = field(default_factory=hashlib.sha256)
    """Of the segments' bytes, which the settlement's body must begin with."""


@dataclass
class _Rest:
    """The body of a streamed reply whose settlement is held until its `release`:
    the bytes after the segments, which a duration that fails leaves out."""

    spool: Spool
    rest: bytes
    offsets: list[int]
    """The offsets of the segments journaled."""


def lost_payload(intent: Mapping[str, object]) -> Payload:
    """The `mediator_lost` settlement of an open intent (S7 7.7.1 item 5): unresolved,
    with the time the loss was recorded. A streamed reply's gets the segments it
    released as its response (`settle_lost`), whose body is their only copy."""
    start = cast(list[int], intent["wall"])[0]
    return {
        **intent,
        "wall": [start, max(start, time.monotonic_ns())],
        "phase": "settled",
        "recording_entry": None,
        "response": None,
        "outcome": "mediator_lost",
        "code": None,
        "resolved": False,
        "charge": None,
    }


type Served = Occurrences | Sequence_
"""A replay list of an execution (S7 7.12.5)."""


@dataclass(frozen=True)
class Serving:
    """What answers the requests of one execution before any goes live: the list of
    a catch-up, a retry or a restore (S7 7.12.5), and where its bodies are."""

    kind: str
    """`catch_up`, `retry` or `restore`."""
    listed: Served
    body: Body


@dataclass
class _Open:
    source: str
    t: int | None
    settled: list[Exchange] = field(default_factory=list)
    serving: Serving | None = None
    missed: int = 0
    """Requests its list did not hold (catch-up and restore)."""
    uncertain: int = 0
    """Uncertain requests on routes with `side_effects: true` (S9 9.10.7)."""
    unanswered: int = 0
    """Uncertain requests on any route: sent, and no complete answer arrived."""
    late: int = 0
    """Requests whose answer arrived after the client had gone (`not_delivered`),
    which no list serves again (S10 10.5 item 3)."""
    digested: int = 0
    """Requests answered whose bodies the record keeps as digests only (S7 7.6.1
    item 7), which no list serves again either."""
    numbers: set[tuple[str, int]] = field(default_factory=set)
    """The sequence numbers of the tasks' sends and takes (S4 4.5.7 item 2)."""

    def number(self, task: str, number: int) -> None:
        """Note a send or take; one used before means a defective process.

        Raises:
            ValueError: the task used the number already.
        """
        if (task, number) in self.numbers:
            raise ValueError(f"task {task} uses sequence number {number} twice")
        self.numbers.add((task, number))


@dataclass(frozen=True)
class Fenced:
    """What the fence of an execution found: its charge in ticks, the requests its
    list did not hold, its uncertain requests on routes with `side_effects: true`,
    and the requests a repeat of the execution would send again: the unanswered
    ones, those answered too late and those whose answer is kept as a digest only
    (S10 10.5 item 3)."""

    charge: int = 0
    missed: int = 0
    uncertain: int = 0
    unanswered: int = 0
    late: int = 0
    digested: int = 0


@dataclass
class _Intent:
    role: Role
    execution: str
    route: int
    payload: Payload


@dataclass
class _Held:
    """A settlement held until its `release` (Architecture §7, Mediator processes and record release)."""

    payload: Payload
    durable: bool
    execution: str
    route: Route | None


@dataclass(frozen=True)
class RecordingMiss:
    source: str
    execution: str
    detail: str


@dataclass(frozen=True, slots=True)
class _Lookup:
    authority: tuple[str, str, int]
    method: str
    target: str
    headers: tuple[tuple[str, str], ...]
    body: bytes
    ignore: Ignore
    digest: str

    @classmethod
    def of(cls, message: Message, ignore: Ignore) -> _Lookup:
        authority = (
            message.text("scheme"),
            message.text("host"),
            message.integer("port"),
        )
        method, target = message.text("method"), message.text("target")
        headers = tuple(
            (key.decode("latin-1"), value.decode("latin-1"))
            for key, value in message.pairs("headers")
        )
        body = message.data("body")
        digest = content(authority, method, target, headers, body, ignore)
        return cls(authority, method, target, headers, body, ignore, digest)


@dataclass
class NetworkAttempt:
    table: RouteTable
    timebase: int
    mediator: Mediator
    last_commit: int = field(default=0, init=False)
    measured: frozenset[str] = frozenset()
    """The instances of measured components, and the dynamic groups of one: their
    calls are charged R (S4 4.8)."""
    _start_failure: MediatorLost | None = field(default=None, init=False)
    _write: Writer | None = field(default=None, init=False)
    _put: Put | None = field(default=None, init=False)
    _loop: asyncio.AbstractEventLoop | None = field(default=None, init=False)
    _open: dict[str, _Open] = field(default_factory=dict, init=False)
    """The executions begun and not yet fenced, by name."""
    _intents: dict[int, _Intent] = field(default_factory=dict, init=False)
    """The intents journaled and not yet settled."""
    _settled: set[int] = field(default_factory=set, init=False)
    _held: dict[int, _Held] = field(default_factory=dict, init=False)
    """The settlements held until their `release`, by `network`."""
    _streams: dict[int, _Stream] = field(default_factory=dict, init=False)
    """The streamed replies with segments journaled and no settlement yet."""
    _rests: dict[int, _Rest] = field(default_factory=dict, init=False)
    """The bodies of held settlements of streamed replies, completed at release."""
    _spooler: Spooler | None = field(default=None, init=False)
    _fences: set[asyncio.Future[Any]] = field(default_factory=set, init=False)
    """The fences under way."""
    modes: dict[str, str] = field(default_factory=dict)
    ignore: dict[str, Ignore] = field(default_factory=dict)
    recordings: dict[str, Recording] = field(default_factory=dict)
    reused: dict[str, int] = field(default_factory=dict)
    live: dict[str, int] = field(default_factory=dict)
    checks: dict[str, str] = field(default_factory=dict)
    """The check value of each substitution key the routes name whose value the
    invocation supplied (S9 9.8)."""
    recording_miss: RecordingMiss | None = field(default=None, init=False)
    _recording_aborted: bool = field(default=False, init=False)
    request_scrubs: Mapping[str, RequestScrub] = field(default_factory=dict)
    _select: Callable[[Payload], None] | None = field(default=None, init=False)
    _on_recording_miss: Callable[[], None] | None = field(default=None, init=False)
    fenced: dict[str, Fenced] = field(default_factory=dict, init=False)
    """What the fence of each execution found, kept until the attempt reads it."""

    def serves(self, name: str) -> bool:
        return self.table.grants_of(name) is not None

    def _looks_up(self, name: str) -> bool:
        # Check that the request can be redacted before any live send.
        return self.table.key(name) in self.request_scrubs or any(
            self.mode_of(self.table.routes[i].key) in ("recorded", "cached")
            for i in self.table.grants_of(name) or ()
        )

    @property
    def ca(self) -> str:
        """The attempt's CA certificate (PEM), empty if no route terminates TLS."""
        return self.mediator.ca

    @property
    def pin_ports(self) -> tuple[int, ...]:
        """Ports excluded from every debug listener in this attempt (S9 9.6.4)."""
        return tuple(
            sorted(
                {
                    route.address[1]
                    for route in self.table.routes
                    if route.address is not None
                }
            )
        )

    def listeners(self, name: str) -> tuple[int, ...]:
        return self.table.listeners(name)

    def attach(
        self,
        write: Writer,
        put: Put,
        spool: Spooler | None = None,
        *,
        select: Callable[[Payload], None] | None = None,
        on_recording_miss: Callable[[], None] | None = None,
    ) -> None:
        """Journal through `write` and store bodies through `put`, and a streamed
        reply's body through a `spool` (in memory, then `put`, by default), all
        called in the attempt's event loop."""
        self._write, self._put, self._spooler = write, put, spool
        self._select = select
        self._on_recording_miss = on_recording_miss

    def _spool(self) -> Spool:
        if self._spooler is not None:
            return self._spooler()
        assert self._put is not None
        return _MemorySpool(self._put)

    async def start(self) -> None:
        """Start the mediator. A start that fails is a lost mediator, which the first
        call of an instance with routes finds."""
        self._loop = asyncio.get_running_loop()
        self.mediator.sink = self._sink
        try:
            await asyncio.to_thread(self.mediator.start)
        except MediatorLost as lost:
            self._start_failure = lost

    def _check(self) -> None:
        if self._start_failure is not None:
            raise self._start_failure

    # Records -----------------------------------------------------------------------

    def _sink(self, role: Role, message: Message) -> Message | None:
        """A process's record, from the mediator's reader thread: checked, then
        journaled in the loop; returns once it is, with the answer to a lookup."""
        loop = self._loop
        if loop is None or self._write is None:
            raise ValueError("the attempt journals no network record")
        if message.text("phase") == "lookup":
            return asyncio.run_coroutine_threadsafe(
                self._answer(role, message), loop
            ).result()
        if message.text("phase") == "release":
            asyncio.run_coroutine_threadsafe(
                self._release(role, message), loop
            ).result()
            return None
        asyncio.run_coroutine_threadsafe(self._journal(role, message), loop).result()
        return None

    async def _journal(self, role: Role, message: Message) -> None:
        payload, durable = self._accept(role, message)
        assert self._write is not None
        number = message.integer("network")
        if payload["phase"] == "intent":
            key = str(payload["route"])
            self.live[key] = self.live.get(key, 0) + 1
            self._write(payload, durable)
            self._intents[number] = _Intent(
                role, message.text("execution"), message.integer("route"), payload
            )
            return
        if payload["phase"] == "segment":
            self._write(payload, durable)  # before it is released
            return
        self._settled.add(number)
        self._intents.pop(number, None)
        index = message.integer("route")
        self._settle_or_hold(
            number,
            payload,
            durable,
            message.text("execution"),
            None if index == NO_ROUTE else self.table.routes[index - 1],
            awaits_release=role is Role.CREDENTIAL and "order_interval" in payload,
        )

    def _settle_or_hold(
        self,
        number: int,
        payload: Payload,
        durable: bool,
        execution: str,
        route: Route | None,
        *,
        awaits_release: bool = False,
    ) -> None:
        """Hold settlements that need release information from the parsing process."""
        task = payload.get("task")
        tagged = isinstance(task, Mapping)
        opened = self._open.get(execution)
        if isinstance(task, Mapping) and opened is not None:
            opened.number(str(task["id"]), int(cast(int, task["sent"])))
        computed = route is not None and route.computed is not None
        if execution and (
            awaits_release or tagged or (computed and route.target != "deny")
        ):
            self._held[number] = _Held(payload, durable, execution, route)
            return
        self._commit(payload, durable, execution)

    def _commit(self, payload: Payload, durable: bool, execution: str) -> None:
        assert self._write is not None
        self._write(payload, durable)
        opened = self._open.get(execution)
        if opened is not None:
            self._settles(opened, payload)

    async def _release(self, role: Role, message: Message) -> None:
        """Complete and journal a settlement at the mediator's release step (Architecture §7, Mediator processes and record release).

        Raises:
            ValueError: the record is not one the parsing process may send now.
        """
        number = message.integer("network")
        held = self._held.get(number)
        if role is not Role.PARSING:
            raise ValueError("only the parsing process releases a reply")
        if held is None or held.execution != message.text("execution"):
            if number in self._settled and held is None:
                return  # nothing held: an answer of a refusal outside an execution
            raise ValueError(f"exchange {number} is not held")
        payload = dict(held.payload)
        if payload.get("source") != message.text("source"):
            raise ValueError(f"exchange {number} is not of {message.text('source')}")
        interval = payload.get("order_interval")
        released = message.integer("end")
        if released and payload["source_mode"] == "live" and isinstance(interval, list):
            payload["order_interval"] = [interval[0], max(interval[0], released)]
        task = payload.get("task")
        taken = message.integer("taken")
        if isinstance(task, Mapping):
            sent = int(cast(int, task["sent"]))
            if taken and (taken <= sent or not valid_tag(str(task["id"]), taken)):
                raise ValueError(f"exchange {number} is taken before it is sent")
            payload["task"] = {**task, "taken": taken or None}
            opened = self._open.get(held.execution)
            if taken and opened is not None:
                opened.number(str(task["id"]), taken)
        elif taken:
            raise ValueError(f"exchange {number} was not tagged")
        route = held.route
        code, text = message.text("code"), message.text("duration")
        rest = self._rests.pop(number, None)
        if route is not None and _void(
            route, str(payload.get("outcome")), payload.get("response")
        ):
            if code or text:
                raise ValueError(
                    f"exchange {number}: a duration on a transient exchange"
                )
        elif route is not None and route.computed is not None:
            if code:
                if code not in DURATION_FAULTS or text:
                    raise ValueError(f"exchange {number}: release code {code!r}")
                # as the client saw it: a 502, or a streamed reply that ends after
                # its segments. Replay reuses the failure of the same source.
                payload.update(
                    outcome="failed",
                    code=code,
                    response=None
                    if rest is None
                    else {
                        **cast(Payload, payload["response"]),
                        "body": dict(rest.spool.commit()),
                        "segments": rest.offsets,
                    },
                )
                if rest is not None:
                    counts = cast(dict[str, int], payload["bytes"])
                    counts["response"] -= len(rest.rest)
                payload["charge"] = None
                rest = None
            elif text:
                if computed_duration(text) is None:
                    raise ValueError(f"exchange {number}: duration {text!r}")
                payload["charge"] = {
                    "duration": str(Fraction(text)),
                    "by": route.computed.by,
                }
        elif code or text:
            raise ValueError(f"exchange {number}: a duration on a constant route")
        if payload.get("execution") is None or payload.get("t") is None:
            payload["charge"] = None  # a restore's or a package's: no charge
        del self._held[number]
        self._commit(self._whole(number, payload, rest), held.durable, held.execution)

    def _whole(self, number: int, payload: Payload, rest: _Rest | None) -> Payload:
        """A held settlement of a streamed reply with its whole body stored."""
        if rest is None:
            return payload
        rest.spool.write(rest.rest)
        response = cast(Payload, payload["response"])
        return {**payload, "response": {**response, "body": dict(rest.spool.commit())}}

    def _flush(self, execution: str | None = None) -> None:
        """Journal what is still held, of `execution` or of all: replies not taken."""
        for number in sorted(self._held):
            held = self._held[number]
            if execution is None or held.execution == execution:
                del self._held[number]
                payload = self._whole(
                    number, held.payload, self._rests.pop(number, None)
                )
                self._commit(payload, held.durable, held.execution)

    def _settles(self, opened: _Open, payload: Payload) -> None:
        cost = cost_of(payload)
        if cost is not None and (
            opened.serving is None or opened.serving.kind != "restore"
        ):
            opened.settled.append(cost)  # a restore has no charge (S7 7.12.5)
        key = payload.get("route")
        route = next((r for r in self.table.routes if r.key == key), None)
        if route is None or not route.live:
            return  # denied, or answered by a package or a recording
        if payload.get("resolved") is False:
            opened.unanswered += 1
            opened.uncertain += route.side_effects
        elif payload.get("source_mode") != "live" or not (
            payload.get("response") or payload.get("code") and payload.get("address")
        ):
            return  # served from a list or a recording, or nothing went out
        elif payload.get("outcome") == "not_delivered":
            # Answered after the client had gone, which no list serves again: a
            # reply, or one refused when it arrived. The record does not tell that
            # refusal from a connection that failed before sending, also counted.
            opened.late += 1
        elif unrecorded(payload):
            opened.digested += 1

    # Answer sources (S9 9.6.8 step 7) ----------------------------------------------

    def _ordered_answer(
        self,
        message: Message,
        opened: _Open,
        route: Route,
        request: _Lookup,
        request_bytes: int,
    ) -> Message:
        recording = self.recordings[route.key]
        index = recording.take_ordered(request.digest, message.text("execution"))
        if index is not None:
            self._selected(message, route, index, recording.cursor or route.key, index)
            return self._serve(
                message,
                opened,
                route,
                recording.entries[index],
                recording.body,
                recording_entry=index,
                request_bytes=request_bytes,
            )
        position = recording.position
        if position == len(recording.entries):
            detail = "the recording has no more replies"
        elif recording.execution != message.text("execution") and recording.partial():
            detail = "an earlier execution left replies unserved"
        elif recording.private:
            detail = "no eligible request matches"
        else:
            expected = recording.entries[position]
            detail = (
                "no eligible request matches"
                if expected.content == request.digest
                else difference(
                    expected,
                    recording.body,
                    request.authority,
                    request.method,
                    request.target,
                    request.headers,
                    request.body,
                    request.ignore,
                )
            )
        self._recording_miss(message, recording, detail)
        return answer(message.integer("network"), "abort")

    def _selected(
        self, message: Message, route: Route, entry: int, cursor: str, position: int
    ) -> None:
        self.reused[route.key] = self.reused.get(route.key, 0) + 1
        if self._select is not None:
            self._select(
                {
                    "network": message.integer("network"),
                    "route": route.key,
                    "execution": message.text("execution") or None,
                    "entry": entry,
                    **(
                        {"cursor": cursor, "position": position}
                        if cursor != route.key
                        else {}
                    ),
                }
            )

    def _recording_miss(
        self, message: Message, recording: Recording, detail: str
    ) -> None:
        position = recording.position
        if not recording.private:
            got = (
                f"{message.text('method')} {message.text('scheme')}://"
                f"{message.text('host')}:{message.integer('port')}{message.text('target')}"
            )
            if position < len(recording.entries):
                request = recording.entries[position].request
                assert request is not None
                expected = f"{request['method']} {recording.entries[position].authority}{request['target']}"
                detail = (
                    f"{got}: {detail}"
                    if expected == got
                    else f"expected {expected}, got {got}"
                )
            else:
                detail = f"{got}: {detail}"
        self.recording_miss = RecordingMiss(
            message.text("source"),
            message.text("execution"),
            f"request {position + 1}: {detail}",
        )
        if self._on_recording_miss is not None:
            self._on_recording_miss()

    async def _answer(self, role: Role, message: Message) -> Message | None:
        """The answer source of a request: its execution's list, then a recorded
        route; None sends it on (`live`)."""
        if role is not Role.PARSING:
            raise ValueError("only the parsing process looks up an answer")
        source, execution = message.text("source"), message.text("execution")
        opened = self._open.get(execution)
        if not execution and source in self.table.packages:
            opened = _Open(source, None)  # its own request (S9 9.6.9 item 3)
        index = message.integer("route")
        granted = self.table.grants_of(source) or ()
        if opened is None or opened.source != source or index - 1 not in granted:
            raise ValueError(f"a lookup of {source} outside its open execution")
        route = self.table.routes[index - 1]
        number = message.integer("network")
        if number in self._settled:
            raise ValueError(f"exchange {number} is settled already")
        if self.recording_miss is not None or self._recording_aborted:
            return answer(number, "abort")
        try:
            message, request_bytes = self._scrub_request(message)
        except ScrubLimit:
            return self._deny(
                _without_request(message),
                opened,
                route,
                "source_buffer",
                len(message.data("body")),
            )
        mode = self.mode_of(route.key)
        live = mode == "live" and route.target != "recording"
        if opened.serving is None and live:
            return None
        request = _Lookup.of(message, self.ignore.get(route.key, NO_IGNORE))
        tag = (message.text("task"), message.integer("sent"))
        tag_ = tag if tag[0] else None
        recording = self.recordings.get(route.key)
        serving = opened.serving
        if serving is not None:
            entry = serving.listed.take(request.digest, tag_)
            if entry is not None:
                return self._serve(
                    message,
                    opened,
                    route,
                    entry,
                    serving.body,
                    request_bytes=request_bytes,
                )
            if serving.kind != "retry":
                opened.missed += 1
                code = (
                    "task_diverged" if serving.kind == "restore" else "replay_diverged"
                )
                return self._deny(message, opened, route, code, request_bytes)
        if live:
            return None
        if recording is None:
            raise ValueError(f"the reply list for {route.key} is unavailable")
        if mode == "cached":
            found = recording.take_cached(request.digest)
            if found is None:
                return None
            index, position = found
            self._selected(
                message, route, index, f"{recording.cursor}/{request.digest}", position
            )
            return self._serve(
                message,
                opened,
                route,
                recording.entries[index],
                recording.body,
                recording_entry=index,
                source_mode="cached",
                request_bytes=request_bytes,
            )
        return self._ordered_answer(message, opened, route, request, request_bytes)

    def _scrub_request(self, message: Message) -> tuple[Message, int]:
        size = len(message.data("body"))
        key = self.table.key(message.text("source"))
        scrub = None if key is None else self.request_scrubs.get(key)
        return (message if scrub is None else scrub.message(message)), size

    def _base(
        self,
        message: Message,
        opened: _Open,
        request_bytes: int | None = None,
        *,
        denied: bool = False,
    ) -> Payload:
        assert self._put is not None
        payload = payload_of(
            message,
            self.table,
            self._put,
            t=self.last_commit if opened.t is None else opened.t,
            denied=denied,
            request_bytes=request_bytes,
        )
        if opened.t is None:  # a package's own request belongs to no execution
            payload = {**payload, "execution": None}
        if opened.serving is not None and opened.serving.kind == "restore":
            payload = {**payload, "execution": None, "t": None}
        return payload

    def _serve(
        self,
        message: Message,
        opened: _Open,
        route: Route,
        entry: Entry,
        body: Body,
        *,
        request_bytes: int,
        recording_entry: int | None = None,
        source_mode: str = "recorded",
    ) -> Message:
        """Journal a reply served again, then give it to the client: the recorded
        sanitised response, or the answer AWERE gave then."""
        assert self._write is not None and self._put is not None
        start = message.integer("start")
        response: Payload | None = None
        data = b""
        headers: Headers = ()
        if entry.response is not None:
            ref = entry.response.get("body")
            data = body(cast(Mapping[str, object], ref)) if ref else b""
            original = tuple(
                (name, value)
                for name, value in cast(
                    list[list[str]], entry.response.get("headers", [])
                )
            )
            excluded = hop_by_hop(original) | {CONDITION_HEADER}
            headers = tuple(
                pair for pair in original if pair[0].lower() not in excluded
            )
            response = {
                **entry.response,
                "headers": [list(pair) for pair in headers],
                "body": dict(self._put(data)) if data else None,
            }
        # A reply served again from a reply served again keeps the execution that
        # first received it (S4 4.5.6 item 3); a computed duration is the one
        # recorded with it, when the same package or model with the same parameters
        # gave it (S4 4.5.7 item 3), else its `release` gives one.
        origin = entry.origin or entry.execution
        known = False
        cost: Payload | None
        if _void(route, entry.outcome, entry.response):
            known, cost = True, None
        elif route.computed is not None:
            known = entry.by == route.computed.by and entry.duration is not None
            cost = None
            if known:
                cost = {"duration": str(entry.duration), "by": entry.by}
        elif route.duration is not None:
            cost = {"duration": str(route.duration)}
        else:
            cost = {"interval": list(entry.interval or (start, start))}
        payload = {
            **self._base(
                message, opened, request_bytes, denied=entry.outcome == "denied"
            ),
            "phase": "settled",
            "recording_entry": recording_entry,
            "source_execution": origin,
            "source_mode": source_mode,
            "response": response,
            "outcome": entry.outcome,
            "code": entry.code,
            "resolved": True,
            **({"condition_resolved": False} if not entry.condition_resolved else {}),
            "address": None,
            "wall": [start, start],
            "bytes": {"request": request_bytes, "response": len(data)},
            "charge": None if opened.t is None else cost,
        }
        if entry.order_interval is not None:
            payload["order_interval"] = list(entry.order_interval)
        if entry.interval is not None and not (cost is not None and "interval" in cost):
            payload["interval"] = list(entry.interval)  # kept for every route
        if (
            recording_entry is not None
            and self.ignore.get(route.key, NO_IGNORE) != NO_IGNORE
        ):
            request = cast(Mapping[str, object], payload["request"])
            payload["request"] = {**request, "match": entry.content}
        number = message.integer("network")
        self._settled.add(number)
        self._settle_or_hold(number, payload, False, message.text("execution"), route)
        if entry.response is None:
            return answer(
                number,
                "deny",
                entry.code or entry.outcome,
                entry.status,
                known=known,
                condition_resolved=entry.condition_resolved,
            )
        segments = entry.response.get("segments")
        offsets = (
            tuple(int(cast(int, item)) for item in segments)
            if isinstance(segments, list)
            else ()
        )
        if recording_entry is not None and entry.outcome != "ok" and not offsets:
            return answer(
                number,
                "deny",
                entry.code or entry.outcome,
                STATUS.get(entry.outcome, 502),
                known=known,
                condition_resolved=entry.condition_resolved,
            )
        return answer(
            number,
            "serve",
            # a streamed reply that failed after its segments ends there again
            code=(entry.code or entry.outcome)
            if entry.outcome != "ok" and offsets
            else "",
            status=entry.status,
            headers=tuple(
                (str(k).encode("latin-1"), str(v).encode("latin-1")) for k, v in headers
            ),
            body=data,
            known=known,
            segments=offsets,
            condition_status=STATUS.get(entry.outcome, 502)
            if entry.outcome != "ok"
            else 0,
            condition_resolved=entry.condition_resolved,
        )

    def _deny(
        self,
        message: Message,
        opened: _Open,
        route: Route,
        code: str,
        request_bytes: int,
    ) -> Message:
        """Journal a refusal before sending the request upstream."""
        assert self._write is not None
        start = message.integer("start")
        payload = {
            **self._base(message, opened, request_bytes, denied=True),
            "phase": "settled",
            "recording_entry": None,
            "source_mode": "live" if code == "source_buffer" else "recorded",
            "response": None,
            "outcome": "denied",
            "code": code,
            "resolved": True,
            "address": None,
            "wall": [start, start],
            "charge": None
            if opened.t is None
            else charged(route, (start, start), "denied", None),
        }
        number = message.integer("network")
        self._settled.add(number)
        self._settle_or_hold(number, payload, False, message.text("execution"), route)
        return answer(number, "deny", code, 403)

    def _accept(self, role: Role, message: Message) -> tuple[Payload, bool]:
        """The payload of a record and whether it is flushed at once.

        Raises:
            ValueError: the record is not one this process may send now; the mediator
                is then lost.
        """
        phase, source = message.text("phase"), message.text("source")
        number, execution = message.integer("network"), message.text("execution")
        index = message.integer("route")
        if phase not in ("intent", "segment", "settled"):
            raise ValueError(f"no phase {phase!r}")
        granted = self.table.grants_of(source)
        if granted is None:
            raise ValueError(f"no source {source!r}")
        route: Route | None = None
        if index != NO_ROUTE:
            if index - 1 not in granted:
                raise ValueError(f"route {index - 1} is not granted to {source}")
            route = self.table.routes[index - 1]
        if role is Role.CREDENTIAL and (route is None or not route.credentialed):
            raise ValueError("a record of the credential process names no route of it")
        opened = self._open.get(execution) if execution else None
        if execution and (opened is None or opened.source != source):
            raise ValueError(f"execution {execution!r} of {source} is not open")
        if number in self._settled:
            raise ValueError(f"exchange {number} is settled already")
        intent = self._intents.get(number)
        if phase == "intent":
            if (
                intent is not None
                or route is None
                or route.target not in ("real", "recording")
            ):
                raise ValueError(f"intent {number} is not a new live request")
            own = not execution and source in self.table.packages
            if route.credentialed != (role is Role.CREDENTIAL) or (
                opened is None and not own
            ):
                raise ValueError(f"intent {number} comes from the wrong process")
        else:
            if phase == "settled" and (
                message.text("outcome") not in OUTCOMES - {"mediator_lost"}
            ):
                raise ValueError(f"no outcome {message.text('outcome')!r}")
            if intent is not None and (
                intent.role is not role
                or intent.execution != execution
                or intent.route != index
            ):
                raise ValueError(f"{phase} {number} does not match its intent")
        if self._put is None:
            raise ValueError("the attempt stores no body")
        t = (
            self.last_commit
            if not execution and source in self.table.packages
            else None
            if opened is None
            else opened.t
        )
        durable = phase == "intent" or intent is not None
        if phase == "segment":
            payload = self._segment(role, message, route, t, durable)
        else:
            streamed = phase == "settled" and number in self._streams
            try:
                scrubbed, request_bytes = self._scrub_request(message)
            except ScrubLimit:
                # A refusal before lookup can still carry the original request.
                scrubbed, request_bytes = (
                    _without_request(message),
                    len(message.data("body")),
                )
            payload = payload_of(
                scrubbed,
                self.table,
                self._put,
                t=t,
                streamed=streamed,
                request_bytes=request_bytes,
            )
            if streamed:
                held = bool(execution) and (
                    route is not None
                    and route.computed is not None
                    and route.target != "deny"
                )
                payload = self._streamed(role, message, payload, held)
        if opened is not None and opened.serving is not None:
            if opened.serving.kind == "restore":  # S7 7.12.5: no execution, no charge
                payload = {**payload, "execution": None, "t": None}
                if phase != "segment":
                    payload["charge"] = None
        task, sent = message.text("task"), message.integer("sent")
        if (task or sent) and (not execution or not valid_tag(task, sent)):
            raise ValueError(f"record {number} has a malformed task tag")
        return payload, durable

    def _segment(
        self,
        role: Role,
        message: Message,
        route: Route | None,
        t: int | None,
        durable: bool,
    ) -> Payload:
        """The payload of a segment, which must continue its reply; its bytes go to
        the body's spool, durable before the record when the record is.

        Raises:
            ValueError: the segment is not one the process may send now.
        """
        number = message.integer("network")
        body = message.data("response_body")
        head = (message.integer("status"), message.pairs("response_headers"))
        if route is None or not (
            route.target == "package"
            or route.target in ("real", "recording")
            and number in self._intents
        ):
            raise ValueError(f"segment {number} is not of a live request")
        if not 200 <= head[0] < 600 or not body or message.text("method"):
            raise ValueError(f"segment {number} is malformed")
        found = self._streams.get(number)
        if found is None:
            assert self._put is not None
            found = self._streams[number] = _Stream(
                role,
                message.text("execution"),
                message.integer("route"),
                head,
                self._spool(),
                payload_of(message, self.table, self._put, t=t, streamed=True),
            )
        elif (found.role, found.execution, found.route, found.head) != (
            role,
            message.text("execution"),
            message.integer("route"),
            head,
        ):
            raise ValueError(f"segment {number} does not continue its reply")
        found.spool.write(body)
        if durable:
            found.spool.sync()
        payload = segment_payload(message, self.table, t=t, offset=found.size)
        found.offsets.append(found.size)
        found.size += len(body)
        found.digest.update(body)
        return payload

    def _streamed(
        self, role: Role, message: Message, payload: Payload, held: bool
    ) -> Payload:
        """The settlement of a streamed reply, with the offsets of its segments: those
        journaled, and for a reply delivered whole, the rest released after it. Its
        body is the spool's, the rest written to it now, or at the `release` of a
        settlement that is `held`.

        Raises:
            ValueError: the settlement does not continue its segments.
        """
        number = message.integer("network")
        found = self._streams.pop(number)
        body = message.data("response_body")
        head = (message.integer("status"), message.pairs("response_headers"))
        if (
            (found.role, found.execution, found.route, found.head)
            != (role, message.text("execution"), message.integer("route"), head)
            or len(body) < found.size
            or hashlib.sha256(body[: found.size]).digest() != found.digest.digest()
        ):
            found.spool.abort()
            raise ValueError(f"settlement {number} does not continue its segments")
        offsets = list(found.offsets)
        if payload["outcome"] == "ok" and len(body) > found.size:
            offsets.append(found.size)
        response: Payload = {**cast(Payload, payload["response"]), "segments": offsets}
        if held:
            self._rests[number] = _Rest(
                found.spool, body[found.size :], list(found.offsets)
            )
        else:
            found.spool.write(body[found.size :])
            response["body"] = dict(found.spool.commit())
        return {**payload, "response": response}

    def settle_lost(self) -> int:
        """Settle each open request once before the failure (S7 7.7.1 item 5)."""
        self._flush()
        streams = dict(self._streams)
        self._streams.clear()
        requests = {n: (stream.route, stream.request) for n, stream in streams.items()}
        requests.update(
            {n: (intent.route, intent.payload) for n, intent in self._intents.items()}
        )
        self._intents.clear()
        for number, (index, request) in sorted(requests.items()):
            self._settled.add(number)
            found = streams.get(number)
            payload = lost_payload(request)
            start = cast(list[int], payload["wall"])[0]
            if request["execution"] and request["t"] is not None:
                route = self.table.routes[index - 1]
                payload["charge"] = charged(
                    route, (start, start), "mediator_lost", None
                )
            if found is not None:  # the bytes released, the body's only copy
                payload["bytes"] = {
                    **cast(Payload, request["bytes"]),
                    "response": found.size,
                }
                payload["response"] = {
                    "status": found.head[0],
                    "headers": _text_pairs(found.head[1]),
                    "body": dict(found.spool.commit()),
                    "segments": found.offsets,
                }
            if self._write is not None:
                self._write(payload, True)
        return len(requests)

    # Calls -------------------------------------------------------------------------

    async def listen(self, name: str, sockets: Mapping[int, socket.socket]) -> None:
        self._check()
        await asyncio.to_thread(self.mediator.listen, name, sockets)

    # Network packages (S9 9.6.9) ---------------------------------------------------

    async def pool(self, name: str, sockets: Sequence[socket.socket]) -> None:
        self._check()
        await asyncio.to_thread(self.mediator.pool, name, sockets)

    async def open_package(self, name: str) -> None:
        """Admit the package's own requests, which belong to no execution."""
        self._check()
        await asyncio.to_thread(self.mediator.open_package, name, self._looks_up(name))

    async def wait_ready(self, name: str, port: int, path: str, seconds: float) -> str:
        self._check()
        return await asyncio.to_thread(
            lambda: self.mediator.package(
                name, "wait", port=port, path=path, seconds=seconds
            )
        )

    async def package_lost(self, name: str) -> None:
        self._check()
        await asyncio.to_thread(self.mediator.package, name, "lost")

    async def end_packages(self) -> None:
        """The drain of the packages' own requests, at the attempt's end."""
        self._check()
        await asyncio.to_thread(self.mediator.end, "", "ended")

    def mode_of(self, key: str) -> str:
        """The source mode of a route by key."""
        return self.modes.get(key, "live")

    async def package_requests(self) -> dict[str, dict[str, list[dict[str, object]]]]:
        """The package requests that may repeat at startup, by package, each with the
        route's source mode and `side_effects` (S9 9.6.9 item 6)."""
        self._check()
        found = await asyncio.to_thread(self.mediator.package_requests)
        effects = {route.key: route.side_effects for route in self.table.routes}
        for sets in found.values():
            for items in sets.values():
                for item in items:
                    key = str(item["route"])
                    item["source_mode"] = self.mode_of(key)
                    item["side_effects"] = effects.get(key, False)
        return found

    async def begin(
        self,
        name: str,
        execution: str,
        t: int | None = 0,
        serving: Serving | None = None,
    ) -> None:
        """Open `execution` of `name`, whose batch is at logical time `t`, served
        first from `serving` when it repeats one (S7 7.12.5). A restore has no time,
        and its records no execution and no charge."""
        self._check()
        self._open[execution] = _Open(name, t, serving=serving)
        lookup = serving is not None or self._looks_up(name)
        await asyncio.to_thread(self.mediator.begin, name, execution, lookup)

    async def end(self, name: str, execution: str, cause: str) -> int:
        """The fence; the call's charge in ticks, zero for any cause but `advanced`.
        What else it found is in `fenced` under the execution. A cancelled caller
        does not cancel the fence, which `fence_open` awaits."""
        self._check()

        async def drain() -> _Open | None:
            try:
                await asyncio.to_thread(self.mediator.end, execution, cause)
                if any(
                    intent.execution == execution for intent in self._intents.values()
                ):
                    raise MediatorLost("the execution drain left an unsettled intent")
            finally:
                if self._write is not None:
                    self._flush(execution)
                opened = self._open.pop(execution, None)
                for recording in self.recordings.values():
                    recording.end(execution)
            return opened

        fence = asyncio.create_task(drain())
        self._fences.add(fence)
        try:
            opened = await asyncio.shield(fence)
        except asyncio.CancelledError:
            # fence_open must observe the result even if the drain finishes
            # between cancellation and the stop or abort.
            raise
        except BaseException:
            self._fences.discard(fence)
            raise
        self._fences.discard(fence)
        if opened is None:
            return 0
        found = Fenced(
            0,
            opened.missed,
            opened.uncertain,
            opened.unanswered,
            opened.late,
            opened.digested,
        )
        self.fenced[execution] = found
        if cause != "advanced":
            return 0  # S4 4.5.6 item 4: a failed execution's charge is void
        if name in self.measured or self.table.key(name) in self.measured:
            cost = recorded_charge(
                [e for e in opened.settled if e.duration is None], self.timebase
            )
        else:
            cost = charge(opened.settled, self.timebase)
        self.fenced[execution] = replace(found, charge=cost)
        return cost

    async def fence_open(self, cause: str) -> None:
        """Fence every execution begun and not fenced, once the fences under way have
        answered: the calls a stop or the end of the attempt cancelled (S7 7.7.1 item
        3). Their records are journaled, so no intent of theirs stays open.

        Raises:
            MediatorLost: a mediator process is lost.
        """
        if self.recordings and cause in ("stop", "abort"):
            self._recording_aborted = True
        if self._fences:
            pending = list(self._fences)
            await asyncio.shield(asyncio.gather(*pending, return_exceptions=True))
            self._fences.difference_update(pending)
            for fence in pending:
                fence.result()
        for execution, opened in list(self._open.items()):
            await self.end(opened.source, execution, cause)
            self.fenced.pop(execution, None)

    async def shutdown(self) -> None:
        await asyncio.to_thread(self.mediator.shutdown)
