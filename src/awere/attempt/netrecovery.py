"""The network of an attempt that repeats history (spec S7 7.12, 7.13.5, S9 9.10.7,
S10 10.6.1): the source mode of each route, the effects after a checkpoint that need
an acknowledgement, and the recorded replies a `recorded` route serves.

Pure but for `configure`: a lock, the operation, the user's choices and
`run.network` payloads in; the attempt's `route_sources`, its `effects` and refusals
out.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, cast

from awere.attempt.records import CATCH_UP, COMMIT, NETWORK
from awere.attempt.viewreader import chain_of
from awere.base.refusal import Refusal
from awere.base.refusing import engineering
from awere.lock.lock import Lock
from awere.network.replay import Ignore, ignore_of
from awere.storage.objects.store import OBJECT_SCHEME
from awere.values.common import CitedObjectReference

OPERATIONS = ("run", "restore", "derive", "rerun")
type Payload = Mapping[str, object]


if TYPE_CHECKING:
    from awere.network.attempt import NetworkAttempt


@dataclass(frozen=True)
class NetworkChoice:
    """What the user chose for the network of a restore, derive or rerun:
    `--source ROUTE=live|recorded|cached` and
    `--acknowledge-effects`."""

    sources: Mapping[str, str] = field(default_factory=dict)
    acknowledge_effects: bool = False


def _routes(lock: Lock) -> dict[str, Mapping[str, object]]:
    routes = lock.network.get("routes", {})
    assert isinstance(routes, Mapping)
    return {
        str(key): cast(Mapping[str, object], route)
        for key, route in routes.items()
        if isinstance(route, Mapping)
    }


def route_sources(
    lock: Lock, operation: str, choice: NetworkChoice | None = None
) -> tuple[dict[str, dict[str, str | None]], list[Refusal]]:
    """Resolve the selected mode and report choices that do not fit the route."""
    choices = {} if choice is None else choice.sources
    routes = _routes(lock)
    found: dict[str, dict[str, str | None]] = {}
    refusals = [
        engineering(
            "route_unknown",
            f"source mode of route {key}",
            "the lock has no such route",
            "name a route of the lock: " + ", ".join(sorted(routes)),
        )
        for key in sorted(choices.keys() - routes.keys())
    ]
    packages = cast(
        Mapping[str, Mapping[str, object]], lock.network.get("packages", {})
    )
    for key, route in sorted(routes.items()):
        target = route.get("target")
        kind = next(iter(target)) if isinstance(target, Mapping) else target
        selected = choices.get(key)
        reason = None
        mode = "recorded" if kind == "recording" else "live"
        if kind == "real":
            if operation in ("run", "restore"):
                mode = (
                    "recorded"
                    if "recording" in route
                    else "cached"
                    if "cache" in route
                    else "live"
                )
            if selected is not None:
                mode = selected
        if selected is not None and kind != "real":
            reason = "only real routes accept a source mode"
        elif selected is not None and operation == "run":
            reason = "a fresh run selects cached replies in its run spec"
        elif mode not in ("live", "recorded", "cached"):
            reason = f"{mode!r} is not a source mode of a route"
        elif (
            kind == "real"
            and mode == "recorded"
            and any(
                key in cast(list[str], package.get("network", []))
                for package in packages.values()
            )
        ):
            reason = "a network package has no logical position to use a recording"
        if reason is not None:
            refusals.append(
                engineering(
                    "source_mode_refused",
                    f"source mode of route {key}",
                    reason,
                    "use --source ROUTE=live|recorded|cached on an eligible real route",
                )
            )
        elif kind != "deny":
            found[key] = {"mode": mode}
    return found, refusals


def _route_identities(route: Mapping[str, object]) -> set[str]:
    """The identities one route names (S9 9.8): its credentials, and the value and
    derivation key of each substitution, which are supplied like a credential."""
    found: set[str] = set()
    credentials = route.get("credentials", [])
    if isinstance(credentials, list):
        found.update(item for item in credentials if isinstance(item, str))
    rules = route.get("substitutions", [])
    for rule in rules if isinstance(rules, list) else []:
        if not isinstance(rule, Mapping):
            continue
        derived = rule.get("derived")
        for identifier in (
            rule.get("value"),
            derived.get("key") if isinstance(derived, Mapping) else None,
        ):
            if isinstance(identifier, str):
                found.add(identifier)
    return found


def _cannot_go_live(
    route: Mapping[str, object], chosen: Mapping[str, str | None]
) -> bool:
    """Whether a route can leave identities used only by it absent (S9 9.8)."""
    return route.get("target") == "deny" or chosen.get("mode") == "recorded"


def credential_destinations(
    lock: Lock, operation: str, choice: NetworkChoice | None = None
) -> list[tuple[str, str]]:
    """Each identity and route that may originate a request in this invocation."""
    sources, _ = route_sources(lock, operation, choice)
    return sorted(
        (identifier, key)
        for key, route in _routes(lock).items()
        if not _cannot_go_live(route, sources.get(key, {}))
        for identifier in _route_identities(route)
    )


def absent_identities(
    lock: Lock, sources: Mapping[str, Mapping[str, str | None]]
) -> set[str]:
    """The route identities the invocation may leave absent: those that only routes
    which cannot go live name (S9 9.8). An identity any live route also names is kept,
    so the value is still required where a request may originate."""
    live: set[str] = set()
    dead: set[str] = set()
    for key, route in _routes(lock).items():
        identities = _route_identities(route)
        if not identities:
            continue
        where = dead if _cannot_go_live(route, sources.get(key, {})) else live
        where.update(identities)
    return dead - live


@dataclass(frozen=True)
class Effects:
    """The network effects after a checkpoint (S9 9.10.7 item 4): those that need an
    acknowledgement, and the uncertain ones on `side_effects: false` routes."""

    listed: tuple[dict[str, object], ...] = ()
    exempt: int = 0
    lost: int = 0
    """The package requests open at the cut, which a restore loses (S9 9.6.9)."""
    unconsumed: int = 0
    """The package requests settled at the cut whose reply may be unread."""
    overlapped: int = 0
    """Equal overlapping requests with different replies in the checkpoint's restore
    lists (S7 7.12.5, `restore_duplicates_overlapped`)."""

    def document(self, acknowledged: bool) -> dict[str, object]:
        """The attempt's `effects`."""
        found: dict[str, object] = {
            "acknowledged": list(self.listed) if acknowledged else [],
            "uncertain_calls_unacknowledged": self.exempt,
        }
        if self.lost or self.unconsumed:
            found["package_requests_lost"] = self.lost
            found["package_requests_unconsumed"] = self.unconsumed
        if self.overlapped:
            found["restore_duplicates_overlapped"] = self.overlapped
        return found

    def with_packages(self, packages: Mapping[str, object], attempt: str) -> Effects:
        """These effects and those of the package requests of a checkpoint's
        `packages` member (S9 9.6.9 item 7): each is counted, and one on a
        `side_effects: true` route is listed, since the package may repeat it."""
        listed = list(self.listed)
        lost = unconsumed = 0
        for key, kept in sorted(packages.items()):
            if not isinstance(kept, Mapping):
                continue
            for member, outcome in (
                ("open_requests", "open"),
                ("unconsumed_requests", "unconsumed"),
            ):
                items = kept.get(member, [])
                assert isinstance(items, list)
                if member == "open_requests":
                    lost += len(items)
                else:
                    unconsumed += len(items)
                for item in items:
                    assert isinstance(item, Mapping)
                    if item.get("side_effects") is True:
                        listed.append(
                            {
                                "attempt": attempt,
                                "network": item["network"],
                                "route": item["route"],
                                "execution": None,
                                "outcome": outcome,
                                "uncertain": outcome == "open"
                                or item.get("resolved") is False,
                                "package": key,
                            }
                        )
        return Effects(tuple(listed), self.exempt, lost, unconsumed)


