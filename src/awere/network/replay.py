"""Request content and matching for the replay lists of catch-up, retry and restore
(S7 7.12.5). Recorded routes and cached routes use the match content defined here
with the selection rules in S7 7.12.3.

A request's **content** is the digest of its effective request with what the route's
`match_ignore` names left out (S7 7.12.3): headers by name, and members of a JSON body
by JSON pointer. A served answer is the sanitised response of a record, or the answer
AWERE itself gave (a 403, 502 or 504 with its code), never a new request.

- `Occurrences` serves the k-th request of a content with the k-th entry of that
  content in the lists of catch-up (per execution) and retry.
- `Sequence_` serves strictly in order: the k-th request must equal the k-th entry
  (the restore list of an open task); anything else is `task_diverged`.

On a replay list, a request tagged with its task and sequence number (S9 9.6.8) is matched
exactly: it gets the entry of equal content with the same tag, wherever that entry
lies, so identical concurrent tagged requests never swap replies. A tagged
request with no such entry is matched as an untagged one.
"""

from __future__ import annotations

from bisect import bisect_left
from collections import deque
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from heapq import heapify, heappop
from typing import cast

from awere.base.canonical import JsonValue, canonical_json_bytes, parse_json_bytes
from awere.base.digest import sha256_text
from awere.base.pointer import escape, split
from awere.base.recording_positions import read_position
from awere.base.refusing import refuse
from awere.network.http import (
    bodyless,
    connection_options,
    content_codings,
    valid_reply_head,
)
from awere.network.jsonread import array_index
from awere.network.policy import request_document, transient

DENIED_BODY_LIMIT = 4 << 10
"""Keep only a digest for a denied request body larger than this."""
AFTER_STEP_7 = frozenset({"route_limit"})
"""Denial codes that a request meets at or after its answer source (S9 9.6.8 step 7):
a denial with another code is given again by steps 1 to 6 and is in no list."""
STATUS = {"denied": 403, "failed": 502, "timeout": 504}
"""The status AWERE answers an outcome with that carries no response."""

BODY_DIGEST = "awere.digest"
"""The member of a body kept only as its digest, `{"awere.digest": d}`: a network body
under digest recording (S7 7.6.1 item 7), as a message value is kept then."""

type Payload = Mapping[str, object]
type Ignore = tuple[frozenset[str], tuple[str, ...]]
"""What `match_ignore` leaves out: header names (lower case) and JSON pointers."""
NO_IGNORE: Ignore = (frozenset(), ())


def ignore_of(route: Mapping[str, object] | None) -> Ignore:
    """The `match_ignore` of a locked route."""
    found = None if route is None else route.get("match_ignore")
    if not isinstance(found, Mapping):
        return NO_IGNORE
    headers = found.get("headers", [])
    fields = found.get("fields", [])
    assert isinstance(headers, list) and isinstance(fields, list)
    return frozenset(str(h).lower() for h in headers), tuple(map(str, fields))


def _drop(value: object, pointers: tuple[str, ...]) -> None:
    """Resolve against the unmodified body, then compact each selected array once."""
    arrays: dict[int, tuple[list, set[int]]] = {}
    members: list[tuple[dict, str]] = []
    for pointer in pointers:
        node = value
        parts = split(pointer)
        for i, part in enumerate(parts):
            last = i == len(parts) - 1
            if isinstance(node, dict) and part in node:
                if last:
                    members.append((node, part))
                node = node[part]
            elif isinstance(node, list):
                index = array_index(part, len(node))
                if index is None:
                    break
                if last:
                    arrays.setdefault(id(node), (node, set()))[1].add(index)
                node = node[index]
            else:
                break
    for parent, key in members:
        parent.pop(key, None)
    for array, indices in arrays.values():
        array[:] = [item for i, item in enumerate(array) if i not in indices]


