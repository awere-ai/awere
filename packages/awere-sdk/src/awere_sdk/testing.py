"""The in-process test driver, for pytest.

`Driver` runs one component instance through the same engine as the SDK's host. It
injects inputs, advances time, fires timers and collects outputs, encoding and
decoding every value through its schema as the host does. It is a simplified model of
the framework: `awere component check` (`awere-sdk check`) stays the reference.

Modelled: one instance; a batch per distinct time, with the timers due and the inputs
of that time in seeded sender order (injection order within a sender).
`wake_on` holds are released into the batch of the reply
or timer that ends the wait (`waiting` says what the component waits for; a reply to
no open request is refused); the SDK's completion steps (`after=`); capture and restore
through the state format, files included; fresh data mounts and declared snapshot
and output directories. Absolute mounts use private directories through
`self.entry.path`. A driver made by `restored` belongs to the driver that made it, whose
`close` closes it too.

`Driver(..., check_restore=True)` captures after every batch and continues with an
instance restored from the capture, so that every open task is re-executed at every
boundary; it also runs an uninterrupted instance beside it and fails when the two
differ. `Driver.tasks` shows the open and queued tasks of coroutine handlers.

Not modelled: other instances and connections; safe time, bounds, lookahead and the
eager-advance policies; retries and failure classes; object
transport (objects stay in memory); credential variation; the conformance checks.

    def test_world_answers_a_move() -> None:
        with Driver(World, config=WorldConfig(max_turns=3)) as d:
            d.inject(World.move, Move(source="e2", target="e4"), at=1)
            d.run_until(2)
            assert [o.value.turn for o in d.outputs(World.observation)] == [0, 1]
            assert d.restored(d.capture()).state == d.state
"""

from __future__ import annotations

import dataclasses
import hashlib
import os
import shutil
import tempfile
import tomllib
import weakref
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path
from types import TracebackType
from typing import TYPE_CHECKING, Any, Literal, Self, cast

import awere_sdk._testing_directories as directory_state
from awere_sdk._component import (
    Component,
    In,
    Out,
    Pending,
    Request,
    Serve,
    class_port,
)
from awere_sdk._declarations import declared_of
from awere_sdk._duration import to_ticks
from awere_sdk._engine import DYNAMIC_INSTANCES_SCHEMA, Engine
from awere_sdk._errors import AuthorError
from awere_sdk._network import Fetched, FetchRequest
from awere_sdk._protocol.objects import MemoryObjectBackend, listed_objects
from awere_sdk._schemas import codec_of
from awere_sdk._tasks import TASK_PREFIX, TaskView
from awere_sdk._values import (
    ABSENT,
    Absent,
    Duration,
    Object,
    Value,
    place_objects,
    seconds,
    split_objects,
)
from awere_sdk._wire import host_protocol_1 as wire
from awere_sdk.canonical import JsonValue, canonical_bytes

if TYPE_CHECKING:
    from awere_sdk._runs._experiment import Experiment
    from awere_sdk._runs.cli_1 import RunResult

STEP_PREFIX = "~step-"


@dataclass(frozen=True)
class Emitted[T]:
    """An output decoded through the port's schema.

    Attributes:
        time: Logical delivery time in seconds.
    """

    time: Fraction
    value: T
    port: str
    to: str | None = None
    """The receiver the output names (`ctx.emit(..., to=)`), or None for fan-out."""


@dataclass(frozen=True)
class Sent[Q, R]:
    """A request sent by the component or queued by the test.

    Attributes:
        time: Logical time in seconds.
    """

    id: str
    port: str
    value: Q
    time: Fraction

    def _reply_type(self, value: R, /) -> None:
        """For type checkers: a reply is an `R`."""


@dataclass(frozen=True)
class Ended:
    """The end the component scheduled.

    Attributes:
        outcome: Component-defined outcome.
        reason: Explanation supplied by the component.
        time: Logical end time in seconds.
    """

    outcome: str
    reason: str
    time: Fraction


@dataclass
class Snapshot:
    """A capture that can be restored by the test driver.

    Attributes:
        entries: Captured state entries by name.
        objects: Captured object bytes by digest.
        time: Capture time in logical ticks.
        timers: Pending timers and their absolute due times in ticks.
        queued: Captured inputs with their due times and insertion order.
        sequence: Last input sequence number, including delivered inputs.
        sent: History of requests made by the component.
    """

    entries: dict[str, wire.SnapshotEntry]
    objects: dict[str, bytes]
    time: int
    timers: dict[str, int]
    queued: list[tuple[int, int, wire.Input]]
    sequence: int
    sent: list[Any] = field(default_factory=list, repr=False)
    """The requests that the component made so far (the driver's own records): the
    history that `requests` of a restored driver lists."""

    _directories: dict[str, directory_state.Node | None] = field(
        default_factory=dict, init=False, repr=False
    )
    """Snapshot and output directory trees, taken after the component capture."""


@dataclass
class _Output:
    time: int
    port: str
    value: object
    request_id: str | None
    reply_to: str | None
    receiver: str | None = None


def _reference(value: object) -> str | None:
    """The `reference` of a dynamic-instance request or reply value, if it has one."""
    found = value.get("reference") if isinstance(value, dict) else None
    return found if isinstance(found, str) else None


