"""The author-facing side of the Python SDK (spec S2 2.13): what handlers
receive, the context, the declarations on a component class and the component base.

A component is a class whose state is one typed value, `self.state`. Its ports, timers,
credentials and data mounts are declarations on the class (the declaration types
below), and its handlers are methods registered on them:

    class Counter(sdk.Component[CounterConfig, CounterState]):
        count = sdk.Out(Count)
        tick = sdk.Timer()

        def initialize(self, ctx, config):
            ctx.set_timer(self.tick, after="1/2")
            return CounterState()

        @tick.handler
        def on_tick(self, ctx, event):
            self.state.n += 1
            ctx.emit(self.count, Count(n=self.state.n), after="1/10")
            ctx.set_timer(self.tick, after=1)

Snapshots capture `self.state` (or what `snapshot()` computes from it) and the SDK's
own state; other attributes are transient and rebuilt by `initialize` or `restore`. The author thinks in seconds (an
integer, a `Fraction`, `"n/d"` text, or a float read as its decimal text). Positions,
microsteps, floors and bounds do not appear: the SDK keeps the rules of S2 2.5 and
S4 4.5 (`awere_sdk._plan`).

`Component.__init_subclass__` reads and checks a class's declarations when the class
is created (`declare`, at the end of this module). The checks that need neither the
declaration types nor `Component`, and `Declared`, what the declarations come to for
the manifest, the engine and the test driver, are in `awere_sdk._declarations`.
"""

from __future__ import annotations

import re
import typing
from collections.abc import Awaitable, Callable, Coroutine, Mapping
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path
from typing import Any, ClassVar, Literal, Protocol, TypeGuard, overload

from awere_sdk._declarations import (
    DECLARED,
    PORT_NAME,
    Declared,
    PortDecl,
    add_handler,
    check_handlers,
    check_mounts,
    check_reserved,
    check_tasks,
    claim,
    declarations_of,
    declared_of,
    mount_problem,
    port_schema,
    read_data,
    read_directories,
    read_timer,
)
from awere_sdk._errors import AuthorError, DeclarationError, Refuse
from awere_sdk._network import Fetched, Fetching, Headers, Need
from awere_sdk._schemas import Schema, has_objects, json_form, model_of, root_of
from awere_sdk._values import Duration, Value
from awere_sdk.canonical import JsonValue

_RestoreConfig = Literal["foreign", "changed", "unchanged"]
_DATA_PATH_AVAILABLE = "use self.<name>.path from initialize() or restore() onward"


# What handlers receive ----------------------------------------------------------------


@dataclass(frozen=True)
class Pending[R]:
    """The handle of a request sent by the component.

    It can be saved in state. The reply names it, including the local tag.
    """

    id: str
    port: str
    tag: JsonValue = None


@dataclass(frozen=True)
class Input[T]:
    """An input decoded through the receiving port's schema.

    Attributes:
        stamp: Message timestamp in logical seconds.
        effective: Delivery time in logical seconds, which can be later
            than the timestamp if the input was held.
    """

    value: T
    port: str
    sender: str
    id: str
    stamp: Fraction
    effective: Fraction
    """When it took effect."""


@dataclass(frozen=True)
class Reply[R](Input[R]):
    """A reply to a request of the component: `request` is the one it answers."""

    request: Pending[R]


@dataclass(frozen=True)
class Requested[Q, R](Input[Q]):
    """A request to the component, to answer with `ctx.reply(request, value)`."""

    def _answer(self, value: R, /) -> None:
        """For type checkers: a reply value is an `R`."""


@dataclass(frozen=True)
class TimerEvent:
    """A timer of the component that is due: its name, its key and its time."""

    timer: str
    key: str | None
    time: Fraction


@dataclass(frozen=True)
class Batch:
    """The timers and inputs delivered at one logical time.

    Attributes:
        time: Batch time in logical seconds.
        timers: Timers to dispatch before the inputs.
        inputs: Inputs in delivery order.
    """

    time: Fraction
    timers: tuple[TimerEvent, ...]
    inputs: tuple[Input[Any], ...]