def content(
    authority: tuple[str, str, int] | None,
    method: str,
    target: str,
    headers: Sequence[tuple[str, str]],
    body: bytes,
    ignore: Ignore = NO_IGNORE,
) -> str:
    """The content of an effective request (S7 7.12.3): its digest, with `match_ignore`
    applied. Without one it is the record's `request.digest`."""
    kept, body = _matching_parts(headers, body, ignore)
    return sha256_text(
        canonical_json_bytes(request_document(authority, method, target, kept, body))
    )


def _matching_parts(
    headers: Sequence[tuple[str, str]], body: bytes, ignore: Ignore
) -> tuple[tuple[tuple[str, str], ...], bytes]:
    names, pointers = ignore
    kept = tuple((k, v) for k, v in headers if k.lower() not in names)
    if pointers:
        try:
            value = parse_json_bytes(body)
            if isinstance(value, (dict, list)):
                _drop(value, pointers)
                body = canonical_json_bytes(cast(JsonValue, value))
        except (ValueError, RecursionError):
            pass  # an unreadable JSON body still has its exact byte identity
    return kept, body


def _json_difference(before: object, after: object, pointer: str = "") -> str | None:
    if isinstance(before, dict) and isinstance(after, dict):
        for key in sorted(before.keys() | after.keys()):
            path = f"{pointer}/{escape(key)}"
            if key not in before or key not in after:
                return path
            if (found := _json_difference(before[key], after[key], path)) is not None:
                return found
        return None
    if isinstance(before, list) and isinstance(after, list):
        for index, (left, right) in enumerate(zip(before, after, strict=False)):
            if (
                found := _json_difference(left, right, f"{pointer}/{index}")
            ) is not None:
                return found
        return (
            None
            if len(before) == len(after)
            else f"{pointer}/{min(len(before), len(after))}"
        )
    return None if type(before) is type(after) and before == after else pointer


def difference(
    expected: Entry,
    read: Body,
    authority: tuple[str, str, int],
    method: str,
    target: str,
    headers: Sequence[tuple[str, str]],
    body: bytes,
    ignore: Ignore,
) -> str:
    """Describe the first differing request part without including field values."""
    request = expected.request
    assert request is not None
    old_method, old_target = request["method"], request["target"]
    ref = request.get("body")
    before = b"" if not isinstance(ref, Mapping) else read(ref)
    expected_headers = [
        (str(k), str(v)) for k, v in cast(list[list[str]], request["headers"])
    ]
    old_headers, old_body = _matching_parts(expected_headers, before, ignore)
    new_headers, new_body = _matching_parts(headers, body, ignore)
    if old_method != method:
        part = "method"
    elif authority_of(expected.authority) != authority:
        part = "URL authority"
    elif str(old_target).partition("?")[0] != target.partition("?")[0]:
        part = "URL path"
    elif old_target != target:
        part = "URL query"
    elif old_headers != new_headers:
        part = "set of headers"
        for left, right in zip(old_headers, new_headers, strict=False):
            if left != right:
                part = f"header {left[0]!r}"
                break
    else:
        part = "body"
        try:
            pointer = _json_difference(
                parse_json_bytes(old_body), parse_json_bytes(new_body)
            )
        except (ValueError, RecursionError):
            pointer = None
        if pointer is not None:
            return f"the body differs at JSON pointer {pointer!r}"
    return f"the {part} differs"


def authority_of(text: object) -> tuple[str, str, int] | None:
    """The canonical authority of a record's `authority` member."""
    if not isinstance(text, str) or "://" not in text:
        return None
    scheme, _, rest = text.partition("://")
    host, _, port = rest.rpartition(":")
    return scheme, host, int(port)