def _calls(payloads: Iterable[Payload]) -> list[dict[str, object]]:
    """Each request in the order of its first record: its settlement, with `live`
    when it had an intent; an intent with none is unresolved (S7 7.7.1 item 5), as
    `awere.runs.network.calls` reads it."""
    found: dict[object, dict[str, object]] = {}
    for payload in payloads:
        number = payload["network"]
        if payload["phase"] == "segment":
            continue
        if payload["phase"] == "intent":
            found.setdefault(number, {**payload, "resolved": False, "live": True})
        else:
            found[number] = {**payload, "live": number in found}
    return list(found.values())


def effects_after(records: Iterable[tuple[str, Payload]], lock: Lock) -> Effects:
    """The effects of the `run.network` records after a checkpoint, `(attempt,
    payload)` in journal order: each request on a `side_effects: true` route, resolved
    (it would be repeated or lost) or not (uncertain). A request was sent when it has
    an intent, a live miss of a `recorded` route included; a reply served again was
    not."""
    routes = _routes(lock)
    by_attempt: dict[str, list[Payload]] = {}
    for attempt, payload in records:
        by_attempt.setdefault(attempt, []).append(payload)
    listed: list[dict[str, object]] = []
    exempt = 0
    for attempt, payloads in by_attempt.items():
        for call in _calls(payloads):
            key = call.get("route")
            if not isinstance(key, str):
                continue
            if call.get("live") is not True:
                continue  # nothing was sent: no effect
            route = routes.get(key, {})
            uncertain = call.get("resolved") is False
            if route.get("side_effects") is not True:
                exempt += int(uncertain)
                continue
            listed.append(
                {
                    "attempt": attempt,
                    "network": call["network"],
                    "route": key,
                    "execution": call.get("execution"),
                    "outcome": call.get("outcome"),
                    "uncertain": uncertain,
                }
            )
    return Effects(tuple(listed), exempt)


