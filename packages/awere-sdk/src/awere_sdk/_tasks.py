"""Tasks: the coroutine authoring style (docs/component-authoring/tasks.md).

A handler written `async def` is a coroutine handler, and each of its triggers (an input,
a timer, a `ctx.spawn`) starts a **task**. The task runs on a `TaskLoop` of its own
from its trigger to its return, across as many lifecycle calls as its awaits take. The
SDK delivers one item at a time (a trigger, a reply to a `ctx.call`, a timer of the
task) and runs the task's loop until nothing is ready.

The **task log** keeps, per open task, its trigger, the result of each await that
completed (a reply or a timer, with the batch time at which it came) and the digest of
each effect (emit, request, reply, evidence, end, timer set or cancel, spawn). Calls and
timers are numbered separately. A capture stores the logs in the SDK state
(`awere.sdk-state` 1, member `tasks`). A restore calls the author's `restore()`, which
may not change the state while a task is open or queued (`restore_changed_state`), and
then **re-executes** each open task against the state it returned: it calls the handler with the trigger, answers its awaits from the log, compares each effect with
the logged digest instead of sending it, and stops where the log ends. The task then
waits for the same pending calls and timers as at the capture.

The log also keeps the configurations the task ran under: the one in force at its
start and each later switch (a derive's `set_config` at a restore), with the number of
log items that came before it. Re-execution sets `self.config` to the recorded one at
each point, so the executed part runs again as it ran; the restore then switches to
the new configuration, which `restore()` already ran under. A capture keeps each distinct configuration once, by digest.

Only timers still pending at the end of an item become timers of the framework
(`~task-<task>-<number>`); a timer set and cancelled within one item stays local.
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import inspect
from collections import deque
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, cast

from awere_sdk._component import (
    BoundOut,
    BoundRequest,
    BoundTimer,
    Component,
    Context,
    Input,
    Pending,
    Requested,
    TimerEvent,
)
from awere_sdk._declarations import Declared
from awere_sdk._duration import format_duration, to_ticks
from awere_sdk._errors import AuthorError
from awere_sdk._loop import TaskLoop, TaskTimer, Violations, install_thread_check
from awere_sdk._network import Fetching, Headers, NetworkHandler, request_of, send
from awere_sdk._plan import PlannedOutput, Reaction
from awere_sdk._schemas import Schema, codec_of
from awere_sdk._state import TREE_KINDS, Encoder, Rec, decode
from awere_sdk._values import (
    Duration,
    Object,
    Value,
    canonical_value,
    seconds,
    split_objects,
)
from awere_sdk.canonical import JsonValue, canonical_bytes

if TYPE_CHECKING:
    from awere_sdk._blobs import Snapshot
    from awere_sdk._wire import host_protocol_1 as wire

HANDLER_STEP = "handler"
"""The task step that names a plain handler (S5 5.7.2)."""
TASK_PREFIX = "~task-"
"""The SDK's timers of tasks; author timer names cannot start with `~`."""


def timer_order(timer_id: str) -> tuple[int, int]:
    """The task and the number of a task's timer `~task-<task>-<number>`: timers due
    at one tick fire in this order (task, then creation), not in the string order of
    their ids (`~task-1-10` before `~task-1-2`)."""
    task, _, number = timer_id[len(TASK_PREFIX) :].partition("-")
    try:
        return int(task), int(number)
    except ValueError:
        raise AuthorError(f"the timer {timer_id!r} is not one of a task") from None


class LiveContext(Protocol):
    """The context of the call that is running, to which a live task sends effects
    (the engine's `EngineContext`)."""

    reaction: Reaction

    def queue_output(self, output: PlannedOutput, after: Duration) -> None: ...

    def end(
        self, outcome: str, reason: str = "", /, *, after: Duration = 0
    ) -> None: ...

    def evidence(self, record: Value, /) -> None: ...

    def view(self, patch: JsonValue, /, *, format: str, sync: bool = True) -> None: ...


class _Requests(Protocol):
    requests: dict[str, dict[str, Any]]


class EngineView(Protocol):
    """What the tasks use of the engine (`awere_sdk._engine.Engine`)."""

    component: Component[Any, Any]
    declared: Declared
    instance: str
    timebase: int

    @property
    def network(self) -> NetworkHandler | None: ...

    def place_credential(
        self, url: str, headers: Headers | None
    ) -> tuple[str, Headers | None]: ...

    @property
    def call_context(self) -> LiveContext | None: ...

    @property
    def state(self) -> _Requests: ...

    def bound(self, item: object, kind: type[Any], what: str) -> Any: ...

    def encode(self, schema: Schema[Any], value: object, port: str) -> object: ...

    def placed(self, item: wire.Input) -> object: ...

    def typed_input(
        self,
        *,
        port: str,
        sender: str,
        id: str,
        stamp: int,
        effective: int,
        placed: object,
        request: Pending[Any] | None,
    ) -> Input[Any]: ...

    def new_request(self, held: dict[str, Any]) -> str: ...

    def referenced(self, port: str, value: object, request_id: str) -> object: ...

    def refuse_own_reference(self, port: str, value: object, what: str) -> None: ...

    def check_receiver(self, to: object, port: str) -> None: ...

    def refuse_credentials(
        self, value: object, what: str, *, attribute: bool = False
    ) -> None: ...

    def holds_credential(self, value: object) -> bool: ...

    def state_fields(self) -> dict[str, bytes]: ...

    def plain_context(self, now: int) -> Context: ...

    def use_config(self, value: object) -> None: ...


STATE_CLASS = "<class>"
"""The key of `Engine.state_fields` that holds the class of a dataclass state (not a
valid field name, so it cannot collide with one)."""


def first_state_change(before: Mapping[str, bytes], after: Mapping[str, bytes]) -> str:
    """Where two `Engine.state_fields` differ, first by field name: the state, one of
    its fields, or its class (the fields all equal)."""
    changed = [
        k for k in sorted(set(after) | set(before)) if after.get(k) != before.get(k)
    ]
    # A changed field is named in preference to the class.
    name = next((k for k in changed if k != STATE_CLASS), STATE_CLASS)
    if name == "":
        return "the state"
    if name == STATE_CLASS:
        return "the state's class"
    return f"the state field {name!r}"


# The checks of a context's arguments, shared by `EngineContext` (`awere_sdk._engine`)
# and `TaskCtx`: what each does with them (an effect now, or one logged and replayed)
# stays with the context.


def timer_name(
    engine: EngineView, timer: BoundTimer, key: str | None, what: str
) -> str:
    """The timer id of a declared timer and its key (`name` or `name/key`)."""
    declaration = engine.bound(timer, BoundTimer, what)
    if key is None:
        return declaration.name
    if not isinstance(key, str):
        raise AuthorError(f"{what}: a timer's key is text, not {key!r}")
    return f"{declaration.name}/{key}"