@dataclass(frozen=True)
class Entry:
    """One answer to serve again: the record it comes from and what the client got."""

    network: str
    """`ATTEMPT/N`: the attempt and the `network` number of the record."""
    source: str
    route: str
    execution: str | None
    content: str
    outcome: str
    code: str | None
    response: Mapping[str, object] | None
    """The sanitised response (`{status, headers, body}`), None for AWERE's own."""
    interval: tuple[int, int] | None
    resolved: bool
    authority: str = ""
    """The canonical authority, `scheme://host:port`."""
    request: Mapping[str, object] | None = None
    """The effective request of the record (`{digest, method, target, headers,
    body}`)."""
    origin: str | None = None
    """For a reply served again, the execution that first received it."""
    tag: tuple[str, int] | None = None
    """The task and send sequence number of the request, if it had them."""
    duration: str | None = None
    """A duration a package or latency model gave, recorded with it (S4 4.5.7)."""
    by: str | None = None
    """What gave that duration (`Computed.by`). Transient exchanges have none."""
    order_interval: tuple[int, int] | None = None
    """Mediator arrival through reply release, inherited when served again."""
    condition_resolved: bool = True
    """The resolution given to the client by the original AWERE condition."""

    @property
    def status(self) -> int:
        if self.response is not None:
            return int(str(self.response["status"]))
        return STATUS.get(self.outcome, 502)

    def exchange(self) -> dict[str, object]:
        """The entry as an exchange of `awere.replay-list` or
        a run recording: the members of its `run.network` settlement, headers
        inline and bodies as objects, one representation (S7 7.11.1, S9 9.14)."""
        request = None if self.request is None else _plain(self.request)
        if request is not None:
            request.pop("match", None)
        return {
            "network": self.network,
            "source": self.source,
            "source_execution": self.origin or self.execution,
            "route": self.route,
            "authority": self.authority,
            "request": request,
            "response": None if self.response is None else _plain(self.response),
            "outcome": self.outcome,
            "code": self.code,
            **({"condition_resolved": False} if not self.condition_resolved else {}),
            "interval": None if self.interval is None else list(self.interval),
            **(
                {}
                if self.order_interval is None
                else {"order_interval": list(self.order_interval)}
            ),
            **(
                {}
                if self.tag is None
                else {"task": {"id": self.tag[0], "sent": self.tag[1]}}
            ),
            **(
                {}
                if self.by is None
                or transient(
                    self.outcome, self.status if self.response is not None else None
                )
                else {"duration": {"value": self.duration, "by": self.by}}
            ),
        }


def _plain(value: Mapping[str, object]) -> dict[str, object]:
    return {
        key: dict(cast(Mapping[str, object], item))
        if isinstance(item, Mapping)
        else [list(pair) for pair in cast(list[list[str]], item)]
        if key == "headers"
        else item
        for key, item in value.items()
    }


def validate_reply(exchange: Mapping[str, object], body: Body) -> None:
    """Refuse a recorded response that cannot be safely framed as HTTP."""
    response = exchange.get("response")
    if response is None:
        return
    status, headers = None, None
    if isinstance(response, Mapping):
        status, headers = response.get("status"), response.get("headers")
    if (
        not isinstance(headers, list)
        or any(
            not isinstance(pair, list)
            or len(pair) != 2
            or any(not isinstance(item, str) for item in pair)
            for pair in headers
        )
        or not valid_reply_head(status, tuple((k, v) for k, v in headers))
    ):
        refuse(
            "source_not_recorded",
            "resolving a reply list",
            "a recorded reply has an invalid HTTP status or header",
            "choose a recording with valid reply heads",
        )
    assert isinstance(response, Mapping)
    request = exchange.get("request")
    method = request.get("method") if isinstance(request, Mapping) else None
    if bodyless(method, status):
        ref = response.get("body")
        if response.get("segments") or (
            ref is not None
            and (not isinstance(ref, Mapping) or ref.get("size") != 0 or body(ref))
        ):
            refuse(
                "source_not_recorded",
                "resolving a reply list",
                "a recorded reply carries a body or segments where HTTP forbids them",
                "choose a recording with empty replies to HEAD and for status 204 or 304",
            )
    fields = tuple((k, v) for k, v in headers)
    if "content-encoding" in connection_options(fields) and content_codings(fields):
        refuse(
            "source_not_recorded",
            "resolving a reply list",
            "a recorded reply's content coding would lose its header",
            "choose a recording with valid reply heads",
        )


