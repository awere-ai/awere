"""The scheduling spec as a function of the lock (S7B 7B.8.1).

`scheduler_spec` is the scheduler's view of the lock. Replay and export verification
check it against the attempt record's `spec` (`check_spec_lock`, S7 7.8.4).
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import cast

from awere.attempt.records import RecordError
from awere.attempt.specdoc import spec_document
from awere.base.canonical import canonical_bytes
from awere.base.duration import to_ticks
from awere.base.lock.manifest import Manifest
from awere.base.lock.manifest import port_kinds as manifest_port_kinds
from awere.lock.lock import Lock, LockedConnection
from awere.logical_time.position import Position
from awere.schedule.model import (
    INSTANCE,
    ComponentDecl,
    Connection,
    DurationSource,
    DynamicGroup,
    Injection,
    PortKind,
    Priority,
    SameInstantOrder,
    ScheduleSpec,
    SeededShuffle,
)


def _order(variant_kind: str, priority: tuple[str, ...], seed: int) -> SameInstantOrder:
    if variant_kind == "priority":
        return Priority(priority, seed)
    return SeededShuffle(seed)


def port_kinds(manifest: Manifest) -> dict[str, PortKind]:
    """The kinds of the ports that are not plain message ports (S3 3.4, 3.8).

    Request and reply output ports; for a manager, its output
    port of schema `awere.dynamic-instances` (requests) and its input port of that
    schema (the framework's replies).
    """
    return {
        name: PortKind(kind) for name, kind in manifest_port_kinds(manifest).items()
    }


def _kinds(
    recorded: Mapping[str, str] | None,
    manifests: Mapping[str, Manifest] | None,
    manifest: str,
) -> dict[str, PortKind]:
    if recorded is not None:
        return {name: PortKind(kind) for name, kind in recorded.items()}
    return port_kinds(_manifest(manifests, manifest))


def _manifest(manifests: Mapping[str, Manifest] | None, digest: str) -> Manifest:
    if manifests is None:
        raise ValueError(
            "the in-memory lock has no scheduling declarations or component manifests"
        )
    return manifests[digest]


def scheduler_spec(
    lock: Lock, manifests: Mapping[str, Manifest] | None = None
) -> ScheduleSpec:
    """The scheduler's view of a lock (S4 4.4, S6 6.3.2, S7B 7B.8).

    A serialized lock gives the port kinds of every component and the timing of
    every dynamic group. A planned injection at time `at` takes the position
    (at, 0) (S4 4.6).

    Raises:
        ValueError: The in-memory lock is missing declarations and manifests.
    """
    if lock.clock != "logical":
        raise NotImplementedError(
            "real-time runs with real components are not implemented"
        )
    seed = lock.same_instant_order.seed
    receivers = lock.same_instant_order.receivers
    routes = cast(Mapping[str, Mapping[str, object]], lock.network.get("routes", {}))
    recordings = frozenset(
        key
        for key, route in routes.items()
        if "recording" in route
        or isinstance(target := route.get("target"), Mapping)
        and "recording" in target
    )
    components = []
    for name, instance in sorted(lock.instances.items()):
        variant = receivers.get(name)
        components.append(
            ComponentDecl(
                name=name,
                lookahead=instance.lookahead.ticks,
                duration=DurationSource(instance.duration_source),
                sampled=None
                if instance.sampled_period is None
                else instance.sampled_period.ticks,
                run_ending=instance.run_ending,
                routes=bool(instance.network),
                recording_routes=recordings.intersection(instance.network),
                concurrency_limit=instance.concurrency_limit,
                ports=_kinds(
                    instance.port_kinds, manifests, instance.component.manifest
                ),
                max_messages=lock.end.max_messages_per_instance,
                same_instant_order=None
                if variant is None
                else _order(variant.kind, variant.priority, seed),
            )
        )
    groups = []
    for group in lock.dynamic_instances:
        if group.lookahead is None or group.duration_source is None:
            manifest = _manifest(manifests, group.component.manifest)
            lookahead = to_ticks(manifest.lookahead, lock.timebase).ticks
            duration = manifest.duration_kind
        else:
            lookahead, duration = group.lookahead.ticks, group.duration_source
        groups.append(
            DynamicGroup(
                id=group.id,
                instance=ComponentDecl(
                    name=INSTANCE,
                    lookahead=lookahead,
                    duration=DurationSource(duration),
                    routes=bool(group.network),
                    recording_routes=recordings.intersection(group.network),
                    ports=_kinds(group.port_kinds, manifests, group.component.manifest),
                    max_messages=lock.end.max_messages_per_instance,
                ),
                connections=tuple(
                    _connection(c, dynamic=True) for c in group.connections
                ),
                max_instances=group.max_instances,
                managers=group.managers,
            )
        )
    default = lock.same_instant_order.default
    end = lock.end
    return ScheduleSpec(
        instances=tuple(components),
        connections=tuple(_connection(c) for c in lock.connections),
        dynamic_instances=tuple(groups),
        same_instant_order=_order(default.kind, default.priority, seed),
        end_time=None if end.logical_end is None else end.logical_end.ticks,
        checkpoints=tuple(c.ticks for c in lock.checkpoints),
        injections=tuple(
            Injection(Position(i.at.ticks, 0), i.instance, i.port, i.value)
            for i in lock.injections
        ),
        max_messages=end.max_messages_total,
        max_microsteps_per_instant=end.max_microsteps_per_instant,
    )


def _endpoint(text: str, dynamic: bool) -> tuple[str, str]:
    instance, _, port = text.partition(".")
    return (INSTANCE if dynamic and instance == "instance" else instance), port


def _connection(connection: LockedConnection, *, dynamic: bool = False) -> Connection:
    sender, out_port = _endpoint(connection.source, dynamic)
    receiver, in_port = _endpoint(connection.target, dynamic)
    return Connection(sender, out_port, receiver, in_port)


def check_spec_lock(spec: Mapping[str, object], lock: Lock) -> None:
    """The attempt's scheduling spec is the function of its lock (S7B 7B.8.1, S7
    7.8.4). This comparison applies to logical clocks.

    Raises:
        RecordError: the spec differs from the one the lock gives.
    """
    if lock.clock != "logical":
        return
    order = lock.same_instant_order
    if not order.receivers.keys() <= lock.instances.keys() or any(
        name not in lock.instances
        for variant in (order.default, *order.receivers.values())
        for name in variant.priority
    ):
        raise RecordError("unknown same-instant order instance")
    expected = spec_document(scheduler_spec(lock))
    if canonical_bytes(dict(spec)) != canonical_bytes(expected):
        raise RecordError(
            f"the attempt's scheduling spec is not the one its lock {lock.digest} gives"
            " (S7B 7B.8.1)"
        )