class Context(Protocol):
    """The operations available to a component during a call.

    Times are logical seconds. Use bound declarations of this component (`self.port`).
    Initialization can set timers. Advance publishes outputs, timer changes, waits,
    evidence, views and end decisions. Restore resumes the checkpoint's timers.
    It publishes no new reaction, including timer changes. Use restore to rebuild
    state from the configuration, files and other handles.
    """

    @property
    def now(self) -> Fraction:
        """The time of this call's batch."""
        ...

    @property
    def instance(self) -> str:
        """The instance name fixed by the lock.

        This is the instance's name in the run spec or `<group>-N` for a dynamic
        instance. Restore and derive preserve it.
        """
        ...

    @property
    def scratch(self) -> Path:
        """The attempt's working directory, which holds the data mounts."""
        ...

    @property
    def workspace(self) -> Mapping[str, Path]:
        """The workspace directories granted to the component, by name."""
        ...

    @property
    def network_bindings(self) -> Mapping[str, str]:
        """Read-only bound names and their route keys, from the attempt's lock.

        An unbound optional name is absent. A derive sees its new bindings.
        This is the JSON map in AWERE_NETWORK_BINDINGS, also available without the SDK.
        """
        ...

    def emit[T](
        self,
        port: BoundOut[T],
        value: T,
        /,
        *,
        after: Duration = 0,
        to: str | None = None,
    ) -> None:
        """Send a value on an output port.

        Args:
            port: Output port bound to this component, such as `self.moves`.
            value: Message that conforms to the output port's schema.
            after: Nonnegative delay in logical seconds, measured from this call.
            to: Receiver instance name or dynamic-instance ID. By default, fan out
                to all connections. A receiver without a connection fails the call
                at commit. An inactive dynamic instance does not receive the output.

        Raises:
            SchemaError: If the value does not conform to the port schema.
            AuthorError: If the port, delay or receiver is invalid, directed
                delivery is unavailable, or the output holds a granted credential.

        Examples:
            ```python
            ctx.emit(self.moves, move, after="1/2", to="world")
            ```
        """
        ...

    def request[Q, R](
        self,
        port: BoundRequest[Q, R],
        value: Q,
        /,
        *,
        tag: JsonValue = None,
        after: Duration = 0,
    ) -> Pending[R]:
        """Send a request whose reply reaches the request port's handler.

        Args:
            port: Request port bound to this component.
            value: Request payload that conforms to the request port's schema.
            tag: Local JSON value returned with the reply's request handle.
            after: Nonnegative delay in logical seconds, measured from this call.

        Returns:
            The request handle, which can be saved in state and matched to `Reply.request`.

        Raises:
            SchemaError: If the value does not conform to the port schema.
            AuthorError: If the port, delay or tag is invalid, or the output holds
                a granted credential.

        Examples:
            ```python
            self.state.pending = ctx.request(self.lookup, query, tag={"row": 3})
            ```
        """
        ...

    def reply[R](
        self, request: Requested[Any, R], value: R, /, *, after: Duration = 0
    ) -> None:
        """Answer a request that the component received.

        Args:
            request: The incoming request from a served-port handler.
            value: Reply payload that conforms to the served port's reply schema.
            after: Nonnegative delay in logical seconds, measured from this call.

        Raises:
            SchemaError: If the value does not conform to the reply schema.
            AuthorError: If the request or delay is invalid, or the reply holds
                a granted credential.
        """
        ...

    def end(self, outcome: str, reason: str = "", /, *, after: Duration = 0) -> None:
        """Schedule this component's end.

        Args:
            outcome: Component-defined outcome recorded by the run.
            reason: Explanation recorded with the outcome.
            after: Nonnegative delay in logical seconds, measured from this call.

        Raises:
            AuthorError: If the outcome, reason or delay is invalid, or either
                text holds a granted credential.
        """
        ...

    def set_timer(
        self,
        timer: BoundTimer,
        /,
        *,
        after: Duration | None = None,
        at: Duration | None = None,
        key: str | None = None,
    ) -> None:
        """Schedule a timer or replace an earlier setting for the same name and key.

        Args:
            timer: Timer bound to this component, such as `self.tick`.
            after: Nonnegative delay from now in logical seconds. Supply either
                this argument or `at`.
            at: Absolute time in logical seconds.
            key: Optional instance key. Omit it to schedule the unkeyed timer.

        Raises:
            AuthorError: If the timer, key or time is invalid, or both or neither
                time arguments are supplied.

        Examples:
            ```python
            ctx.set_timer(self.tick, after="1/10", key="poll")
            ```
        """
        ...

    def cancel_timer(self, timer: BoundTimer, /, *, key: str | None = None) -> None:
        """Cancel a pending timer.

        Args:
            timer: Timer bound to this component.
            key: Instance key used when setting the timer. Omit it for the unkeyed timer.

        Raises:
            AuthorError: If the timer or key is invalid.
        """
        ...

    def wake_on_replies(self, *pending: Pending[Any]) -> None:
        """Hold other inputs until a reply to one of the given requests arrives.

        The SDK asserts the wait at every return until it ends.

        Args:
            *pending: One or more handles returned by `Context.request`.

        Raises:
            AuthorError: If no handles are supplied, a handle is invalid, a
                dynamic-instance reply is requested, or this wait is unavailable.
        """
        ...

    def wake_on_timers(self) -> None:
        """Hold every input until the next timer batch.

        The wait ends when one of the component's own timers fires. The framework
        also releases held inputs into a batch that only the SDK's completion
        timers (the steps behind `after=` outputs) make due, and the handlers then
        receive those inputs while the wait is still set; a component must not
        assume that its inputs are held until its own timer fires.

        Raises:
            AuthorError: If the framework has not enabled this wait or the
                component uses coroutine handlers.
        """
        ...

    def wake_on_any(self) -> None:
        """End a wait set by `wake_on_replies` or `wake_on_timers`.

        Raises:
            AuthorError: If the component uses coroutine handlers.
        """
        ...

    def evidence(self, record: Value, /) -> None:
        """Record evidence during an advance.

        This call waits when the evidence window is full.

        Args:
            record: JSON data with `Object` values permitted at any position.

        Raises:
            AuthorError: If called outside advance or the record holds a granted
                credential or an unsupported value.
        """
        ...

    def view(self, patch: JsonValue, /, *, format: str, sync: bool = True) -> None:
        """Emit a view for display and live progress.

        The framework keeps views when the call commits.

        Args:
            patch: JSON data for the view, without `Object` values.
            format: A format name declared in the component class's `views`.
            sync: Whether a reader can start with this view. Use `False` for a patch
                that depends on earlier views.

        Raises:
            AuthorError: If called outside advance, the format or contents are
                invalid, the view holds a granted credential, or it exceeds the
                connection's frame limit.
        """
        ...

    def insecure_credential(self, credential: BoundCredential, /) -> str:
        """Read a granted plaintext credential.

        Args:
            credential: Bound credential need declared with `use="insecure_plaintext"`.

        Returns:
            The plaintext grant.

        Raises:
            AuthorError: If the need is unbound, has another use or has no grant.
        """
        ...

    def fetch(
        self,
        method: str,
        url: str,
        /,
        *,
        headers: Headers | None = None,
        body: bytes | str | None = None,
    ) -> Fetched:
        """Perform one blocking HTTP exchange through the sandbox's proxy.

        The marked request is untagged and sent in absolute form. Charges follow
        the rules for other clients in S4. Replay lists match untagged requests by
        content and occurrence (S7 7.12.5).

        Args:
            method: One of GET, HEAD, POST, PUT, PATCH, DELETE or OPTIONS.
            url: Absolute HTTP or HTTPS URL.
            headers: Mapping or ordered pairs. The SDK reserves the `awere-mark`
                and `awere-task` headers.
            body: Request bytes or text encoded as UTF-8.

        Returns:
            The HTTP response, including ordinary HTTP error statuses.

        Raises:
            AuthorError: If the method, URL, reserved headers or body are invalid.
            NetworkError: If the mediator reports an AWERE condition, including a
                request made outside a batch execution.
        """
        ...


def task[F: Callable[..., object]](method: F, /) -> F:
    """Declare an asynchronous component method that `ctx.spawn` may start.

    Write `@sdk.task` above an `async def` instance method with three
    parameters, such as `(self, ctx, carry)`. The SDK passes the task
    context and the value supplied to `ctx.spawn`. A port or timer handler
    cannot also be a spawn target.

    Args:
        method: The component method to declare.

    Returns:
        The same method with its signature unchanged.
    """
    setattr(method, "__awere_task__", True)
    return method