def effects_refusal(
    effects: Effects, choice: NetworkChoice | None, what: str
) -> list[Refusal]:
    """`external_effects_unacknowledged` unless the user acknowledged the effects."""
    if not effects.listed or (choice is not None and choice.acknowledge_effects):
        return []
    uncertain = sum(1 for item in effects.listed if item["uncertain"])
    routes = sorted({str(item["route"]) for item in effects.listed})
    return [
        engineering(
            "external_effects_unacknowledged",
            what,
            f"{len(effects.listed)} request(s) on routes with `side_effects: true` "
            f"({', '.join(routes)}) came after the checkpoint, {uncertain} of uncertain "
            "outcome; continuing would repeat or lose them (S7 7.13.5)",
            "acknowledge them with --acknowledge-effects, which records them in the "
            "attempt",
        )
    ]


def key_refusals(
    network: NetworkAttempt | None,
    sources: Mapping[str, Mapping[str, str | None]],
    earlier: Iterable[tuple[str, Mapping[str, str]]] = (),
    unchecked: set[str] | None = None,
) -> list[Refusal]:
    """`substitution_key_missing` and `substitution_key_changed` (S9 9.8): a route that
    may go live in this attempt (a live or cached source mode) with a rule
    derived from a key needs that key, with the check value of every earlier record
    that has one (`earlier`: what holds it and its `substitution_checks`) and of each
    recording the routes name. Recorded routes need no key."""
    if network is None:
        return []
    needed: dict[str, list[str]] = {}
    for route in network.table.routes:
        chosen = sources.get(route.key, {})
        live = route.target == "real" and chosen.get("mode") != "recorded"
        if not live:
            continue
        for rule in route.substitutions:
            if rule.key:
                needed.setdefault(rule.key, []).append(route.key)
    held = tuple(earlier)
    refusals: list[Refusal] = []
    for key, routes in sorted(needed.items()):
        what = f"the substitution key {key} of route(s) {', '.join(sorted(routes))}"
        value = network.checks.get(key)
        if value is None:
            if unchecked is not None:
                unchecked.add(key)
                continue
            refusals.append(
                engineering(
                    "substitution_key_missing",
                    what,
                    "a route that may go live derives placeholders from the key, and"
                    " the invocation supplies no value for it",
                    f"supply the key, as a credential: --credential {key}=ENV; recorded"
                    " routes work without it",
                )
            )
            continue
        changed = sorted(
            {where for where, checks in held if checks.get(key, value) != value}
        )
        if changed:
            refusals.append(
                engineering(
                    "substitution_key_changed",
                    what,
                    "its check value differs from that of "
                    + ", ".join(changed)
                    + ": the same real value would get another placeholder",
                    "supply the key those used; a lost key leaves recorded routes only",
                )
            )
    return refusals


