"""The SDK engine: runs a component through the lifecycle calls of S2 2.4.

`Engine` is synchronous and in-process. The host program wraps it for the wire
(`awere_sdk._handler`); tests drive it directly. It owns the SDK's private state,
which is plain data and part of every snapshot: the requests that wait for replies,
the completion timers' steps, the wait state and the id counters.
"""

from __future__ import annotations

import dataclasses
import hashlib
import os
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path
from types import MappingProxyType
from typing import Any, cast

from awere_sdk._blobs import Roots, Snapshot, scan_directory, scan_file
from awere_sdk._capture import (
    SDK_STATE_FORMAT,
    SDK_STATE_VERSION,
    CaptureMemory,
    CaptureSession,
    NotThisSdk,
    author_fields,
    entry_value,
    read_author_value,
)
from awere_sdk._component import (
    Batch,
    BoundCredential,
    BoundOut,
    BoundRequest,
    BoundTimer,
    Component,
    Credential,
    Input,
    Out,
    Pending,
    Reply,
    Request,
    Requested,
    TimerEvent,
    _RestoreConfig,
    bound_check,
    config_handle,
    state_problem,
)
from awere_sdk._declarations import Declared, declared_of
from awere_sdk._duration import to_ticks
from awere_sdk._errors import AuthorError, Fail, Invalid, Refuse, SchemaError
from awere_sdk._lang.model import (
    ListOf,
    MapOf,
    Named,
    SetOf,
    StructDef,
    UnionDef,
    fields_of,
)
from awere_sdk._lang.validate import resolve_pointer
from awere_sdk._manifest import duration_source_of, network_of, views_of
from awere_sdk._network import (
    CredentialPlacement,
    Fetched,
    Headers,
    NetworkHandler,
    fetch,
    request_of,
)
from awere_sdk._plan import (
    Decision,
    PlannedEnd,
    PlannedOutput,
    Reaction,
    Step,
    plan,
)
from awere_sdk._protocol.constants import FEATURE_DIRECTED_DELIVERY, FEATURE_WAKE_ON
from awere_sdk._protocol.errors import FrameTooLarge
from awere_sdk._protocol.objects import (
    HostObjects,
    MemoryObjectBackend,
    listed_objects,
)
from awere_sdk._protocol.redaction import Redactor
from awere_sdk._schemas import Schema, codec_of, model_of, validate_json
from awere_sdk._state import (
    Encoder,
    Rec,
    StateFieldError,
    StateTypes,
)
from awere_sdk._tasks import (
    STATE_CLASS,
    TASK_PREFIX,
    Tasks,
    canonical_tag,
    first_state_change,
    served_reply,
    timer_name,
    timer_order,
)
from awere_sdk._values import (
    Duration,
    Object,
    Value,
    canonical_value,
    place_objects,
    seconds,
    split_objects,
)
from awere_sdk._versions import check_version
from awere_sdk._wire import host_protocol_1 as wire
from awere_sdk.canonical import JsonValue, canonical_bytes, parse_json_bytes

DYNAMIC_INSTANCES_SCHEMA = "awere.dynamic-instances"
"""The id of the built-in schema of the ports of dynamic instances (S3 3.8)."""

STEP_PREFIX = "~step-"
"""Completion timers of the SDK; author timer names cannot start with `~`."""

type EvidenceSink = Callable[[object, Sequence[str]], None]
type ViewSink = Callable[[str, bool, object], None]


@dataclass
class _State:
    """The SDK's private plain-data state."""

    next_request: int = 1
    next_step: int = 1
    requests: dict[str, dict[str, Any]] = field(default_factory=dict)
    steps: dict[str, Step] = field(default_factory=dict)
    waiting: dict[str, Any] | None = None
    """None, ``{"timers": True}`` or ``{"replies": [ids]}``."""
    config: object = None
    """The configuration the component was initialized or restored with."""
    config_schema: dict[str, str] | None = None
    """The `{"id", "version"}` of the schema of `config`, or None."""

    def document(self) -> dict[str, object]:
        """The state without the delayed steps (the engine adds them, placed)."""
        return {
            "format": SDK_STATE_FORMAT,
            "version": SDK_STATE_VERSION,
            "config": self.config,
            "config_schema": self.config_schema,
            "next_request": self.next_request,
            "next_step": self.next_step,
            "requests": {k: dict(v) for k, v in sorted(self.requests.items())},
            "waiting": self.waiting,
        }

    @classmethod
    def from_document(cls, document: object, source: Snapshot) -> _State:
        check_version(document, SDK_STATE_FORMAT, version=SDK_STATE_VERSION)
        document = cast(dict[str, Any], document)
        return cls(
            next_request=int(document["next_request"]),
            next_step=int(document["next_step"]),
            requests={k: dict(v) for k, v in document["requests"].items()},
            steps={k: _step_from(v, source) for k, v in document["steps"].items()},
            waiting=document["waiting"],
            config=canonical_value(document["config"]),
            config_schema=_schema_identity(document["config_schema"]),
        )


def _schema_identity(value: object) -> dict[str, str] | None:
    if value is None:
        return None
    if (
        not isinstance(value, dict)
        or set(value) != {"id", "version"}
        or not all(isinstance(item, str) for item in value.values())
    ):
        raise ValueError("config_schema is not {id, version}")
    return {"id": value["id"], "version": value["version"]}


def _output_value(document: Mapping[str, Any], source: Snapshot) -> object:
    objects = [
        (str(held["pointer"]), Object(source.blob(held), str(held["media_type"])))
        for held in document.get("objects", [])
    ]
    return place_objects(document["value"], objects)


def _step_from(document: Mapping[str, Any], source: Snapshot) -> Step:
    end = document["end"]
    return Step(
        at=int(document["at"]),
        outputs=tuple(
            PlannedOutput(
                o["port"],
                _output_value(o, source),
                o["request_id"],
                o["reply_to"],
                o.get("receiver"),
            )
            for o in document["outputs"]
        ),
        end=None if end is None else PlannedEnd(end[0], end[1]),
    )