def _project_data(component: type) -> Path | None:
    """The `data/` directory of the SDK project that holds the component's module."""
    import sys

    module = sys.modules.get(component.__module__)
    path = getattr(module, "__file__", None)
    if path is None:
        return None
    for directory in Path(path).resolve().parents:
        pyproject = directory / "pyproject.toml"
        if pyproject.is_file():
            try:
                tool = tomllib.loads(pyproject.read_text(encoding="utf-8")).get(
                    "tool", {}
                )
            except (OSError, tomllib.TOMLDecodeError):
                return None
            return directory / "data" if "awere-sdk" in tool else None
    return None


def _remove_directories(directories: list[Path]) -> None:
    """Remove the driver's own directories (a `weakref.finalize` callback)."""
    for directory in directories:
        shutil.rmtree(directory, ignore_errors=True)
    directories.clear()


class Driver[C, S]:
    """An in-process test driver for one component instance.

    Examples:
        ```python
        with Driver(Counter, config=Config(start=0)) as driver:
            driver.run_until(1)
            assert driver.state == 1
        ```
    """

    _restoring: tuple[Snapshot, Any] | None = None

    def __init__(
        self,
        component: type[Component[C, S]],
        /,
        *,
        config: C,
        instance: str = "subject",
        seed: int = 0,
        priority: Sequence[str] = (),
        timebase: int = 1_000_000_000,
        start: Duration = 0,
        credentials: Mapping[str, str] | None = None,
        workdir: Path | None = None,
        data: Mapping[str, Path] | None = None,
        check_restore: bool = False,
        network: Callable[[FetchRequest], Fetched] | None = None,
    ) -> None:
        """Initialize and drive one component instance in this process.

        Args:
            component: Component class to instantiate.
            config: Initial configuration in the class's declared value form.
            instance: Name reported by the context and used in request IDs.
            seed: Same-instant shuffle seed. Injected times have microstep zero.
            priority: Senders to deliver first, in order, before shuffled senders.
            timebase: Number of logical ticks per second.
            start: Initial logical time in seconds.
            credentials: Explicit values by declared need name. Missing needs get synthetic
                values without reading the environment.
            workdir: Working directory. By default, the driver owns a temporary
                directory and removes it on close.
            data: Source directories by declared data name. Required bound data
                needs an entry. For packaged data, an entry overrides project data.
            check_restore: Restore after each batch and compare subsequent behavior
                against an uninterrupted instance.
            network: Optional handler that supplies responses to `Context.fetch`
                and `TaskContext.fetch`.

        Raises:
            AuthorError: If the component lacks a configuration schema, its data
                bindings or start time are invalid, or the configuration holds an object.
            SchemaError: If the configuration violates its schema.
        """
        _restore, self._restoring = self._restoring, None
        self.component_class = component
        if check_restore or _restore is not None:
            self._require_restorable()
        self.instance = instance
        self._seed = seed
        self._priority = tuple(priority)
        self.timebase = timebase
        self.check_restore = check_restore
        """Restore after every batch, and compare with an uninterrupted instance."""
        self._declared = declared_of(component)
        self._objects = MemoryObjectBackend()
        self._own_workdir = workdir is None
        self._closed = False
        self._data = data
        self._network = network
        self._bound_data: dict[Path, dict[str, str]] = {}
        self._mount_roots: dict[Path, Path] = {}
        self._own_dirs: list[Path] = []
        """The working directories that the driver made and removes."""
        # Removed by `close`, and also when the driver is collected or the interpreter
        # exits, so that a test that never closes its driver leaves no directory behind.
        self._cleanup = weakref.finalize(self, _remove_directories, self._own_dirs)
        self.workdir = (
            Path(tempfile.mkdtemp(prefix="awere-sdk-driver-"))
            if workdir is None
            else workdir
        )
        self.workdir.mkdir(parents=True, exist_ok=True)
        if self._own_workdir:
            self._own_dirs.append(self.workdir)
        self._copy_data(data)
        if _restore is not None:
            directory_state.restore(self._roots(self.workdir), _restore[0]._directories)
        needs = sorted(self._declared.credentials)
        given = dict(credentials or {})
        self._credentials = {
            name: given.get(name, f"synthetic-{instance}-{name}") for name in needs
        }
        self._engine = self._new_engine(self._objects)
        self._codec_config = self._engine.config_schema
        self._time = to_ticks(seconds(start), timebase).ticks
        self._timers: dict[str, int] = {}
        self._queue: list[tuple[int, int, wire.Input]] = []
        self._sequence = 0
        self._outputs: list[_Output] = []
        self._restored: list[Driver[C, S]] = []
        self.evidence: list[Value] = []
        self.views: list[tuple[str, bool, JsonValue]] = []
        """The views the component emitted, in order: `(format, sync, data)`."""
        self.ended: Ended | None = None
        environment = wire.Environment(scratch=str(self.workdir))
        if self._codec_config is None:
            raise AuthorError(f"{component.__qualname__} has no configuration schema")
        config_value = codec_of(self._codec_config).to_value(config)
        _, held = split_objects(config_value, "the configuration")
        if held:
            raise AuthorError("a configuration holds no object")
        self._shadow: tuple[Engine, MemoryObjectBackend, list[Value]] | None = None
        """With `check_restore`: the uninterrupted instance and its evidence."""
        if _restore is None:
            timers = self._initialize(self._engine, config_value, environment)
            for timer in timers:
                self._timers[timer.id] = timer.at
            if check_restore:
                shadow = self._side_engine()
                self._initialize(
                    shadow[0], config_value, wire.Environment(scratch=str(shadow[2]))
                )
                self._shadow = (shadow[0], shadow[1], [])
        else:
            snapshot, _ = _restore
            for digest, held in snapshot.objects.items():
                self._objects.objects[digest] = held
            self._time = snapshot.time
            self._timers = dict(snapshot.timers)
            self._queue = list(snapshot.queued)
            self._outputs = [dataclasses.replace(o) for o in snapshot.sent]
            self._sequence = snapshot.sequence
            refused = self._restore_into(
                self._engine, snapshot, config_value, environment
            )
            if refused is not None:
                self.close()  # the refused driver's directories go too
                raise AuthorError(f"the component refused the snapshot: {refused}")
            if check_restore:
                engine, objects, directory = self._side_engine(snapshot)
                objects.objects.update(snapshot.objects)
                refused = self._restore_into(
                    engine,
                    snapshot,
                    config_value,
                    wire.Environment(scratch=str(directory)),
                )
                assert refused is None, refused
                self._shadow = (engine, objects, [])

    def _new_engine(
        self, objects: MemoryObjectBackend, directory: Path | None = None
    ) -> Engine:
        engine = Engine(
            self.component_class(),
            self.instance,
            features=frozenset({"directed_delivery", "wake_on"}),
            objects=objects,
            network=self._network,
        )
        engine.data_mounts = self._bound_data[
            self.workdir if directory is None else directory
        ]
        engine.absolute_root = self._mount_roots.get(
            directory or self.workdir, Path("/")
        )
        engine.credentials = dict(self._credentials)
        return engine

    def _roots(self, workdir: Path) -> dict[str, Path]:
        return {
            path: self._mount_roots[workdir] if path.startswith("/") else workdir
            for path in (
                *self._declared.snapshot_directories,
                *self._declared.output_directories,
            )
        }

    def _side_engine(
        self, snapshot: Snapshot | None = None
    ) -> tuple[Engine, MemoryObjectBackend, Path]:
        """An engine with its own objects and working directory (data copied)."""
        directory = Path(tempfile.mkdtemp(prefix="awere-sdk-driver-"))
        self._own_dirs.append(directory)
        self._copy_data(self._data, directory)
        if snapshot is not None:
            directory_state.restore(self._roots(directory), snapshot._directories)
        objects = MemoryObjectBackend()
        objects.objects.update(self._objects.objects)
        return self._new_engine(objects, directory), objects, directory

    def _initialize(
        self, engine: Engine, config: object, environment: wire.Environment
    ) -> list[wire.Timer]:
        return engine.initialize(
            wire.InitializeBody(
                config=cast(JsonValue, config),
                environment=environment,
                t0=self._time,
                timebase=self.timebase,
            )
        )

    def _restore_into(
        self,
        engine: Engine,
        snapshot: Snapshot,
        config: object,
        environment: wire.Environment,
    ) -> str | None:
        return engine.restore(
            wire.RestoreBody(
                config=cast(JsonValue, config),
                environment=environment,
                t=snapshot.time,
                timebase=self.timebase,
                snapshot=wire.Snapshot(entries=dict(snapshot.entries)),
            )
        )

    def _copy_data(
        self, data: Mapping[str, Path] | None, workdir: Path | None = None
    ) -> None:
        workdir = self.workdir if workdir is None else workdir
        project = _project_data(self.component_class)
        self._bound_data[workdir] = {}
        for name, entry in self._declared.data.items():
            source = (data or {}).get(name)
            if entry.bound and source is not None:
                if not Path(source).is_dir():
                    raise AuthorError(f"bound data entry {name!r} needs a directory")
                self._bound_data[workdir][name] = str(Path(source).resolve())
                continue
            if entry.bound and not entry.optional:
                raise AuthorError(
                    f"required bound data entry {name!r} needs Driver(data=)"
                )
            if source is None and project is not None:
                source = project / name
            if entry.bound:
                if source is None or not Path(source).is_dir():
                    raise AuthorError(
                        f"optional bound data entry {name!r} has no default data part"
                    )
                directory = Path(
                    tempfile.mkdtemp(prefix="awere-sdk-data-", dir=workdir.parent)
                )
                self._own_dirs.append(directory)
                target = directory / name
                shutil.copytree(source, target, symlinks=False)
                self._bound_data[workdir][name] = str(target.resolve())
                continue
            if entry.mount.startswith("/"):
                if workdir not in self._mount_roots:
                    root = Path(tempfile.mkdtemp(prefix="awere-sdk-mounts-"))
                    self._mount_roots[workdir] = root
                    self._own_dirs.append(root)
                target = self._mount_roots[workdir] / entry.mount.lstrip("/")
            else:
                target = workdir / entry.mount
            if source is None or not Path(source).is_dir():
                continue
            if target.exists():
                shutil.rmtree(target)
            shutil.copytree(source, target, symlinks=False)

    # What the test reads ------------------------------------------------------------

    @property
    def now(self) -> Fraction:
        """The current logical time in seconds."""
        return Fraction(self._time, self.timebase)

    @property
    def state(self) -> S:
        """The component's state after the last call."""
        return self._engine.component.state

    def snapshot(self) -> S:
        """Read the state in the form a restore receives.

        The driver encodes and decodes the component's `snapshot()` result
        without advancing its capture baseline.

        Returns:
            The decoded state for comparison across a capture and restore.

        Raises:
            AuthorError: If the snapshot cannot be encoded.
        """
        return cast(S, self._engine.snapshot_value())

    @property
    def component(self) -> Component[C, S]:
        """The component instance (read-only: the driver owns it)."""
        return self._engine.component

    @property
    def waiting(self) -> frozenset[str] | Literal["timers"] | None:
        """The component's wait after the last call.

        `None` means no wait, `"timers"` means a timer wait, and a set of
        request IDs means a reply wait. The remaining inputs stay held until
        the wait ends.
        """
        kind, released = self._held()
        if kind == "timers":
            return "timers"
        return released if kind == "replies" else None

    @property
    def timers(self) -> Mapping[str, Fraction]:
        """The pending timers of the component, by wire name (`name` or `name/key`)."""
        return {
            name: Fraction(at, self.timebase)
            for name, at in sorted(self._timers.items())
            if not name.startswith((STEP_PREFIX, TASK_PREFIX))
        }

    @property
    def tasks(self) -> tuple[TaskView, ...]:
        """The open tasks and queued triggers after the last call.

        The open tasks include what each task waits for. Queued triggers appear
        after the open tasks of a serial component.
        """
        return self._engine.tasks.views()

    def outputs[T](self, port: Out[T], /, *, to: str | None = None) -> list[Emitted[T]]:
        """Read the outputs emitted on a port in order.

        The driver accepts directed receiver names other than `awere`.
        Conformance checks and runs validate the connections. Use
        `inject(..., sender="awere")` to simulate a run-spec injection.

        Args:
            port: Output port read through the component class.
            to: Filter for an explicit receiver. By default, include all outputs.

        Returns:
            The decoded outputs with times and receiver names.

        Raises:
            AuthorError: If the port is invalid or a referenced object is missing.
            SchemaError: If an output cannot be decoded through the port schema.
        """
        declaration = class_port(self.component_class, port, Out)
        return [
            self._emitted(o)
            for o in self._outputs
            if o.port == declaration.name and (to is None or o.receiver == to)
        ]

    def requests[Q, R](self, port: Request[Q, R], /) -> list[Sent[Q, R]]:
        """Read the component's outbound requests in order.

        Args:
            port: Request port read through the component class.

        Returns:
            Request handles that can be passed to `reply`.

        Raises:
            AuthorError: If the port is invalid or a referenced object is missing.
            SchemaError: If a request cannot be decoded through the port schema.
        """
        declaration = class_port(self.component_class, port, Request)
        return [
            Sent(
                o.request_id or "",
                o.port,
                self._emitted(o).value,
                Fraction(o.time, self.timebase),
            )
            for o in self._outputs
            if o.port == declaration.name and o.request_id is not None
        ]

    def replies[R](self, sent: Sent[Any, R], /) -> list[Emitted[R]]:
        """Read the component's replies to a test request.

        Args:
            sent: The request returned by `Driver.request`.

        Returns:
            Decoded replies in emission order.
        """
        return [self._emitted(o) for o in self._outputs if o.reply_to == sent.id]

    # What the test does -------------------------------------------------------------

    def _at(self, at: Duration | None) -> int:
        if at is None:
            return self._time
        ticks = to_ticks(seconds(at), self.timebase).ticks
        if ticks < self._time:
            raise AuthorError(f"{at} is before the driver's time {self.now}")
        return ticks

    def _queue_input(
        self,
        port: str,
        value: object,
        at: int,
        sender: str,
        reply_to: str | None = None,
        reference: str | None = None,
    ) -> str:
        schema = self._declared.ports[port].schema
        encoded = codec_of(schema).to_value(value)
        if reference is not None and isinstance(encoded, dict):
            encoded = {**encoded, "reference": reference}
        plain, objects = split_objects(encoded, f"the input on {port!r}")
        for _, item in objects:
            self._objects.add(item.data, item.media_type)
            if self._shadow is not None:
                self._shadow[1].add(item.data, item.media_type)
        self._sequence += 1
        identifier = f"test-{self._sequence}"
        self._queue.append(
            (
                at,
                self._sequence,
                wire.Input(
                    id=identifier,
                    port=port,
                    value=plain,
                    sender=sender,
                    stamp=at,
                    effective=at,
                    reply_to=reply_to,
                    object_pointers=tuple(pointer for pointer, _ in objects),
                ),
            )
        )
        return identifier

    def inject[T](
        self,
        port: In[T],
        value: T,
        /,
        *,
        at: Duration | None = None,
        sender: str = "test",
    ) -> None:
        """Queue a value on a component input port.

        Args:
            port: Input port read through the component class.
            value: Message that conforms to the input port's schema.
            at: Absolute time in logical seconds. Defaults to the current time.
            sender: Sender name seen by the component. Use `"awere"` for a run-spec injection.

        Raises:
            AuthorError: If the port or time is invalid.
            SchemaError: If the value violates the input schema.
        """
        declaration = class_port(self.component_class, port, In)
        self._queue_input(declaration.name, value, self._at(at), sender)

    def request[Q, R](
        self,
        port: Serve[Q, R],
        value: Q,
        /,
        *,
        at: Duration | None = None,
        sender: str = "test",
    ) -> Sent[Q, R]:
        """Queue a request to a served port.

        Args:
            port: Served port read through the component class.
            value: Request payload that conforms to the served port's request schema.
            at: Absolute time in logical seconds. Defaults to the current time.
            sender: Sender name seen by the component, defaulting to `"test"`.

        Returns:
            A handle to pass to `Driver.replies`.

        Raises:
            AuthorError: If the port or time is invalid.
            SchemaError: If the value violates the request schema.
        """
        declaration = class_port(self.component_class, port, Serve)
        when = self._at(at)
        identifier = self._queue_input(declaration.name, value, when, sender)
        return Sent(identifier, declaration.name, value, Fraction(when, self.timebase))

    def reply[R](
        self, sent: Sent[Any, R], value: R, /, *, at: Duration | None = None
    ) -> None:
        """Queue an answer to a request the component made.

        Args:
            sent: Open request returned by `Driver.requests`.
            value: Reply payload that conforms to the request port's reply schema.
            at: Absolute time in logical seconds. Defaults to the current time.

        Raises:
            AuthorError: If the request is unknown, closed, or already has a
                queued reply, or the time is invalid.
            SchemaError: If the value violates the reply schema.
        """
        reply_port = None
        for declaration in self._declared.request_ports.items():
            if declaration[1] == sent.port:
                reply_port = declaration[0]
        if reply_port is None:
            raise AuthorError(f"{sent.port!r} is not a request port of the component")
        # A reply that matches no open request would be held for ever: refuse it.
        open_requests = self._engine.state.requests
        if sent.id not in open_requests:
            listed = ", ".join(sorted(open_requests)) or "none"
            raise AuthorError(
                f"{sent.id!r} is not an open request of the component (open: {listed});"
                " reply to a request from `requests(...)` that has no reply yet"
            )
        reference = self._reference_of(sent, reply_port)
        if any(
            item.port == reply_port
            and (
                item.reply_to == sent.id
                or (reference is not None and _reference(item.value) == reference)
            )
            for _, _, item in self._queue
        ):
            raise AuthorError(
                f"the request {sent.id!r} has a reply already, which is not yet"
                " delivered; a request gets one reply"
            )
        # The framework answers a dynamic-instance request with the request's `reference`
        # and no `reply_to` (S3 3.8); a request without a reference gets no reference.
        by_reference = (
            self._declared.ports[reply_port].schema.id == DYNAMIC_INSTANCES_SCHEMA
        )
        self._queue_input(
            reply_port,
            value,
            self._at(at),
            "awere" if by_reference else "test",
            reply_to=None if by_reference else sent.id,
            reference=reference if by_reference else None,
        )

    def _reference_of(self, sent: Sent[Any, Any], reply_port: str) -> str | None:
        """The `reference` that the request carried when the component sent it, if the
        reply port answers by reference."""
        if self._declared.ports[reply_port].schema.id != DYNAMIC_INSTANCES_SCHEMA:
            return None
        for output in self._outputs:
            if output.request_id == sent.id:
                return _reference(output.value)
        return None

    # Running -----------------------------------------------------------------------

    def _held(self) -> tuple[str | None, frozenset[str]]:
        """The kind of wait the component asserts (None, timers or replies)."""
        waiting = self._engine.state.waiting
        if waiting is None:
            return None, frozenset()
        if "timers" in waiting:
            return "timers", frozenset()
        return "replies", frozenset(waiting["replies"])

    @staticmethod
    def _eligible(item: wire.Input, kind: str | None, released: frozenset[str]) -> bool:
        if kind is None:
            return True
        return kind == "replies" and item.reply_to in released

    def _next(self) -> int | None:
        """The time of the next batch; never before the driver's time (an input that
        a wait held takes effect when it is released, S4 4.5.2)."""
        kind, released = self._held()
        times = list(self._timers.values())
        times += [
            at for at, _, item in self._queue if self._eligible(item, kind, released)
        ]
        return max(min(times), self._time) if times else None

    def _input_order(self, item: wire.Input) -> tuple[int, int, bytes]:
        """S4 4.7.2 uses the original stamp even when a wait collapses batches."""
        if item.sender in self._priority:
            return item.stamp, self._priority.index(item.sender), b""
        encoded = canonical_bytes(
            [self._seed, self.instance, item.stamp, 0, item.sender]
        )
        return item.stamp, len(self._priority), hashlib.sha256(encoded).digest()

    def step(self) -> bool:
        """Run the next due batch.

        Returns:
            Whether a batch ran. Returns `False` after the component ends or
            when no batch is due.

        Raises:
            AuthorError: If a component effect violates the SDK contract or
                `check_restore` detects a restore discrepancy.
        """
        if self.ended is not None:
            return False
        due = self._next()
        if due is None:
            return False
        kind, released = self._held()
        timers = sorted(
            (
                wire.Timer(at=at, id=name)
                for name, at in self._timers.items()
                if at <= due
            ),
            key=lambda t: (t.at, t.id),
        )
        for timer in timers:
            del self._timers[timer.id]
        # A matching reply releases the held inputs into its batch, and a timer batch
        # those that a wait on timers held (S4 4.5.2 items 1 and 2): the inputs at or
        # before the batch's time, effective at it.
        releasing = (kind == "timers" and bool(timers)) or (
            kind == "replies"
            and any(
                at <= due and item.reply_to in released for at, _, item in self._queue
            )
        )
        inputs: list[wire.Input] = []
        rest: list[tuple[int, int, wire.Input]] = []
        for entry in self._queue:
            at, _, item = entry
            if at <= due and (self._eligible(item, kind, released) or releasing):
                inputs.append(dataclasses.replace(item, effective=due))
            else:
                rest.append(entry)
        # Queue order preserves each sender's emissions across holds and restores.
        inputs.sort(key=self._input_order)
        self._queue = rest
        self._time = max(self._time, due)
        body = wire.AdvanceBody(
            execution=f"driver-{self._sequence}-{self._time}",
            t=self._time,
            bound=wire.BoundTime(at=self._time),
            timers_due=tuple(timers),
            inputs=tuple(inputs),
        )
        recorded = len(self.evidence)
        result = self._engine.advance(body, evidence=self._evidence, view=self._view)
        unknown = next(
            (output for output in result.outputs if output.receiver == "awere"), None
        )
        if unknown is not None:
            raise AuthorError(
                f"output_receiver_unknown: 'awere' has no connection from "
                f"{self.instance}.{unknown.port}\n"
                "  fix: omit `to=` when the input is a framework injection"
            )
        if self._shadow is not None:
            self._compare(body, result, self.evidence[recorded:])
        changes = result.timers or wire.TimerChanges()
        for name in changes.cancel:
            self._timers.pop(name, None)
        for timer in changes.set:
            self._timers[timer.id] = timer.at
        for output in result.outputs:
            value = place_objects(
                output.value,
                [
                    (pointer, self._object(reference))
                    for pointer, reference in listed_objects(
                        output.value, output.object_pointers
                    )
                ],
            )
            self._outputs.append(
                _Output(
                    result.t_end or self._time,
                    output.port,
                    value,
                    output.request_id,
                    output.reply_to,
                    output.receiver,
                )
            )
        if result.end is not None:
            self.ended = Ended(
                result.end.outcome,
                result.end.reason,
                Fraction(result.t_end or self._time, self.timebase),
            )
        elif self.check_restore:
            self._reincarnate()
        return True

    def _compare(
        self, body: wire.AdvanceBody, result: wire.AdvancedBody, evidence: list[Value]
    ) -> None:
        """The batch on the uninterrupted instance must give the same result."""
        assert self._shadow is not None
        engine, objects, records = self._shadow
        start = len(records)

        def sink(record: object, pointers: Any) -> None:
            found = [
                (
                    pointer,
                    Object(objects.objects[reference.digest], reference.media_type),
                )
                for pointer, reference in listed_objects(
                    cast(JsonValue, record), pointers
                )
            ]
            records.append(cast(Value, place_objects(record, found)))

        try:
            expected = engine.advance(body, evidence=sink, view=lambda *_: None)
        except Exception as error:
            raise AuthorError(
                f"check_restore: the batch at {self.now} s failed on the uninterrupted"
                f" instance ({type(error).__name__}: {error}) but not on the restored one"
            ) from error

        def comparison(
            answer: wire.AdvancedBody, backend: MemoryObjectBackend, events: list[Value]
        ) -> dict[str, object]:
            # The wire encoding includes object pointers and references. Also compare
            # the bytes actually held on each side, including those in evidence.
            fields = wire.BINDING.to_value(answer)
            values: dict[str, object] = {
                name: canonical_bytes(fields.get(key))
                for key, name in (
                    ("outputs", "outputs"),
                    ("timers", "timers"),
                    ("end", "end"),
                    ("t_end", "end time"),
                    ("wake_on", "waits"),
                )
            }
            values["outputs"] = (
                values["outputs"],
                [
                    backend.objects[ref.digest]
                    for output in answer.outputs
                    for _, ref in listed_objects(output.value, output.object_pointers)
                ],
            )
            plain, held = split_objects(events, "the evidence")
            values["evidence"] = (canonical_bytes(plain), held)
            return values

        ours = comparison(result, self._objects, evidence)
        theirs = comparison(expected, objects, records[start:])
        differs = [name for name in ours if ours[name] != theirs[name]]
        if differs:
            raise AuthorError(
                f"check_restore: the batch at {self.now} s differs ({', '.join(differs)})"
                " between the instance restored after the previous batch and an"
                " uninterrupted one. A restore changed what the component does: a value"
                " that re-execution cannot reproduce (uuid, os.urandom, the wall clock,"
                " retry jitter, an unseeded random) or state that the capture does not"
                " keep"
            )

    def _reincarnate(self) -> None:
        """Capture, and continue with an instance restored from the capture."""
        snapshot = self.capture()
        engine, objects, directory = self._side_engine(snapshot)
        objects.objects.update(snapshot.objects)
        refused = self._restore_into(
            engine,
            snapshot,
            self._engine.state.config,
            wire.Environment(scratch=str(directory)),
        )
        if refused is not None:
            raise AuthorError(
                f"check_restore: the restore after the batch at {self.now} s was refused:"
                f" {refused}"
            )
        old, old_directory = self._engine, self.workdir
        old.close("restored")
        self._engine, self._objects, self.workdir = engine, objects, directory
        self._bound_data.pop(old_directory, None)
        root = self._mount_roots.pop(old_directory, None)
        if root is not None:
            self._own_dirs.remove(root)
            shutil.rmtree(root, ignore_errors=True)
        if old_directory in self._own_dirs:
            self._own_dirs.remove(old_directory)
            shutil.rmtree(old_directory, ignore_errors=True)

    def _object(self, reference: wire.ObjectReference) -> Object:
        data = self._objects.objects.get(reference.digest)
        if data is None:
            raise AuthorError(f"object {reference.digest} is not held")
        return Object(data, reference.media_type)

    def _view(self, format: str, sync: bool, data: object) -> None:
        self.views.append((format, sync, cast(JsonValue, data)))

    def _evidence(self, record: object, pointers: Any) -> None:
        objects = [
            (pointer, self._object(reference))
            for pointer, reference in listed_objects(cast(JsonValue, record), pointers)
        ]
        self.evidence.append(cast(Value, place_objects(record, objects)))

    def _emitted(self, output: _Output) -> Emitted[Any]:
        schema = self._declared.ports[output.port].schema
        value = codec_of(schema).from_value(output.value)
        time = Fraction(output.time, self.timebase)
        return Emitted(time, value, output.port, output.receiver)

    def run_until(self, time: Duration, /) -> None:
        """Run batches through the given logical time.

        Args:
            time: Inclusive time limit in logical seconds. The clock advances
                at least to this time, even if no batch runs.

        Raises:
            AuthorError: If the time is invalid or a batch fails an SDK check.
        """
        limit = to_ticks(seconds(time), self.timebase).ticks
        while self.ended is None:
            due = self._next()
            if due is None or due > limit:
                break
            self.step()
        self._time = max(self._time, limit)

    def run(self, *, max_batches: int = 10_000) -> None:
        """Run batches until the component ends or no batch is due.

        Args:
            max_batches: Maximum number of steps before the driver raises.
                Allow a step to observe that no further batch is due.

        Raises:
            AuthorError: If the batch limit is reached or a batch fails an SDK check.
        """
        for _ in range(max_batches):
            if not self.step():
                return
        raise AuthorError(f"the component was still busy after {max_batches} batches")

    # Snapshots ---------------------------------------------------------------------

    def _require_restorable(self) -> None:
        if not self.component_class.restorable:
            raise AuthorError(
                f"{self.component_class.__qualname__} declares restorable = False;"
                " set restorable = True to capture or restore snapshots"
            )

    def capture(self) -> Snapshot:
        """Capture the component at the current time.

        Returns:
            The snapshot, objects, timers and queued inputs needed for `restored`.

        Raises:
            AuthorError: If the component's snapshot cannot be encoded.
        """
        self._require_restorable()
        entries = self._engine.capture()
        snapshot = Snapshot(
            dict(entries),
            dict(self._objects.objects),
            self._time,
            dict(self._timers),
            list(self._queue),
            self._sequence,
            [o for o in self._outputs if o.request_id is not None],
        )
        snapshot._directories = directory_state.capture(
            self._roots(self.workdir), list(self._credentials.values())
        )
        return snapshot

    def restored(
        self, snapshot: Snapshot, /, *, config: C | Absent = ABSENT
    ) -> Driver[C, S]:
        """Restore a captured instance in a new driver.

        The restored driver uses a new working directory. Closing this driver
        also closes the restored one.

        Args:
            snapshot: Capture with the pending timers and inputs to restore.
            config: Replacement configuration, like a derive's `set_config`.
                Omission reuses this driver's configuration. Pass `None` to
                derive to JSON null when the schema accepts it.

        Returns:
            The driver for the restored instance.

        Raises:
            AuthorError: If the component refuses the snapshot.
            SchemaError: If the configuration violates its schema.
        """
        self._require_restorable()
        if isinstance(config, Absent):
            previous = self._engine.state.config
            assert self._codec_config is not None
            config = codec_of(self._codec_config).from_value(previous)
        restored = Driver.__new__(Driver)
        restored._restoring = (snapshot, None)
        restored.__init__(
            self.component_class,
            config=config,  # type: ignore[arg-type]
            instance=self.instance,
            seed=self._seed,
            priority=self._priority,
            timebase=self.timebase,
            credentials=dict(self._engine.credentials),
            data=self._data,
            check_restore=self.check_restore,
            network=self._network,
        )
        self._restored.append(restored)
        return restored

    def close(self) -> None:
        """Close the component and clean up directories owned by the driver.

        This also closes drivers created by `restored`. Closing again has no effect.
        """
        while self._restored:
            self._restored.pop().close()
        if self._closed:
            return
        self._closed = True
        self._engine.close("closed")
        if self._shadow is not None:
            self._shadow[0].close("closed")
        self._cleanup()

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        trace: TracebackType | None,
    ) -> None:
        self.close()


