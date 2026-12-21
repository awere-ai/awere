"""An in-process `Hosts` over the scheduler harness components, with faults.

`FakePool` hosts the harness's deterministic components (`schedule_harness.Sdk`
and friends). A host's snapshot is the component's whole state, encoded with
type tags so that tuples, steps and wake conditions come back exactly. Calls
yield to the event loop a seeded random number of times, so that completion
orders vary with the seed.

Faults (`Fault`) inject the failure classes of S5 5.12 at a chosen call or
operation: a component error, a lost host, a hang (which the pool's watchdog,
with the limits of the host's `Launch`, turns into `watchdog_timeout`), a protocol violation reported by the
host, a result the scheduler's checks refuse, a launch failure, a refused
snapshot, a capture error, and nondeterminism (outputs that differ on every
host, so that a replay diverges).
"""

from __future__ import annotations

import asyncio
import random
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass, field, fields, is_dataclass
from fractions import Fraction
from typing import cast

from awere.attempt.changes import Change, Rebind, SetConfig, Settings, policy_settings
from awere.attempt.hosts import (
    Answer,
    Captured,
    Containment,
    HostFailure,
    HostLog,
    Launch,
    MeasuredClock,
    NetworkPackages,
    Outputs,
    Restored,
    RestoreRefused,
)
from awere.attempt.policy import InstancePolicy, RunPolicy
from awere.attempt.preparation import Planned
from awere.attempt.snapshots import (
    Entries,
    JsonEntry,
    SnapshotValue,
    UnchangedEntry,
    entry_id,
)
from awere.base.canonical import JsonValue, canonical_bytes
from awere.base.lock.defaults import DEFAULT_WATCHDOG
from awere.lock.lock import (
    Lock,
    LockedComponent,
    LockedConnection,
    LockedDuration,
    LockedDynamicGroup,
    LockedEnd,
    LockedInjection,
    LockedInstance,
    LockedLaunch,
    LockedOrder,
)
from awere.lock.runspec import OrderVariant
from awere.schedule import model as sched_model
from awere.schedule.engine import InstanceAdded
from awere.schedule.model import (
    CallRequest,
    End,
    Output,
    Result,
    ScheduleSpec,
    TimerSet,
    WakeOnReplies,
    WakeOnTimers,
)
from tests.support import schedule_harness
from tests.support.schedule_harness import Component, Sdk, Step

ZERO = "sha256:" + "0" * 64


def digest(text: str) -> str:
    import hashlib

    return "sha256:" + hashlib.sha256(text.encode()).hexdigest()


# Typed encoding of component state ------------------------------------------------

_TYPES: dict[str, type] = {
    "Step": Step,
    "Output": Output,
    "TimerSet": TimerSet,
    "End": End,
    "WakeOnReplies": WakeOnReplies,
    "WakeOnTimers": WakeOnTimers,
}


def encode(value: object) -> object:
    """A portable encoding that keeps tuples, frozensets and dataclasses."""
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, tuple):
        return {"$t": [encode(v) for v in value]}
    if isinstance(value, frozenset):
        return {"$fs": sorted((encode(v) for v in value), key=repr)}
    if isinstance(value, list):
        return [encode(v) for v in value]
    if isinstance(value, dict):
        return {"$d": [[encode(k), encode(v)] for k, v in value.items()]}
    if is_dataclass(value) and type(value).__name__ in _TYPES:
        return {
            "$c": type(value).__name__,
            "f": {f.name: encode(getattr(value, f.name)) for f in fields(value)},
        }
    raise TypeError(f"cannot encode {value!r}")


def decode(value: object) -> object:
    if isinstance(value, list):
        return [decode(v) for v in value]
    if not isinstance(value, dict):
        return value
    if "$t" in value:
        return tuple(decode(v) for v in value["$t"])
    if "$fs" in value:
        return frozenset(decode(v) for v in value["$fs"])
    if "$d" in value:
        return {decode(k): decode(v) for k, v in value["$d"]}  # type: ignore[misc]
    if "$c" in value:
        kind = _TYPES[cast(str, value["$c"])]
        return kind(**{k: decode(v) for k, v in cast(dict, value["f"]).items()})
    raise TypeError(f"cannot decode {value!r}")