def _detached(value: object) -> object:
    """`value` with fresh maps and lists: a queued value shares no container with
    the author's state (objects and scalars are immutable and stay)."""
    if isinstance(value, Mapping):
        return {key: _detached(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_detached(item) for item in value]
    return value


def _credential_in(
    value: object, credentials: Sequence[str], path: str = ""
) -> str | None:
    """The path at which `value` holds one of `credentials`, or None ("" for the top)."""
    if not credentials:
        return None
    if isinstance(value, str):
        return path if any(credential in value for credential in credentials) else None
    if isinstance(value, (bytes, bytearray)):
        data = bytes(value)
        return path if any(s.encode() in data for s in credentials) else None
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        for item in dataclasses.fields(value):
            found = _credential_in(
                getattr(value, item.name), credentials, f"{path}.{item.name}"
            )
            if found is not None:
                return found
        return None
    if isinstance(value, Mapping):
        for key, item in value.items():
            if isinstance(key, str) and _credential_in(key, credentials) is not None:
                return f"{path}[<redacted>]"
            here = f"{path}[{key!r}]"
            found = _credential_in(item, credentials, here)
            if found is not None:
                return found
        return None
    if isinstance(value, (list, tuple, set, frozenset)):
        for index, item in enumerate(value):
            found = _credential_in(item, credentials, f"{path}[{index}]")
            if found is not None:
                return found
    return None


@dataclass(frozen=True)
class Handles:
    """The only handles the SDK gives a component (S2 2.4 item 4, S9 9.4.3)."""

    scratch: Path | None = None
    workspace: Mapping[str, Path] | None = None


class EngineContext:
    """The `Context` that the engine hands to the component's methods."""

    def __init__(
        self,
        engine: Engine,
        *,
        now: int,
        handles: Handles,
        evidence: EvidenceSink | None,
        view: ViewSink | None = None,
        restore_config: _RestoreConfig | None = None,
    ) -> None:
        self._restore_config = restore_config
        self._engine = engine
        self._now = now
        self._evidence = evidence
        self._view = view
        self.reaction = Reaction()
        self._scratch = handles.scratch
        self.workspace = handles.workspace or {}
        self.ended = False
        """Set when the call ends; the context then refuses to act."""

    def _acting(self) -> None:
        if self.ended:
            raise AuthorError(
                "this ctx belongs to a call that has ended; use the ctx of the"
                " current call"
            )

    @property
    def now(self) -> Fraction:
        """The time of this call's batch."""
        return Fraction(self._now, self._engine.timebase)

    @property
    def instance(self) -> str:
        """This instance's name in the run spec; a dynamic instance's `<group>-N`."""
        return self._engine.instance

    @property
    def network_bindings(self) -> Mapping[str, str]:
        """Read-only bound names and their route keys, from the attempt's lock."""
        return self._engine.network_bindings

    @property
    def scratch(self) -> Path:
        """The attempt's working directory (the host's), which holds the data mounts."""
        return self._scratch if self._scratch is not None else Path.cwd()

    def fetch(
        self,
        method: str,
        url: str,
        /,
        *,
        headers: Headers | None = None,
        body: bytes | str | None = None,
    ) -> Fetched:
        """One blocking, untagged, marked exchange through the sandbox's proxy."""
        self._acting()
        url, headers = self._engine.place_credential(url, headers)
        if self._engine.network is not None:
            return self._engine.network(request_of(method, url, headers, body))
        return fetch(method, url, headers, body)

    # Time -----------------------------------------------------------------------

    def _ticks(self, duration: Duration) -> int:
        return to_ticks(seconds(duration), self._engine.timebase).ticks

    # Outputs ----------------------------------------------------------------------

    def queue_output(self, output: PlannedOutput, after: Duration) -> None:
        """Queue an output. Its value is checked for credentials now, before a
        deferred one can enter a snapshot, and detached from the author's
        containers, so that a later change of the state does not change it."""
        self._acting()
        self._engine.refuse_credentials(output.value, f"the output on {output.port!r}")
        if output.receiver is not None:
            self._engine.check_receiver(output.receiver, output.port)
        output = dataclasses.replace(output, value=_detached(output.value))
        split_objects(output.value, f"the value for port {output.port!r}")
        delay = self._ticks(after)
        if delay == 0:
            self.reaction.outputs.append(output)
        else:
            self.reaction.steps.append(Step(self._now + delay, (output,)))

    def emit(
        self,
        port: BoundOut[Any],
        value: Any,
        /,
        *,
        after: Duration = 0,
        to: str | None = None,
    ) -> None:
        """Send a value on an output port, `after` seconds from now (default: now),
        to every connection of the port, or with `to` only to that receiver."""
        declaration: Out[Any] = self._engine.bound(port, BoundOut, "ctx.emit")
        encoded = self._engine.encode(declaration.schema, value, declaration.name)
        self.queue_output(PlannedOutput(declaration.name, encoded, receiver=to), after)

    def request(
        self,
        port: BoundRequest[Any, Any],
        value: Any,
        /,
        *,
        tag: JsonValue = None,
        after: Duration = 0,
    ) -> Pending[Any]:
        """Send a request; the reply reaches the request's handler."""
        self._acting()
        declaration: Request[Any, Any] = self._engine.bound(
            port, BoundRequest, "ctx.request"
        )
        tag = canonical_tag(tag)
        self._engine.refuse_credentials(tag, "the request tag")
        encoded = self._engine.encode(declaration.schema, value, declaration.name)
        request_id = self._engine.new_request({"port": declaration.name, "tag": tag})
        encoded = self._engine.referenced(declaration.name, encoded, request_id)
        self.queue_output(
            PlannedOutput(declaration.name, encoded, request_id=request_id), after
        )
        return Pending(request_id, declaration.name, cast(JsonValue, _detached(tag)))

    def reply(
        self, request: Requested[Any, Any], value: Any, /, *, after: Duration = 0
    ) -> None:
        """Answer a request that the component received."""
        port, encoded = served_reply(self._engine, request, value)
        self.queue_output(PlannedOutput(port, encoded, reply_to=request.id), after)

    def end(self, outcome: str, reason: str = "", /, *, after: Duration = 0) -> None:
        """End this component (S2 2.6), `after` seconds from now."""
        self._acting()
        if not isinstance(outcome, str) or not isinstance(reason, str):
            raise AuthorError("an end's outcome and reason are text")
        self._engine.refuse_credentials(outcome, "end.outcome")
        self._engine.refuse_credentials(reason, "end.reason")
        delay = self._ticks(after)
        planned = PlannedEnd(outcome, reason)
        if delay == 0:
            self.reaction.end = planned
        else:
            self.reaction.steps.append(Step(self._now + delay, end=planned))

    # Timers -----------------------------------------------------------------------

    def set_timer(
        self,
        timer: BoundTimer,
        /,
        *,
        after: Duration | None = None,
        at: Duration | None = None,
        key: str | None = None,
    ) -> None:
        """Set the timer `after` seconds from now or at the time `at`; it replaces the
        same timer and key."""
        self._acting()
        name = timer_name(self._engine, timer, key, "ctx.set_timer")
        if (after is None) == (at is None):
            raise AuthorError("a timer is set with exactly one of after and at")
        if after is not None:
            when = self._now + self._ticks(after)
        else:
            assert at is not None
            when = self._ticks(at)
        self.reaction.timers[name] = when

    def cancel_timer(self, timer: BoundTimer, /, *, key: str | None = None) -> None:
        self._acting()
        name = timer_name(self._engine, timer, key, "ctx.cancel_timer")
        self.reaction.timers.pop(name, None)
        self.reaction.cancel.append(name)

    # Waiting ----------------------------------------------------------------------

    def _no_tasks(self) -> None:
        if self._engine.declared.coroutines:
            raise AuthorError(
                "a component with coroutine handlers (async def) does not use"
                " ctx.wake_on_*: a task waits with await ctx.call(...), and holding"
                " inputs while it waits could hold its reply as well"
            )

    def _wait(self, waiting: dict[str, Any]) -> None:
        self._acting()
        self._no_tasks()
        if FEATURE_WAKE_ON not in self._engine.features:
            raise AuthorError(
                "waiting needs the wake_on feature, which the framework did not grant"
            )
        self._engine.state.waiting = waiting

    def wake_on_replies(self, *pending: Pending[Any]) -> None:
        """Hold other inputs until a reply to any of `pending` arrives.

        The SDK asserts this at every return while the wait lasts."""
        if not pending:
            raise AuthorError("wake_on_replies needs at least one pending request")
        if not all(isinstance(p, Pending) for p in pending):
            raise AuthorError("wake_on_replies takes what ctx.request returned")
        declared = self._engine.declared
        for item in pending:
            reply_port = next(
                (r for r, q in declared.request_ports.items() if q == item.port), None
            )
            if reply_port is not None and (
                declared.ports[reply_port].schema.id == DYNAMIC_INSTANCES_SCHEMA
            ):
                raise AuthorError(
                    f"wake_on_replies cannot wait for a reply on {item.port!r}: the"
                    " framework's dynamic-instance reply carries a `reference`, not the"
                    " `reply_to` that releases a wait, so the wait could not end;"
                    " match the reply by its tag in the handler"
                )
        self._wait({"replies": sorted(p.id for p in pending)})

    def wake_on_timers(self) -> None:
        """Hold every input until the next timer batch."""
        self._wait({"timers": True})

    def wake_on_any(self) -> None:
        self._acting()
        self._no_tasks()
        self._engine.state.waiting = None

    # Evidence, credentials and data ---------------------------------------------------

    def evidence(self, record: Value, /) -> None:
        """Send an evidence record (S2 2.8); waits while the window is full.

        `Object`s may appear anywhere in the record; they are sent as objects.
        A record that holds a granted credential is refused: evidence is persisted,
        and credentials never are (S5 5.9)."""
        self._acting()
        if self._evidence is None:
            raise AuthorError("evidence is only available during advance")
        self._engine.refuse_credentials(record, "the evidence record")
        value, objects = split_objects(record, "the evidence record")
        self._evidence(value, self._engine.hold_objects(objects))

    def view(self, patch: JsonValue, /, *, format: str, sync: bool = True) -> None:
        """Emit a view (S8): see `Context.view`."""
        self._acting()
        if self._view is None:
            raise AuthorError("a view is only available during advance")
        declared = {view.format for view in views_of(type(self._engine.component))}
        if format not in declared:
            raise AuthorError(
                f"ctx.view names the format {format!r}, which the class does not declare:"
                " add sdk.View(...) to its `views`"
                + (f" (declared: {', '.join(sorted(declared))})" if declared else "")
            )
        if not isinstance(sync, bool):
            raise AuthorError("the sync of a view is True or False")
        self._engine.refuse_credentials(patch, "the view")
        value, objects = split_objects(patch, "the view")
        if objects:
            raise AuthorError(
                "a view holds no objects: put the data in the view itself, or keep"
                " the object in an output"
            )
        try:
            self._view(format, sync, value)
        except FrameTooLarge as error:
            raise AuthorError(
                f"the view does not fit one frame ({error}); a view is at most the"
                " connection's frame limit: emit a smaller patch"
            ) from None

    def insecure_credential(self, credential: BoundCredential, /) -> str:
        """The value of a granted credential need of the use `insecure_plaintext`."""
        declaration: Credential = self._engine.bound(
            credential, BoundCredential, "ctx.insecure_credential"
        )
        if declaration.use != "insecure_plaintext":
            raise AuthorError(
                f"ctx.insecure_credential reads a need of the use insecure_plaintext;"
                f" {declaration.name!r} is {declaration.use}"
            )
        try:
            return self._engine.credentials[declaration.name]
        except KeyError:
            raise AuthorError(
                Redactor(self._engine.credentials.values()).text(
                    f"no credential need {declaration.name!r} was granted"
                )
            ) from None


def _in_task_order(timers: Sequence[wire.Timer]) -> list[wire.Timer]:
    """The timers of a batch with the SDK's timers of tasks, at the positions they
    hold, in time, task and creation order (numeric: `~task-1-2` before
    `~task-1-10`), as asyncio fires timers with equal deadlines in the order they were
    set."""
    ordered = list(timers)
    slots = [i for i, timer in enumerate(ordered) if timer.id.startswith(TASK_PREFIX)]
    by_number = sorted(
        (ordered[i] for i in slots), key=lambda t: (t.at, *timer_order(t.id))
    )
    for slot, timer in zip(slots, by_number, strict=True):
        ordered[slot] = timer
    return ordered


def _config_field(config: Schema[Any], value: JsonValue, pointer: str) -> bool:
    """An omitted field can be named on any struct or active union in the config."""
    schema = model_of(config).schema
    expression = schema.resolve()
    parts = pointer.split("/")
    if parts[0]:
        return False
    for index, raw in enumerate(parts[1:], 1):
        while isinstance(expression, Named):
            expression = schema.resolve(expression.name)
        key = raw.replace("~1", "/").replace("~0", "~")
        if isinstance(expression, (ListOf, SetOf, MapOf)):
            expression = expression.of
        else:
            if isinstance(expression, StructDef):
                fields = expression.fields
            elif isinstance(expression, UnionDef) and isinstance(value, dict):
                fields = fields_of(expression, str(value[expression.by]))
            else:
                return False
            if key not in fields:
                return False
            if index == len(parts) - 1:
                return True
            expression = fields[key].type
        try:
            value = resolve_pointer(value, "/" + raw)
        except KeyError:
            return False
    return False


class Engine:
    """One component instance behind the lifecycle calls."""

    def __init__(
        self,
        component: Component[Any, Any],
        instance: str,
        *,
        features: frozenset[str] = frozenset(),
        objects: HostObjects | None = None,
        absolute_paths: bool = False,
        network: NetworkHandler | None = None,
        bundle: Path | None = None,
    ) -> None:
        self.bundle = bundle
        self.component = component
        self.declared: Declared = declared_of(type(component))
        self.measured = duration_source_of(type(component)) == "measured"
        self.instance = instance
        try:
            bindings = parse_json_bytes(
                os.environ.get("AWERE_NETWORK_BINDINGS", "{}").encode("utf-8")
            )
        except ValueError as error:
            raise AuthorError(
                f"AWERE_NETWORK_BINDINGS is not strict JSON: {error}"
            ) from None
        if not isinstance(bindings, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in bindings.items()
        ):
            raise AuthorError(
                "AWERE_NETWORK_BINDINGS must be a JSON map of names to hosts"
            )
        self.network_bindings: Mapping[str, str] = MappingProxyType(bindings)
        self._placement = CredentialPlacement(
            network_of(type(component)), self.network_bindings
        )
        self.network = network
        try:
            data_mounts = parse_json_bytes(
                os.environ.get("AWERE_DATA_MOUNTS", "{}").encode("utf-8")
            )
        except ValueError as error:
            raise AuthorError(
                f"AWERE_DATA_MOUNTS is not strict JSON: {error}"
            ) from None
        if not isinstance(data_mounts, dict) or not all(
            isinstance(k, str)
            and isinstance(v, str)
            and v.startswith("/")
            and "\0" not in v
            for k, v in data_mounts.items()
        ):
            raise AuthorError(
                "AWERE_DATA_MOUNTS must be a JSON map of names to absolute directories"
            )
        self.data_mounts: Mapping[str, str] = MappingProxyType(data_mounts)
        self.features = features
        self.objects = objects
        """Where object values live: the host's object backend (S5 5.10)."""
        self.absolute_root = Path("/")  # the Driver substitutes a private mount root
        self.absolute_paths = absolute_paths
        """Whether `sdk.FileState` and `sdk.DirectoryState` may name a path outside the
        directories that the framework gives the component. Those directories move
        from one attempt to the next, so only a host whose paths are stable (a
        container) may say so; the default host does not."""
        self.config_schema = config_handle(type(component))
        self.state = _State()
        self.timebase = 0
        self.credentials: Mapping[str, str] = {}
        self.handles = Handles()
        self.roots = Roots()
        self.capture_memory = CaptureMemory()
        """What the last capture leaves for the next (`awere_sdk._capture`)."""
        self._output_objects: set[str] = set()
        """The digests of object outputs of the current call (freed with the next)."""
        self.tasks = Tasks(self)
        """The tasks of the coroutine handlers (`async def`)."""
        self.call_context: EngineContext | None = None
        """The context of the `advance` that is running, to which tasks send effects."""

    # Values -------------------------------------------------------------------------

    def bound(self, item: object, kind: type[Any], what: str) -> Any:
        """The declaration of a bound object of this component (`self.port`)."""
        return bound_check(item, kind, self.component, what)

    def encode(self, schema: Schema[Any], value: object, port: str) -> object:
        """The JSON value of `value` for `port`, with its `Object`s, validated."""
        try:
            return codec_of(schema).to_value(value)
        except AuthorError as error:
            message = f"the value for port {port!r}: {error}"
            if type(error) is SchemaError:
                raise SchemaError(message, error.pointer) from None
            raise type(error)(message) from None

    def _config_identity(self) -> dict[str, str] | None:
        """The `{"id", "version"}` of the class's configuration schema."""
        if self.config_schema is None:
            return None
        return {"id": self.config_schema.id, "version": self.config_schema.version}

    def _config(self, value: object) -> Any:
        if self.config_schema is None:
            raise AuthorError(
                f"{type(self.component).__name__} has no configuration schema: type it"
                " Component[Config, State] with a schema class, or set config_schema"
            )
        return codec_of(self.config_schema).from_value(value)

    # Lifecycle ----------------------------------------------------------------------

    def place_credential(
        self, url: str, headers: Headers | None
    ) -> tuple[str, Headers | None]:
        return self._placement.place(url, headers, self.handles.scratch)

    def _begin(self, timebase: int, environment: wire.Environment) -> dict[str, Path]:
        if timebase < 1:
            raise AuthorError("the timebase is at least 1")
        self.timebase = timebase
        self.component._awere_data_paths = None
        self.handles = Handles(
            scratch=None if environment.scratch is None else Path(environment.scratch),
            workspace={k: Path(v) for k, v in environment.workspace.items()},
        )
        roots: dict[str, Path] = {}
        if self.handles.scratch is not None:
            roots["scratch"] = self.handles.scratch
        for name, path in sorted((self.handles.workspace or {}).items()):
            roots[f"workspace:{name}"] = path
        reserved = getattr(self.objects, "reserved", None)
        base = self.handles.scratch if self.handles.scratch is not None else Path.cwd()
        mounts = {
            data.name: (
                self.absolute_root / data.mount.lstrip("/")
                if data.mount.startswith("/")
                else base.joinpath(*data.mount.split("/"))
            )
            for data in self.declared.data.values()
            if not data.bound
        }
        bound = {
            data.name: Path(self.data_mounts[data.name])
            for data in self.declared.data.values()
            if data.bound and data.name in self.data_mounts
        }
        directories = frozenset(
            os.path.realpath(
                self.absolute_root / path.lstrip("/")
                if path.startswith("/")
                else base.joinpath(*path.split("/"))
            )
            for path in (
                *self.declared.snapshot_directories,
                *self.declared.output_directories,
            )
        )
        self.roots = Roots(
            roots,
            reserved=frozenset() if reserved is None else frozenset({reserved}),
            absolute=self.absolute_paths,
            mounts=frozenset(os.path.realpath(path) for path in mounts.values()),
            directories=directories,
            bound=frozenset(os.path.realpath(path) for path in bound.values()),
        )
        return mounts | bound

    def _validate_config(self, config: object, value: JsonValue) -> None:
        try:
            self.component.check_config(config)
        except Invalid as error:
            assert self.config_schema is not None
            try:
                current = validate_json(self.config_schema, value)
                resolve_pointer(current, error.pointer)
            except KeyError:
                if _config_field(self.config_schema, current, error.pointer):
                    raise error from None
                raise AuthorError(
                    f"sdk.Invalid pointer {error.pointer!r} names no configuration value"
                ) from None
            raise

    def initialize(self, body: wire.InitializeBody) -> list[wire.Timer]:
        data_paths = self._begin(body.timebase, body.environment)
        value = canonical_value(body.config)
        self.state = _State(config=value, config_schema=self._config_identity())
        config = self._config(value)
        try:
            self._validate_config(config, value)
        except Invalid as error:
            raise Fail(
                str(error),
                "config_check_failed",
                {"pointer": error.pointer, "message": error.message},
            ) from None
        self.component.config = config
        self.component._awere_data_paths = data_paths
        self.tasks.configure(value)
        ctx = EngineContext(self, now=body.t0, handles=self.handles, evidence=None)
        try:
            self.component.state = self.component.initialize(ctx, config)
        finally:
            ctx.ended = True
        return self._initial_timers(ctx, body.t0)

    def restore(self, body: wire.RestoreBody) -> str | None:
        """None accepts the snapshot; a text refuses it."""
        data_paths = self._begin(body.timebase, body.environment)
        entries = body.snapshot.entries
        source = Snapshot(
            dict(entries),
            self.objects or MemoryObjectBackend(),
            self.roots,
            StateTypes(type(self.component), self.bundle),
        )
        try:
            sdk_value = entry_value(entries.get("sdk"), self.objects)
            if not isinstance(sdk_value, dict):
                raise ValueError("not an SDK state")
            document = cast(dict[str, Any], sdk_value)
            author_value = read_author_value(entries, document, source, self.objects)
        except NotThisSdk:
            return "the snapshot was not made by this SDK (entries author and sdk)"
        except StateFieldError as error:
            return str(error)
        except (ValueError, KeyError, TypeError) as error:
            reason = f"the SDK state of the snapshot is unreadable: {error}"
            fix = getattr(error, "fix", None)
            return f"{reason} {fix}" if fix else reason
        try:
            self.state = _State.from_document(sdk_value, source)
            self.tasks.load(document["tasks"], source, config=self.state.config)
            if refused := self.tasks.check_snapshot():
                return refused
        except StateFieldError as error:
            return str(error)
        except (ValueError, KeyError, TypeError) as error:
            return f"the SDK state of the snapshot is unreadable: {error}"
        # A snapshot whose configuration has another schema (a rebind to another
        # kind of component) is not decoded as this class's configuration:
        # restore() receives previous=None. A snapshot with a null identity
        # is decoded with this class's schema.
        stored = self.state.config_schema
        previous = None
        same_schema = stored is None or stored == self._config_identity()
        if same_schema:
            try:
                previous = self._config(self.state.config)
            except AuthorError as error:
                return f"the configuration of the snapshot is unreadable: {error}"
        value = canonical_value(body.config)
        config = self._config(value)
        try:
            self._validate_config(config, value)
        except Invalid as error:
            return str(error)
        try:
            source.write_back()  # files and folders are back before restore() runs
        except (ValueError, KeyError, TypeError, OSError) as error:
            return f"the files of the snapshot cannot be written back: {error}"
        # restore() runs under the restore's configuration (a derive's set_config),
        # and may refuse, adjust or replace the state.
        self.component.config = config
        self.component._awere_data_paths = data_paths
        restore_config: _RestoreConfig = "foreign"
        if same_schema:
            assert self.config_schema is not None
            codec = codec_of(self.config_schema)
            restore_config = (
                "unchanged"
                if canonical_bytes(codec.to_value(config))
                == canonical_bytes(codec.to_value(previous))
                else "changed"
            )
        ctx = EngineContext(
            self,
            now=body.t,
            handles=self.handles,
            evidence=None,
            restore_config=restore_config,
        )
        # While a task is open or queued, restore() may not change the state: a
        # task's executed part read the snapshot's state, and re-executing it against
        # another one could pass every check and still continue from values that the
        # uninterrupted task never saw.
        busy = bool(self.tasks.open or self.tasks.queue)
        kept = self.state_fields(author_value) if busy else None
        try:
            self.component.state = self.component.restore(
                ctx, config, author_value, previous=previous
            )
        except Refuse as refusal:
            return str(refusal) or "the component refused the snapshot"
        finally:
            ctx.ended = True
        if kept is not None:
            refused = self._restore_changed_state(kept)
            if refused is not None:
                return refused
        # The open tasks are rebuilt from their logs against the state restore()
        # returned, so that they hold that state and not a copy of the snapshot's,
        # each under the configurations it ran with. The divergence and state checks
        # stay as guards.
        refused = self.tasks.reexecute()
        if refused is not None:
            return refused
        # Then the new configuration is in force, a switch for every open task.
        self.state.config = value
        self.state.config_schema = self._config_identity()
        self.component.config = config
        self.tasks.configure(value)
        return None

    def _restore_changed_state(self, kept: dict[str, bytes]) -> str | None:
        """The refusal of a `restore()` that changed the state (`kept`, as the
        snapshot held it) while a task is open or queued; None if it did not."""
        after = self.state_fields()
        if after == kept:
            return None
        where = first_state_change(kept, after)
        opened, queued = len(self.tasks.open), len(self.tasks.queue)
        what = " and ".join(
            f"{count} {kind}{'' if count == 1 else 's'}"
            for count, kind in ((opened, "open task"), (queued, "queued trigger"))
            if count
        )
        return (
            f"restore_changed_state: restore() changed {where} (its value or class, or"
            " the content of its sdk.FileState or sdk.DirectoryState) while the snapshot"
            f" has {what}. A task re-executes against the state as the snapshot kept"
            " it; derive from a checkpoint between tasks to change the state, or put"
            " the change in the configuration, which tasks read through self.config"
        )

    def use_config(self, value: object) -> None:
        """Set `self.config` of the component to a configuration's wire value."""
        self.component.config = self._config(value)

    def capture(self) -> dict[str, wire.SnapshotEntry]:
        """Every boundary is capturable: the state of the author and of the SDK."""
        return self._capture(self.objects, self.capture_memory)

    def _capture(
        self, objects: HostObjects | None, memory: CaptureMemory
    ) -> dict[str, wire.SnapshotEntry]:
        """A capture of the author state and the SDK state (`CaptureSession`), its
        objects in `objects`, on the baseline `memory`."""
        state = self._snapshot_state()
        fields = author_fields(state)
        if fields is None:
            self.refuse_credentials(state, "the state", attribute=True)
        else:
            for name, value in fields.items():
                self.refuse_credentials(value, f"state field {name!r}", attribute=True)
        document = self.state.document()
        self.refuse_credentials(document, "the SDK state (a request tag)")
        session = CaptureSession(
            memory,
            objects,
            roots=self.roots,
            credentials=self.credentials,
            output_objects=self._output_objects,
        )
        return session.capture(state, fields, document, self.state.steps, self.tasks)

    def snapshot_value(self) -> object:
        """What a capture keeps of the author state, as `restore()` would receive it:
        the capture's own path (the same checks and errors), then decoded again from
        its entries. Read-only: it writes no file back, and leaves the component, the
        object backend and the memory of the last capture (the baseline of the next
        capture's `unchanged` parts) as they were; the objects it needs live in a
        backend of their own for the call."""
        scratch = None if self.objects is None else MemoryObjectBackend()
        entries = self._capture(scratch, CaptureMemory())
        document = entry_value(entries.get("sdk"), scratch)
        if not isinstance(document, dict):
            raise AuthorError("the SDK state of the capture is not a document")
        source = Snapshot(
            dict(entries),
            scratch or MemoryObjectBackend(),
            self.roots,
            StateTypes(type(self.component), self.bundle),
        )
        return read_author_value(
            entries, cast(dict[str, Any], document), source, scratch
        )

    def _snapshot_state(self) -> object:
        """What the component's `snapshot()` returns (by default `self.state`),
        checked against its state type `S`."""
        component = self.component
        if not hasattr(component, "state"):
            return None  # never initialized nor restored
        value = component.snapshot()
        problem = state_problem(type(component), value)
        if problem is not None:
            overridden = type(component).snapshot is not Component.snapshot
            raise AuthorError(
                f"{type(component).__qualname__}."
                + ("snapshot() returned " if overridden else "state is ")
                + f"{problem}, the state type of Component[Config, State]; "
                + (
                    "return a value of the state type from snapshot()"
                    if overridden
                    else "return a value of the state type from initialize() and restore()"
                )
            )
        return value

    def release_objects(self, keep: Collection[str] = ()) -> frozenset[str]:
        """Free the objects of earlier calls; return the digests still held.

        A host serves the objects it referenced until its next lifecycle call
        (S5 5.10.2 item 4), and the objects of an input are needed by the call that
        delivers it only, so memory does not grow with the bytes a stream has carried.
        The binary entries of the last two captures stay (`CaptureSession`), and so
        does `keep`: the objects that the current call needs or that are in transfer.
        """
        if self.objects is None:
            return frozenset()
        kept = set(keep).union(*self.capture_memory.snapshot_objects)
        held = self.objects.digests()
        for digest in held - kept:
            self.objects.drop(digest)
        self._output_objects.clear()
        return frozenset(held & kept)

    def close(self, reason: str) -> None:
        self.tasks.drop()
        self.component.close(reason)

    def check_receiver(self, to: object, port: str) -> None:
        """The checks of `to` at the emit: the connections are the framework's to
        check, at the commit (S3 3.3 item 5). A rejected record journals the name, so
        it is held to the rule for credentials."""
        if not isinstance(to, str) or not to:
            raise AuthorError(
                f"to= on {port!r} takes a receiver: an instance name or a dynamic-instance id,"
                f" nonempty text, not {to!r}"
            )
        if FEATURE_DIRECTED_DELIVERY not in self.features:
            raise AuthorError(
                "to= needs the directed_delivery feature, which the framework did not"
                " grant: use a framework that grants directed_delivery, or emit without to="
            )
        self.refuse_credentials(to, f"the receiver on {port!r}")

    def refuse_credentials(
        self, value: object, what: str, *, attribute: bool = False
    ) -> None:
        """Refuse to persist a value that holds a granted credential (S5 5.9).

        Snapshots, evidence and outputs are persisted by the framework; a credential
        must never be. The check covers text, map keys, object bytes and media types.
        """
        found = _credential_in(value, [s for s in self.credentials.values() if s])
        if found is None:
            return
        where = what + (found and f" at {found}")
        fix = (
            "keep the credential out of the component's state (read it with "
            "ctx.insecure_credential() when needed)"
            if attribute
            else "leave the credential out of what the component returns or records"
        )
        raise AuthorError(
            Redactor(self.credentials.values()).text(
                f"{where} holds a granted credential, and credentials are never persisted: {fix}"
            )
        )

    def holds_credential(self, value: object) -> bool:
        """Whether `value` holds a granted credential (in a string, key or bytes)."""
        found = _credential_in(value, [s for s in self.credentials.values() if s])
        return found is not None

    def _initial_timers(self, ctx: EngineContext, t0: int) -> list[wire.Timer]:
        reaction = ctx.reaction
        # A cancel only removes a timer that this call set (`reaction.timers`).
        if reaction.outputs or reaction.end or reaction.steps:
            raise AuthorError(
                "initialize produces no outputs and ends nothing (S2 2.4)"
            )
        for name in reaction.timers:
            self.refuse_credentials(name, "timer name")
        return [
            wire.Timer(at=max(at, t0), id=name)
            for name, at in sorted(reaction.timers.items())
        ]

    # advance ------------------------------------------------------------------------

    def advance(
        self,
        body: wire.AdvanceBody,
        evidence: EvidenceSink | None = None,
        view: ViewSink | None = None,
    ) -> wire.AdvancedBody:
        state, rate = self.state, self.timebase
        bound = body.bound.at if isinstance(body.bound, wire.BoundTime) else None
        # The batch time (S4 4.5.3): every item of a batch is at one moment.
        if body.inputs:
            t_b = body.inputs[0].effective
        elif body.timers_due:
            t_b = max(body.t, body.timers_due[0].at)
        else:
            t_b = body.t
        own: list[TimerEvent] = []
        due_steps: list[Step] = []
        for timer in body.timers_due:
            if timer.id.startswith(STEP_PREFIX):
                due_steps.append(state.steps.pop(timer.id))
            elif not timer.id.startswith(TASK_PREFIX):
                name, slash, key = timer.id.partition("/")
                own.append(
                    TimerEvent(name, key if slash else None, Fraction(timer.at, rate))
                )
        tasks = bool(self.declared.coroutines)
        items = () if tasks else tuple(self._item(i) for i in body.inputs)
        self._update_wait(own, body.inputs)
        ctx = EngineContext(
            self, now=t_b, handles=self.handles, evidence=evidence, view=view
        )
        for step in due_steps:
            ctx.reaction.outputs.extend(step.outputs)
            ctx.reaction.end = ctx.reaction.end or step.end
        steps: tuple[str, ...] | None = None
        if tasks:
            self.tasks.take_steps()
            self.call_context = ctx
            try:
                self._dispatch(ctx, body, t_b)
            finally:
                self.call_context = None
                ctx.ended = True
            steps = self.tasks.take_steps()
        elif own or items:
            try:
                self.component.advance(
                    ctx, Batch(Fraction(t_b, rate), tuple(own), items)
                )
            finally:
                ctx.ended = True
        decision = plan(
            ctx.reaction,
            t_b=t_b,
            bound=bound,
            new_step_id=self._new_step_id,
            measured=self.measured,
        )
        state.steps.update(decision.deferred)
        return self._result(decision, steps or None)

    def _object(self, reference: wire.ObjectReference) -> Object:
        reader = None if self.objects is None else self.objects.open(reference)
        if reader is None:
            raise AuthorError(f"object {reference.digest} is not held by the host")
        try:
            return Object(reader.read(0, reference.size), reference.media_type)
        finally:
            reader.close()

    def hold_objects(self, objects: Sequence[tuple[str, Object]]) -> tuple[str, ...]:
        """Put the bytes of objects that the component sends into the host's
        backend; return their pointers, the wire `object_pointers` (S5 5.7.2, 5.10)."""
        if objects and self.objects is None:
            raise AuthorError("this host serves no objects")
        result: list[str] = []
        for at, item in objects:
            assert self.objects is not None
            reference = self.objects.add(item.data, item.media_type)
            self._output_objects.add(reference.digest)
            result.append(at)
        return tuple(result)

    def _input_port(self, name: str) -> Any:
        port = self.declared.ports.get(name)
        if port is None or port.direction != "in":
            raise AuthorError(
                f"an input arrived on {name!r}, which is not an input port"
            )
        return port

    def placed(self, item: wire.Input) -> object:
        """An input's value with its objects in place: the JSON value as committed."""
        return place_objects(
            item.value,
            [
                (at, self._object(ref))
                for at, ref in listed_objects(item.value, item.object_pointers)
            ],
        )

    def answered(self, item: wire.Input) -> str | None:
        """The id of the open request that a reply answers.

        A reply names its request (`reply_to`), except the framework's reply on a
        dynamic-instance reply port (S3 3.8): it repeats the `reference` of the request
        which the SDK set to the request id. A `reference`
        that names an open request of the port's request port answers it, whatever
        the order of sending, delaying, capture and restore. Any other reply (no
        `reference`, or one that names no open request: a plain `sdk.Out` request, an
        author's own reference) answers nothing."""
        if item.reply_to is not None:
            return item.reply_to
        port = self.declared.ports.get(item.port)
        request_port = self.declared.request_ports.get(item.port)
        if (
            port is None
            or request_port is None
            or port.schema.id != DYNAMIC_INSTANCES_SCHEMA
        ):
            return None
        reference = (
            item.value.get("reference") if isinstance(item.value, dict) else None
        )
        if not isinstance(reference, str):
            return None
        held = self.state.requests.get(reference)
        return (
            reference if held is not None and held.get("port") == request_port else None
        )

    def refuse_own_reference(self, port: str, value: object, what: str) -> None:
        """Refuse `what` (a call that waits for the reply) when the author set the
        `reference` of a dynamic-instance request: the call owns it, since the reply is
        matched to the call by the request id that the SDK puts there. `ctx.request`
        keeps an author's reference, and its reply reaches the handler without a
        `Pending`."""
        if (
            self.declared.ports[port].schema.id == DYNAMIC_INSTANCES_SCHEMA
            and isinstance(value, dict)
            and "reference" in value
        ):
            raise AuthorError(
                f"{what} on {port!r} sets its own reference, which the call owns: the"
                " framework's reply repeats it, and the call is answered by it; leave"
                " `reference` unset, or use ctx.request and match the reply yourself"
            )

    def referenced(self, port: str, value: object, request_id: str) -> object:
        """The value of a request as it is sent: on a dynamic-instance request port of
        `awere.dynamic-instances`, with the request
        id as `reference` unless the author set one, so that the framework's reply names the request."""
        schema = self.declared.ports[port].schema
        if schema.id != DYNAMIC_INSTANCES_SCHEMA or not isinstance(value, dict):
            return value
        if "reference" in value:
            return value
        return {**value, "reference": request_id}

    def _pending_of(self, item: wire.Input) -> Pending[Any]:
        """The request that a reply answers, taken from the open requests."""
        request_port = self.declared.request_ports.get(item.port, "")
        answered = self.answered(item)
        known = None if answered is None else self.state.requests.pop(answered, None)
        return Pending(
            answered or "",
            request_port if known is None else str(known["port"]),
            None if known is None else known["tag"],
        )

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
    ) -> Input[Any]:
        """What a handler receives for an input: an `Input`, `Reply` or `Requested`."""
        declaration = self._input_port(port)
        common: dict[str, Any] = {
            "value": codec_of(declaration.schema).from_value(placed),
            "port": port,
            "sender": sender,
            "id": id,
            "stamp": Fraction(stamp, self.timebase),
            "effective": Fraction(effective, self.timebase),
        }
        if declaration.role == "reply":
            return Reply(**common, request=request or Pending("", port))
        if declaration.role == "request":
            return Requested(**common)
        return Input(**common)

    def _item(self, item: wire.Input) -> Input[Any]:
        port = self._input_port(item.port)
        placed = self.placed(item)
        pending = self._pending_of(item) if port.role == "reply" else None
        return self.typed_input(
            port=item.port,
            sender=item.sender,
            id=item.id,
            stamp=item.stamp,
            effective=item.effective,
            placed=placed,
            request=pending,
        )

    def plain_context(self, now: int) -> EngineContext:
        """A context for the directories and credentials a task reads."""
        return EngineContext(self, now=now, handles=self.handles, evidence=None)

    def new_request(self, held: dict[str, Any]) -> str:
        """A new request id, entered in the open requests with `held`."""
        request_id = f"{self.instance}-rq{self.state.next_request}"
        self.state.next_request += 1
        self.state.requests[request_id] = held
        return request_id

    def _dispatch(self, ctx: EngineContext, body: wire.AdvanceBody, t_b: int) -> None:
        """The dispatcher of a component with coroutine handlers: each item in batch
        order (timers, then inputs). A synchronous handler is called; a coroutine
        handler's trigger starts its task or is queued; a reply to a call or a timer of
        a task resumes that task. After each item the task's loop runs until nothing is
        ready."""
        declared, tasks = self.declared, self.tasks
        for timer in _in_task_order(body.timers_due):
            if timer.id.startswith(STEP_PREFIX):
                continue
            if timer.id.startswith(TASK_PREFIX):
                tasks.fire(timer.id, t_b)
                continue
            name, slash, key = timer.id.partition("/")
            method = declared.timers.get(name)
            if not method:
                raise AuthorError(f"no handler for timer {name!r}")
            if method in declared.coroutines:
                trigger: dict[str, Any] = {
                    "kind": "timer",
                    "timer": name,
                    "time": timer.at,
                }
                if slash:
                    trigger["key"] = key
                tasks.trigger(method, trigger, t_b)
                continue
            tasks.handler_ran()
            getattr(self.component, method)(
                ctx,
                TimerEvent(
                    name, key if slash else None, Fraction(timer.at, self.timebase)
                ),
            )
            tasks.check_outside()
        for raw in body.inputs:
            port = self._input_port(raw.port)
            answered = self.answered(raw) if port.role == "reply" else None
            if answered is not None:
                held = self.state.requests.get(answered)
                if held is not None and ("task" in held or held.get("abandoned")):
                    del self.state.requests[answered]
                    tasks.reply(held, raw, t_b)
                    continue
            found = declared.handlers.get(raw.port)
            if found is None or not found[0]:
                raise AuthorError(f"no handler for input port {raw.port!r}")
            method = found[0]
            if method not in declared.coroutines:
                tasks.handler_ran()
                getattr(self.component, method)(ctx, self._item(raw))
                tasks.check_outside()
                continue
            described: dict[str, Any] = {
                "port": raw.port,
                "sender": raw.sender,
                "id": raw.id,
                "stamp": raw.stamp,
                "effective": raw.effective,
                "value": self.placed(raw),
            }
            if port.role == "reply":
                pending = self._pending_of(raw)
                request: dict[str, Any] = {"id": pending.id, "port": pending.port}
                if pending.tag is not None:
                    request["tag"] = pending.tag
                described["request"] = request
            tasks.trigger(method, {"kind": "input", "input": described}, t_b)

    def state_fields(self, *given: object) -> dict[str, bytes]:
        """The author state (or the one value `given`) encoded field by field (`""`
        for a state that is not a dataclass), the class of a dataclass root and the
        content of its state files, to check that `restore()` and re-execution leave
        it unchanged."""
        if given:
            (value,) = given
        elif hasattr(self.component, "state"):
            value = self.component.state
        else:
            return {}
        found: dict[str, bytes] = {}
        if dataclasses.is_dataclass(value) and not isinstance(value, type):
            parts = {f.name: getattr(value, f.name) for f in dataclasses.fields(value)}
            # The root's class too, as the snapshot records it: a same-field subclass
            # is another state.
            found[STATE_CLASS] = canonical_bytes(
                f"{type(value).__module__}:{type(value).__qualname__}"
            )
        else:
            parts = {"": value}

        def digest_of(item: bytes | bytearray | Object) -> str:
            data = item.data if isinstance(item, Object) else bytes(item)
            return "sha256:" + hashlib.sha256(data).hexdigest()

        encoder = Encoder(digest_of)
        for name, item in parts.items():
            plain, records = encoder.encode(item, f"state field {name!r}")
            found[name] = canonical_bytes(
                [
                    plain,
                    [
                        [
                            r.pointer,
                            r.kind,
                            None if r.payload is None else r.payload.digest,
                            None if r.reference is None else str(r.reference),
                            r.extra,
                            self._content(r),
                        ]
                        for r in records
                    ],
                ]
            )
        return found

    def _content(self, record: Rec) -> JsonValue:
        """What an `sdk.FileState` or `sdk.DirectoryState` holds, as `state_fields`
        compares it: the file's digest and exec bit, or the tree with the digests of
        its files; None for the other records."""
        if record.reference is None or record.kind not in ("file", "directory"):
            return None
        try:
            if record.kind == "file":
                payload = scan_file(record.reference, "FileState")
                return [payload.digest, payload.executable]
            items = scan_directory(record.reference, self.roots.reserved)
        except AuthorError as error:
            return ["unreadable", str(error)]
        return [
            [
                item.below,
                item.kind,
                item.target,
                item.mode,
                None if item.payload is None else item.payload.digest,
                None if item.payload is None else item.payload.executable,
            ]
            for item in items
        ]

    def _update_wait(self, own: list[TimerEvent], inputs: Sequence[wire.Input]) -> None:
        waiting = self.state.waiting
        if waiting is None:
            return
        if "timers" in waiting:
            if own:
                self.state.waiting = None
        elif any(i.reply_to in waiting["replies"] for i in inputs):
            self.state.waiting = None

    def _new_step_id(self) -> str:
        step_id = f"{STEP_PREFIX}{self.state.next_step:08d}"
        self.state.next_step += 1
        return step_id

    def _result(
        self, decision: Decision, task_steps: tuple[str, ...] | None = None
    ) -> wire.AdvancedBody:
        """The `advanced` body; `task_steps` for a component with coroutine handlers
        (S5 5.7.4)."""
        if decision.end is not None:
            self.refuse_credentials(decision.end.outcome, "end.outcome")
            self.refuse_credentials(decision.end.reason, "end.reason")
        for name in (*decision.timers, *decision.cancel):
            self.refuse_credentials(name, "timer name")
        waiting = None if decision.end is not None else self.state.waiting
        wake_on: wire.WakeOn | None = None
        if waiting is not None:
            wake_on = (
                wire.WakeOnTimers()
                if "timers" in waiting
                else wire.WakeOnReplies(ids=frozenset(waiting["replies"]))
            )
        if decision.end is not None:
            self.state.waiting = None
        outputs: list[wire.Output] = []
        for out in decision.outputs:
            self._check_port(out)
            self.refuse_credentials(out.value, f"the output on {out.port!r}")
            value, objects = split_objects(out.value, f"the output on {out.port!r}")
            outputs.append(
                wire.Output(
                    object_pointers=self.hold_objects(objects),
                    port=out.port,
                    receiver=out.receiver,
                    reply_to=out.reply_to,
                    request_id=out.request_id,
                    value=value,
                )
            )
        return wire.AdvancedBody(
            # A measured component reports no time at all (S4 4.4.2, S5 5.7.2).
            t_end=None if self.measured else decision.t_end,
            outputs=tuple(outputs),
            timers=wire.TimerChanges(
                set=tuple(
                    wire.Timer(at=at, id=name)
                    for name, at in sorted(decision.timers.items())
                ),
                cancel=tuple(sorted(set(decision.cancel) - set(decision.timers))),
            ),
            wake_on=wake_on,
            end=None
            if decision.end is None
            else wire.End(outcome=decision.end.outcome, reason=decision.end.reason),
            task_steps=task_steps,
        )

    def _check_port(self, out: PlannedOutput) -> None:
        port = self.declared.ports.get(out.port)
        if port is None or port.direction != "out":
            raise AuthorError(f"{out.port!r} is not an output port of the component")
        if out.request_id is not None and port.role != "request":
            raise AuthorError(f"{out.port!r} is not a request port")
        if out.reply_to is not None and port.role != "reply":
            raise AuthorError(f"{out.port!r} is not a reply port")
        if port.role == "reply" and out.reply_to is None:
            raise AuthorError(f"use ctx.reply for the reply port {out.port!r}")
        if port.role == "request" and out.request_id is None:
            raise AuthorError(f"use ctx.request for the request port {out.port!r}")