class TaskContext(Protocol):
    """What a task may do: the context of a coroutine handler (`async def`).

    It has every member of `Context` except the waits (`wake_on_replies`,
    `wake_on_timers`, `wake_on_any`), which a task expresses with `await`, and adds
    `call`, `sleep` and `spawn`. Its `fetch` returns an awaitable instead of blocking.
    Each effect (emit, request, reply, evidence, end, timer set or cancel, spawn) is
    recorded in the task log by its digest, and a restore
    re-executes the open task and compares its effects instead of sending them again
    (docs/component-authoring/tasks.md)."""

    @property
    def now(self) -> Fraction:
        """The batch time of the segment that is running.

        It is the time of the trigger, or of the await that resumed the task."""
        ...

    @property
    def instance(self) -> str:
        """This instance's name in the run spec (`<group>-N` for a dynamic instance)."""
        ...

    @property
    def scratch(self) -> Path:
        """The attempt's working directory, which holds the data mounts."""
        ...

    @property
    def workspace(self) -> Mapping[str, Path]:
        """The workspace directories granted to the component, by name."""
        ...

    @property
    def network_bindings(self) -> Mapping[str, str]:
        """Read-only bound names and their route keys, from the attempt's lock."""
        ...

    async def call[Q, R](
        self, port: BoundRequest[Q, R], value: Q, /, *, after: Duration = 0
    ) -> R:
        """Send a request and wait for its reply in this task.

        Args:
            port: Request port bound to this component.
            value: Request payload that conforms to the request port's schema.
            after: Nonnegative delay in logical seconds, measured from this call.

        Returns:
            The decoded reply value.

        Raises:
            SchemaError: If the value does not conform to the port schema.
            AuthorError: If the port or delay is invalid or the request cannot
                be correlated to a reply by the SDK.
        """
        ...

    async def sleep(self, duration: Duration, /) -> None:
        """Suspend the task for a duration of logical time.

        Args:
            duration: Nonnegative duration in logical seconds. Zero yields
                one turn of the task loop.

        Raises:
            AuthorError: If the duration is invalid.
        """
        ...

    def spawn[V](
        self, task: Callable[[TaskContext, V], Awaitable[None]], value: V, /
    ) -> None:
        """Start a new task on this component.

        To continue as a new task, call `spawn` and then return. The old task
        closes and its log is dropped.

        Args:
            task: Bound method of this instance declared with `@sdk.task`.
            value: Trigger in the state format, without file or directory references.

        Raises:
            AuthorError: If the method or value is invalid or the value holds a
                granted credential.
        """
        ...

    def emit[T](
        self,
        port: BoundOut[T],
        value: T,
        /,
        *,
        after: Duration = 0,
        to: str | None = None,
    ) -> None:
        """Send a value on an output port.

        Args:
            port: Output port bound to this component, such as `self.moves`.
            value: Message that conforms to the output port's schema.
            after: Nonnegative delay in logical seconds, measured from this call.
            to: Receiver instance name or dynamic-instance ID. By default, fan out
                to all connections. A receiver without a connection fails the call
                at commit. An inactive dynamic instance does not receive the output.

        Raises:
            SchemaError: If the value does not conform to the port schema.
            AuthorError: If the port, delay or receiver is invalid, directed
                delivery is unavailable, or the output holds a granted credential.
        """
        ...

    def request[Q, R](
        self,
        port: BoundRequest[Q, R],
        value: Q,
        /,
        *,
        tag: JsonValue = None,
        after: Duration = 0,
    ) -> Pending[R]:
        """Send a request whose reply reaches the request port's handler.

        Use `call` to wait for the reply in this task.

        Args:
            port: Request port bound to this component.
            value: Request payload that conforms to the request port's schema.
            tag: Local JSON value returned with the reply's request handle.
            after: Nonnegative delay in logical seconds, measured from this call.

        Returns:
            The request handle, which can be saved in state and matched to `Reply.request`.

        Raises:
            SchemaError: If the value does not conform to the port schema.
            AuthorError: If the port, delay or tag is invalid, or the output holds
                a granted credential.
        """
        ...

    def reply[R](
        self, request: Requested[Any, R], value: R, /, *, after: Duration = 0
    ) -> None:
        """Answer a request that the component received.

        Args:
            request: The incoming request from a served-port handler.
            value: Reply payload that conforms to the served port's reply schema.
            after: Nonnegative delay in logical seconds, measured from this call.

        Raises:
            SchemaError: If the value does not conform to the reply schema.
            AuthorError: If the request or delay is invalid, or the reply holds
                a granted credential.
        """
        ...

    def end(self, outcome: str, reason: str = "", /, *, after: Duration = 0) -> None:
        """Schedule this component's end.

        Args:
            outcome: Component-defined outcome recorded by the run.
            reason: Explanation recorded with the outcome.
            after: Nonnegative delay in logical seconds, measured from this call.

        Raises:
            AuthorError: If the outcome, reason or delay is invalid, or either
                text holds a granted credential.
        """
        ...

    def set_timer(
        self,
        timer: BoundTimer,
        /,
        *,
        after: Duration | None = None,
        at: Duration | None = None,
        key: str | None = None,
    ) -> None:
        """Schedule a timer or replace an earlier setting for the same name and key.

        Args:
            timer: Timer bound to this component, such as `self.tick`.
            after: Nonnegative delay from now in logical seconds. Supply either
                this argument or `at`.
            at: Absolute time in logical seconds.
            key: Optional instance key. Omit it to schedule the unkeyed timer.

        Raises:
            AuthorError: If the timer, key or time is invalid, or both or neither
                time arguments are supplied.
        """
        ...

    def cancel_timer(self, timer: BoundTimer, /, *, key: str | None = None) -> None:
        """Cancel a pending timer.

        Args:
            timer: Timer bound to this component.
            key: Instance key used when setting the timer. Omit it for the unkeyed timer.

        Raises:
            AuthorError: If the timer or key is invalid.
        """
        ...

    def evidence(self, record: Value, /) -> None:
        """Record evidence during an advance.

        This call waits when the evidence window is full.

        Args:
            record: JSON data with `Object` values permitted at any position.

        Raises:
            AuthorError: If called outside advance or the record holds a granted
                credential or an unsupported value.
        """
        ...

    def view(self, patch: JsonValue, /, *, format: str, sync: bool = True) -> None:
        """Emit a view for display and live progress.

        The framework keeps views when the call commits. Task re-execution
        during restore skips view emission.

        Args:
            patch: JSON data for the view, without `Object` values.
            format: A format name declared in the component class's `views`.
            sync: Whether a reader can start with this view. Use `False` for a patch
                that depends on earlier views.

        Raises:
            AuthorError: If called outside advance, the format or contents are
                invalid, the view holds a granted credential, or it exceeds the
                connection's frame limit.
        """
        ...

    def insecure_credential(self, credential: BoundCredential, /) -> str:
        """Read a granted plaintext credential.

        Args:
            credential: Bound credential need declared with `use="insecure_plaintext"`.

        Returns:
            The plaintext grant.

        Raises:
            AuthorError: If the need is unbound, has another use or has no grant.
        """
        ...

    def fetch(
        self,
        method: str,
        url: str,
        /,
        *,
        headers: Headers | None = None,
        body: bytes | str | None = None,
    ) -> Fetching:
        """Start a tagged HTTP exchange through the sandbox's proxy.

        The request is sent immediately. Requests made alongside one another can
        overlap. Each reply is taken in the call that sent the request. A restore
        re-executes the task and serves matching fetches from the checkpoint by tag.

        Args:
            method: One of GET, HEAD, POST, PUT, PATCH, DELETE or OPTIONS.
            url: Absolute HTTP or HTTPS URL.
            headers: Mapping or ordered pairs. The SDK reserves the `awere-mark`
                and `awere-task` headers.
            body: Request bytes or text encoded as UTF-8.

        Returns:
            An awaitable that takes the response in the current call.

        Raises:
            AuthorError: If the method, URL, reserved headers or body are invalid.
            NetworkError: When awaiting a response that reports an AWERE condition.
        """
        ...


_VIEW_FORMAT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*", re.ASCII)


@dataclass(frozen=True)
class View:
    """A view format declared by a component.

    Args:
        format: Author-chosen format name, beginning with an ASCII letter
            or digit and containing letters, digits, periods, underscores
            or hyphens.
        version: Positive format version.

    Raises:
        AuthorError: If the format name or version is invalid.
    """

    format: str
    version: int = field(kw_only=True)

    def __post_init__(self) -> None:
        if not isinstance(self.format, str) or not _VIEW_FORMAT.fullmatch(self.format):
            raise AuthorError(
                f"a view format is a name of ASCII letters, digits, '.', '_' and '-', not"
                f" {self.format!r}"
            )
        if (
            isinstance(self.version, bool)
            or not isinstance(self.version, int)
            or self.version < 1
        ):
            raise AuthorError(
                f"the version of the view format {self.format!r} is a positive integer"
            )