def recorded_interval(value: object) -> tuple[int, int] | None:
    """The upstream interval kept with a recorded reply (S4 4.5.7)."""
    if value is None:
        return None
    if (
        not isinstance(value, list)
        or len(value) != 2
        or any(type(t) is not int for t in value)
        or not 0 <= value[0] <= value[1]
    ):
        raise ValueError("invalid recorded upstream interval")
    return value[0], value[1]


def entry_of_exchange(
    exchange: Mapping[str, object],
    body: Body,
    ignore: Ignore = NO_IGNORE,
    route: str | None = None,
) -> Entry:
    """The entry of an exchange of a list or a recording, its content taken with
    `ignore`, the `match_ignore` of the route that serves it (`route`, by default the
    exchange's own)."""
    request = cast(Mapping[str, object], exchange["request"])
    code, execution = exchange.get("code"), exchange.get("source_execution")
    response = exchange.get("response")
    validate_reply(exchange, body)
    task, given = exchange.get("task"), exchange.get("duration")
    return Entry(
        str(exchange["network"]),
        str(exchange["source"]),
        str(exchange["route"]) if route is None else route,
        None if execution is None else str(execution),
        request_content(exchange.get("authority"), request, body, ignore),
        str(exchange["outcome"]),
        None if code is None else str(code),
        cast(Mapping[str, object], response) if isinstance(response, Mapping) else None,
        recorded_interval(exchange.get("interval")),
        True,
        str(exchange.get("authority") or ""),
        request,
        tag=_tag(task),
        duration=str(given["value"])
        if isinstance(given, Mapping) and given.get("value") is not None
        else None,
        by=str(given["by"]) if isinstance(given, Mapping) else None,
        order_interval=_interval(exchange.get("order_interval")),
        condition_resolved=exchange.get("condition_resolved") is not False,
    )


def _tag(task: object) -> tuple[str, int] | None:
    if not isinstance(task, Mapping):
        return None
    return str(task["id"]), int(cast(int, task["sent"]))


def request_content(
    authority: object, request: Mapping[str, object], body: Body, ignored: Ignore
) -> str:
    """The matching digest of a recorded request under the consuming route’s rules."""
    if ignored == NO_IGNORE:
        return str(request["digest"])
    ref = request.get("body")
    return content(
        authority_of(authority),
        str(request["method"]),
        str(request["target"]),
        [(str(k), str(v)) for k, v in cast(list[list[str]], request["headers"])],
        b"" if not isinstance(ref, Mapping) else body(ref),
        ignored,
    )


type Body = Callable[[Mapping[str, object]], bytes]
"""The bytes of a body object of a record."""


def _interval(value: object) -> tuple[int, int] | None:
    if isinstance(value, list) and len(value) == 2 and value[1] is not None:
        start, end = int(value[0]), int(value[1])
        if 0 <= start <= end:
            return start, end
    return None