def component_state(component: Component) -> object:
    """The state of a harness component, as a portable value."""
    if isinstance(component, Sdk):
        return encode(
            {
                "state": component.state,
                "pending": component.pending,
                "steps": component.steps,
                "live": component.live,
                "waiting": component.waiting,
            }
        )
    raise TypeError(f"{type(component).__name__} has no snapshot")


def load_state(component: Component, value: object) -> None:
    assert isinstance(component, Sdk)
    data = cast(dict, decode(value))
    component.state = data["state"]
    component.pending = dict(data["pending"])
    component.steps = data["steps"]
    component.live = dict(data["live"])
    component.waiting = data["waiting"]


# Faults ----------------------------------------------------------------------------


@dataclass
class Fault:
    """A failure injected at the n-th live call of an instance (counted over hosts),
    or at an operation (`launch`, `initialize`, `restore`, `capture`).

    `kind` is `component_error`, `host_lost`, `hang` (the call never returns; the
    watchdog limit of the host ends it), `overrun` (the call exceeds its limit at once,
    for a test whose outcome must not depend on how fast the machine is),
    `protocol_violation`,
    `bad_result`, `launch_failure`, `refuse_restore`, `objects_unavailable` (the
    framework could not serve an object of the snapshot) or `capture_error`.
    `times` is how many times in a row it fires (retries included).
    """

    instance: str
    kind: str = "component_error"
    call: int | None = 1
    operation: str = "call"
    times: int = 1
    uncertain: bool = False
    repeats: str = ""
    validity: bool = False
    fired: int = 0


@dataclass
class FakeHost:
    launch: Launch
    component: Component
    generation: int
    baseline: dict[str, object] = field(default_factory=dict)
    last_capture: dict[str, object] = field(default_factory=dict)
    alive: bool = True