class Component[C, S]:
    """Base class of SDK components: `Component[Config, State]`.

    `C` is the configuration's schema class (or set `config_schema` to the schema of
    another type), `S` the type of `self.state`: None, a dataclass, or another value
    of the state format. Override `initialize` (required), and `restore`, `advance`,
    `snapshot` or `close` when the component needs them.

    The class keyword `tasks` says how the tasks of coroutine handlers (`async def`)
    run: `"serial"` (the default: at most one task is open, and the triggers that
    arrive meanwhile wait in order) or `"concurrent"` (each trigger starts its task at
    once), as in `class Agent(sdk.Component[C, S], tasks="concurrent")`. A subclass
    that does not name it keeps the mode of its component base. It is no attribute:
    a port or attribute may be named `tasks`.

    Examples:
        ```python
        import awere_sdk as sdk

        @sdk.schema(id="example.counter", version="1.0")
        class Config(sdk.Struct):
            start: int

        class Counter(sdk.Component[Config, int]):
            tick = sdk.Timer()

            def initialize(self, ctx: sdk.Context, config: Config) -> int:
                ctx.set_timer(self.tick, after=1)
                return config.start

            @tick.handler
            def on_tick(self, ctx: sdk.Context, event: sdk.TimerEvent) -> None:
                self.state += 1
        ```
    """

    lookahead: ClassVar[Duration] = 0
    duration_source: ClassVar[Literal["declared", "measured"]] = "declared"
    """How the framework determines the duration of a call.

    With `"declared"`, the component declares its durations. With `"measured"`,
    the framework measures each call. A delay scheduled in a measured call
    becomes a completion timer. If it falls inside the call, it is due when
    the call ends (S4 4.8).
    """
    deterministic: ClassVar[bool] = False
    """True claims the same outputs for the same configuration, state, inputs and
    timers (S2 2.3); conformance then checks it. The default claims nothing."""
    restorable: ClassVar[bool] = True
    """Whether this component supports capture and restore."""
    retry: ClassVar[Literal["none", "single_step"] | None] = None
    image: ClassVar[Image | None] = None
    """The OCI image the component runs in at isolation L2 and above (`sdk.Image`). With
    it the component's floor is L2; without one it runs at `debug` only."""
    snapshot_directories: ClassVar[tuple[str, ...]] = ()
    """Directories that the framework captures and restores itself, as a tuple of paths
    relative to the working directory or at or below an absolute `rw` data mount (S7
    7.11.1). A `sdk.FileState` or `sdk.DirectoryState` inside one is refused."""
    output_directories: ClassVar[tuple[str, ...]] = ()
    """Directories whose files are results: the framework reads each when the instance
    ends (the end of the run, the removal of a dynamic instance, a failure as far as the
    directory can be read) and keeps the tree in the run record; the experimenter takes
    it out with `awere export directory` (S11 11.3.3, S2 2.3 item 12). Paths as for `snapshot_directories`,
    none of them in both. With `restorable = True` an output directory is also captured at
    each checkpoint and restored. There is no output mount: the files reach the
    framework as data, and are not visible on the host during the run."""
    views: ClassVar[tuple[View, ...]] = ()
    """The view formats the component may emit with `ctx.view` (S8). A component that
    declares none emits none."""
    network: ClassVar[tuple[Need, ...]] = ()
    """The network names the component reaches (`sdk.Need`), each with the keys that the
    mediator puts into its requests (`sdk.Mediated`). A declaration grants nothing: the
    run spec binds each name to a route (S2 2.3 item 11)."""
    config_schema: ClassVar[Schema[Any] | type | None] = None
    """The configuration's schema (an `sdk.alias`, or a schema class): required when `C`
    is `sdk.JsonValue`, and otherwise only when `C` is not a schema class, then the type
    of the schema's root."""
    state: S
    """The component's state, set by the SDK from what `initialize` and `restore`
    return. A snapshot captures it."""
    config: C
    """The configuration in force, set by the SDK before `initialize`, `restore` and
    every handler runs. A restore re-executes an open task under the configurations it
    ran with, and only then sets the restore's (a derive's `set_config`): a task that
    reads `self.config` after an await sees the new one. A snapshot keeps it."""
    _awere_data_paths: Mapping[str, Path] | None = None

    def __init_subclass__(
        cls,
        *,
        tasks: Literal["serial", "concurrent"] | None = None,
        **options: Any,
    ) -> None:
        super().__init_subclass__(**options)
        declare(cls, tasks)

    def check_config(self, config: C) -> None:
        """Validate relationships between configuration fields with `sdk.Invalid`.

        This pure hook runs before initialization and before restore writes files.
        """

    def initialize(self, ctx: Context, config: C) -> S:
        """Set up the component and return its initial state.

        Use `Context.set_timer` to schedule the first timer. Outputs become
        available during advance.

        Raises:
            AuthorError: If the subclass has not implemented this method.
        """
        raise AuthorError(f"{type(self).__name__} does not define initialize()")

    def restore(self, ctx: Context, config: C, state: S, *, previous: C) -> S:
        """Restore a component from captured state.

        While a task is open or a trigger is queued, preserve the captured state.
        Use configuration if the restored task needs to see a new value.

        Args:
            ctx: Framework handles available during restore.
            config: Configuration to use after restore, including any change
                supplied to a derive.
            state: State decoded from the capture.
            previous: Configuration stored in the capture. It is None when the
                capture's configuration has another schema `(id, version)` than
                this class's configuration, as after a rebind from another kind
                of component: that configuration is not decoded, and `state` is
                the other class's state. If the capture omits the schema, the SDK
                decodes the recorded configuration with this class's schema. Annotate it `Config | None` in an override that
                accepts such a rebind.

        Returns:
            State to continue with. The default implementation returns `state`.

        Raises:
            Refuse: If the snapshot cannot be restored. The default implementation
                refuses a configuration change and a capture of another
                configuration schema.
        """
        status = getattr(ctx, "_restore_config", None)
        if status == "foreign":
            raise Refuse(
                "the snapshot's configuration has another schema than this"
                " component's (a rebind from another kind of component), and the"
                " default restore() cannot apply it: override restore(ctx, config,"
                " state, previous=...) to start from it"
            )
        if status == "changed":
            raise Refuse(
                "the configuration changed since the snapshot, and the default"
                " restore() cannot apply it: override restore(ctx, config, state,"
                " previous=...) to apply a new configuration"
            )
        return state

    def snapshot(self) -> S:
        """Return the state to capture.

        Keep this operation free of side effects. Override it to derive state
        at capture time, for example from files kept up to date during advance.

        Returns:
            The state in the component's state type. By default, `self.state`.
        """
        return self.state

    def advance(self, ctx: Context, batch: Batch) -> None:
        """Handle one batch of timers and inputs.

        The default invokes the handlers for timers and then for inputs, in
        the batch's order.
        """
        dispatch(self, ctx, batch)

    def close(self, reason: str) -> None:
        """Release resources when the instance closes.

        Args:
            reason: Text supplied by the host describing why the instance closed.
        """


def state_type(cls: type) -> object:
    """The type argument `S` of `Component[C, S]` of a component class, or None when
    the class does not name it (`Any` then)."""
    for base in cls.__mro__:
        for original in base.__dict__.get("__orig_bases__", ()):
            if typing.get_origin(original) is Component:
                arguments = typing.get_args(original)
                if len(arguments) == 2:
                    return arguments[1]
    return Any


def state_problem(cls: type, value: object) -> str | None:
    """Why `value` is not of the state type `S` of `cls`, or None. Only the outer type
    is checked (a class, None, or the origin of a generic alias such as `list[int]`);
    `Any`, type variables, unions and forward references are not checked, and the
    encoding checks the rest."""
    expected = state_type(cls)
    if expected is None or expected is type(None):
        return None if value is None else f"{type(value).__qualname__}, not None"
    origin = typing.get_origin(expected)
    if origin is typing.Annotated:
        expected = typing.get_args(expected)[0]
        origin = typing.get_origin(expected)
    runtime = origin if isinstance(origin, type) else expected
    if not isinstance(runtime, type) or runtime in (object, Any):
        return None
    if isinstance(value, runtime):
        return None
    name = expected.__qualname__ if isinstance(expected, type) else repr(expected)
    return f"{type(value).__qualname__}, not {name}"


def config_type(cls: type) -> object:
    """The type argument `C` of `Component[C, S]` of a component class (`Any` when the
    class does not name it)."""
    for base in cls.__mro__:
        for original in base.__dict__.get("__orig_bases__", ()):
            if typing.get_origin(original) is Component:
                arguments = typing.get_args(original)
                if arguments:
                    return arguments[0]
    return Any


def _explicit_config(cls: type) -> Schema[Any] | None:
    for base in cls.__mro__:
        found = root_of(base.__dict__.get("config_schema"))
        if found is not None:
            return found
    return None


def config_is_json(cls: type) -> bool:
    """Whether the configuration of `cls` is the JSON value of its schema
    (`Component[sdk.JsonValue, S]`)."""
    return config_type(cls) is JsonValue