# Packing, a scratch experiment and the run result, for tests that run the real `awere`.


@dataclass(frozen=True)
class Packed:
    """Paths within the release written by `pack`."""

    components: Mapping[str, Path]
    """The component packages, by component name (`out/components/<name>`)."""
    schemas: Path | None
    """The directory of schema documents (`out/schemas`), when present."""
    warnings: tuple[str, ...] = ()

    def packages(self) -> list[Path]:
        """The release to install, if the pack wrote one."""
        if self.schemas is not None:
            return [self.schemas.parent]
        if self.components:
            return [next(iter(self.components.values())).parent.parent]
        return []


_PACKED: dict[
    tuple[Path, tuple[str, ...], Path, bool, tuple[str, ...], Path],
    tuple[Packed, bytes],
] = {}


def _release_identity(target: Path) -> bytes | None:
    try:
        return hashlib.sha256((target / "awere-release.json").read_bytes()).digest()
    except OSError:
        return None


def pack(
    project: os.PathLike[str] | str,
    *entries: str,
    out: os.PathLike[str] | str | None = None,
    awere: str | Sequence[str] | None = None,
    cache: os.PathLike[str] | str | None = None,
    gzip: bool = False,
) -> Packed:
    """Pack a release in process, for a test.

    `project` is a project directory (or a directory inside one). `out` defaults to the
    project's `build/`. `awere` is found by the rule of `awere_sdk.runs`: the command
    you name, else the `awere` beside `sys.executable`, else `PATH`; no `PATH` set-up
    is needed. A refusal is raised as `awere_sdk.runs.Refused`'s base, the SDK's
    `Refused`.

    The process remembers the result by project, entries, output directory,
    framework command, cache and `gzip`. It assumes the sources stay the same.
    It packs again if a package disappears or the release manifest changes.

    Args:
        project: SDK project directory or a directory inside it.
        *entries: Entry points in `MODULE:CLASS` form. Defaults to the project component list.
        out: Output directory, defaulting to the project's `build/`.
        awere: Command override, as for `Experiment`.
        cache: Optional cache directory for packing.
        gzip: Whether to compress the component bundle and data parts.

    Returns:
        Package paths and any packing warnings.

    Raises:
        Refused: If the SDK authoring tools refuse to pack the project.
    """
    from awere_sdk._authoring import build
    from awere_sdk._authoring.framework import find_awere
    from awere_sdk._authoring.project import default_cache, find_project

    root = find_project(Path(project), f"packing {project}")
    entries = entries or root.components
    target = Path(out) if out is not None else root.root / "build"
    command = find_awere(awere, f"packing {', '.join(entries)}")
    selected = Path(cache) if cache is not None else default_cache()
    key = (
        root.root,
        tuple(entries),
        target.resolve(),
        gzip,
        command.command,
        selected.resolve(),
    )
    cached = _PACKED.get(key)
    known = (
        cached[0]
        if cached and cached[1] == _release_identity(target) and not target.is_symlink()
        else None
    )
    if known is not None and all(
        p.is_dir()
        for p in [
            *known.components.values(),
            *([known.schemas] if known.schemas else []),
        ]
    ):
        return known
    written, schemas, warnings = build.pack(
        root,
        list(entries),
        target,
        command,
        selected,
        gzip=gzip,
    )
    packed = Packed({p.name: p for p in written}, schemas, tuple(warnings))
    for previous in [memo for memo in _PACKED if memo[2] == key[2]]:
        del _PACKED[previous]
    if (identity := _release_identity(target)) is not None:
        _PACKED[key] = packed, identity
    return packed