def canonical_tag(tag: object) -> JsonValue:
    """Take a detached copy in the same order used by snapshots and the wire."""
    try:
        return canonical_value(tag)
    except (TypeError, ValueError) as error:
        raise AuthorError(f"a request's tag is plain data ({error})") from None


def served_reply(
    engine: EngineView, request: object, value: object
) -> tuple[str, object]:
    """The reply port of a request the component received and the encoded reply."""
    if not isinstance(request, Requested):
        raise AuthorError(
            f"ctx.reply answers a Requested (the input of a sdk.Serve handler), not"
            f" {type(request).__name__}"
        )
    port = engine.declared.reply_ports.get(request.port)
    if port is None:
        raise AuthorError(f"{request.port!r} is not a served request port")
    return port, engine.encode(engine.declared.ports[port].schema, value, port)


class Diverged(BaseException):
    """Re-execution did not reproduce the log. A `BaseException`, so that author code
    that catches `Exception` does not swallow it."""

    def __init__(self, text: str) -> None:
        super().__init__(text)
        self.text = text


def effect_digest(payload: Mapping[str, object]) -> str:
    """SHA-256 over the canonical JSON of an effect as planned, objects replaced by
    their digest, media type and size."""
    return "sha256:" + hashlib.sha256(canonical_bytes(payload)).hexdigest()


_SHOWN_MEMBERS = frozenset(
    {"port", "timer", "handler", "after", "at", "call", "reply_to", "to"}
)
"""The members of an effect that a checkpoint keeps as they are, and that a
`task_diverged` message prints: names, numbers and ticks. Any other member (a value,
a tag, a record, a reason) is kept as a digest and never printed."""
_POINTED_MEMBERS = frozenset({"value", "record"})
_MAX_POINTERS = 64


def _short_digest(value: object) -> str:
    return effect_digest({"v": value})[:23]


def _pointer(token: object) -> str:
    return "/" + str(token).replace("~", "~0").replace("/", "~1")


def effect_parts(
    payload: Mapping[str, object], secret: Callable[[object], bool] = lambda _: False
) -> dict[str, object]:
    """What a checkpoint keeps of an effect beside its digest, to name what differs
    when a re-execution diverges: the plain members as they are, and a digest for each
    other member (for a value or record, also one per top-level key or item, by
    pointer). A member whose keys `secret` finds a credential in gets no pointers: a
    pointer is printed, and its escaping would hide the credential from redaction."""
    parts: dict[str, object] = {}
    for key, member in payload.items():
        if key == "kind":
            continue
        if key in _SHOWN_MEMBERS:
            parts[key] = member
            continue
        part: dict[str, object] = {"digest": _short_digest(member)}
        if key in _POINTED_MEMBERS and isinstance(member, (Mapping, list)):
            items = (
                list(member.items())
                if isinstance(member, Mapping)
                else list(enumerate(member))
            )
            if len(items) <= _MAX_POINTERS and not any(secret(t) for t, _ in items):
                part["pointers"] = {
                    _pointer(t): _short_digest(item) for t, item in items
                }
        parts[key] = part
    return parts


def config_digest(value: object) -> str:
    """The digest of a configuration (its wire value): SHA-256 over its canonical
    JSON."""
    return "sha256:" + hashlib.sha256(canonical_bytes(value)).hexdigest()


def _effect_entry(held: Mapping[str, Any]) -> dict[str, Any]:
    """An effect of a task log of a snapshot: its kind, digest and parts."""
    if (
        not isinstance(held.get("kind"), str)
        or not isinstance(held.get("digest"), str)
        or not isinstance(held.get("parts"), Mapping)
    ):
        raise ValueError("an effect of a task log has no kind, digest or parts")
    return dict(held)


def _configs_of(task: Task) -> Iterator[str]:
    yield task.config
    for _, digest in task.switches:
        yield digest


def _check_configs(task: Task, table: Mapping[str, object], current: str) -> None:
    """The configurations of a task of a snapshot: each one of the table, the
    switches in log order and within the log, the last the one in force."""
    positions = [position for position, _ in task.switches]
    if (
        positions != sorted(set(positions))
        or any(not 0 <= position <= len(task.log) for position in positions)
        or any(digest not in table for digest in _configs_of(task))
        or task.config_at(len(task.log)) != current
    ):
        raise ValueError(f"the configurations of {task.name} do not fit its log")


def _plain(value: object, what: str) -> JsonValue:
    return split_objects(value, what)[0]