def config_handle(cls: type) -> Schema[Any] | None:
    """The configuration schema of a component class, or None when it has none: in
    its JSON form when `C` is `sdk.JsonValue`."""
    found = _explicit_config(cls)
    if found is None:
        found = root_of(config_type(cls))
    if found is None:
        return None
    if config_is_json(cls) and found.kind != "library":
        return json_form(found)
    return found


def _check_config_schema(cls: type) -> None:
    config = cls.__dict__.get("config_schema")
    if config is not None and root_of(config) is None:
        raise AuthorError(
            f"{cls.__qualname__}.config_schema is not a schema: type the configuration"
            " with Component[Config, State], or set config_schema = sdk.alias(...)"
        )


def _check_config(cls: type) -> None:
    """Refuse a `config_schema` that does not go with `C`: the schema
    class itself, or `sdk.JsonValue` with `config_schema`."""
    explicit = _explicit_config(cls)
    kind = config_type(cls)
    if kind is JsonValue:
        if explicit is None:
            raise DeclarationError(
                f"{cls.__qualname__} is a Component[sdk.JsonValue, ...] without a"
                " config_schema",
                "set config_schema = the schema of the configuration, or type the"
                " class with the schema class",
            )
        if explicit.kind != "library" and has_objects(model_of(explicit).document):
            raise DeclarationError(
                f"{cls.__qualname__}: the configuration schema {explicit.id}"
                f" {explicit.version} has an object position",
                "a configuration with object positions takes the schema class",
            )
        return
    if explicit is None or isinstance(kind, typing.TypeVar):
        return
    if (
        explicit.kind == "library"
        or explicit.root is not kind
        and explicit.root != kind
    ):
        raise DeclarationError(
            f"{cls.__qualname__} sets config_schema, but its configuration type is"
            f" {kind!r}, neither the schema's type nor sdk.JsonValue",
            "type the class Component[<the type of config_schema>, S] or"
            " Component[sdk.JsonValue, S]",
        )


# Declarations on a component class ------------------------------------------------
#
# Each is a descriptor. Read through the class (`World.move`) it is the declaration;
# read through an instance (`self.move`) it is a bound object, which is what `ctx`
# accepts, so that a declaration of another component fails the type check and, at
# run time, the check of the instance. Handlers are registered on the declarations
# (`@move.handler`) and called by the default `advance`. `declare` reads a component
# class's declarations when the class is created and refuses what breaks the SDK's
# contract.

CREDENTIAL_USES = (
    "database",
    "data_decryption",
    "http_header",
    "http_query",
    "insecure_plaintext",
    "oauth2",
    "request_signature",
    "ssh",
)
type CredentialUse = Literal[
    "database",
    "data_decryption",
    "http_header",
    "http_query",
    "insecure_plaintext",
    "oauth2",
    "request_signature",
    "ssh",
]

"""The supported purposes of a declared credential need."""


class _Declaration:
    """A declaration on a component class; `name` is its name on the wire."""

    kind = "declaration"

    def __init__(self, name: str | None) -> None:
        self.name: str = name or ""
        self.attribute: str | None = None
        self._handler: str | None = None

    def __set_name__(self, owner: type, attribute: str) -> None:
        self.attribute = attribute
        if not self.name:
            self.name = self._default_name(attribute)

    def _default_name(self, attribute: str) -> str:
        return attribute

    def _register[F: Callable[..., object]](self, method: F) -> F:
        name = getattr(method, "__name__", None)
        if not isinstance(name, str):
            raise AuthorError(f"a handler of {self.name or '?'} is a function")
        if self._handler is not None:
            raise AuthorError(
                f"the {self.kind} {self.name or '?'} has two handlers:"
                f" {self._handler} and {name}"
            )
        self._handler = name
        return method

    def __repr__(self) -> str:
        return f"<{type(self).__name__} {self.name}>"


class _Bound:
    """A declaration bound to the instance it was read through."""

    __slots__ = ("_declaration", "_instance", "name")

    def __init__(self, declaration: _Declaration, instance: object) -> None:
        self._declaration = declaration
        self._instance = instance
        self.name = declaration.name

    def __repr__(self) -> str:
        return f"<{type(self).__name__} {self.name}>"


# Ports --------------------------------------------------------------------------------


class In[T](_Declaration):
    """A declaration for an input port.

    Args:
        schema: Schema of values carried by the port.
        name: Wire name, defaulting to the class attribute name.
        json: Whether the port carries values in the schema's JSON form.
        role: Data or control port role.

    Raises:
        AuthorError: If the port options or schema are invalid.
    """

    kind = "input port"

    @overload
    def __init__(
        self: In[JsonValue],
        schema: type | Schema[Any],
        /,
        *,
        role: Literal["data", "control"] = "data",
        name: str | None = None,
        json: Literal[True],
    ) -> None: ...
    @overload
    def __init__(
        self,
        schema: type[T] | Schema[T],
        /,
        *,
        role: Literal["data", "control"] = "data",
        name: str | None = None,
        json: Literal[False] = False,
    ) -> None: ...
    @overload
    def __init__(
        self: In[Any],
        schema: type | Schema[Any],
        /,
        *,
        role: Literal["data", "control"] = "data",
        name: str | None = None,
        json: bool,
    ) -> None: ...
    def __init__(
        self,
        schema: Any,
        /,
        *,
        role: Literal["data", "control"] = "data",
        name: str | None = None,
        json: bool = False,
    ) -> None:
        """`json=True`: the port's values are the JSON values of the schema's type,
        delivered as committed, after validation."""
        super().__init__(name)
        if role not in ("data", "control"):
            raise AuthorError(f"an input port's role is data or control, not {role!r}")
        self.schema = port_schema(schema, "sdk.In", json)
        self.role = role

    @overload
    def __get__(self, instance: None, owner: type, /) -> In[T]: ...
    @overload
    def __get__(self, instance: Component[Any, Any], owner: type, /) -> BoundIn[T]: ...
    def __get__(self, instance: object, owner: type, /) -> In[T] | BoundIn[T]:
        return self if instance is None else BoundIn(self, instance)

    @overload
    def handler[C: Component[Any, Any]](
        self, method: Callable[[C, Context, Input[T]], None], /
    ) -> Callable[[C, Context, Input[T]], None]: ...
    @overload
    def handler[C: Component[Any, Any]](
        self, method: Callable[[C, TaskContext, Input[T]], Coroutine[Any, Any, None]], /
    ) -> Callable[[C, TaskContext, Input[T]], Coroutine[Any, Any, None]]: ...
    def handler(self, method: Callable[..., Any], /) -> Callable[..., Any]:
        """Register the method (`def`, or `async def` for a task) as the port's handler."""
        return self._register(method)


class Out[T](_Declaration):
    """A declaration for an output port.

    Args:
        schema: Schema of values carried by the port.
        name: Wire name, defaulting to the class attribute name.
        json: Whether the port carries values in the schema's JSON form.

    Raises:
        AuthorError: If the port options or schema are invalid.
    """

    kind = "output port"

    @overload
    def __init__(
        self: Out[JsonValue],
        schema: type | Schema[Any],
        /,
        *,
        name: str | None = None,
        json: Literal[True],
    ) -> None: ...
    @overload
    def __init__(
        self,
        schema: type[T] | Schema[T],
        /,
        *,
        name: str | None = None,
        json: Literal[False] = False,
    ) -> None: ...
    @overload
    def __init__(
        self: Out[Any],
        schema: type | Schema[Any],
        /,
        *,
        name: str | None = None,
        json: bool,
    ) -> None: ...
    def __init__(
        self, schema: Any, /, *, name: str | None = None, json: bool = False
    ) -> None:
        """`json=True`: the port's values are the JSON values of the schema's type,
        validated when emitted and sent as given."""
        super().__init__(name)
        self.schema = port_schema(schema, "sdk.Out", json)

    @overload
    def __get__(self, instance: None, owner: type, /) -> Out[T]: ...
    @overload
    def __get__(self, instance: Component[Any, Any], owner: type, /) -> BoundOut[T]: ...
    def __get__(self, instance: object, owner: type, /) -> Out[T] | BoundOut[T]:
        return self if instance is None else BoundOut(self, instance)