def configure(
    network: NetworkAttempt,
    lock: Lock,
    sources: Mapping[str, Mapping[str, str | None]],
    *,
    recording_state: object = None,
) -> None:
    network.modes = {key: str(value["mode"]) for key, value in sources.items()}
    network.ignore = {key: ignore_of(route) for key, route in _routes(lock).items()}
    if isinstance(recording_state, Mapping):
        for key, held in network.recordings.items():
            if not held.cursor:
                held.cursor = key
            held.restore(recording_state)


def list_ignore(lock: Lock) -> Callable[[str], Ignore]:
    """The `match_ignore` of each locked route, by key."""
    routes = _routes(lock)
    return lambda key: ignore_of(routes.get(key))


def network_records(
    source: object, attempt: str, after: int = 0
) -> tuple[tuple[str, Payload], ...]:
    """The `run.network` records of `attempt` of a store or a run source after journal
    sequence `after`, as `(attempt, payload)`."""
    iterate = getattr(source, "iterate")
    return tuple(
        (attempt, cast(Payload, record.payload))
        for _, record in iterate(attempt, after + 1, only={NETWORK})
    )


def records_after(
    source: object, attempt: str, after: int
) -> tuple[tuple[str, Payload], ...]:
    """The `run.network` records after a checkpoint taken in `attempt` at journal
    sequence `after`: in that attempt after its cut, and in every later attempt of a
    store or a run source (S9 9.10.7 item 4)."""
    found: list[tuple[str, Payload]] = []
    later = False
    for attempt_id, _ in cast(Any, source).attempts():
        if attempt_id == attempt:
            later = True
            found += network_records(source, attempt_id, after)
        elif later:
            found += network_records(source, attempt_id)
    return tuple(found)


def committed_network(
    source: object,
    *,
    include_package_sources: frozenset[str] = frozenset(),
    after: tuple[str, int] | None = None,
) -> tuple[tuple[str, Payload], ...]:
    """The `run.network` records of the executions that the run committed, in
    whichever attempt it committed them, as `(attempt, payload)` in journal order: what
    a rerun's `recorded` routes serve (S7 7.12.1 and 7.12.3).

    The run's history is the chain of attempts that restored a checkpoint, each up to
    the cut it was restored from (`chain_of`). In each, the records of an execution
    count when the same attempt committed it: a failed execution and one after a cut
    are not the run's, and neither are the replies a catch-up served again, which
    carry the journaled execution they repeat (the records of an instance between its
    `run.caught_up` start and end). A package's own live request, which has no
    execution, counts where it was made. A recording extractor includes recorded
    requests of the named packages as well, so it can refuse those routes. A selection
    after a cut keeps only records later than its attempt and sequence, while still
    reading earlier catch-up and commit markers in that attempt."""
    chain = chain_of(cast(Any, source))
    iterate = getattr(source, "iterate")
    found: list[tuple[str, Payload]] = []
    reached_cut = after is None
    for attempt, _ in cast(Any, source).attempts():
        minimum = 0
        if after is not None and attempt == after[0]:
            reached_cut, minimum = True, after[1]
        if not reached_cut or attempt not in chain:
            continue
        stop = chain[attempt]
        committed: set[object] = set()
        held: list[Payload] = []
        catching_up: set[object] = set()
        for sequence, record in iterate(attempt, 1, only={NETWORK, COMMIT, CATCH_UP}):
            if stop is not None and sequence > stop:
                break
            payload = record.payload
            if record.record_type == COMMIT:
                committed.add(payload.get("execution"))
            elif record.record_type == CATCH_UP:
                if payload.get("phase") == "started":
                    catching_up.add(payload.get("instance"))
                else:
                    catching_up.discard(payload.get("instance"))
            elif sequence > minimum and payload.get("source") not in catching_up:
                held.append(cast(Payload, payload))
        for payload in held:
            execution = payload.get("execution")
            if execution in committed or (
                execution is None
                and (
                    payload.get("source_mode") == "live"
                    or payload.get("source") in include_package_sources
                )
            ):
                found.append((attempt, payload))
    return tuple(found)


def cited_object_from_ref(ref: Mapping[str, object]) -> CitedObjectReference:
    """The object of a body reference `{digest, size, media_type}` of a record."""
    digest = str(ref["digest"])
    return CitedObjectReference(
        OBJECT_SCHEME,
        digest,
        digest=digest,
        media_type=str(ref["media_type"]),
        size=int(str(ref["size"])),
    )