class FakePool:
    """A `Hosts` over in-process harness components."""

    packages: NetworkPackages | None = None
    containment = None
    emits_views = False

    def __init__(
        self,
        make: Callable[[], Mapping[str, Component]],
        groups: Mapping[str, Callable[[InstanceAdded], Component]] | None = None,
        *,
        snapshot: frozenset[str] | set[str] = frozenset(),
        faults: list[Fault] | None = None,
        seed: int = 0,
        nondeterministic: frozenset[str] = frozenset(),
        durations: Callable[[str, CallRequest], int] | None = None,
        code: Mapping[str, tuple[str, str]] | None = None,
    ) -> None:
        self.make = make
        self.groups = dict(groups or {})
        self.snapshot = frozenset(snapshot)
        self.faults = list(faults or [])
        self.rng = random.Random(seed)
        self.nondeterministic = nondeterministic
        self.durations = durations
        self.on_measured_write: Callable[[], None] | None = None
        self.code = dict(code or {})
        self.generation = 0
        self.live_calls: dict[str, int] = {}
        self.catch_up_calls: dict[str, int] = {}
        self.launches: list[Launch] = []
        self.terminated: list[str] = []
        self.logs: dict[str, HostLog] = {}
        """Logs that a test gives a failed instance; `host_log` hands each out once."""
        self.restores: list[tuple[str, int]] = []
        self.calls: list[tuple[str, str, str | None]] = []

    def _fault(
        self, instance: str, operation: str, call: int | None = None
    ) -> Fault | None:
        for fault in self.faults:
            if fault.instance != instance or fault.operation != operation:
                continue
            if operation == "call" and fault.call is not None and fault.call != call:
                continue
            if fault.fired < fault.times:
                fault.fired += 1
                return fault
        return None

    def _raise(self, fault: Fault, host: FakeHost | None) -> None:
        kind = fault.kind
        if host is not None and kind in ("host_lost",):
            host.alive = False
        if kind == "host_lost":
            raise HostFailure("host_lost", "the host exited", finder="launcher")
        if kind == "protocol_violation":
            raise HostFailure("protocol_violation", "a malformed frame", finder="host")
        if kind == "launch_failure":
            raise HostFailure(
                "launch_failure",
                "the launcher failed",
                finder="launcher",
                validity=fault.validity,
            )
        raise HostFailure(
            "component_error",
            "the component raised",
            finder="host",
            detail="Traceback: ValueError",
            uncertain=fault.uncertain,
            repeats=fault.repeats,
        )

    async def _yield(self) -> None:
        for _ in range(self.rng.randrange(4)):
            await asyncio.sleep(0)

    def attach(self, objects: object, evidence: object) -> None:
        """In-process hosts exchange no objects and write no evidence."""
        del objects, evidence

    def attach_views(self, sink: object) -> None:
        """In-process hosts emit no views (`emits_views`)."""
        del sink

    async def _launch(self, launch: Launch) -> FakeHost:
        await self._yield()
        self.launches.append(launch)
        fault = self._fault(launch.instance, "launch")
        if fault is not None:
            self._raise(fault, None)
        self.generation += 1
        if launch.group is not None:
            added = InstanceAdded(
                launch.instance,
                launch.group,
                launch.name or "",
                launch.config,
                launch.add_time or 0,
            )
            component = self.groups[launch.group](added)
        else:
            component = self.make()[launch.instance]
        return FakeHost(launch, component, self.generation)

    async def _initialize(self, host: FakeHost, t0: int) -> list[TimerSet]:
        await self._yield()
        fault = self._fault(host.launch.instance, "initialize")
        if fault is not None:
            self._raise(fault, host)
        return host.component.initialize(t0)

    async def _restore(
        self, host: FakeHost, snapshot: Entries, t: int
    ) -> Restored | RestoreRefused:
        await self._yield()
        self.restores.append((host.launch.instance, t))
        fault = self._fault(host.launch.instance, "restore")
        if fault is not None:
            if fault.kind == "refuse_restore":
                return RestoreRefused("the snapshot is from an incompatible version")
            if fault.kind == "objects_unavailable":
                # The store could not serve a page the host asked for (S5 5.10.2).
                return RestoreRefused(
                    "the store could not produce 1 object(s)", framework=True
                )
            self._raise(fault, host)
        entry = snapshot["state"]
        assert isinstance(entry, JsonEntry)
        load_state(host.component, entry.value)
        host.baseline = dict(snapshot)
        return Restored()

    async def _call(
        self, host: FakeHost, request: CallRequest, *, tag: str | None
    ) -> Answer:
        name = host.launch.instance
        if not host.alive:
            raise HostFailure("host_lost", "the host is gone", finder="launcher")
        self.calls.append((name, request.execution, tag))
        if tag is None:
            self.live_calls[name] = self.live_calls.get(name, 0) + 1
            fault = self._fault(name, "call", self.live_calls[name])
        else:
            self.catch_up_calls[name] = self.catch_up_calls.get(name, 0) + 1
            fault = None
        await self._yield()
        if fault is not None and fault.kind == "hang":
            await asyncio.Event().wait()
        if fault is not None and fault.kind == "overrun":
            # The same failure as a hang once its limit has passed, without waiting for
            # the clock: `_limited` turns it into `watchdog_timeout`.
            raise TimeoutError
        result = host.component.advance(request)
        if fault is not None:
            if fault.kind == "bad_result":
                assert request.batch_position is not None
                result = Result(
                    t_end=request.batch_position.t_ticks - 1
                    if request.batch_position.t_ticks
                    else -1,
                    outputs=result.outputs,
                )
            else:
                self._raise(fault, host)
        if name in self.nondeterministic and result.outputs:
            result = Result(
                t_end=result.t_end,
                outputs=tuple(
                    Output(
                        o.port,
                        f"{o.value}#host{host.generation}",
                        o.request_id,
                        o.reply_to,
                    )
                    for o in result.outputs
                ),
                timers=result.timers,
                cancel=result.cancel,
                wake_on=result.wake_on,
                end=result.end,
            )
        duration = None
        if request.measured:
            assert self.durations is not None
            duration = self.durations(name, request)
        return Answer(result, duration)

    async def _capture(self, host: FakeHost) -> Captured:
        await self._yield()
        fault = self._fault(host.launch.instance, "capture")
        if fault is not None:
            self._raise(fault, host)
        entry = JsonEntry(component_state(host.component))
        entries: dict[str, SnapshotValue] = {"state": entry}
        held = host.baseline.get("state")
        if isinstance(held, JsonEntry) and entry_id(held) == entry_id(entry):
            entries = {"state": UnchangedEntry(entry_id(entry))}
        host.last_capture = {"state": entry}
        return Captured(entries)

    async def captured_ok(self, host: FakeHost) -> None:
        host.baseline = dict(host.last_capture)

    def host_log(self, instance: str) -> HostLog | None:
        return self.logs.pop(instance, None)

    def output_directories(self, instance: str) -> Outputs | None:
        return None

    async def terminate(self, host: FakeHost) -> None:
        host.alive = False
        self.terminated.append(host.launch.instance)

    async def _close(self, host: FakeHost, reason: str) -> None:
        host.alive = False

    # The watchdog of each call (S4 4.15), with the limits of the host's launch.

    async def _limited[T](
        self, limits: Mapping[str, float | None], kind: str, work: Awaitable[T]
    ) -> T:
        limit = limits.get(kind)
        try:
            return await asyncio.wait_for(work, limit)
        except TimeoutError:
            raise HostFailure(
                "watchdog_timeout",
                f"{kind} exceeded its limit of {limit} s",
                finder="framework",
            ) from None

    async def launch(self, launch: Launch) -> FakeHost:
        return await self._limited(launch.limits, "launch", self._launch(launch))

    async def initialize(self, host: FakeHost, t0: int) -> list[TimerSet]:
        return await self._limited(
            host.launch.limits, "initialize", self._initialize(host, t0)
        )

    async def restore(
        self, host: FakeHost, snapshot: Entries, t: int
    ) -> Restored | RestoreRefused:
        return await self._limited(
            host.launch.limits, "restore", self._restore(host, snapshot, t)
        )

    def elapsed(self, host: FakeHost) -> int | None:
        return None

    def measuring(self, host: FakeHost) -> MeasuredClock | None:
        return None

    async def call(
        self, host: FakeHost, request: CallRequest, *, tag: str | None
    ) -> Answer:
        return await self._limited(
            host.launch.limits, "advance", self._call(host, request, tag=tag)
        )

    async def capture(self, host: FakeHost) -> Captured:
        return await self._limited(host.launch.limits, "capture", self._capture(host))

    async def close(self, host: FakeHost, reason: str) -> None:
        await self._limited(host.launch.limits, "close", self._close(host, reason))

    def code_matches(self, instance: str, component: tuple[str, str]) -> bool:
        expected = self.code.get(instance)
        return expected is None or expected == component

    def check_code(self) -> list[tuple[str, list[str]]]:
        """In-process components run no unpacked code: nothing changes."""
        return []

    def containment_record(self) -> Containment:
        return Containment()