class Request[Q, R](_Declaration):
    """A port that sends requests and receives their replies.

    Args:
        request: Schema of the outbound request.
        reply: Schema of the inbound reply.
        name: Wire name, defaulting to the class attribute name.
        reply_port: Reply wire name, defaulting to `<name>_reply`.
        json: Whether both directions use the schemas' JSON forms.

    Raises:
        AuthorError: If a schema is invalid for the selected value form.
    """

    kind = "request port"

    @overload
    def __init__(
        self: Request[JsonValue, JsonValue],
        request: type | Schema[Any],
        reply: type | Schema[Any],
        /,
        *,
        name: str | None = None,
        reply_port: str | None = None,
        json: Literal[True],
    ) -> None: ...
    @overload
    def __init__(
        self,
        request: type[Q] | Schema[Q],
        reply: type[R] | Schema[R],
        /,
        *,
        name: str | None = None,
        reply_port: str | None = None,
        json: Literal[False] = False,
    ) -> None: ...
    @overload
    def __init__(
        self: Request[Any, Any],
        request: type | Schema[Any],
        reply: type | Schema[Any],
        /,
        *,
        name: str | None = None,
        reply_port: str | None = None,
        json: bool,
    ) -> None: ...
    def __init__(
        self,
        request: Any,
        reply: Any,
        /,
        *,
        name: str | None = None,
        reply_port: str | None = None,
        json: bool = False,
    ) -> None:
        """`json=True`: both directions carry the JSON values of the schemas' types."""
        super().__init__(name)
        self.schema = port_schema(request, "sdk.Request", json)
        self.reply_schema = port_schema(reply, "sdk.Request", json)
        self.reply_port = reply_port or ""

    def __set_name__(self, owner: type, attribute: str) -> None:
        super().__set_name__(owner, attribute)
        if not self.reply_port:
            self.reply_port = f"{self.name}_reply"

    @overload
    def __get__(self, instance: None, owner: type, /) -> Request[Q, R]: ...
    @overload
    def __get__(
        self, instance: Component[Any, Any], owner: type, /
    ) -> BoundRequest[Q, R]: ...
    def __get__(
        self, instance: object, owner: type, /
    ) -> Request[Q, R] | BoundRequest[Q, R]:
        return self if instance is None else BoundRequest(self, instance)

    @overload
    def handler[C: Component[Any, Any]](
        self, method: Callable[[C, Context, Reply[R]], None], /
    ) -> Callable[[C, Context, Reply[R]], None]: ...
    @overload
    def handler[C: Component[Any, Any]](
        self, method: Callable[[C, TaskContext, Reply[R]], Coroutine[Any, Any, None]], /
    ) -> Callable[[C, TaskContext, Reply[R]], Coroutine[Any, Any, None]]: ...
    def handler(self, method: Callable[..., Any], /) -> Callable[..., Any]:
        """Register the method (`def` or `async def`) as the handler of the replies.

        A reply to `ctx.call` goes to the task that waits for it instead."""
        return self._register(method)


class Serve[Q, R](_Declaration):
    """A port that receives requests and sends their replies.

    Args:
        request: Schema of the inbound request.
        reply: Schema of the outbound reply.
        name: Wire name, defaulting to the class attribute name.
        reply_port: Reply wire name, defaulting to `<name>_reply`.
        json: Whether both directions use the schemas' JSON forms.

    Raises:
        AuthorError: If a schema is invalid for the selected value form.
    """

    kind = "served request port"

    @overload
    def __init__(
        self: Serve[JsonValue, JsonValue],
        request: type | Schema[Any],
        reply: type | Schema[Any],
        /,
        *,
        name: str | None = None,
        reply_port: str | None = None,
        json: Literal[True],
    ) -> None: ...
    @overload
    def __init__(
        self,
        request: type[Q] | Schema[Q],
        reply: type[R] | Schema[R],
        /,
        *,
        name: str | None = None,
        reply_port: str | None = None,
        json: Literal[False] = False,
    ) -> None: ...
    @overload
    def __init__(
        self: Serve[Any, Any],
        request: type | Schema[Any],
        reply: type | Schema[Any],
        /,
        *,
        name: str | None = None,
        reply_port: str | None = None,
        json: bool,
    ) -> None: ...
    def __init__(
        self,
        request: Any,
        reply: Any,
        /,
        *,
        name: str | None = None,
        reply_port: str | None = None,
        json: bool = False,
    ) -> None:
        """`json=True`: both directions carry the JSON values of the schemas' types."""
        super().__init__(name)
        self.schema = port_schema(request, "sdk.Serve", json)
        self.reply_schema = port_schema(reply, "sdk.Serve", json)
        self.reply_port = reply_port or ""

    def __set_name__(self, owner: type, attribute: str) -> None:
        super().__set_name__(owner, attribute)
        if not self.reply_port:
            self.reply_port = f"{self.name}_reply"

    @overload
    def __get__(self, instance: None, owner: type, /) -> Serve[Q, R]: ...
    @overload
    def __get__(
        self, instance: Component[Any, Any], owner: type, /
    ) -> BoundServe[Q, R]: ...
    def __get__(
        self, instance: object, owner: type, /
    ) -> Serve[Q, R] | BoundServe[Q, R]:
        return self if instance is None else BoundServe(self, instance)

    @overload
    def handler[C: Component[Any, Any]](
        self, method: Callable[[C, Context, Requested[Q, R]], None], /
    ) -> Callable[[C, Context, Requested[Q, R]], None]: ...
    @overload
    def handler[C: Component[Any, Any]](
        self,
        method: Callable[[C, TaskContext, Requested[Q, R]], Coroutine[Any, Any, None]],
        /,
    ) -> Callable[[C, TaskContext, Requested[Q, R]], Coroutine[Any, Any, None]]: ...
    def handler(self, method: Callable[..., Any], /) -> Callable[..., Any]:
        """Register the method (`def` or `async def`) as the handler of the requests."""
        return self._register(method)


class Timer(_Declaration):
    """A declaration for a component timer.

    A timer can have multiple keyed instances scheduled independently.

    Args:
        name: Wire name, defaulting to the class attribute name.
    """

    kind = "timer"

    def __init__(self, *, name: str | None = None) -> None:
        super().__init__(name)

    @overload
    def __get__(self, instance: None, owner: type, /) -> Timer: ...
    @overload
    def __get__(self, instance: Component[Any, Any], owner: type, /) -> BoundTimer: ...
    def __get__(self, instance: object, owner: type, /) -> Timer | BoundTimer:
        return self if instance is None else BoundTimer(self, instance)

    @overload
    def handler[C: Component[Any, Any]](
        self, method: Callable[[C, Context, TimerEvent], None], /
    ) -> Callable[[C, Context, TimerEvent], None]: ...
    @overload
    def handler[C: Component[Any, Any]](
        self,
        method: Callable[[C, TaskContext, TimerEvent], Coroutine[Any, Any, None]],
        /,
    ) -> Callable[[C, TaskContext, TimerEvent], Coroutine[Any, Any, None]]: ...
    def handler(self, method: Callable[..., Any], /) -> Callable[..., Any]:
        """Register the method (`def` or `async def`) as the timer's handler."""
        return self._register(method)