def _detached(value: object) -> object:
    """A copy of a JSON value with objects: fresh maps and lists, the same objects."""
    if isinstance(value, Mapping):
        return {key: _detached(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_detached(item) for item in value]
    return value


def _sha256(value: bytes | bytearray | Object) -> str:
    data = value.data if isinstance(value, Object) else bytes(value)
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _record_key(record: Rec) -> dict[str, object]:
    """What identifies a record of a value without its placement."""
    key: dict[str, object] = {"pointer": record.pointer, "kind": record.kind}
    if record.payload is not None:
        key["digest"] = record.payload.digest or ""
    if record.reference is not None:
        key["reference"] = str(record.reference)
    key.update({k: v for k, v in record.extra.items() if k != "tree"})
    return key


@dataclass(eq=False)
class _Call:
    future: asyncio.Future[Any]
    request: str
    port: str


@dataclass(eq=False)
class Task:
    """One open task: its record (trigger, log, effects) and, while it lives, its loop."""

    id: int
    handler: str
    started: int
    trigger: dict[str, Any]
    log: list[dict[str, Any]] = field(default_factory=list)
    effects: list[dict[str, Any]] = field(default_factory=list)
    loop: TaskLoop | None = None
    main: asyncio.Task[Any] | None = None
    calls: dict[int, _Call] = field(default_factory=dict)
    timers: dict[int, TaskTimer] = field(default_factory=dict)
    next_call: int = 0
    next_timer: int = 0
    next_fetch: int = 0
    """The last sequence number of the task's network sends and takes (S9 9.6.8)."""
    expected: list[dict[str, Any]] | None = None
    """While the task is re-executed: the logged effects."""
    dropped: bool = False
    config: str = ""
    """The digest of the configuration in force at the task's start."""
    switches: list[tuple[int, str]] = field(default_factory=list)
    """The later switches of the configuration, in log order: the number of log items
    before the switch, and the digest of the configuration from then on."""

    def config_at(self, position: int) -> str:
        """The configuration in force for log item `position` (len(log): now)."""
        found = self.config
        for at, digest in self.switches:
            if at <= position:
                found = digest
        return found

    @property
    def name(self) -> str:
        return f"task {self.id} of {self.handler}"


@dataclass(frozen=True)
class TaskView:
    """A task of the component, for tests (`Driver.tasks`).

    `trigger` summarizes what started it: `("input", port, input id, time)`,
    `("timer", name, key, time)` or `("spawned",)`. `waiting` lists what an open task
    waits for: `("call", port, request id)` and `("timer", time)`; the reply to a call
    whose await was cancelled is not waited for (it is dropped when it comes). A
    trigger of a serial component that waits for the open task to return is `queued`,
    with `id` None."""

    id: int | None
    handler: str
    trigger: tuple[object, ...]
    waiting: tuple[tuple[object, ...], ...] = ()
    queued: bool = False


class _Part:
    """A value of the task log during a capture: its plain tree and records."""

    __slots__ = ("plain", "records")

    def __init__(self, plain: object, records: list[Rec]) -> None:
        self.plain = plain
        self.records = records


def _finished(node: object) -> object:
    if isinstance(node, _Part):
        return {"records": [r.document() for r in node.records], "value": node.plain}
    if isinstance(node, dict):
        return {key: _finished(item) for key, item in node.items()}
    if isinstance(node, list):
        return [_finished(item) for item in node]
    return node


def _parts_of(entry: Mapping[str, Any]) -> Iterator[Mapping[str, Any]]:
    """The parts (`{"records", "value"}`) of a task or queue entry of a document."""
    trigger = entry.get("trigger", {})
    if trigger.get("kind") == "input":
        yield trigger["input"]["value"]
    elif trigger.get("kind") == "spawned":
        yield trigger["value"]
    for item in entry.get("log", []):
        if item.get("kind") == "reply":
            yield item["reply"]["value"]


class Tasks:
    """The tasks of one engine: the open ones, the serial queue, the id counter."""

    def __init__(self, engine: EngineView) -> None:
        self.engine = engine
        self.next = 1
        self.open: dict[int, Task] = {}
        self.queue: deque[dict[str, Any]] = deque()
        """Triggers of a serial component that wait: `{handler, arrived, trigger}`."""
        self.violations = Violations()
        self.spawned: deque[tuple[str, object]] = deque()
        self._draining = False
        self.diverged: Diverged | None = None
        self.configs: dict[str, object] = {}
        """The configurations (their wire values) by digest: the one in force and
        those that open tasks ran under."""
        self.current = ""
        """The digest of the configuration in force."""
        self.steps: dict[str, None] = {}
        """The ids of the tasks that ran in the current call, in the order they first
        ran, and `handler` when a plain handler ran (S5 5.7.2, `task_steps`)."""

    # Configurations -------------------------------------------------------------------

    def configure(self, value: object) -> None:
        """The configuration in force from now on. An open task that ran under another
        one records the switch at the end of its log."""
        value = canonical_value(value)
        digest = config_digest(value)
        self.configs.setdefault(digest, value)
        self.current = digest
        for task in self.open.values():
            position = len(task.log)
            if task.switches and task.switches[-1][0] == position:
                task.switches.pop()  # no item came under that configuration
            if task.config_at(position) != digest:
                task.switches.append((position, digest))
        used = {d for task in self.open.values() for d in _configs_of(task)}
        self.configs = {
            key: held
            for key, held in self.configs.items()
            if key in used or key == self.current
        }

    def _use_config(self, task: Task, digest: str) -> None:
        try:
            self.engine.use_config(self.configs[digest])
        except AuthorError as error:
            raise Diverged(
                f"the configuration under which {task.name} ran is unreadable by this"
                f" code: {error}"
            ) from None

    # Task steps -----------------------------------------------------------------------

    def _ran(self, task: Task) -> None:
        if task.expected is None:  # a re-executed task runs in a restore, not a call
            self.steps.setdefault(str(task.id), None)

    def handler_ran(self) -> None:
        self.steps.setdefault(HANDLER_STEP, None)

    def take_steps(self) -> tuple[str, ...]:
        """The task steps of the call that ends, and a fresh list for the next."""
        steps, self.steps = tuple(self.steps), {}
        return steps

    def open_ids(self) -> tuple[str, ...]:
        """The ids of the open tasks, in start order (`open_tasks`, S5 5.7.4)."""
        return tuple(str(task_id) for task_id in sorted(self.open))

    # Times and names ------------------------------------------------------------------

    def _seconds(self, ticks: int) -> str:
        """A time or duration in ticks, exactly, in seconds (`3/2 s`)."""
        return f"{format_duration(Fraction(ticks, self.engine.timebase))} s"

    def _describe(self, trigger: Mapping[str, Any]) -> str:
        kind = trigger["kind"]
        if kind == "input":
            held = trigger["input"]
            return (
                f"the input {held['id']} on {held['port']!r} at"
                f" {self._seconds(held['effective'])}"
            )
        if kind == "timer":
            key = trigger.get("key")
            name = trigger["timer"] + ("" if key is None else f"/{key}")
            return f"the timer {name} at {self._seconds(trigger['time'])}"
        return "ctx.spawn"

    # Effects --------------------------------------------------------------------------

    def effect(
        self, task: Task, payload: dict[str, Any], **extra: object
    ) -> dict[str, Any]:
        """Record an effect; while re-executing, compare it with the log instead."""
        index = len(task.effects)
        if task.expected is not None:
            # A live effect that holds a credential is refused when it is made, so the
            # log holds none. Report the divergence without any keys or values.
            if self.engine.holds_credential(payload):
                raise self.diverge(
                    task,
                    f"made a different effect {index}: the new effect holds a granted"
                    " credential, which an effect may not hold",
                )
        entry: dict[str, Any] = {
            "kind": payload["kind"],
            "digest": effect_digest(payload),
            "parts": effect_parts(payload, self.engine.holds_credential),
            **extra,
        }
        if task.expected is not None:
            recorded = task.expected[index] if index < len(task.expected) else None
            if (
                recorded is None
                or recorded.get("kind") != entry["kind"]
                or recorded.get("digest") != entry["digest"]
            ):
                was = "nothing" if recorded is None else self._effect_text(recorded)
                detail = (
                    ""
                    if recorded is None or recorded.get("kind") != entry["kind"]
                    else self._difference(recorded, entry)
                )
                raise self.diverge(
                    task,
                    f"made a different effect {index}: the log recorded {was}, the"
                    f" code now makes {self._effect_text(payload)}{detail}",
                )
            entry = recorded
        task.effects.append(entry)
        return entry

    def _difference(self, recorded: Mapping[str, Any], now: Mapping[str, Any]) -> str:
        """What differs between a logged effect and the one the code now makes: the
        first differing member, with the plain values of names and numbers, or the
        pointer of the differing part of a value. Digests and values are not printed."""
        before, after = recorded["parts"], now["parts"]
        for key in [*after, *(k for k in before if k not in after)]:
            old, new = before.get(key), after.get(key)
            if old == new:
                continue
            if key in _SHOWN_MEMBERS:
                if key in ("after", "at"):
                    return (
                        f" (`{key}`: recorded {self._duration(old)}, now"
                        f" {self._duration(new)})"
                    )
                return f" (`{key}`: recorded {old!r}, now {new!r})"
            if not isinstance(old, Mapping) or not isinstance(new, Mapping):
                return f" (`{key}` is present on one side only)"
            where = ""
            old_at, new_at = old.get("pointers"), new.get("pointers")
            if isinstance(old_at, Mapping) and isinstance(new_at, Mapping):
                for pointer in [*new_at, *(k for k in old_at if k not in new_at)]:
                    if old_at.get(pointer) != new_at.get(pointer):
                        where = f" at {pointer}"
                        break
            return f" (`{key}` differs{where})"
        return ""

    def _duration(self, ticks: object) -> str:
        if not isinstance(ticks, int) or ticks < 0:
            return repr(ticks)
        return self._seconds(ticks)

    @staticmethod
    def _effect_text(effect: Mapping[str, Any]) -> str:
        kind = str(effect.get("kind"))
        for member in ("port", "timer", "handler"):
            if member in effect:
                return f"{kind} {effect[member]!r}"
        return kind

    def diverge(self, task: Task, detail: str) -> Diverged:
        trigger = self._describe(task.trigger)
        error = Diverged(
            f"task_diverged: re-executing {task.name} (started by {trigger}), the"
            f" handler {detail}. Re-execution must repeat the task's effects up to its"
            " pending awaits: restore with the code that made the checkpoint, or derive"
            " from a checkpoint at which this handler has no open task (between tasks)"
        )
        if self.diverged is None:
            self.diverged = error
        return error

    # Triggers -------------------------------------------------------------------------

    def trigger(self, handler: str, trigger: dict[str, Any], now: int) -> None:
        """A trigger of a coroutine handler: start its task, or queue it (serial)."""
        serial = self.engine.declared.task_mode == "serial"
        if serial and (self.open or self.queue):
            self.queue.append({"handler": handler, "arrived": now, "trigger": trigger})
            return
        self._start(handler, trigger, now)

    def _start(self, handler: str, trigger: dict[str, Any], now: int) -> None:
        task = Task(self.next, handler, now, trigger, config=self.current)
        self.next += 1
        self.open[task.id] = task
        self._launch(task)
        self.after_item(task, now)

    def _method(
        self, name: str, trigger: Mapping[str, Any]
    ) -> Callable[..., Any] | None:
        """Resolve only a method declared for this trigger, including on restore."""
        declared = self.engine.declared
        component = self.engine.component
        if trigger["kind"] == "spawned":
            target = declared.spawn_targets.get(name)
            return None if target is None else target.__get__(component)
        if trigger["kind"] == "input":
            expected = declared.handlers.get(trigger["input"]["port"], ("", ""))[0]
        else:
            expected = declared.timers.get(trigger["timer"])
        if expected != name or not inspect.iscoroutinefunction(
            getattr(type(component), name, None)
        ):
            return None
        return getattr(component, name)

    def _argument(self, trigger: Mapping[str, Any]) -> object:
        kind = trigger["kind"]
        if kind == "input":
            held = trigger["input"]
            request = held.get("request")
            return self.engine.typed_input(
                port=held["port"],
                sender=held["sender"],
                id=held["id"],
                stamp=held["stamp"],
                effective=held["effective"],
                placed=_detached(held["value"]),
                request=None
                if request is None
                else Pending(
                    request["id"], request["port"], cast(JsonValue, request.get("tag"))
                ),
            )
        if kind == "timer":
            return TimerEvent(
                trigger["timer"],
                trigger.get("key"),
                Fraction(trigger["time"], self.engine.timebase),
            )
        return copy.deepcopy(trigger["value"])

    def _launch(self, task: Task) -> None:
        install_thread_check()
        method = self._method(task.handler, task.trigger)
        if method is None:
            raise AuthorError(f"{task.handler} is not an async def method")
        loop = TaskLoop(self.violations, self.engine.timebase, task.started, task.name)
        loop.on_cancel = lambda handle: self._timer_cancelled(task, handle)
        task.loop = loop
        self._ran(task)
        context = TaskCtx(self, task)
        argument = self._argument(task.trigger)
        with loop.feeding():
            coroutine = method(context, argument)
            if not inspect.iscoroutine(coroutine):
                raise AuthorError(f"{task.handler} did not return a coroutine")
            task.main = loop.create_task(coroutine, name=task.name)
        loop.run()

    # Delivering items -----------------------------------------------------------------

    def reply(self, held: Mapping[str, Any], item: wire.Input, now: int) -> None:
        """A reply to a call (its entry in the SDK's requests already removed). A reply
        to a call whose await was cancelled, or whose task closed, is dropped."""
        task = self.open.get(int(held.get("task", 0)))
        number = held.get("call")
        if task is None or held.get("abandoned") or number not in task.calls:
            return
        reply = {
            "id": item.id,
            "stamp": item.stamp,
            "effective": item.effective,
            "value": self.engine.placed(item),
        }
        self._resume_call(task, int(number), reply, now)

    def _resume_call(
        self, task: Task, number: int, reply: dict[str, Any], now: int
    ) -> None:
        call = task.calls.pop(number, None)
        if call is None or call.future.done():
            raise self.diverge(
                task, f"does not wait for the reply to call {number} that the log has"
            )
        declared = self.engine.declared
        reply_port = next(
            r for r, q in declared.request_ports.items() if q == call.port
        )
        schema = declared.ports[reply_port].schema
        value = codec_of(schema).from_value(_detached(reply["value"]))
        self._ran(task)
        task.log.append({"kind": "reply", "call": number, "time": now, "reply": reply})
        loop = cast(TaskLoop, task.loop)
        loop.now = now
        with loop.feeding():
            call.future.set_result(value)
        loop.run()
        self.after_item(task, now)

    def fire(self, timer_id: str, now: int) -> None:
        """A timer of a task. One that its task cancelled or closed is dropped."""
        task_id, number = timer_order(timer_id)
        task = self.open.get(task_id)
        if task is None or number not in task.timers:
            return
        self._resume_timer(task, number, now)

    def _resume_timer(self, task: Task, number: int, now: int) -> None:
        handle = task.timers.pop(number, None)
        if handle is None:
            raise self.diverge(
                task, f"does not wait for the timer {number} that the log has firing"
            )
        self._ran(task)
        task.log.append({"kind": "timer", "timer": number, "time": now})
        cast(TaskLoop, task.loop).fire(handle, now)
        self.after_item(task, now)

    def check_outside(self) -> None:
        """After a synchronous handler: it must not have woken a task."""
        problem = self.violations.take()
        if problem is not None:
            raise AuthorError(problem)

    def _check(self, task: Task) -> None:
        """Refuse what the author code that just ran did: a divergence, a violation
        (even one the code caught) or a callback that failed."""
        loop = cast(TaskLoop, task.loop)
        if self.diverged is not None:
            raise self.diverged
        problem = self.violations.take()
        if problem is not None:
            raise AuthorError(problem)
        errors = [c for c in loop.errors if c.get("exception") is not None]
        loop.errors.clear()
        if errors:
            error = errors[0]["exception"]
            raise AuthorError(
                f"{task.name}: {errors[0].get('message', 'a callback failed')}:"
                f" {type(error).__name__}: {error}"
            ) from error

    def after_item(self, task: Task, now: int) -> None:
        """What follows an item of a task: refusals, its end, its new timers, spawns,
        and the deadlock check."""
        main = cast(asyncio.Task[Any], task.main)
        self._check(task)
        if main.done():
            if task.expected is not None:
                raise self.diverge(task, "returned before the end of its log")
            self._close(task)
            self._check(task)  # the cleanup of its leftover asyncio tasks ran
            if main.cancelled():
                raise AuthorError(f"{task.name} was cancelled")
            error = main.exception()
            if error is not None:
                raise error
            self._drain(now)
            return
        self._promote(task)
        self._drain(now)
        if not task.calls and not task.timers:
            raise AuthorError(
                f"{task.name} waits for nothing that can arrive: it has no pending"
                " ctx.call and no pending timer (a task is woken only by its own"
                " awaits)"
            )

    def _promote(self, task: Task) -> None:
        """The timers still pending at the end of an item become framework timers."""
        loop = cast(TaskLoop, task.loop)
        for handle in loop.unpromoted():
            number = task.next_timer
            task.next_timer += 1
            handle.number = number
            task.timers[number] = handle
            timer_id = f"{TASK_PREFIX}{task.id}-{number}"
            self.effect(
                task,
                {"kind": "timer_set", "timer": timer_id, "at": handle.tick},
                timer=timer_id,
            )
            live = self._live(task)
            if live is not None:
                live.reaction.timers[timer_id] = handle.tick
        loop.prune()

    def _timer_cancelled(self, task: Task, handle: TaskTimer) -> None:
        number = cast(int, handle.number)
        if task.timers.pop(number, None) is None or task.dropped:
            return
        timer_id = f"{TASK_PREFIX}{task.id}-{number}"
        self.effect(task, {"kind": "timer_cancel", "timer": timer_id}, timer=timer_id)
        live = self._live(task)
        if live is not None:
            live.reaction.timers.pop(timer_id, None)
            live.reaction.cancel.append(timer_id)

    def _live(self, task: Task) -> LiveContext | None:
        """The call's context when the task runs live; None while it is re-executed."""
        if task.expected is not None:
            return None
        ctx = self.engine.call_context
        if ctx is None:
            raise AuthorError(f"{task.name} ran outside a call of the SDK")
        return ctx

    def _close(self, task: Task) -> None:
        """The handler returned: its leftover asyncio tasks are cancelled, its timers
        cancelled and the replies to its calls will be dropped."""
        loop = cast(TaskLoop, task.loop)
        leftovers = loop.live_tasks()  # in creation order, so cleanup is deterministic
        if leftovers:
            with loop.feeding():
                for child in leftovers:
                    child.cancel()
            loop.run()
            still = sorted(t.get_name() for t in loop.live_tasks())
            if still:
                raise AuthorError(
                    f"{task.name} returned, and its asyncio tasks {', '.join(still)}"
                    " ignore cancellation; await them before returning"
                )
        live = self._live(task)
        for number in sorted(task.timers):
            timer_id = f"{TASK_PREFIX}{task.id}-{number}"
            if live is not None:
                live.reaction.timers.pop(timer_id, None)
                live.reaction.cancel.append(timer_id)
        for call in task.calls.values():
            held = self.engine.state.requests.get(call.request)
            if held is not None:
                held["abandoned"] = True
        task.calls.clear()
        task.timers.clear()
        del self.open[task.id]
        loop.close()

    def _drain(self, now: int) -> None:
        """Immediate completions add work to the outer drain at the same tick."""
        if self._draining:
            return
        self._draining = True
        try:
            while True:
                if self.spawned:
                    handler, value = self.spawned.popleft()
                    self.trigger(handler, {"kind": "spawned", "value": value}, now)
                elif (
                    self.engine.declared.task_mode == "serial"
                    and not self.open
                    and self.queue
                ):
                    queued = self.queue.popleft()
                    self._start(queued["handler"], queued["trigger"], now)
                else:
                    break
        finally:
            self._draining = False

    def drop(self) -> None:
        """The instance is discarded: its open tasks are dropped, not cancelled (their
        `finally` code would have nowhere to send its effects)."""
        for task in self.open.values():
            task.dropped = True
        self.spawned.clear()

    # Re-execution ---------------------------------------------------------------------

    def reexecute(self) -> str | None:
        """Check the queue and the task mode, then rebuild every open task from its
        log, in start order; None, or the reason that refuses the snapshot."""
        if not self.open:
            return None
        baseline = self.engine.state_fields()
        for task in sorted(self.open.values(), key=lambda t: t.id):
            refused = self._reexecute(task)
            if refused is not None:
                return refused
            after = self.engine.state_fields()
            if after != baseline:
                where = first_state_change(baseline, after)
                return (
                    f"task_changed_state: re-executing {task.name} changed {where}"
                    " (its value or class, or the content of its sdk.FileState or"
                    " sdk.DirectoryState) from what restore() returned. A task's writes"
                    " to self.state and to its state files must repeat exactly when it"
                    " is re-executed: assign values that the task computed"
                    " (self.state.x = local) instead of read-modify-write"
                    " (self.state.n += 1, appending to a file) before an await, and"
                    " write a field that a handler or another task also writes after"
                    " the task's last await"
                )
        return None

    def check_snapshot(self) -> str | None:
        """Every handler of an open or queued task is an async def method, and the
        tasks fit the class's task mode."""
        cls = type(self.engine.component).__qualname__
        fix = (
            ": restore with the code that made the checkpoint, or derive from a"
            " checkpoint between tasks"
        )
        held = [
            (f"an open {task.name}", task.handler, task.trigger)
            for task in sorted(self.open.values(), key=lambda t: t.id)
        ]
        held += [
            (
                f"the queued trigger {index} ({self._describe(queued['trigger'])})",
                str(queued["handler"]),
                queued["trigger"],
            )
            for index, queued in enumerate(self.queue)
        ]
        for what, handler, trigger in held:
            if self._method(handler, trigger) is None:
                wanted = (
                    f"method {handler!r} declared with @sdk.task"
                    if trigger["kind"] == "spawned"
                    else f"async def method {handler!r} for that trigger"
                )
                return (
                    f"task_handler_missing: the snapshot has {what}, and {cls} has no"
                    f" {wanted}{fix}"
                )
        mode = self.engine.declared.task_mode
        if mode == "concurrent" and self.queue:
            return (
                f"task_mode_changed: the snapshot has {len(self.queue)} queued"
                f" triggers of a serial component, and {cls} runs its tasks"
                f" concurrently, so they would never start{fix}"
            )
        if mode == "serial" and len(self.open) > 1:
            return (
                f"task_mode_changed: the snapshot has {len(self.open)} open tasks of a"
                f" concurrent component, and {cls} runs its tasks serially (at most"
                f" one is open){fix}"
            )
        return None

    def _reexecute(self, task: Task) -> str | None:
        log, expected = task.log, task.effects
        task.log, task.effects, task.expected = [], [], expected
        task.calls, task.timers = {}, {}
        task.next_call = task.next_timer = 0
        switches = dict(task.switches)
        try:
            self._use_config(task, task.config)
            self._launch(task)
            self.after_item(task, task.started)
            for index, item in enumerate(log):
                if index in switches:
                    self._use_config(task, switches[index])
                if item["kind"] == "reply":
                    self._resume_call(
                        task, int(item["call"]), item["reply"], item["time"]
                    )
                else:
                    self._resume_timer(task, int(item["timer"]), item["time"])
            if len(task.effects) != len(expected):
                raise self.diverge(
                    task,
                    f"made {len(task.effects)} effects where the log recorded"
                    f" {len(expected)}",
                )
            waited = self._logged_calls(expected, log)
            if set(task.calls) != waited:
                raise self.diverge(
                    task,
                    f"waits for the calls {sorted(task.calls)}; the checkpoint waited for"
                    f" {sorted(waited)}",
                )
        except Diverged as error:
            return error.text
        except Exception as error:  # noqa: BLE001 - the restore is refused, not failed
            return self.diverge(task, f"raised {type(error).__name__}: {error}").text
        finally:
            task.expected = None
            self.diverged = None
            self.violations.take()
        return None

    def _logged_calls(
        self, effects: list[dict[str, Any]], log: list[dict[str, Any]]
    ) -> set[int]:
        answered = {int(item["call"]) for item in log if item["kind"] == "reply"}
        waited: set[int] = set()
        for effect in effects:
            if "call" not in effect:
                continue
            held = self.engine.state.requests.get(str(effect.get("request")))
            number = int(effect["call"])
            if (
                held is not None
                and not held.get("abandoned")
                and number not in answered
            ):
                waited.add(number)
        return waited

    # Views ----------------------------------------------------------------------------

    def views(self) -> tuple[TaskView, ...]:
        rate = self.engine.timebase
        views = []
        for task in sorted(self.open.values(), key=lambda t: t.id):
            waiting: list[tuple[object, ...]] = [
                ("call", call.port, call.request)
                for _, call in sorted(task.calls.items())
            ]
            waiting += [
                ("timer", Fraction(handle.tick, rate))
                for _, handle in sorted(task.timers.items())
            ]
            views.append(
                TaskView(
                    task.id, task.handler, self._summary(task.trigger), tuple(waiting)
                )
            )
        for queued in self.queue:
            views.append(
                TaskView(
                    None,
                    queued["handler"],
                    self._summary(queued["trigger"]),
                    queued=True,
                )
            )
        return tuple(views)

    def _summary(self, trigger: Mapping[str, Any]) -> tuple[object, ...]:
        rate = self.engine.timebase
        if trigger["kind"] == "input":
            held = trigger["input"]
            return (
                "input",
                held["port"],
                held["id"],
                Fraction(held["effective"], rate),
            )
        if trigger["kind"] == "timer":
            return (
                "timer",
                trigger["timer"],
                trigger.get("key"),
                Fraction(trigger["time"], rate),
            )
        return ("spawned",)

    # The snapshot document ------------------------------------------------------------

    def document(
        self, encoder: Encoder, keyed: list[tuple[str, Rec]]
    ) -> dict[str, Any]:
        """The member `tasks` with its values as parts; `finish` renders it after the
        capture placed the payloads."""

        def part(value: object, scope: str, role: str) -> _Part:
            self.engine.refuse_credentials(value, role)
            plain, records = encoder.encode(value, role)
            keyed.extend((scope, record) for record in records)
            return _Part(plain, records)

        def trigger(held: Mapping[str, Any], scope: str, role: str) -> dict[str, Any]:
            if held["kind"] == "input":
                described = dict(held["input"])
                described["value"] = part(described["value"], scope, role)
                return {"kind": "input", "input": described}
            if held["kind"] == "spawned":
                return {"kind": "spawned", "value": part(held["value"], scope, role)}
            return dict(held)

        opened = []
        for task in sorted(self.open.values(), key=lambda t: t.id):
            log = []
            for index, item in enumerate(task.log):
                described = dict(item)
                if item["kind"] == "reply":
                    reply = dict(item["reply"])
                    reply["value"] = part(
                        reply["value"],
                        f"t:{task.id}:log:{index}",
                        f"the reply of call {item['call']} of {task.name}",
                    )
                    described["reply"] = reply
                log.append(described)
            opened.append(
                {
                    "id": task.id,
                    "handler": task.handler,
                    "started": task.started,
                    "trigger": trigger(
                        task.trigger,
                        f"t:{task.id}:trigger",
                        f"the trigger of {task.name}",
                    ),
                    "log": log,
                    "effects": [dict(effect) for effect in task.effects],
                    "config": task.config,
                    "switches": [
                        {"log": position, "config": digest}
                        for position, digest in task.switches
                    ],
                }
            )
        queue = [
            {
                "handler": queued["handler"],
                "arrived": queued["arrived"],
                "trigger": trigger(
                    queued["trigger"], f"q:{index}", f"queued trigger {index}"
                ),
            }
            for index, queued in enumerate(self.queue)
        ]
        used = sorted({d for task in self.open.values() for d in _configs_of(task)})
        return {
            "next": self.next,
            "open": opened,
            "queue": queue,
            "configs": {digest: self.configs[digest] for digest in used},
        }

    def finish(self, document: dict[str, Any]) -> dict[str, Any]:
        result = cast(dict[str, Any], _finished(document))
        self.engine.refuse_credentials(result, "the task log")
        return result

    @staticmethod
    def parts(document: Mapping[str, Any]) -> Iterator[Mapping[str, Any]]:
        """All encoded task values, including queued triggers."""
        for entry in [*document["open"], *document["queue"]]:
            yield from _parts_of(entry)

    def load(
        self, document: Mapping[str, Any], source: Snapshot, *, config: object
    ) -> None:
        """The tasks of a snapshot, without their loops (re-execution rebuilds them);
        `config` is the snapshot's configuration, the one in force."""

        def value(held: Mapping[str, Any]) -> object:
            return decode(held["value"], held["records"], source)

        def trigger(held: Mapping[str, Any]) -> dict[str, Any]:
            kind = held["kind"]
            if kind == "input":
                described = dict(held["input"])
                described["value"] = value(described["value"])
                return {"kind": "input", "input": described}
            if kind == "spawned":
                return {"kind": "spawned", "value": value(held["value"])}
            if kind != "timer":
                raise ValueError(f"a task's trigger has the unknown kind {kind!r}")
            return dict(held)

        self.next = int(document["next"])
        self.open = {}
        self.configs = {}
        for digest, held in document["configs"].items():
            if config_digest(held) != digest:
                raise ValueError(f"the configuration {digest} has another digest")
            self.configs[digest] = canonical_value(held)
        config = canonical_value(config)
        self.current = config_digest(config)
        # A recorded configuration stays as recorded: an equal one never replaces it.
        self.configs.setdefault(self.current, config)
        for entry in document["open"]:
            log = []
            for item in entry["log"]:
                described = dict(item)
                if item["kind"] == "reply":
                    reply = dict(item["reply"])
                    reply["value"] = value(reply["value"])
                    described["reply"] = reply
                elif item["kind"] != "timer":
                    raise ValueError(
                        f"a task log item has the unknown kind {item['kind']!r}"
                    )
                log.append(described)
            task = Task(
                int(entry["id"]),
                str(entry["handler"]),
                int(entry["started"]),
                trigger(entry["trigger"]),
                log,
                [_effect_entry(effect) for effect in entry["effects"]],
                config=str(entry["config"]),
                switches=[
                    (int(held["log"]), str(held["config"]))
                    for held in entry["switches"]
                ],
            )
            _check_configs(task, self.configs, self.current)
            if task.id in self.open:
                raise ValueError("two open tasks have the same id")
            self.open[task.id] = task
        self.queue = deque(
            {
                "handler": str(entry["handler"]),
                "arrived": int(entry["arrived"]),
                "trigger": trigger(entry["trigger"]),
            }
            for entry in document["queue"]
        )


class TaskCtx:
    """The `sdk.TaskContext` of one task."""

    def __init__(self, tasks: Tasks, task: Task) -> None:
        self._tasks = tasks
        self._task = task
        self._engine = tasks.engine

    # What the task reads --------------------------------------------------------------

    @property
    def now(self) -> Fraction:
        return Fraction(cast(TaskLoop, self._task.loop).now, self._engine.timebase)

    @property
    def instance(self) -> str:
        return self._engine.instance

    @property
    def scratch(self) -> Path:
        return self._plain_context().scratch

    @property
    def workspace(self) -> Mapping[str, Path]:
        return self._plain_context().workspace

    @property
    def network_bindings(self) -> Mapping[str, str]:
        return self._plain_context().network_bindings

    def _plain_context(self) -> Context:
        return self._engine.plain_context(cast(TaskLoop, self._task.loop).now)

    def _live(self) -> LiveContext | None:
        if self._task.dropped:
            raise asyncio.CancelledError()
        if cast(TaskLoop, self._task.loop).is_closed():
            raise AuthorError(
                f"this ctx belongs to {self._task.name}, which has ended; use the ctx"
                " of the current call"
            )
        return self._tasks._live(self._task)

    def _ticks(self, duration: Duration) -> int:
        return to_ticks(seconds(duration), self._engine.timebase).ticks

    def _effect(self, payload: dict[str, Any], **extra: object) -> dict[str, Any]:
        return self._tasks.effect(self._task, payload, **extra)

    # Effects --------------------------------------------------------------------------

    def emit(
        self,
        port: BoundOut[Any],
        value: Any,
        /,
        *,
        after: Duration = 0,
        to: str | None = None,
    ) -> None:
        engine = self._engine
        declaration = engine.bound(port, BoundOut, "ctx.emit")
        encoded = engine.encode(declaration.schema, value, declaration.name)
        delay = self._ticks(after)
        live = self._live()
        what = f"the value for port {declaration.name!r}"
        payload: dict[str, Any] = {
            "kind": "emit",
            "port": declaration.name,
            "value": _plain(encoded, what),
            "after": delay,
        }
        if to is not None:
            engine.check_receiver(to, declaration.name)
            payload["to"] = to
        self._effect(payload, port=declaration.name)
        if live is not None:
            live.queue_output(
                PlannedOutput(declaration.name, encoded, receiver=to), after
            )

    def request(
        self,
        port: BoundRequest[Any, Any],
        value: Any,
        /,
        *,
        tag: JsonValue = None,
        after: Duration = 0,
    ) -> Pending[Any]:
        engine = self._engine
        declaration = engine.bound(port, BoundRequest, "ctx.request")
        tag = canonical_tag(tag)
        engine.refuse_credentials(tag, "the request tag")
        encoded = engine.encode(declaration.schema, value, declaration.name)
        payload = {
            "kind": "request",
            "port": declaration.name,
            "value": _plain(encoded, f"the value for port {declaration.name!r}"),
            "after": self._ticks(after),
            "tag": tag,
        }
        live = self._live()
        if live is None:
            request_id = str(self._effect(payload).get("request"))
        else:
            request_id = engine.new_request({"port": declaration.name, "tag": tag})
            self._effect(payload, port=declaration.name, request=request_id)
            encoded = engine.referenced(declaration.name, encoded, request_id)
            live.queue_output(
                PlannedOutput(declaration.name, encoded, request_id=request_id), after
            )
        return Pending(request_id, declaration.name, cast(JsonValue, _detached(tag)))

    async def call(
        self, port: BoundRequest[Any, Any], value: Any, /, *, after: Duration = 0
    ) -> Any:
        engine, task = self._engine, self._task
        declaration = engine.bound(port, BoundRequest, "ctx.call")
        encoded = engine.encode(declaration.schema, value, declaration.name)
        engine.refuse_own_reference(declaration.name, encoded, "ctx.call")
        number = task.next_call
        task.next_call += 1
        payload = {
            "kind": "request",
            "port": declaration.name,
            "value": _plain(encoded, f"the value for port {declaration.name!r}"),
            "after": self._ticks(after),
            "call": number,
        }
        live = self._live()
        if live is None:
            request_id = str(self._effect(payload).get("request"))
        else:
            request_id = engine.new_request(
                {"port": declaration.name, "tag": None, "task": task.id, "call": number}
            )
            self._effect(
                payload, port=declaration.name, call=number, request=request_id
            )
            encoded = engine.referenced(declaration.name, encoded, request_id)
            live.queue_output(
                PlannedOutput(declaration.name, encoded, request_id=request_id), after
            )
        future = cast(TaskLoop, task.loop).create_future()
        task.calls[number] = _Call(future, request_id, declaration.name)
        try:
            return await future
        except asyncio.CancelledError:
            if task.calls.pop(number, None) is not None and task.expected is None:
                held = engine.state.requests.get(request_id)
                if held is not None:
                    held["abandoned"] = True  # its reply is dropped when it comes
            raise

    async def sleep(self, duration: Duration, /) -> None:
        ticks = self._ticks(duration)
        if ticks == 0:
            await asyncio.sleep(0)
            return
        loop = cast(TaskLoop, self._task.loop)
        future = loop.create_future()
        handle = loop.call_at_tick(loop.now + ticks, _wake, future)
        try:
            await future
        finally:
            handle.cancel()

    def spawn(self, task: Callable[..., Any], value: Any, /) -> None:
        engine = self._engine
        name = None
        if inspect.ismethod(task) and task.__self__ is engine.component:
            for attribute, method in engine.declared.spawn_targets.items():
                if method is task.__func__:
                    name = attribute
                    break
        if name is None:
            raise AuthorError(
                "ctx.spawn starts an async def method of this component. "
                "Pass self.<method> and add @sdk.task to that method. "
                "Use a separate method for a port or timer handler."
            )
        engine.refuse_credentials(value, "the spawned value")
        plain, records = Encoder(_sha256).encode(value, "the spawned value")
        if any(record.kind in TREE_KINDS for record in records):
            raise AuthorError(
                "a spawned value holds no sdk.FileState or sdk.DirectoryState: keep the"
                " file in self.state and pass its name"
            )
        live = self._live()
        self._effect(
            {
                "kind": "spawn",
                "handler": name,
                "value": plain,
                "records": [_record_key(record) for record in records],
            },
            handler=name,
        )
        if live is not None:
            self._tasks.spawned.append((name, copy.deepcopy(value)))

    def reply(
        self, request: Requested[Any, Any], value: Any, /, *, after: Duration = 0
    ) -> None:
        port, encoded = served_reply(self._engine, request, value)
        live = self._live()
        self._effect(
            {
                "kind": "reply",
                "port": port,
                "reply_to": request.id,
                "value": _plain(encoded, f"the value for port {port!r}"),
                "after": self._ticks(after),
            },
            port=port,
        )
        if live is not None:
            live.queue_output(PlannedOutput(port, encoded, reply_to=request.id), after)

    def end(self, outcome: str, reason: str = "", /, *, after: Duration = 0) -> None:
        if not isinstance(outcome, str) or not isinstance(reason, str):
            raise AuthorError("an end's outcome and reason are text")
        live = self._live()
        self._effect(
            {
                "kind": "end",
                "outcome": outcome,
                "reason": reason,
                "after": self._ticks(after),
            }
        )
        if live is not None:
            live.end(outcome, reason, after=after)

    def set_timer(
        self,
        timer: BoundTimer,
        /,
        *,
        after: Duration | None = None,
        at: Duration | None = None,
        key: str | None = None,
    ) -> None:
        name = timer_name(self._engine, timer, key, "ctx.set_timer")
        if (after is None) == (at is None):
            raise AuthorError("a timer is set with exactly one of after and at")
        now = cast(TaskLoop, self._task.loop).now
        when = now + self._ticks(after) if after is not None else self._ticks(at or 0)
        live = self._live()
        self._effect({"kind": "timer_set", "timer": name, "at": when}, timer=name)
        if live is not None:
            live.reaction.timers[name] = when

    def cancel_timer(self, timer: BoundTimer, /, *, key: str | None = None) -> None:
        name = timer_name(self._engine, timer, key, "ctx.cancel_timer")
        live = self._live()
        self._effect({"kind": "timer_cancel", "timer": name}, timer=name)
        if live is not None:
            live.reaction.timers.pop(name, None)
            live.reaction.cancel.append(name)

    def evidence(self, record: Value, /) -> None:
        live = self._live()
        self._effect(
            {"kind": "evidence", "record": _plain(record, "the evidence record")}
        )
        if live is not None:
            live.evidence(record)

    def view(self, patch: JsonValue, /, *, format: str, sync: bool = True) -> None:
        # A view is a projection and no effect of the task: a replay of the task
        # emits none.
        live = self._live()
        if live is not None:
            live.view(patch, format=format, sync=sync)

    def insecure_credential(self, credential: Any, /) -> str:
        return self._plain_context().insecure_credential(credential)

    # Waits are awaits -----------------------------------------------------------------

    def fetch(
        self,
        method: str,
        url: str,
        /,
        *,
        headers: Headers | None = None,
        body: bytes | str | None = None,
    ) -> Fetching:
        self._live()  # in a call of the SDK, or re-executed by a restore
        url, headers = self._engine.place_credential(url, headers)
        task = self._task

        def number() -> int:
            task.next_fetch += 1
            return task.next_fetch

        tag = (str(task.id), number())
        handler = self._engine.network
        if handler is not None:
            return Fetching._from_handler(
                handler, request_of(method, url, headers, body)
            )
        return Fetching(send(method, url, headers, body, tag), tag, number)

    def _no_wait(self) -> AuthorError:
        return AuthorError(
            "a task waits with await (ctx.call, ctx.sleep, asyncio timeouts), not with"
            " ctx.wake_on_*"
        )

    def wake_on_replies(self, *pending: object) -> None:
        raise self._no_wait()

    def wake_on_timers(self) -> None:
        raise self._no_wait()

    def wake_on_any(self) -> None:
        raise self._no_wait()


def _wake(future: asyncio.Future[Any]) -> None:
    if not future.done():
        future.set_result(None)


__all__ = ["TASK_PREFIX", "TaskView", "Tasks"]