def scratch_experiment(
    root: os.PathLike[str] | str,
    install: Sequence[Packed | os.PathLike[str] | str] = (),
    *,
    project: os.PathLike[str] | str | None = None,
    awere: str | Sequence[str] | None = None,
    views: str | None = None,
    backend: str | None = None,
    allow_environment_mismatch: bool = False,
) -> Experiment:
    """Create a test experiment in `root/experiment`.

    Args:
        root: Parent directory of the experiment.
        install: Releases, component packages or `Packed` results to install in order.
        project: Optional SDK project to pack in scratch and install as a release.
            Its versioned component names then resolve in plans and runs.
        awere: Command override, as for `Experiment`.
        views: Default view policy for the experiment's run commands.
        backend: Default containment backend for run commands.
        allow_environment_mismatch: Allow image-declaring components to
            run at debug containment.

    Returns:
        The initialized experiment with the requested packages installed.

    Raises:
        Refused: If initialization or installation is refused.
        AwereError: If a command fails to produce a usable result.
    """
    from awere_sdk._runs._experiment import Experiment

    path = Path(root)
    if project is not None:
        packed = pack(project, out=path / "build", awere=awere)
        install = (packed, *install)
    experiment = Experiment.init(
        path / "experiment",
        awere=awere,
        views=views,
        backend=backend,
        allow_environment_mismatch=allow_environment_mismatch,
    )
    for item in install:
        for package in item.packages() if isinstance(item, Packed) else [item]:
            experiment.install(package)
    return experiment