@dataclass
class Recording:
    """A copied route list and its ordered or per-content consumption state."""

    entries: tuple[Entry, ...]
    body: Body
    private: bool = False
    position: int = 0
    cursor: str = ""
    cached: bool = False
    by_content: dict[str, list[int]] = field(default_factory=dict, init=False)
    used: dict[str, int] = field(default_factory=dict)
    served: set[int] = field(default_factory=set, init=False)
    execution: str | None = field(default=None, init=False)

    _timed_stop: int = field(default=0, init=False)
    _ends: list[tuple[int, int]] = field(default_factory=list, init=False)

    def partial(self) -> bool:
        return bool(self.served) or (
            0 < self.position < len(self.entries)
            and self.entries[self.position - 1].execution
            == self.entries[self.position].execution
        )

    def take_ordered(self, digest: str, execution: str) -> int | None:
        """Consume the first equal entry with no unserved source predecessor."""
        if (
            self.position == len(self.entries)
            or self.execution != execution
            and self.partial()
        ):
            return None
        first = self.entries[self.position]
        if first.order_interval is None:
            index = self.position if digest == first.content else None
        else:
            index = self._timed_match(digest, first.execution)
        if index is not None:
            self.execution = execution
            self.served.add(index)
            while self.position in self.served:
                self.served.remove(self.position)
                self.position += 1
        return index

    def _timed_match(self, digest: str, source_execution: str | None) -> int | None:
        # Keep the earliest unserved end in this contiguous block. Every start
        # at or before it has no unserved predecessor.
        if self.position >= self._timed_stop:
            self._ends.clear()
            for index in range(self.position, len(self.entries)):
                entry = self.entries[index]
                if entry.execution != source_execution or entry.order_interval is None:
                    break
                self._ends.append((entry.order_interval[1], index))
            self._timed_stop = self.position + len(self._ends)
            heapify(self._ends)
        while self._ends[0][1] < self.position or self._ends[0][1] in self.served:
            heappop(self._ends)
        earliest_end = self._ends[0][0]
        matches = self.by_content.get(digest, [])
        for offset in range(bisect_left(matches, self.position), len(matches)):
            index = matches[offset]
            if index >= self._timed_stop:
                break
            interval = self.entries[index].order_interval
            assert interval is not None
            if index not in self.served and interval[0] <= earliest_end:
                return index
        return None

    def __post_init__(self) -> None:
        for index, entry in enumerate(self.entries):
            self.by_content.setdefault(entry.content, []).append(index)

    def restore(self, positions: Mapping[str, object]) -> None:
        if self.cached:
            for digest, indexes in self.by_content.items():
                used = cast(int, positions.get(f"{self.cursor}/{digest}", 0))
                if type(used) is not int or not 0 <= used <= len(indexes):
                    raise ValueError("cache position exceeds the list")
                self.used[digest] = used
        else:
            value = read_position(positions.get(self.cursor, 0))
            self.position = value if isinstance(value, int) else value[0]
            self.served = set() if isinstance(value, int) else set(value[1:])
            self.execution = None
            self._timed_stop = 0
            self._ends.clear()
            if self.position > len(self.entries) or any(
                index >= len(self.entries) for index in self.served
            ):
                raise ValueError("recording position exceeds the list")

    def end(self, execution: str) -> None:
        if self.execution == execution:
            self.execution = None

    def take_cached(self, digest: str) -> tuple[int, int] | None:
        used = self.used.get(digest, 0)
        indexes = self.by_content.get(digest, [])
        if used == len(indexes):
            return None
        self.used[digest] = used + 1
        return indexes[used], used


def unrecorded(payload: Payload) -> bool:
    """Whether a body of a `run.network` record is kept as its digest only (digest
    recording, S7 7.6.1 item 7): its exchange cannot be served again."""
    for member in ("request", "response"):
        value = payload.get(member)
        found = value.get("body") if isinstance(value, Mapping) else None
        if isinstance(found, Mapping) and BODY_DIGEST in found:
            return True
    return False