# Locks and policies for harness scenarios -----------------------------------------


def _duration(ticks: int) -> LockedDuration:
    return LockedDuration(Fraction(ticks), ticks)


def component_of(name: str) -> tuple[str, str]:
    return digest(f"object:{name}"), digest(f"manifest:{name}")


def fake_lock(
    spec: ScheduleSpec,
    *,
    preset: str = "hold",
    recording: str = "full",
    durability: str = "consistent_prefix",
    network: Mapping[str, JsonValue] | None = None,
) -> Lock:
    """A lock at 1 tick/s whose routed declarations all use the supplied routes."""

    network = {} if network is None else network
    routes = tuple(sorted(cast(Mapping[str, JsonValue], network.get("routes", {}))))

    def variant(order):
        if hasattr(order, "senders"):
            return OrderVariant("priority", order.senders)
        return OrderVariant("seeded_shuffle")

    instances: dict[str, LockedInstance] = {}
    for decl in spec.instances:
        cited_object, manifest = component_of(decl.name)
        instances[decl.name] = LockedInstance(
            component=LockedComponent(cited_object, manifest),
            category="causal",
            driving="advance",
            lookahead=_duration(decl.lookahead),
            config={"name": decl.name},
            run_ending=decl.run_ending,
            retry="single_step",
            deterministic=True,
            watchdog=dict(DEFAULT_WATCHDOG),
            launch=LockedLaunch(
                "local", cited_object, 1, 0, None, {}, None, ("awere-host",)
            ),
            credentials={},
            duration_source=decl.duration.value,
            concurrency_limit=decl.concurrency_limit,
            network=routes if decl.routes else (),
            port_kinds={name: kind.value for name, kind in decl.ports.items()},
            sampled_period=None if decl.sampled is None else _duration(decl.sampled),
        )
    dynamic_groups = tuple(
        LockedDynamicGroup(
            group.id,
            LockedComponent(*component_of("template-" + group.id)),
            tuple(
                LockedConnection(
                    f"{c.sender}.{c.out_port}".replace("$", ""),
                    f"{c.receiver}.{c.in_port}".replace("$", ""),
                )
                for c in group.connections
            ),
            group.max_instances,
            group.managers,
            LockedLaunch(
                "local",
                component_of("template-" + group.id)[0],
                1,
                0,
                None,
                {},
                None,
                ("awere-host",),
            ),
            {},
            dict(DEFAULT_WATCHDOG),
            deterministic=True,
            retry="single_step",
            network=routes if group.instance.routes else (),
            lookahead=_duration(group.instance.lookahead),
            duration_source=group.instance.duration.value,
            port_kinds={
                name: kind.value for name, kind in group.instance.ports.items()
            },
        )
        for group in spec.dynamic_instances
    )
    return Lock(
        clock="logical",
        pacing=None,
        timebase=1,
        end=LockedEnd(
            logical_end=None if spec.end_time is None else _duration(spec.end_time),
            max_messages_total=spec.max_messages,
            max_messages_per_instance=next(
                iter({d.max_messages for d in spec.instances}), None
            ),
            max_microsteps_per_instant=spec.max_microsteps_per_instant,
        ),
        checkpoints=tuple(_duration(t) for t in spec.checkpoints),
        injections=tuple(
            LockedInjection(
                _duration(i.position.t_ticks),
                i.instance,
                i.port,
                cast(JsonValue, i.value),
            )
            for i in spec.injections
        ),
        same_instant_order=LockedOrder(
            spec.same_instant_order.seed,
            variant(spec.same_instant_order),
            {
                d.name: variant(d.same_instant_order)
                for d in spec.instances
                if d.same_instant_order is not None
            },
        ),
        failure_preset=preset,
        recording_messages=recording,
        durability=durability,
        instances=instances,
        connections=tuple(
            LockedConnection(f"{c.sender}.{c.out_port}", f"{c.receiver}.{c.in_port}")
            for c in spec.connections
        ),
        schemas={},
        dynamic_instances=dynamic_groups,
        protocol_version="1.0",
        protocol_features=(),
        network=network,
    )


