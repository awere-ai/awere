"""Ordered network lists and the objects that a consuming run owns."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import InitVar, dataclass, field, replace
from typing import cast

from awere.attempt.netrecovery import (
    NetworkChoice,
    cited_object_from_ref,
    route_sources,
)
from awere.attempt.records import CALL, base_execution
from awere.base.canonical import JsonValue, canonical_bytes, require_canonical_json
from awere.base.digest import sha256_text
from awere.base.limits import EXPORT_STRUCTURAL_LIMIT
from awere.base.refusing import Refused, refuse
from awere.lock.lock import Lock
from awere.network.replay import (
    NO_IGNORE,
    Body,
    Entry,
    Ignore,
    Recording,
    entry_of_exchange,
    ignore_of,
    recorded_interval,
    recording_entry_of,
    request_content,
    unrecorded,
    validate_reply,
)
from awere.storage.record_roles import RECORDING_LIST_MEDIA_TYPE
from awere.values.common import CitedObjectReference
from awere.values.storage import ObjectStore


@dataclass(frozen=True)
class RecordingObjects:
    data: bytes
    bodies: Mapping[str, tuple[Mapping[str, object], bytes]]

    _exchanges: InitVar[Sequence[Mapping[str, object]] | None] = field(
        default=None, kw_only=True
    )

    def __post_init__(self, _exchanges: Sequence[Mapping[str, object]] | None) -> None:
        if len(self.data) > EXPORT_STRUCTURAL_LIMIT:
            refuse(
                "source_not_recorded",
                "resolving a reply list",
                "the list exceeds the structural document limit",
                "choose a smaller reply list",
            )
        if _exchanges is None:
            _exchanges = cast(
                list[Mapping[str, object]], require_canonical_json(self.data)
            )
        for exchange in _exchanges:
            validate_reply(exchange, self.body)

    def body(self, ref: Mapping[str, object]) -> bytes:
        return self.bodies[str(ref["digest"])][1]

    def entries(self, route: str, ignore: Ignore = NO_IGNORE) -> tuple[Entry, ...]:
        exchanges = cast(list[Mapping[str, object]], require_canonical_json(self.data))
        return tuple(
            entry_of_exchange(exchange, self.body, ignore, route)
            for exchange in exchanges
        )

    def with_matches(self, ignore: Ignore) -> RecordingObjects:
        if ignore == NO_IGNORE:
            return self
        exchanges = cast(list[dict], require_canonical_json(self.data))
        for exchange in exchanges:
            request = exchange["request"]
            request["match"] = request_content(
                exchange.get("authority"), request, self.body, ignore
            )
        return RecordingObjects(
            canonical_bytes(exchanges), self.bodies, _exchanges=exchanges
        )

    def store(self, put: Callable[[bytes, str], object]) -> None:
        for ref, data in self.bodies.values():
            put(data, str(ref["media_type"]))
        put(self.data, RECORDING_LIST_MEDIA_TYPE)


def body_refs(
    exchanges: Sequence[Mapping[str, object]],
) -> dict[str, Mapping[str, object]]:
    found = {}
    for exchange in exchanges:
        for side in ("request", "response"):
            value = exchange.get(side)
            ref = value.get("body") if isinstance(value, Mapping) else None
            if isinstance(ref, Mapping):
                found[str(ref["digest"])] = ref
    return found


def collect_recording(
    route: str,
    where: str,
    committed: Iterable[tuple[str, Mapping[str, object]]],
    batches: Mapping[tuple[str, str], tuple[int, int]],
    body: Body,
    packages: frozenset[str],
    *,
    cached: bool = False,
) -> RecordingObjects:
    grouped: dict[tuple[int, int, str], list[tuple[int, Entry]]] = defaultdict(list)
    package_entries = []
    for attempt, payload in committed:
        if payload.get("route") != route:
            continue
        package = payload.get("execution") is None and payload.get("source") in packages
        if payload.get("execution") is None and not package:
            continue
        if package and not cached:
            refuse(
                "source_not_recorded",
                where,
                "a network package used the route without a logical position",
                "record the route that instances use to reach the package",
            )
        entry = recording_entry_of(payload, attempt)
        if entry is None:
            continue
        if unrecorded(payload):
            refuse(
                "source_not_recorded",
                where,
                "the source kept network bodies as digests only",
                "record the source with options.recording.messages set to full",
            )
        if package:
            package_entries.append(entry)
            continue
        batch = batches[attempt, base_execution(cast(str, payload["execution"]))]
        grouped[(*batch, entry.source)].append(
            (int(cast(int, payload["network"])), entry)
        )
    exchanges = []
    for _, items in sorted(grouped.items()):
        ordered = [entry for _, entry in sorted(items, key=lambda item: item[0])]
        if cached:
            # Preserve the cache's original per-task send ordering.
            tagged = defaultdict(list)
            for entry in ordered:
                if entry.tag is not None:
                    tagged[entry.tag[0]].append(entry)
            sends = {
                task: iter(
                    sorted(
                        entries, key=lambda entry: cast(tuple[str, int], entry.tag)[1]
                    )
                )
                for task, entries in tagged.items()
            }
            ordered = [
                entry if entry.tag is None else next(sends[entry.tag[0]])
                for entry in ordered
            ]
        exchanges.extend(entry.exchange() for entry in ordered)
    exchanges.extend(entry.exchange() for entry in package_entries)
    return RecordingObjects(
        canonical_bytes(exchanges),
        {digest: (ref, body(ref)) for digest, ref in body_refs(exchanges).items()},
        _exchanges=exchanges,
    )


def load_recordings(
    lock: Lock, read: Body, *, skip: Mapping[str, object] | None = None
) -> dict[str, RecordingObjects]:
    found = {}
    routes = cast(dict[str, dict[str, JsonValue]], lock.network.get("routes", {}))
    for key, route in routes.items():
        if skip is not None and key in skip:
            continue
        _, selected = binding(route)
        if isinstance(selected, dict):
            ref = cast(Mapping[str, object], selected["list"])
            if cast(int, ref["size"]) > EXPORT_STRUCTURAL_LIMIT:
                refuse(
                    "source_not_recorded",
                    f"resolving the reply list for route {key}",
                    "the list exceeds the structural document limit",
                    "choose a smaller reply list",
                )
            data = read(ref)
            exchanges = cast(list[Mapping[str, object]], require_canonical_json(data))
            found[key] = RecordingObjects(
                data,
                {
                    digest: (body, read(body))
                    for digest, body in body_refs(exchanges).items()
                },
                _exchanges=exchanges,
            )
    return found


def recording_reader(objects: ObjectStore) -> Body:
    return lambda ref: objects.get(cited_object_from_ref(ref))


type ResolveRecording = Callable[
    [str, str, str], tuple[str, int | None, RecordingObjects]
]


def binding(route: Mapping[str, object]) -> tuple[str, Mapping[str, object] | None]:
    target = route.get("target")
    if isinstance(target, Mapping) and "recording" in target:
        return "recorded", cast(Mapping[str, object], target["recording"])
    for member, mode in (("recording", "recorded"), ("cache", "cached")):
        selected = route.get(member)
        if isinstance(selected, Mapping):
            return mode, selected
    return "live", None


def locked_binding(
    run: str, route: str, created: int | None, held: RecordingObjects
) -> dict[str, JsonValue]:
    return {
        "run": run,
        "route": route,
        "created": created,
        "list": {
            "digest": sha256_text(held.data),
            "size": len(held.data),
            "media_type": RECORDING_LIST_MEDIA_TYPE,
        },
    }


def lock_recordings(
    lock: Lock, resolve: ResolveRecording | None
) -> tuple[Lock, dict[str, RecordingObjects]]:
    routes = cast(dict[str, dict[str, JsonValue]], lock.network.get("routes", {}))
    found = {}
    locked = dict(routes)
    for key, route in routes.items():
        mode, selected = binding(route)
        if selected is None:
            continue
        if resolve is None:
            refuse(
                "source_not_found",
                f"resolving the reply list for route {key}",
                "the route names a run in an experiment",
                "plan or start the run in an experiment containing that run or its imported export",
            )
        source_route = str(selected.get("route", key))
        run_id, created, held = resolve(str(selected["run"]), source_route, mode)
        held = held.with_matches(ignore_of(route))
        found[key] = held
        ref = locked_binding(run_id, source_route, created, held)
        locked[key] = {
            **route,
            **({"cache": ref} if mode == "cached" else {"target": {"recording": ref}}),
        }
    return with_routes(lock, locked) if found else lock, found


def with_routes(lock: Lock, routes: dict[str, dict[str, JsonValue]]) -> Lock:
    return replace(lock, network={**lock.network, "routes": routes})


def restore_bindings(lock: Lock, cut: Lock) -> Lock:
    """Use the route sources whose positions the selected checkpoint holds."""
    if cut.digest == lock.digest:
        return lock
    routes = cast(dict[str, dict[str, JsonValue]], lock.network.get("routes", {}))
    prior = cast(dict[str, dict[str, JsonValue]], cut.network.get("routes", {}))
    selectors = ("cache", "recording")
    restored = {
        key: (
            {k: v for k, v in route.items() if k not in selectors}
            | {k: v for k, v in prior.get(key, {}).items() if k in selectors}
            if route["target"] == "real"
            else route
        )
        for key, route in routes.items()
    }
    return with_routes(lock, restored) if restored != routes else lock


def select_recordings(
    lock: Lock,
    operation: str,
    choice: NetworkChoice | None,
    run: str,
    created: int | None,
    read: Callable[[str, str], RecordingObjects],
) -> tuple[Lock, dict[str, RecordingObjects]]:
    modes, refusals = route_sources(lock, operation, choice)
    if refusals:
        raise Refused(*refusals)
    routes = cast(dict[str, dict[str, JsonValue]], lock.network.get("routes", {}))
    found = {}
    locked = dict(routes)
    for key, route in routes.items():
        if route["target"] != "real":
            continue
        mode = modes[key]["mode"]
        held_mode, _ = binding(route)
        if operation == "restore" and mode == held_mode:
            continue
        chosen = {k: v for k, v in route.items() if k not in ("cache", "recording")}
        if mode in ("recorded", "cached"):
            held = read(key, mode)
            held = held.with_matches(ignore_of(route))
            found[key] = held
            chosen["cache" if mode == "cached" else "recording"] = locked_binding(
                run, key, created, held
            )
        locked[key] = chosen
    return with_routes(lock, locked) if locked != routes else lock, found


def recording_cursor(
    key: str, route: Mapping[str, object], selector: Mapping[str, object] | None
) -> str:
    if route["target"] == "real":
        return key + "/" + sha256_text(canonical_bytes(dict(selector or {})))
    return key


def recordings(
    lock: Lock, objects: Mapping[str, RecordingObjects]
) -> dict[str, Recording]:
    routes = cast(dict[str, dict[str, JsonValue]], lock.network.get("routes", {}))
    found = {}
    for key, held in objects.items():
        route = routes[key]
        mode, selected = binding(route)
        found[key] = Recording(
            held.entries(key, ignore_of(route)),
            held.body,
            private=route.get("private") is True,
            cursor=recording_cursor(key, route, selected),
            cached=mode == "cached",
        )
    return found


@dataclass(slots=True)
class RecordingSelection:
    """A selection in journal order and the matching fields of its settlement."""

    execution: str | None
    route: str
    entry: int
    cursor: str
    position: int
    mode: str | None = None
    digest: str | None = None
    match: str | None = None
    interval: tuple[int, int] | None = None


def charged_interval(payload: Mapping[str, object]) -> tuple[int, int] | None:
    """Keep only the endpoints of a decoded charge for comparison with its source."""
    charge = payload.get("charge")
    if isinstance(charge, Mapping) and "interval" in charge:
        start, end = charge["interval"]
        return start, end
    return None


def measured(route: Mapping[str, object]) -> bool:
    source = route.get("duration_source")
    return isinstance(source, Mapping) and source.get("kind") == "measured"


def recording_intervals(
    route: Mapping[str, object], objects: ObjectStore
) -> list[tuple[int, int] | None]:
    """Read a locked list once for working-store replay, without reading its bodies."""
    _, selector = binding(route)
    if selector is None:
        raise ValueError("recording selection has no locked list")
    ref = cited_object_from_ref(cast(Mapping[str, object], selector["list"]))
    rows = require_canonical_json(objects.get_document(ref))
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise ValueError("invalid recording list")
    return [recorded_interval(row.get("interval")) for row in cast(list[dict], rows)]


def check_recorded_interval(
    expected: tuple[int, int] | None, actual: tuple[int, int] | None
) -> None:
    if expected is not None and actual != expected:
        raise ValueError("measured charge interval differs from the selected recording")


def check_recording_selections(
    routes: Mapping[str, Mapping[str, object]],
    selections: Iterable[RecordingSelection],
    positions: object,
    read: Callable[[CitedObjectReference], bytes],
) -> None:
    """Replay selections in journal order, including ones whose reply is pending."""
    if not isinstance(positions, Mapping):
        raise ValueError("recording positions are not a map")
    lists: dict[str, Recording] = {}

    def body(ref: Mapping[str, object]) -> bytes:
        return read(cited_object_from_ref(ref))

    for selected in selections:
        route = routes[selected.route]
        ignored = ignore_of(route) != NO_IGNORE
        recording = lists.get(selected.route)
        if recording is None:
            mode, selector = binding(route)
            if selector is None:
                raise ValueError("recording selection has no locked list")
            ref = cast(Mapping[str, object], selector["list"])
            if cast(int, ref["size"]) > EXPORT_STRUCTURAL_LIMIT:
                raise ValueError("recording list exceeds the structural document limit")
            exchanges = cast(list[dict], require_canonical_json(body(ref)))
            try:
                entries = tuple(
                    replace(
                        entry_of_exchange(row, body),
                        content=row["request"].get("match", row["request"]["digest"])
                        if ignored
                        else row["request"]["digest"],
                    )
                    for row in exchanges
                )
            except Refused as error:
                raise ValueError("recording list has an invalid reply") from error
            recording = lists[selected.route] = Recording(
                entries,
                body,
                cursor=recording_cursor(selected.route, route, selector),
                cached=mode == "cached",
            )
            recording.restore(positions)
        if selected.entry >= len(recording.entries):
            raise ValueError("recording selection skips an entry")
        entry = recording.entries[selected.entry]
        cursor = recording.cursor
        if recording.cached:
            cursor += "/" + entry.content
            picked = recording.take_cached(entry.content)
            mode = "cached"
        else:
            index = recording.take_ordered(entry.content, selected.execution or "")
            picked = index, index
            mode = "recorded"
        if picked != (selected.entry, selected.position) or cursor != selected.cursor:
            raise ValueError(
                "recording selection skips an entry or violates its source order"
            )
        content = (
            selected.match
            if ignored and "match" in (entry.request or {})
            else selected.digest
        )
        if selected.mode is not None and (
            selected.mode != mode or content != entry.content
        ):
            raise ValueError("network settlement differs from recording selection")
        if (
            selected.mode is not None
            and selected.execution is not None
            and measured(route)
        ):
            check_recorded_interval(entry.interval, selected.interval)


def batches_of(source: object) -> dict[tuple[str, str], tuple[int, int]]:
    found = {}
    for attempt, _ in getattr(source, "attempts")():
        for _, record in getattr(source, "iterate")(attempt, 1, only={CALL}):
            batch = record.payload["batch"]
            if batch is not None:
                found[attempt, str(record.payload["execution"])] = tuple(batch)
    return found


def suffix_recording(
    lock: Lock,
    route: str,
    run: str,
    records: Sequence[tuple[str, Mapping[str, object]]],
    batches: Mapping[tuple[str, str], tuple[int, int]] | None,
    body: Body,
    *,
    cached: bool = False,
) -> RecordingObjects:
    where = f"the reply list of route {route} in run {run}"
    if batches is None:
        refuse(
            "source_not_recorded",
            where,
            "a checkpoint file has no journal",
            "use the run or import its run export",
        )
    if route not in cast(Mapping[str, object], lock.network.get("routes", {})):
        refuse(
            "route_unknown",
            where,
            "the source run has no such route",
            "choose a route of the source run",
        )
    if lock.recording_messages == "digest":
        refuse(
            "source_not_recorded",
            where,
            "the source kept network bodies as digests only",
            "record the source with options.recording.messages set to full",
        )
    packages = frozenset(cast(dict[str, JsonValue], lock.network.get("packages", {})))
    return collect_recording(
        route, where, records, batches, body, packages, cached=cached
    )