def entry_of(
    payload: Payload,
    attempt: str,
    body: Body,
    ignore: Callable[[str], Ignore] = lambda _: NO_IGNORE,
    *,
    digests: bool = False,
    recording: bool = False,
) -> Entry | None:
    """The entry of one settled record, or None for a record no list serves: an
    intent, a request with no route or request, an answer the client never got
    (`not_delivered`, `mediator_lost`), a denial of steps 1 to 6, and, unless
    `digests` (the attempt holds those bodies still), a record whose bodies are
    kept as digests only."""
    if payload.get("phase") != "settled":
        return None
    if not digests and unrecorded(payload):
        return None
    request, route = payload.get("request"), payload.get("route")
    outcome = str(payload.get("outcome"))
    if not isinstance(request, Mapping) or not isinstance(route, str):
        return None
    if not recording and outcome in ("not_delivered", "mediator_lost"):
        return None
    if outcome == "denied" and (
        payload.get("code") not in AFTER_STEP_7
        or unrecorded(payload)
        and cast(Mapping[str, int], payload.get("bytes", {})).get("request", 0)
        > DENIED_BODY_LIMIT
    ):
        return None
    digest = request_content(payload.get("authority"), request, body, ignore(route))
    # A reply served again keeps its original interval in its charge, and its wall
    # is the instant it was served (S4 4.5.6 item 3).
    charged = payload.get("charge")
    wall = payload.get("interval")  # on the upstream socket, whatever the route
    if wall is None and isinstance(charged, Mapping):
        wall = charged.get("interval")
    if wall is None:
        wall = payload.get("wall")
    response = payload.get("response")
    code, origin = payload.get("code"), payload.get("source_execution")
    given = charged.get("by") if isinstance(charged, Mapping) else None
    return Entry(
        f"{attempt}/{payload['network']}",
        str(payload["source"]),
        route,
        None if payload.get("execution") is None else str(payload["execution"]),
        digest,
        outcome,
        None if code is None else str(code),
        response if isinstance(response, Mapping) else None,
        _interval(wall),
        payload.get("resolved") is True,
        str(payload.get("authority") or ""),
        request,
        None if recording or origin is None else str(origin),
        tag=_tag(payload.get("task")),
        duration=None
        if given is None or "duration" not in cast(Mapping[str, object], charged)
        else str(cast(Mapping[str, object], charged)["duration"]),
        by=None if given is None else str(given),
        order_interval=_interval(payload.get("order_interval")),
        condition_resolved=payload.get("condition_resolved", payload.get("resolved"))
        is not False,
    )


def recording_entry_of(payload: Payload, attempt: str) -> Entry | None:
    return entry_of(payload, attempt, lambda _: b"", digests=True, recording=True)


def entries(
    records: Iterable[tuple[str, Payload]],
    body: Body,
    ignore: Callable[[str], Ignore] = lambda _: NO_IGNORE,
    *,
    digests: bool = False,
) -> list[Entry]:
    """The entries of `(attempt, payload)` records, in order (`entry_of`)."""
    found = []
    for attempt, payload in records:
        entry = entry_of(payload, attempt, body, ignore, digests=digests)
        if entry is not None:
            found.append(entry)
    return found


@dataclass
class Occurrences:
    """The k-th request of a content gets the k-th entry of that content."""

    by_content: dict[str, deque[Entry]] = field(default_factory=dict)

    @classmethod
    def of(cls, listed: Iterable[Entry]) -> Occurrences:
        made = cls()
        for entry in listed:
            made.by_content.setdefault(entry.content, deque()).append(entry)
        return made

    def take(self, digest: str, tag: tuple[str, int] | None = None) -> Entry | None:
        """The entry of the request's tag, else the first untagged one of its
        content. A tagged entry is reserved for its own tag (S7 7.12.3)."""
        queue = self.by_content.get(digest)
        if not queue:
            return None
        found = next((e for e in queue if tag is not None and e.tag == tag), None)
        if found is None:
            found = next((e for e in queue if e.tag is None), None)
        if found is not None:
            queue.remove(found)
        return found


@dataclass
class Sequence_:
    """The entries of an open task's restore, served strictly in order."""

    listed: deque[Entry]

    def take(self, digest: str, tag: tuple[str, int] | None = None) -> Entry | None:
        """The entry of the request's tag, else the first untagged entry, which
        must have the request's content; a tagged entry is reserved for its tag."""
        if tag is not None:
            for entry in self.listed:
                if entry.tag == tag:
                    if entry.content != digest:
                        return None
                    self.listed.remove(entry)
                    return entry
        for entry in self.listed:
            if entry.tag is None:
                if entry.content != digest:
                    return None
                self.listed.remove(entry)
                return entry
        return None

    @property
    def unserved(self) -> int:
        return len(self.listed)


def per_execution(listed: Iterable[Entry]) -> dict[str, list[Entry]]:
    """The entries of each execution, in order."""
    found: dict[str, list[Entry]] = {}
    for entry in listed:
        if entry.execution is not None:
            found.setdefault(entry.execution, []).append(entry)
    return found