def fake_policy(
    spec: ScheduleSpec,
    *,
    preset: str = "hold",
    recording: str = "full",
    snapshot: frozenset[str] | set[str] = frozenset(),
    overrides: Mapping[str, Mapping[str, object]] | None = None,
    watchdog: float | None = None,
    hold_timeout: float = 900.0,
) -> RunPolicy:
    """A policy for a harness scenario; `overrides` replace instance fields."""
    from dataclasses import replace

    def instance(name: str) -> InstancePolicy:
        limits = {
            k: None if v is None else float(v) for k, v in DEFAULT_WATCHDOG.items()
        }
        if watchdog is not None:
            limits["advance"] = watchdog
        policy = InstancePolicy(
            retry="single_step",
            deterministic=True,
            snapshot=name in snapshot,
            component=component_of(name),
            config={"name": name},
            watchdog=limits,
        )
        return replace(policy, **dict((overrides or {}).get(name, {})))  # type: ignore[arg-type]

    return RunPolicy(
        instances={decl.name: instance(decl.name) for decl in spec.instances},
        groups={
            t.id: replace(
                instance("template-" + t.id), component=component_of("template-" + t.id)
            )
            for t in spec.dynamic_instances
        },
        failure_preset=preset,
        recording=recording,
        hold_timeout=hold_timeout,
    )