class Credential(_Declaration):
    """A declaration for a credential need.

    Args:
        use: The purpose for which the key can be granted.
        scope: Nonempty scope of the credential. Supply this or `destination`.
        destination: Nonempty destination of the credential.
        name: Wire name, defaulting to the class attribute name.

    Raises:
        AuthorError: If the use is unknown or the scope or destination is invalid.
    """

    kind = "credential need"

    @overload
    def __init__(
        self,
        *,
        use: CredentialUse,
        scope: str | Mapping[str, JsonValue],
        name: str | None = None,
    ) -> None: ...
    @overload
    def __init__(
        self,
        *,
        use: CredentialUse,
        destination: str | Mapping[str, JsonValue],
        name: str | None = None,
    ) -> None: ...
    def __init__(
        self,
        *,
        use: CredentialUse,
        scope: str | Mapping[str, JsonValue] | None = None,
        destination: str | Mapping[str, JsonValue] | None = None,
        name: str | None = None,
    ) -> None:
        super().__init__(name)
        if use not in CREDENTIAL_USES:
            raise AuthorError(
                f"a credential's use is one of {', '.join(CREDENTIAL_USES)}, not {use!r}"
            )
        if (scope is None) == (destination is None):
            raise AuthorError(
                "a credential need has exactly one of scope and destination"
            )
        self.use = use
        self.destination = destination is not None
        value = destination if destination is not None else scope
        if not value:
            raise AuthorError("a credential need's scope or destination is not empty")
        self.scope: JsonValue = value if isinstance(value, str) else dict(value)

    def document(self) -> dict[str, JsonValue]:
        """Encode the need for the component manifest.

        Returns:
            The name and use, with exactly one of `scope` and `destination`.
        """
        return {
            "name": self.name,
            "use": self.use,
            "destination" if self.destination else "scope": self.scope,
        }

    @overload
    def __get__(self, instance: None, owner: type, /) -> Credential: ...
    @overload
    def __get__(
        self, instance: Component[Any, Any], owner: type, /
    ) -> BoundCredential: ...
    def __get__(self, instance: object, owner: type, /) -> Credential | BoundCredential:
        return self if instance is None else BoundCredential(self, instance)


_DIGEST = re.compile(r"sha256:[0-9a-f]{64}", re.ASCII)


@dataclass(frozen=True)
class Image:
    """The OCI image for a component running at containment L2 or above.

    Set it on the component class as `image`. The image supplies
    dependencies and Python 3.12 or newer as `python3` on its PATH. The
    component bundle supplies the SDK.

    Args:
        digest: One platform's manifest digest, as `sha256:` followed by
            64 lowercase hex digits.
        reference: Optional image reference used to fetch the image.

    Raises:
        AuthorError: If the digest is malformed or the reference is
            empty or contains whitespace or control characters.
    """

    digest: str
    reference: str | None = field(default=None, kw_only=True)

    def __post_init__(self) -> None:
        if not isinstance(self.digest, str) or _DIGEST.fullmatch(self.digest) is None:
            raise AuthorError(
                f"sdk.Image({self.digest!r}): the digest is 'sha256:' and 64 lowercase"
                " hex digits, that of the image's manifest for one platform"
            )
        reference = self.reference
        if reference is not None and (
            not isinstance(reference, str)
            or not reference
            or any(c.isspace() or ord(c) < 32 for c in reference)
        ):
            raise AuthorError(
                f"sdk.Image(reference={reference!r}): the reference is a nonempty text"
                " without spaces, such as 'docker.io/library/python:3.12-slim'"
            )

    def document(self) -> dict[str, JsonValue]:
        """The manifest's `image` member."""
        result: dict[str, JsonValue] = {"digest": self.digest}
        if self.reference is not None:
            result["reference"] = self.reference
        return result


class Data(_Declaration):
    """A declaration for a mounted data directory.

    Args:
        mount: Path relative to the working directory or an absolute path
            when using a sandbox. Empty, dot and parent segments are invalid.
        name: Data name, defaulting to the class attribute name with hyphens
            in place of underscores.
        mode: `"rw"` for a writable instance copy or `"ro"` for shared data.
        bound: Whether the run spec supplies the directory. Requires `mode="ro"`.
        optional: For a bound entry, whether to package a default directory.

    Raises:
        AuthorError: If the mount path or combination of flags is invalid.
    """

    kind = "data entry"

    def __init__(
        self,
        *,
        mount: str,
        name: str | None = None,
        mode: Literal["rw", "ro"] = "rw",
        bound: bool = False,
        optional: bool = False,
    ) -> None:
        super().__init__(name)
        problem = mount_problem(mount)
        if problem is not None:
            raise AuthorError(f"sdk.Data(mount={mount!r}): {problem}")
        if mode not in ("rw", "ro"):
            raise AuthorError(
                f"sdk.Data(mount={mount!r}): the mode is 'rw' (a fresh writable copy"
                f" for each instance, the default) or 'ro' (one shared read-only"
                f" part), not {mode!r}"
            )
        if type(bound) is not bool or type(optional) is not bool:
            raise AuthorError("sdk.Data bound and optional must be booleans")
        if bound and mode != "ro":
            raise AuthorError("a bound sdk.Data entry must state mode='ro'")
        if optional and not bound:
            raise AuthorError("sdk.Data optional=True requires bound=True")
        self.mount = mount
        self.mode = mode
        self.bound = bound
        self.optional = optional

    def document(self) -> dict[str, JsonValue]:
        """The manifest data entry; false flags are absent."""
        result: dict[str, JsonValue] = {"mount": self.mount}
        if self.mode != "rw":
            result["mode"] = self.mode
        if self.bound:
            result["bound"] = True
        if self.optional:
            result["optional"] = True
        return result

    @property
    def path(self) -> Path:
        """Read the path through a component instance during its attempt."""
        raise AuthorError(
            f"{self.name} was read through the class; {_DATA_PATH_AVAILABLE}"
        )

    def _default_name(self, attribute: str) -> str:
        return attribute.replace("_", "-")

    @overload
    def __get__(self, instance: None, owner: type, /) -> Data: ...
    @overload
    def __get__(self, instance: Component[Any, Any], owner: type, /) -> BoundData: ...
    def __get__(self, instance: object, owner: type, /) -> Data | BoundData:
        return self if instance is None else BoundData(self, instance)


# Bound objects ------------------------------------------------------------------------


class BoundIn[T](_Bound):
    """An input port of the component being called."""

    __slots__ = ()

    def matches(self, input: Input[Any], /) -> TypeGuard[Input[T]]:
        """Whether `input` arrived on this port (for an own `advance`)."""
        return input.port == self.name


class BoundOut[T](_Bound):
    """An output port of the component being called."""

    __slots__ = ()

    def _accepts(self, value: T, /) -> None:
        """For type checkers: the port takes a `T` (or a variant of a union `T`)."""


class BoundRequest[Q, R](_Bound):
    """A request port of the component being called, with its reply port."""

    __slots__ = ("reply_port",)

    def __init__(self, declaration: Request[Q, R], instance: object) -> None:
        super().__init__(declaration, instance)
        self.reply_port = declaration.reply_port

    def _accepts(self, value: Q, /) -> None:
        """For type checkers: a request is a `Q`."""

    def matches(self, input: Input[Any], /) -> TypeGuard[Reply[R]]:
        """Whether `input` is a reply on this request's reply port."""
        return input.port == self.reply_port


class BoundServe[Q, R](_Bound):
    """A served request port of the component being called, with its reply port."""

    __slots__ = ("reply_port",)

    def __init__(self, declaration: Serve[Q, R], instance: object) -> None:
        super().__init__(declaration, instance)
        self.reply_port = declaration.reply_port

    def matches(self, input: Input[Any], /) -> TypeGuard[Requested[Q, R]]:
        """Whether `input` is a request on this port."""
        return input.port == self.name


