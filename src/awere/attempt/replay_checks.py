"""Derived-number and ordering checks of replay (S7 7.8.4).

This is deliberately separate from the live fold and its auxiliary rebuilds.
The replay keeps open calls, their settlements, pending intents and selections,
intervals from locked recordings and unresolved failures. A late
settlement consults the source journal rather than retaining committed identities.
Inputs already present at retirement are remembered only through that event's
consequences, so their drops are not mistaken for later arrivals.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, cast

from awere.attempt.fold import Fold
from awere.attempt.recordings import (
    charged_interval,
    check_recorded_interval,
    measured,
    recording_intervals,
)
from awere.attempt.records import (
    CALL,
    CATCH_UP,
    COMMIT,
    DROPPED,
    FAILURE,
    FRAMEWORK_EVENT,
    HOLD,
    NETWORK,
    RECORDING_SELECTED,
    RESUMED,
    RETRY,
    Record,
    RecordError,
    RecordKind,
    base_execution,
    record_type,
    unpos,
)
from awere.attempt.stream_checks import ReplyStream, check_stream
from awere.base.duration import parse_duration
from awere.base.hosts import canonical_host, valid_name
from awere.lock.lock import Lock
from awere.lock.network_checks import address_rules, scope_problem
from awere.logical_time.position import Position
from awere.network.table import DEFAULT_PORTS
from awere.schedule.model import DurationSource
from awere.schedule.network import (
    Exchange,
    charge,
    cost_of,
    recorded_charge,
    settled_duration,
)
from awere.values.storage import ObjectStore


@dataclass
class _Call:
    execution: str
    measured: bool
    elapsed: int = 0
    exchanges: list[Exchange] = field(default_factory=list)


type Commits = dict[str, tuple[str, str, int, int]]
"""Execution id to attempt, instance, call time and commit index."""


class Repetition:
    """One instance repeats calls serially, including network and evidence."""

    def __init__(self, p: Mapping[str, Any]) -> None:
        self.name: str = p["instance"]
        self.attempts = set(p["attempts"])
        self.count: int = p["calls"]
        self.seen: dict[str, int | None] = {}
        self.sequence: dict[str, int] = {}
        self.completed: list[str] = []

    def observe(self, execution: str, t: int | None = None) -> None:
        if execution in self.seen and execution != next(reversed(self.seen)):
            raise RecordError("return to an earlier catch-up execution")
        if t is not None and self.seen.get(execution) not in (None, t):
            raise RecordError("catch-up call time changed")
        if t is not None or execution not in self.seen:
            self.seen[execution] = t
        if len(self.seen) > self.count:
            raise RecordError("too many catch-up calls")

    def close(self, p: Mapping[str, Any]) -> None:
        self.completed = list(p["executions"])
        completed = set(self.completed)
        if p.get("execution") is not None:
            if p["execution"] in completed:
                raise RecordError("divergence on a completed call")
            self.observe(p["execution"])
        missing = [e for e in self.seen if e not in completed]
        if (
            len(completed) != len(self.completed)
            or len(completed) + len(missing) > self.count
            or p["phase"] == "finished"
            and (missing or len(completed) != self.count)
            or missing
            and missing != [next(reversed(self.seen))]
            or [e for e in self.completed if e in self.seen] + missing
            != list(self.seen)
        ):
            raise RecordError("catch-up observations differ from executions")

    def executions(self) -> dict[str, None]:
        """Completed executions and, if interrupted, the observed tail."""
        return dict.fromkeys([*self.completed, *self.seen])

    def check(self, commits: Commits) -> None:
        previous = -1
        for execution in self.executions():
            call = commits.get(execution)
            if (
                not call
                or call[0] not in self.attempts
                or call[1] != self.name
                or self.seen.get(execution) not in (None, call[2])
                or call[3] <= previous
            ):
                raise RecordError("catch-up differs from committed calls")
            previous = call[3]


class RetryChecks:
    """One-use operator orders and automatic retry budgets (S10 10.5)."""

    def __init__(self) -> None:
        self.held: dict[str, Any] | None = None
        self.failed: dict[str, tuple[str, str, bool]] = {}
        self.held_failures: set[str] = set()
        self.orders: set[str] = set()
        self.automatic: dict[str, int] = {}
        self.used: set[tuple[str, bool]] = set()

    def observe(self, kind: str, p: Mapping[str, Any]) -> None:
        if kind == HOLD:
            if not p.get("while_held"):
                self.held = {k: v for k, v in p.items() if k != "while_held"}
            if p.get("failure") in self.failed:
                self.held_failures.add(p["failure"])
        elif kind == FAILURE:
            execution = p["position"]["failed_execution"]
            name = p["instance"]
            if p["phase"] == "catch_up":
                self.failed = {k: v for k, v in self.failed.items() if v[0] != name}
            elif (
                execution
                and p["phase"] == "call"
                and not p["uncertain"]
                and not p["validity"]
            ):
                self.failed[p["failure"]] = (name, execution, p["repeats"])
        elif kind == RESUMED and p.get("from") != "pause":
            hold = p.get("hold")
            if p.get("from") != "hold" or not isinstance(hold, Mapping):
                raise RecordError("invalid hold resume")
            orders = hold.get("operator_reissues")
            if (
                not isinstance(orders, (tuple, list))
                or hold.get("resumable") is not True
                or self.held
                != {k: v for k, v in hold.items() if k != "operator_reissues"}
                or list(orders)
                != [e for _, e, _ in sorted(self.failed[k] for k in self.held_failures)]
                or len(set(orders)) != len(orders)
                or not self.orders.isdisjoint(orders)
            ):
                raise RecordError("invalid operator reissues")
            self.held = None
            self.orders.update(orders)
            self.held_failures.clear()
        elif kind == RETRY:
            failed = p["failed"]
            prior = self.failed.pop(p["failure"], None)
            if not prior or prior[1] != failed or p["failure"] in self.held_failures:
                raise RecordError(f"retry of {failed} has no eligible failure")
            ordered = failed in self.orders
            if ordered:
                self.orders.remove(failed)
                if p["backoff"] != 0:
                    raise RecordError("operator reissue has nonzero backoff")
            else:
                if prior[2]:
                    # S10 10.5 item 3: a repeat would send a request again.
                    raise RecordError(f"automatic retry of {failed} would ask again")
                base = base_execution(failed)
                self.automatic[base] = self.automatic.get(base, 0) + 1
                if self.automatic[base] > 3:
                    raise RecordError(f"automatic retry budget exceeded for {base}")
            self.used.add((prior[0], ordered))

    def check_lock(self, lock: Lock) -> None:
        groups = {g.id: g for g in lock.dynamic_instances}
        for name, ordered in self.used:
            row = lock.instances.get(name) or groups.get(name.rpartition("-")[0])
            if (
                lock.failure_preset == "strict"
                or not row
                or not row.deterministic
                or not ordered
                and row.retry != "single_step"
            ):
                raise RecordError(f"retry of {name} not authorized by the lock")


def check_destination(
    lock: Lock,
    source: str,
    key: str,
    authority: str | None,
    credential: str | None,
    *,
    lost: bool,
) -> None:
    """Bind the canonical authority and mediated identity to a live route."""
    routes = cast(Mapping[str, Any], lock.network.get("routes", {}))
    route = routes.get(key)
    if not route or address_rules(key, route):
        raise RecordError("invalid live route")
    target = route["target"]
    group, _, ordinal = source.rpartition("-")
    instance = lock.instances.get(source) or next(
        (g for g in lock.dynamic_instances if ordinal.isdigit() and g.id == group), None
    )
    packages = cast(Mapping[str, Any], lock.network.get("packages", {}))
    granted = (
        instance.network if instance else packages.get(source, {}).get("network", [])
    )
    if key not in granted or target == "deny":
        raise RecordError("live route not granted to source")
    package = isinstance(target, Mapping) and "package" in target
    if lost and package and authority is None and credential is None:
        return
    scheme, _, address = (authority or "").partition("://")
    host, _, port = address.rpartition(":")
    if scheme not in DEFAULT_PORTS or not host or "%" in host:
        raise RecordError("invalid live authority")
    if key == "*":
        if (
            not valid_name(host)
            or port != str(DEFAULT_PORTS[scheme])
            or any(canonical_host(k) == host for k in routes)
            or route.get("credentials")
        ):
            raise RecordError("invalid wildcard authority")
    elif (
        host != canonical_host(key)
        or scheme != route.get("scheme", "https")
        or port != str(route.get("port", DEFAULT_PORTS[scheme]))
    ):
        raise RecordError("live authority differs from route")
    if not route.get("credentials") and credential is None:
        return
    identity = lock.credential_identities.get(credential or "")
    if (
        scheme != "https"
        or package
        or not identity
        or identity.use != "mediated"
        or credential not in route.get("credentials", [])
        or not instance
        or credential not in instance.credentials.values()
        or scope_problem(identity.scope, key, route)
    ):
        raise RecordError("live credential not granted to source on route")


class ReplayChecks:
    """Feed every record before applying it, including evidence and control.

    `committed_at` looks up an execution's commit in the already-read prefix.
    `timebase` reads the attempt's lock only when a settlement costs time.
    """

    def __init__(
        self,
        timebase: Callable[[], int],
        committed_at: Callable[[str], int | None],
        removed_at: Callable[[str], Position | None],
        routes: Mapping[str, Mapping[str, object]] | None,
        lock: Lock | None = None,
        repeated_calls: Callable[[Repetition], Commits] | None = None,
        *,
        objects: ObjectStore | None = None,
        full: bool = True,
    ) -> None:
        self.objects = objects
        self.full = full
        self.timebase = timebase
        self.committed_at = committed_at
        self.removed_at = removed_at
        self.routes = routes
        self.lock = lock
        self.retries = RetryChecks()
        self.intervals: dict[str, list[tuple[int, int] | None]] = {}
        self.selections: dict[int, tuple[object, object, object]] = {}
        self.intents: set[int] = set()
        self.streams: dict[int, ReplyStream] = {}
        self.calls: dict[str, _Call] = {}
        self.failures: dict[str, str] = {}
        self.repeated_calls = repeated_calls
        self.catching_up: dict[str, Repetition] = {}
        self.retiring_inputs: set[str] = set()

    def _check_settlement(self, sequence: int, payload: Mapping[str, object]) -> None:
        number = cast(int, payload["network"])
        had_intent = number in self.intents
        self.intents.discard(number)
        stream = self.streams.pop(number, None)
        live = payload.get("source_mode") == "live"
        lost = payload.get("outcome") == "mediator_lost"
        reused = not live and payload.get("recording_entry") is not None
        if lost and not (had_intent or stream or reused):
            raise RecordError(f"settlement {number} has no preceding intent or segment")
        check_stream(stream, payload, self.objects, full=self.full)
        if self.routes is None or payload.get("source") in self.catching_up:
            return
        key = cast(str | None, payload.get("route"))
        selected = self.selections.pop(number, None)
        entry = payload.get("recording_entry")
        if (selected is not None or entry is not None) and (
            live or selected != (payload.get("execution"), key, entry)
        ):
            raise RecordError(
                f"sequence {sequence}: settlement {number} differs from recording selection"
            )
        route = self.routes.get(key, {}) if key is not None else {}
        target = route.get("target")
        package = isinstance(target, Mapping) and "package" in target
        outcome = payload.get("outcome")
        sent_upstream = live and outcome != "denied"
        # S7 7.7.1: only requests sent outside the framework need an intent.
        if (lost and not reused or sent_upstream) and not package and not had_intent:
            raise RecordError(
                f"sequence {sequence}: settlement {number} of a request sent "
                "upstream has no preceding intent"
            )
        if (
            reused
            and key is not None
            and measured(route)
            and payload.get("execution") is not None
            and payload.get("t") is not None
        ):
            try:
                if key not in self.intervals:
                    if self.objects is None:
                        raise ValueError("recording list unavailable")
                    self.intervals[key] = recording_intervals(route, self.objects)
                index = cast(int, entry)
                check_recorded_interval(
                    self.intervals[key][index], charged_interval(payload)
                )
            except (ValueError, KeyError, IndexError, TypeError) as error:
                raise RecordError(
                    f"sequence {sequence}: settlement {number}: {error}"
                ) from error
        # S7B 7B.4: a fixed charge must agree with the route, even when the
        # recorded commit happens to agree with the settlement's arithmetic.
        duration_source = route.get("duration_source")
        charged = payload.get("charge")
        if isinstance(duration_source, Mapping) and isinstance(charged, Mapping):
            declared = duration_source.get("duration")
            duration = charged.get("duration")
            if isinstance(declared, str) and duration is not None:
                try:
                    matches = settled_duration(duration) == parse_duration(declared)
                except (TypeError, ValueError, ZeroDivisionError) as error:
                    raise RecordError(
                        f"sequence {sequence}: settlement {number}: invalid duration: {error}"
                    ) from error
                if not matches:
                    raise RecordError(
                        f"sequence {sequence}: settlement {number} charged duration "
                        f"{duration}, but route {key!r} declares {declared}"
                    )

    def apply(self, sequence: int, record: Record, fold: Fold | None) -> None:
        p = record.payload
        kind = record.record_type
        if self.lock is not None:
            self.retries.observe(kind, p)
            if kind == RETRY:
                self.retries.check_lock(self.lock)
            if (
                kind == NETWORK
                and p.get("phase") != "segment"
                and p.get("source_mode") == "live"
                and p.get("outcome") != "denied"
            ):
                check_destination(
                    self.lock,
                    str(p["source"]),
                    str(p["route"]),
                    cast(str | None, p["authority"]),
                    cast(str | None, p["credential"]),
                    lost=p.get("outcome") == "mediator_lost",
                )
        if kind == CATCH_UP:
            instance = cast(str, p["instance"])
            if p.get("phase") == "started":
                self.catching_up[instance] = Repetition(p)
            else:
                repeated = self.catching_up.pop(instance)
                repeated.close(p)
                if self.repeated_calls:
                    repeated.check(self.repeated_calls(repeated))
            return
        if kind in (NETWORK, "run.evidence"):
            repeated = self.catching_up.get(str(p.get("source", p.get("instance"))))
            if repeated and p.get("execution") is not None:
                repeated.observe(str(p["execution"]), cast(int | None, p.get("t")))
        if record_type(kind).kind is RecordKind.CAUSAL:
            # A settle may drop inputs that arrived earlier and were held by
            # wake_on. Its consequence records do not represent new arrivals.
            self.retiring_inputs.clear()
            if kind == FRAMEWORK_EVENT and fold is not None:
                for instance in cast(list[str], p.get("removed", [])):
                    self.retiring_inputs.update(fold.scheduler.queued_inputs(instance))
            for instance, w in cast(Mapping[str, int], p.get("elapsed") or {}).items():
                call = self.calls.get(instance)
                if call is None or not call.measured:
                    execution = instance if call is None else call.execution
                    status = (
                        "no call in flight" if call is None else "declared duration"
                    )
                    raise RecordError(
                        f"call {execution}: published elapsed {w}, but {status}"
                    )
                call.elapsed = max(call.elapsed, w)

        if kind == DROPPED and p["reason"] == "receiver_removed":
            identifier = cast(str, p["id"])
            if identifier in self.retiring_inputs:
                self.retiring_inputs.remove(identifier)
                return
            instance = cast(str, p["receiver"])
            removal = self.removed_at(instance)
            effective = unpos(p["effective"])
            if removal is not None and effective is not None and effective < removal:
                raise RecordError(
                    f"input {p['id']} at {effective} arrived after {instance} "
                    f"was removed at {removal}"
                )
        elif kind == CALL:
            if fold is None:
                return  # Replay diagnoses a call before the start state.
            instance = cast(str, p["instance"])
            self.calls[instance] = _Call(
                cast(str, p["execution"]),
                fold.scheduler.declaration(instance).duration
                is DurationSource.MEASURED,
            )
        elif kind == RECORDING_SELECTED:
            number = cast(int, p["network"])
            if number in self.selections:
                raise RecordError(f"sequence {sequence}: duplicate recording selection")
            self.selections[number] = p["execution"], p["route"], p["entry"]
        elif kind == NETWORK and p.get("phase") == "intent":
            self.intents.add(cast(int, p["network"]))
        elif kind == NETWORK and p.get("phase") == "segment":
            self.streams.setdefault(cast(int, p["network"]), ReplyStream(p)).add(p)
        elif kind == NETWORK and p.get("phase") == "settled":
            self._check_settlement(sequence, p)
            if p.get("source") in self.catching_up:
                # Catch-up repeats a committed execution under its original id
                # (S7 7.12.5). These are not that call's original settlements.
                return
            execution = cast(str | None, p.get("execution"))
            if execution is None:
                return
            call = next(
                (c for c in self.calls.values() if c.execution == execution), None
            )
            if call is None:
                commit = self.committed_at(execution)
                if commit is not None:
                    raise RecordError(
                        f"call {execution}: settlement sequence {sequence} exceeds "
                        f"commit sequence {commit}"
                    )
                return  # Outside an advance (for example restore), no call charge.
            try:
                exchange = cost_of(p)
            except (
                ValueError,
                TypeError,
                KeyError,
                IndexError,
                ZeroDivisionError,
            ) as error:
                raise RecordError(
                    f"call {execution}: invalid settlement: {error}"
                ) from error
            if exchange is not None:
                call.exchanges.append(exchange)
        elif kind == FAILURE:
            position = cast(Mapping[str, object], p.get("position") or {})
            failed = cast(str | None, position.get("failed_execution"))
            if failed is not None:
                self.failures[cast(str, p["failure"])] = failed
                for call in self.calls.values():
                    if call.execution == failed:
                        call.exchanges.clear()  # A failed execution's charge is void.
        elif kind == RETRY:
            execution = cast(str, p["execution"])
            failed = cast(str, p["failed"])
            failure = cast(str, p["failure"])
            found = self.failures.pop(failure, None)
            if found != failed:
                raise RecordError(
                    f"call {execution}: retry names failed execution {failed}, "
                    f"preceding failure {failure} records {found}"
                )
            for call in self.calls.values():
                if base_execution(call.execution) == base_execution(failed):
                    call.execution = execution
                    call.exchanges.clear()
        elif kind == COMMIT:
            execution = cast(str, p["execution"])
            instance = cast(str, p["instance"])
            call = self.calls.get(instance)
            if call is None:
                return  # The fold diagnoses a missing call.
            if call.execution != execution:
                raise RecordError(
                    f"call {execution}: committed execution {execution}, "
                    f"call in flight {call.execution}"
                )
            try:
                compute = recorded_charge if call.measured else charge
                computed = (
                    compute(call.exchanges, self.timebase()) if call.exchanges else 0
                )
            except ValueError as error:
                raise RecordError(
                    f"call {execution}: invalid charge inputs: {error}"
                ) from error
            recorded = p.get("charge")
            valid = (
                type(recorded) is int and recorded == computed
                if computed
                else recorded is None
            )
            if not valid:
                raise RecordError(
                    f"call {execution}: recorded charge {recorded}, "
                    f"recomputed charge {computed} (null when zero)"
                )
            d = cast(int | None, p.get("measured_duration"))
            if call.measured and (d is None or call.elapsed > d):
                raise RecordError(
                    f"call {execution}: published elapsed {call.elapsed} exceeds "
                    f"committed measured_duration {d}"
                )
            del self.calls[instance]
            self.failures = {
                key: value
                for key, value in self.failures.items()
                if base_execution(value) != base_execution(execution)
            }