HARNESS_SCHEDULES: ContextVar[set[tuple[str, bytes]] | None] = ContextVar(
    "harness_schedules", default=None
)


def harness_schedule(
    lock: Lock, spec: ScheduleSpec, *, project_lock: bool = False
) -> ScheduleSpec:
    """Keep arbitrary scheduler inputs for the trajectory harness.

    Portable fixtures project the lock. The in-process trajectory tests also
    exercise scheduler inputs that have no RunSpec representation.
    """
    from awere.attempt.lockspec import scheduler_spec
    from awere.attempt.specdoc import spec_document

    schedules = HARNESS_SCHEDULES.get()
    if schedules is not None:
        schedules.add((lock.digest, canonical_bytes(spec_document(spec))))
        return spec
    return scheduler_spec(lock) if project_lock else spec


def fake_planner(
    spec: ScheduleSpec, policy: RunPolicy, pool: FakePool
) -> Callable[[Lock, Sequence[Change]], Planned]:
    """A planner for harness scenarios (no resolver, no planning checks).

    It applies a change set to the lock and the policy field by field: a rebind
    swaps the component, `set_config` the config, and the settings their
    values. The scheduling view is the scenario's.
    """
    from dataclasses import replace

    def plan(base: Lock, changes: Sequence[Change]) -> Planned:
        lock = base
        instances = dict(base.instances)
        policies = dict(policy.instances)
        run = policy
        for change in changes:
            if isinstance(change, Rebind):
                locked = instances[change.instance]
                instances[change.instance] = replace(
                    locked,
                    component=LockedComponent(
                        change.package_digest, change.manifest_digest
                    ),
                    launch=replace(locked.launch, package_digest=change.package_digest),
                )
                policies[change.instance] = replace(
                    policies[change.instance],
                    component=(change.package_digest, change.manifest_digest),
                )
            elif isinstance(change, SetConfig):
                instances[change.instance] = replace(
                    instances[change.instance], config=change.config
                )
                policies[change.instance] = replace(
                    policies[change.instance], config=change.config
                )
            elif isinstance(change, Settings):
                if change.failure_preset is not None:
                    lock = replace(lock, failure_preset=change.failure_preset)
                    run = replace(run, failure_preset=change.failure_preset)
                if change.recording is not None:
                    lock = replace(lock, recording_messages=change.recording)
                    run = replace(run, recording=change.recording)
                if change.durability is not None:
                    lock = replace(lock, durability=change.durability)
                    run = replace(run, durability=change.durability)
                for name, value in change.retry.items():
                    instances[name] = replace(instances[name], retry=value)
                    policies[name] = replace(policies[name], retry=value)
        lock = replace(lock, instances=instances)
        run = policy_settings(replace(run, instances=policies), changes)
        return Planned(lock, harness_schedule(lock, spec), run, pool)

    return plan


_ = (sched_model, schedule_harness)