# Restore lists of open tasks (S7 7.12.5) -------------------------------------------

HANDLER_STEP = "handler"
"""The task step that names a plain handler (S5 5.7.2)."""


@dataclass(frozen=True)
class TaskList:
    """The exchanges of one open task, in order, as a checkpoint's `awere.replay-list`
    holds them, and the executions of the task whose exchanges cannot be attributed to
    it, because another task or a plain handler ran in them too."""

    task: str
    exchanges: tuple[Mapping[str, object], ...] = ()
    unattributed: tuple[str, ...] = ()

    def document(self) -> dict[str, object]:
        found: dict[str, object] = {
            "task": self.task,
            "exchanges": [dict(exchange) for exchange in self.exchanges],
        }
        if self.unattributed:
            found["unattributed"] = list(self.unattributed)
        return found


def task_lists(
    open_tasks: Sequence[str],
    carried: Mapping[str, TaskList],
    steps: Iterable[tuple[str, Sequence[str] | None]],
    exchanges: Mapping[str, Sequence[Entry]],
) -> tuple[TaskList, ...]:
    """The list of each open task, in start order: the part `carried` from the
    instance's previous checkpoint while the task was open, then the exchanges of
    each later execution it ran in (`steps`: the `task_steps` of each committed
    execution, in order). An exchange belongs to a task only if that task alone ran in
    its execution (S7 7.12.5); an execution of the task with exchanges that
    another task or a plain handler shared is `unattributed`."""
    made = []
    ordered = list(steps)
    for task in open_tasks:
        before = carried.get(task, TaskList(task))
        held = list(before.exchanges)
        unattributed = list(before.unattributed)
        for execution, ran in ordered:
            if not ran or task not in ran:
                continue
            found = exchanges.get(execution, ())
            if not found:
                continue
            if len(ran) > 1:
                unattributed.append(execution)
            else:
                held += [entry.exchange() for entry in found]
        made.append(TaskList(task, tuple(held), tuple(unattributed)))
    return tuple(made)


def list_document(lists: Sequence[TaskList]) -> dict[str, object]:
    """The `awere.replay-list` of an instance's open tasks."""
    return {
        "format": "awere.replay-list",
        "version": 1,
        "tasks": [item.document() for item in lists],
    }


def lists_of(document: Mapping[str, object]) -> dict[str, TaskList]:
    """The task lists of an `awere.replay-list`, by task id (read before)."""
    found = {}
    for item in cast(list[Mapping[str, object]], document.get("tasks", [])):
        task = str(item["task"])
        found[task] = TaskList(
            task,
            tuple(cast(list[Mapping[str, object]], item.get("exchanges", []))),
            tuple(str(e) for e in cast(list[object], item.get("unattributed", []))),
        )
    return found


def restore_sequence(
    lists: Iterable[TaskList], body: Body, ignore: Callable[[str], Ignore]
) -> list[Entry]:
    """What a restore serves, strictly in order: the exchanges of each open task in
    start order, as the host re-executes them one whole task at a time."""
    return [
        entry_of_exchange(exchange, body, ignore(str(exchange["route"])))
        for item in lists
        for exchange in item.exchanges
    ]


def overlapped(listed: Sequence[Entry]) -> int:
    """The pairs of exchanges of one list with equal content, overlapping intervals and
    different replies (S7 7.12.5, `restore_duplicates_overlapped`): workers of one
    task whose identical requests may swap replies on restore."""
    count = 0
    for i, first in enumerate(listed):
        for second in listed[i + 1 :]:
            if first.content != second.content:
                continue
            if first.interval is None or second.interval is None:
                continue
            if first.interval[1] < second.interval[0]:
                continue
            if second.interval[1] < first.interval[0]:
                continue
            if (
                first.outcome,
                first.code,
                first.response,
                first.condition_resolved,
            ) != (
                second.outcome,
                second.code,
                second.response,
                second.condition_resolved,
            ):
                count += 1
    return count
