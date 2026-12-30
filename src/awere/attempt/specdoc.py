"""The scheduling spec of a run as a portable document (`awere.schedule-spec`).

The journal of an attempt must suffice for `apply` (S7 7.8.2). The scheduler's
`ScheduleSpec` is derived from the lock and the component manifests; the attempt
record carries it in this form, so that a reader of a run export folds the journal
without resolving manifests.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import cast

from awere.attempt.records import RecordError, need_pos, pos
from awere.base.versions import check_version
from awere.schedule.model import (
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

SPEC_FORMAT = "awere.schedule-spec"
SPEC_FORMAT_VERSION = 1


def _order(same_instant_order: SameInstantOrder | None) -> dict[str, object] | None:
    match same_instant_order:
        case None:
            return None
        case SeededShuffle(seed=seed):
            return {"kind": "seeded_shuffle", "seed": seed}
        case Priority(senders=senders, seed=seed):
            return {"kind": "priority", "senders": list(senders), "seed": seed}
    raise RecordError(f"unknown same_instant_order {same_instant_order!r}")


def _unorder(value: object) -> SameInstantOrder | None:
    if value is None:
        return None
    data = cast(Mapping[str, object], value)
    if data["kind"] == "seeded_shuffle":
        return SeededShuffle(cast(int, data["seed"]))
    if data["kind"] == "priority":
        return Priority(
            tuple(cast(Sequence[str], data["senders"])), cast(int, data["seed"])
        )
    raise RecordError(f"unknown same_instant_order {value!r}")


def _decl(decl: ComponentDecl) -> dict[str, object]:
    # `concurrency_limit` is written only when set, so other specs keep their bytes.
    limit = (
        {}
        if decl.concurrency_limit is None
        else {"concurrency_limit": decl.concurrency_limit}
    )
    recording = (
        {"recording_routes": sorted(decl.recording_routes)}
        if decl.recording_routes
        else {}
    )
    return (
        limit
        | recording
        | {
            "name": decl.name,
            "lookahead": decl.lookahead,
            "duration": decl.duration.value,
            "sampled": decl.sampled,
            "run_ending": decl.run_ending,
            "routes": decl.routes,
            "ports": {name: kind.value for name, kind in sorted(decl.ports.items())},
            "max_messages": decl.max_messages,
            "same_instant_order": _order(decl.same_instant_order),
        }
    )


def _undecl(value: object) -> ComponentDecl:
    data = cast(Mapping[str, object], value)
    return ComponentDecl(
        name=cast(str, data["name"]),
        lookahead=cast(int, data["lookahead"]),
        duration=DurationSource(cast(str, data["duration"])),
        sampled=cast(int | None, data["sampled"]),
        run_ending=cast(bool, data["run_ending"]),
        routes=cast(bool, data.get("routes", False)),
        recording_routes=frozenset(cast(list[str], data.get("recording_routes", []))),
        concurrency_limit=cast(int | None, data.get("concurrency_limit")),
        ports={
            name: PortKind(kind)
            for name, kind in cast(Mapping[str, str], data["ports"]).items()
        },
        max_messages=cast(int | None, data["max_messages"]),
        same_instant_order=_unorder(data["same_instant_order"]),
    )


def _connection(connection: Connection) -> list[str]:
    return [
        connection.sender,
        connection.out_port,
        connection.receiver,
        connection.in_port,
    ]


def _unconnection(value: object) -> Connection:
    items = cast(Sequence[str], value)
    return Connection(items[0], items[1], items[2], items[3])


def spec_document(spec: ScheduleSpec) -> dict[str, object]:
    """`spec` as a portable document."""
    return {
        "format": SPEC_FORMAT,
        "version": SPEC_FORMAT_VERSION,
        "instances": [_decl(decl) for decl in spec.instances],
        "connections": [_connection(c) for c in spec.connections],
        "dynamic_instances": [
            {
                "id": group.id,
                "instance": _decl(group.instance),
                "connections": [_connection(c) for c in group.connections],
                "max_instances": group.max_instances,
                "managers": list(group.managers),
            }
            for group in spec.dynamic_instances
        ],
        "same_instant_order": _order(spec.same_instant_order),
        "end_time": spec.end_time,
        "checkpoints": list(spec.checkpoints),
        "injections": [
            {
                "position": pos(injection.position),
                "instance": injection.instance,
                "port": injection.port,
                "value": injection.value,
            }
            for injection in spec.injections
        ],
        "max_messages": spec.max_messages,
        "max_microsteps_per_instant": spec.max_microsteps_per_instant,
        "start_time": spec.start_time,
    }


_DOCUMENT = frozenset(
    {
        "format",
        "version",
        "instances",
        "connections",
        "dynamic_instances",
        "same_instant_order",
        "end_time",
        "checkpoints",
        "injections",
        "max_messages",
        "max_microsteps_per_instant",
        "start_time",
    }
)
_DECLARATION = frozenset(
    {
        "name",
        "lookahead",
        "duration",
        "sampled",
        "run_ending",
        "routes",
        "ports",
        "max_messages",
        "same_instant_order",
    }
)
_GROUP = frozenset({"id", "instance", "connections", "max_instances", "managers"})
_INJECTION = frozenset({"position", "instance", "port", "value"})
_PORT_KINDS = frozenset(kind.value for kind in PortKind if kind is not PortKind.MESSAGE)


def _fault(where: str, problem: str) -> RecordError:
    return RecordError(f"scheduling spec {where}: {problem}")


def _members(
    value: object,
    where: str,
    required: frozenset[str],
    optional: tuple[str, ...] = (),
) -> Mapping[str, object]:
    if not isinstance(value, Mapping):
        raise _fault(where, "is not an object")
    keys = set(value)
    if not required <= keys:
        raise _fault(where, f"lacks {sorted(required - keys)}")
    if keys - required - set(optional):
        raise _fault(
            where,
            f"has unknown members {sorted(keys - required - set(optional))}. Accepted members: {', '.join(sorted(required | set(optional)))}",
        )
    return cast(Mapping[str, object], value)


def _integer(
    value: object, where: str, *, minimum: int, nullable: bool = False
) -> None:
    if value is None and nullable:
        return
    if type(value) is not int or value < minimum:
        raise _fault(where, f"is not an integer >= {minimum}")


def _text(value: object, where: str) -> None:
    if not isinstance(value, str) or not value:
        raise _fault(where, "is not a nonempty text")


def _list(value: object, where: str) -> Sequence[object]:
    if not isinstance(value, list):
        raise _fault(where, "is not a list")
    return value


def _check_order(value: object, where: str, *, nullable: bool) -> None:
    if value is None and nullable:
        return
    data = _members(value, where, frozenset({"kind", "seed"}), ("senders",))
    _integer(data["seed"], f"{where}/seed", minimum=0)
    if data["kind"] == "priority":
        if "senders" not in data:
            raise _fault(where, "a priority order lacks senders")
        for index, sender in enumerate(_list(data["senders"], f"{where}/senders")):
            _text(sender, f"{where}/senders/{index}")
        senders = cast(list[str], data["senders"])
        if len(set(senders)) != len(senders):
            raise _fault(where, "priority sender names repeat")
    elif data["kind"] != "seeded_shuffle" or "senders" in data:
        raise _fault(where, "is not a seeded_shuffle or priority order")


def _check_declaration(value: object, where: str) -> None:
    data = _members(
        value, where, _DECLARATION, ("concurrency_limit", "recording_routes")
    )
    _text(data["name"], f"{where}/name")
    _integer(data["lookahead"], f"{where}/lookahead", minimum=0)
    if data["duration"] not in ("declared", "measured"):
        raise _fault(f"{where}/duration", "is not declared or measured")
    _integer(data["sampled"], f"{where}/sampled", minimum=1, nullable=True)
    for flag in ("run_ending", "routes"):
        if not isinstance(data[flag], bool):
            raise _fault(f"{where}/{flag}", "is not a boolean")
    if "concurrency_limit" in data:
        _integer(data["concurrency_limit"], f"{where}/concurrency_limit", minimum=1)
    if "recording_routes" in data:
        used = _list(data["recording_routes"], f"{where}/recording_routes")
        if (
            not used
            or not all(isinstance(route, str) and route for route in used)
            or used != sorted(set(cast(list[str], used)))
        ):
            raise _fault(
                f"{where}/recording_routes", "requires sorted unique route names"
            )
    ports = data["ports"]
    if not isinstance(ports, Mapping) or not all(
        isinstance(k, str) and kind in _PORT_KINDS for k, kind in ports.items()
    ):
        raise _fault(f"{where}/ports", "is not a map of port kinds")
    _integer(data["max_messages"], f"{where}/max_messages", minimum=1, nullable=True)
    _check_order(
        data["same_instant_order"], f"{where}/same_instant_order", nullable=True
    )


def _check_connection(value: object, where: str) -> None:
    items = _list(value, where)
    if len(items) != 4:
        raise _fault(where, "is not [sender, port, receiver, port]")
    for index, item in enumerate(items):
        _text(item, f"{where}/{index}")


def _check_document(document: Mapping[str, object]) -> None:
    """The members and forms of version 1 (S7B 7B.8): strict, as the spec reads it."""
    data = _members(document, "", _DOCUMENT)
    for index, decl in enumerate(_list(data["instances"], "/instances")):
        _check_declaration(decl, f"/instances/{index}")
    for index, connection in enumerate(_list(data["connections"], "/connections")):
        _check_connection(connection, f"/connections/{index}")
    for index, group in enumerate(
        _list(data["dynamic_instances"], "/dynamic_instances")
    ):
        where = f"/dynamic_instances/{index}"
        body = _members(group, where, _GROUP)
        _text(body["id"], f"{where}/id")
        _check_declaration(body["instance"], f"{where}/instance")
        for at, connection in enumerate(
            _list(body["connections"], f"{where}/connections")
        ):
            _check_connection(connection, f"{where}/connections/{at}")
        _integer(body["max_instances"], f"{where}/max_instances", minimum=1)
        for at, manager in enumerate(_list(body["managers"], f"{where}/managers")):
            _text(manager, f"{where}/managers/{at}")
    _check_order(data["same_instant_order"], "/same_instant_order", nullable=False)
    _integer(data["end_time"], "/end_time", minimum=0, nullable=True)
    for index, time in enumerate(_list(data["checkpoints"], "/checkpoints")):
        _integer(time, f"/checkpoints/{index}", minimum=0)
    for index, injection in enumerate(_list(data["injections"], "/injections")):
        where = f"/injections/{index}"
        body = _members(injection, where, _INJECTION)
        position = _list(body["position"], f"{where}/position")
        if len(position) != 2:
            raise _fault(f"{where}/position", "is not [t, m]")
        for at, part in enumerate(position):
            _integer(part, f"{where}/position/{at}", minimum=0)
        _text(body["instance"], f"{where}/instance")
        _text(body["port"], f"{where}/port")
    _integer(data["max_messages"], "/max_messages", minimum=1, nullable=True)
    _integer(
        data["max_microsteps_per_instant"],
        "/max_microsteps_per_instant",
        minimum=1,
        nullable=True,
    )
    _integer(data["start_time"], "/start_time", minimum=0)


def spec_from_document(document: object) -> ScheduleSpec:
    """Read a document of `spec_document`, strictly (S7B 7B.8).

    The document must have exactly the members of S7B 7B.8
    in their forms, and must be a spec a fold can start from (its validity rules).

    Raises:
        RecordError: for another format or version, a member that is missing,
            unknown or of another form, or a spec that breaks a validity rule.
    """
    check_version(document, SPEC_FORMAT, RecordError, highest=SPEC_FORMAT_VERSION)
    data = cast(Mapping[str, object], document)
    _check_document(data)
    try:
        spec = _spec(data)
    except ValueError as error:
        raise RecordError(f"scheduling spec is not valid: {error}") from error
    _check_validity(spec)
    return spec


def _spec(data: Mapping[str, object]) -> ScheduleSpec:
    same_instant_order = _unorder(data["same_instant_order"])
    assert same_instant_order is not None
    return ScheduleSpec(
        instances=tuple(_undecl(d) for d in cast(Sequence[object], data["instances"])),
        connections=tuple(
            _unconnection(c) for c in cast(Sequence[object], data["connections"])
        ),
        dynamic_instances=tuple(
            DynamicGroup(
                id=cast(str, t["id"]),
                instance=_undecl(t["instance"]),
                connections=tuple(
                    _unconnection(c) for c in cast(Sequence[object], t["connections"])
                ),
                max_instances=cast(int, t["max_instances"]),
                managers=tuple(cast(Sequence[str], t["managers"])),
            )
            for t in cast(Sequence[Mapping[str, object]], data["dynamic_instances"])
        ),
        same_instant_order=same_instant_order,
        end_time=cast(int | None, data["end_time"]),
        checkpoints=tuple(cast(Sequence[int], data["checkpoints"])),
        injections=tuple(
            Injection(
                need_pos(i["position"]),
                cast(str, i["instance"]),
                cast(str, i["port"]),
                i["value"],
            )
            for i in cast(Sequence[Mapping[str, object]], data["injections"])
        ),
        max_messages=cast(int | None, data["max_messages"]),
        max_microsteps_per_instant=cast(int | None, data["max_microsteps_per_instant"]),
        start_time=cast(int, data["start_time"]),
    )


def _check_validity(spec: ScheduleSpec) -> None:
    """The validity rules of S7B 7B.8 that a fold checks when it starts: distinct
    names, known connection ends, one manager with both dynamic-instance ports per
    group, request routes."""
    from awere.schedule.engine import Scheduler
    from awere.schedule.model import SchedulerError

    try:
        names = {d.name for d in spec.instances}
        if names & {"awere", "instance", "$instance"}:
            raise RecordError("reserved instance name")
        if any(i.instance not in names for i in spec.injections):
            raise RecordError("injection names an unknown instance")
        for edges in (
            spec.connections,
            *(g.connections for g in spec.dynamic_instances),
        ):
            if len(set(edges)) != len(edges) or any(
                c.sender == c.receiver for c in edges
            ):
                raise RecordError("repeated connection or connection to self")
        for group in spec.dynamic_instances:
            if group.instance.name != "$instance":
                raise RecordError("invalid group template")
            for c in group.connections:
                ends = {c.sender, c.receiver}
                if "$instance" not in ends or not ends - {"$instance"} <= names:
                    raise RecordError("invalid group connection endpoints")
        Scheduler(spec)
    except SchedulerError as error:
        raise RecordError(f"scheduling spec is not valid: {error}") from error