class BoundTimer(_Bound):
    """A timer of the component being called."""

    __slots__ = ()

    def matches(self, event: TimerEvent, /) -> bool:
        """Check whether an event names this timer.

        Returns:
            Whether the base timer name matches, regardless of the event's key.
        """
        return event.timer == self.name


class BoundCredential(_Bound):
    """A credential need of the component being called."""

    __slots__ = ()


class BoundData(_Bound):
    """A data declaration read through a component instance."""

    __slots__ = ("mount",)

    def __init__(self, declaration: Data, instance: object) -> None:
        super().__init__(declaration, instance)
        self.mount = declaration.mount

    @property
    def path(self) -> Path:
        """The directory in this attempt, available from initialize or restore onward.

        The path can change after a restore and between debug and L2. Read it
        where you use it. Keep it out of saved state and messages.

        Raises:
            AuthorError: If the instance has yet to initialize or restore, or a
                bound entry has no mount.
        """
        instance = self._instance
        paths = instance._awere_data_paths if isinstance(instance, Component) else None
        if paths is None:
            raise AuthorError(_DATA_PATH_AVAILABLE)
        name = self._declaration.name
        try:
            return paths[name]
        except KeyError:
            raise AuthorError(
                f"AWERE_DATA_MOUNTS has no bound data entry {name!r}"
            ) from None


def bound_check(bound: object, kind: type[Any], component: object, what: str) -> Any:
    """The declaration of `bound` when it is a `kind` read through `component`."""
    if isinstance(bound, _Bound) and type(bound) is kind:
        if bound._instance is not component:
            raise AuthorError(
                f"{what}: {bound.name} is a declaration of another component instance;"
                " use the one of this component (self.<name>)"
            )
        return bound._declaration
    if isinstance(bound, _Declaration):
        raise AuthorError(
            f"{what}: {bound.name} was read through the class; pass self.{bound.attribute}"
        )
    raise AuthorError(f"{what}: expected a {kind.__name__}, got {bound!r}")


# Declaring a component class ----------------------------------------------------------
#
# What each declaration type declares, and the image, are read here, beside the types;
# the other checks of a class and what the declarations come to (`Declared`) are in
# `awere_sdk._declarations`.


def class_port(component: type, port: object, kind: type) -> Any:
    """Resolve a port read through the class, including inherited declarations."""
    if not isinstance(port, kind):
        raise AuthorError(f"expected a {kind.__name__} of the class, got {port!r}")
    if not any(
        item is port for item in declarations_of(component, _Declaration).values()
    ):
        raise AuthorError(
            f"{component.__qualname__} has no such {kind.__name__} port {getattr(port, 'name')!r}"
        )
    return port


def declare(cls: type[Component[Any, Any]], tasks: object = None) -> None:
    """Read and check the declarations of a component class (at class creation);
    `tasks` is the class keyword, None when the class statement does not name it.
    The phases run in this order, which fixes the refusal an author sees first."""
    _check_config_schema(cls)
    _check_config(cls)
    declared = Declared()
    for attribute, item in declarations_of(cls, _Declaration).items():
        _read_declaration(cls, declared, attribute, item)
    check_mounts(cls, declared)
    _read_image(cls, declared)
    read_directories(cls, declared, _Declaration)
    if type(cls.restorable) is not bool:
        raise DeclarationError(
            f"{cls.__qualname__}.restorable must be a bool", "use True or False"
        )
    if not cls.restorable:
        if declared.snapshot_directories:
            raise DeclarationError(
                f"{cls.__qualname__} declares restorable = False with snapshot_directories",
                "remove snapshot_directories or set restorable = True",
            )
        if (
            cls.snapshot is not Component.snapshot
            or cls.restore is not Component.restore
        ):
            raise DeclarationError(
                f"{cls.__qualname__} declares restorable = False, so snapshot() and restore() are never called",
                "remove the override or set restorable = True",
            )
    declared.own_advance = getattr(cls, "advance") is not Component.advance
    check_tasks(cls, declared, tasks)
    check_handlers(cls, declared)
    handle = config_handle(cls)
    if handle is not None and handle.kind == "library":
        raise AuthorError(f"{cls.__qualname__}: the configuration schema has no root")
    setattr(cls, DECLARED, declared)


def _read_declaration(
    cls: type, declared: Declared, attribute: str, item: _Declaration
) -> None:
    """Enter one declaration into `declared`, by its type."""
    check_reserved(cls, attribute)
    if isinstance(item, (In, Out, Request, Serve)):
        _read_port(cls, declared, attribute, item)
    elif isinstance(item, Timer):
        read_timer(cls, declared, attribute, item.name, item._handler)
    elif isinstance(item, Credential):
        claim(cls, declared.credentials, item.name, "credential need")
        declared.credentials[item.name] = item
    elif isinstance(item, Data):
        read_data(cls, declared, attribute, item)


def _read_port(
    cls: type,
    declared: Declared,
    attribute: str,
    item: In[Any] | Out[Any] | Request[Any, Any] | Serve[Any, Any],
) -> None:
    """A port, or the two ports of a request."""
    names = [item.name]
    if isinstance(item, (Request, Serve)):
        names.append(item.reply_port)
    for name in names:
        claim(cls, declared.ports, name, "port")
        if PORT_NAME.fullmatch(name) is None:
            raise AuthorError(
                f"{cls.__qualname__}.{attribute}: the port name {name!r} is"
                " not [A-Za-z][A-Za-z0-9_-]*"
            )
    if isinstance(item, In):
        declared.ports[item.name] = PortDecl(item.name, "in", item.role, item.schema)
        add_handler(declared, item.name, item._handler, "input")
    elif isinstance(item, Out):
        declared.ports[item.name] = PortDecl(item.name, "out", "data", item.schema)
    elif isinstance(item, Request):
        declared.ports[item.name] = PortDecl(item.name, "out", "request", item.schema)
        declared.ports[item.reply_port] = PortDecl(
            item.reply_port, "in", "reply", item.reply_schema
        )
        declared.request_ports[item.reply_port] = item.name
        add_handler(declared, item.reply_port, item._handler, "reply")
    else:
        declared.ports[item.name] = PortDecl(item.name, "in", "request", item.schema)
        declared.ports[item.reply_port] = PortDecl(
            item.reply_port, "out", "reply", item.reply_schema
        )
        declared.reply_ports[item.name] = item.reply_port
        add_handler(declared, item.name, item._handler, "request")


def _read_image(cls: type, declared: Declared) -> None:
    """The image of a class (S2 2.3 item 9). An attribute `image` that is a
    declaration (a port named `image`) is the author's own and no image."""
    image = getattr(cls, "image", None)
    if isinstance(image, Image):
        declared.image = image
    elif image is not None and not isinstance(image, _Declaration):
        raise AuthorError(
            f"{cls.__qualname__}.image is an sdk.Image, such as"
            ' sdk.Image("sha256:...", reference="docker.io/library/python:3.12-slim"),'
            f" not {image!r}"
        )


def dispatch(component: object, ctx: Context, batch: Batch) -> None:
    """The default `advance`: the timers' handlers, then the inputs' handlers."""
    declared = declared_of(type(component))
    for event in batch.timers:
        method = declared.timers.get(event.timer)
        if not method:
            raise AuthorError(f"no handler for timer {event.timer!r}")
        getattr(component, method)(ctx, event)
    for item in batch.inputs:
        found = declared.handlers.get(item.port)
        if found is None or not found[0]:
            raise AuthorError(f"no handler for input port {item.port!r}")
        getattr(component, found[0])(ctx, item)