def assert_succeeded(result: RunResult) -> None:
    """Fail the test unless the run succeeded.

    The `AssertionError` lists each failure (instance, class, finder, code, message,
    diagnosis, and the call it belongs to) and the tail of each host's standard error.
    """
    if result.state == "succeeded":
        return
    lines = [f"run {result.run_id} {result.state}, not succeeded"]
    if result.hold is not None:
        reason = result.hold.reason
        lines.append(
            f"  hold: {result.hold.kind}: {reason.code}: {reason.stopped}; why:"
            f" {reason.why}; fix: {reason.fix}"
        )
    for instance, failure in sorted(result.failures.items()):
        call = (
            ""
            if failure.call is None
            else f" in {failure.call.kind}"
            + (f" {failure.call.execution}" if failure.call.execution else "")
        )
        lines.append(
            f"  failure of {instance}: {failure.class_} (found by {failure.finder})"
            f"{call}"
        )
        if failure.code is not None:
            lines.append(f"    code: {failure.code}")
        lines.append(f"    message: {failure.message}")
        if failure.component_diagnosis is not None:
            lines.append(f"    diagnosis: {failure.component_diagnosis!r}")
    for instance, log in sorted(result.logs.items()):
        if log.stderr_tail:
            status = "" if log.exit_status is None else f" (exit {log.exit_status})"
            lines.append(f"  host log of {instance}{status}, last lines of stderr:")
            lines.extend(f"    | {line}" for line in log.stderr_tail[-20:])
    raise AssertionError("\n".join(lines))


__all__ = [
    "Driver",
    "Emitted",
    "Ended",
    "Packed",
    "Pending",
    "Sent",
    "Snapshot",
    "TaskView",
    "assert_succeeded",
    "pack",
    "scratch_experiment",
]
