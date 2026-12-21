"""S4 4.5.6-4.5.7, 4.8 and S7 7.8.4 items 1-4: the checks ``charge``,
``charge.settlement``, ``fence``, ``intent``, ``published_bound`` and ``retry_order``
over the records of one attempt."""

import math
from collections.abc import Iterable
from fractions import Fraction

from .interfaces import Document, Finding
from .wire import as_dict

NS = 10**9


class ChargeRefused(Exception):
    """A call whose requests have no charge: ``route_time_unprovable``,
    ``task_tag_repeated``.
    """


def exchanges(settlements: list[Document]) -> list[Document]:
    """The costing exchanges of settled payloads (S7B 7B.4 settlement `charge` row)."""
    out = []
    for settlement in settlements:
        charge = settlement.get("charge")
        if type(charge) is not dict or set(charge) == {"by"}:
            continue  # absent, null, or a computed duration that failed: no exchange
        exchange = {}
        if settlement.get("task") is not None:
            exchange["task"] = settlement["task"]
        if "duration" in charge:
            out.append(exchange | {"duration": charge["duration"]})
        elif "interval" in charge:
            if source := settlement.get("source_execution"):
                exchange["source"] = source
            out.append(exchange | {"wall": charge["interval"]})
    return out


def union_length(intervals):
    """The length of the union of intervals (S4 4.5.6 item 3)."""
    total, end = 0, None
    for low, high in sorted(intervals):
        if end is None or low > end:
            total, end = total + high - low, high
        elif high > end:
            total, end = total + high - end, high
    return total


def route_time(exchanges, *, recorded_only=False):
    """Measure unions separately by source execution and sum their lengths."""
    groups = {}
    for exchange in exchanges:
        source = exchange.get("source")
        if "wall" in exchange and (source is not None or not recorded_only):
            groups.setdefault(source, []).append(exchange["wall"])
    return Fraction(sum(map(union_length, groups.values())), NS)


def charge(exchanges: list[Document], timebase: int, measured: bool = False) -> int:
    """C of S4 4.5.6 items 2-3 as revised by 4.5.7 item 2, or R of 4.8 item 3."""
    if measured:
        if any("duration" in exchange for exchange in exchanges):
            raise ChargeRefused("route_time_unprovable")
        return math.ceil(route_time(exchanges, recorded_only=True) * timebase)
    untagged = [exchange for exchange in exchanges if "task" not in exchange]
    declared_time = sum(Fraction(e["duration"]) for e in untagged if "duration" in e)
    tagged_time = critical_path([e for e in exchanges if "task" in e])
    return math.ceil((tagged_time + declared_time + route_time(untagged)) * timebase)


def critical_path(tagged: list[Document]) -> Fraction:
    """S4 4.5.7 item 2: P, the latest task clock or the latest arrival of a reply not
    taken.
    """
    longest, tasks = Fraction(0), {}
    for exchange in tagged:
        tasks.setdefault(exchange["task"]["id"], []).append(exchange)
    for task_exchanges in tasks.values():
        events = [
            (exchange["task"]["sent"], "send", exchange) for exchange in task_exchanges
        ]
        events += [
            (exchange["task"]["taken"], "take", exchange)
            for exchange in task_exchanges
            if exchange["task"]["taken"] is not None
        ]
        sequence_numbers = [event[0] for event in events]
        if len(set(sequence_numbers)) != len(sequence_numbers):
            raise ChargeRefused("task_tag_repeated")
        clock, arrival = Fraction(0), {}
        for _, kind, exchange in sorted(events, key=lambda event: event[0]):
            if kind == "send":
                cost = (
                    Fraction(exchange["duration"])
                    if "duration" in exchange
                    else Fraction(exchange["wall"][1] - exchange["wall"][0], NS)
                )
                arrival[id(exchange)] = clock + cost
                # The final task clock accounts for taken replies. Counting every
                # arrival also includes those the task never takes.
                longest = max(longest, arrival[id(exchange)])
            else:
                clock = max(clock, arrival[id(exchange)])
    return longest


def verify(
    lines: Iterable[Document],
    spec: Document,
    timebase: int,
    routes: dict[str, Document] | None = None,
) -> list[Finding]:
    """The findings (check, detail) of S7 7.8.4 items 1-4 and the settlement checks over
    one attempt's records. ``routes`` is the lock's `network.routes`, or None when no
    lock is at hand."""
    found = []
    measured = {
        measured_duration["name"]: measured_duration["duration"] == "measured"
        for measured_duration in spec["instances"]
    }
    group_measured = {
        group["id"]: group["instance"]["duration"] == "measured"
        for group in spec["dynamic_instances"]
    }
    flights = {}
    settled = {}
    committed = set()
    failed = {}
    catchup = set()
    intents = set()

    def is_measured(name):
        """Whether the instance or its group has a measured duration (S4 4.8)."""
        group = name.rpartition("-")[0]
        return measured.get(name, group_measured.get(group, False))

    def note(check, detail):
        found.append((check, f"{where}: {detail}"))

    def publish(elapsed):
        """Published progress requires a measured call in flight."""
        for name, published in (elapsed or {}).items():
            flight = flights.get(name)
            if flight is None or not flight["measured"]:
                note(
                    "published_bound",
                    f"elapsed {published} of {name}, which has no measured call in flight",
                )
            else:
                flight["ws"].append(published)

    for line in lines:
        record_type = line["record_type"]
        payload = line["payload"]
        where = f"sequence {line['sequence']}"
        if record_type in ("run.called", "run.committed", "run.framework_event"):
            # A call's own record publishes before the call is in flight.
            publish(payload.get("elapsed"))
        if record_type == "run.called":
            flights[payload["instance"]] = {
                "execution": payload["execution"],
                "measured": is_measured(payload["instance"]),
                "ws": [],
            }
        elif record_type == "run.network" and payload.get("phase") == "intent":
            intents.add(payload.get("network"))
        elif record_type == "run.network" and payload.get("phase") == "settled":
            if payload.get("source") in catchup:
                continue  # a catch-up repetition (S7B 7B.4)
            if payload.get("execution") in committed:
                note(
                    "fence",
                    f"settlement {payload.get('network')} names {payload['execution']} after its commit",
                )
            settled.setdefault(payload.get("execution"), []).append(payload)
            if routes is not None:  # with the lock at hand (an export)
                found += settlement_findings(
                    payload, routes.get(payload.get("route")), intents, where
                )
            intents.discard(payload.get("network"))
        elif record_type == "run.failed":
            e = payload["position"]["failed_execution"]
            failed[payload["failure"]] = e
            # A failed execution's charge is void (S4 4.5.6 item 4).
            settled.pop(e, None)
        elif record_type == "run.retried":
            if failed.get(payload["failure"]) != payload["failed"]:
                note(
                    "retry_order",
                    f"{payload['execution']} follows no run.failed of {payload['failed']}",
                )
            for flight in flights.values():
                if flight["execution"] == payload["failed"]:
                    flight["execution"] = payload["execution"]
        elif record_type == "run.caught_up":
            (catchup.add if payload["phase"] == "started" else catchup.discard)(
                payload["instance"]
            )
        if record_type == "run.committed":
            flight = flights.pop(payload["instance"], None)
            if flight is None:
                continue
            committed.add(payload["execution"])
            measured_duration = payload["measured_duration"]
            for published in flight["ws"]:
                if measured_duration is not None and published > measured_duration:
                    note(
                        "published_bound",
                        f"published elapsed {published} exceeds measured_duration {measured_duration}",
                    )
            try:
                recomputed = charge(
                    exchanges(settled.pop(payload["execution"], [])),
                    timebase,
                    flight["measured"],
                )
            except ChargeRefused as e:
                note("charge", f"{payload['execution']}: {e}")
                continue
            if (payload.get("charge") or 0) != recomputed:
                note(
                    "charge",
                    f"recorded charge {payload.get('charge')}, recomputed {recomputed}",
                )
    return found


def transient(settlement):
    """S7B 7B.4, Network records: every outcome but `ok`, and `ok` without a status or
    with 408, 429 or 502-504.
    """
    status = as_dict(settlement.get("response")).get("status")
    failed = settlement.get("outcome") != "ok"
    return failed or status in (None, 408, 429, 502, 503, 504)


def settlement_findings(settlement, route, intents, where):
    """``intent`` (S7 7.7.1 item 1), and the charge forms (S7B 7B.4 "Charge forms")
    that S7 7.8.4 item 1 checks before the arithmetic: a disagreeing form fails
    ``charge``, and is also the fact ``charge.settlement`` names."""
    network = settlement.get("network")
    if settlement.get("route") is not None and type(route) is not dict:
        detail = (
            f"{where}: settlement {network} names route {settlement.get('route')!r}, "
            "not in the lock"
        )
        return [("charge", detail)]
    route = route or {}
    duration_source = as_dict(route.get("duration_source"))
    target = route.get("target")
    findings = []
    # S7 7.7.1 item 1: a request sent upstream to a non-package target has an intent.
    if (
        settlement["source_mode"] == "live"
        and settlement["outcome"] != "denied"
        and not (type(target) is dict and "package" in target)
        and network not in intents
    ):
        detail = (
            f"{where}: settlement {network} of a request sent upstream has no intent"
        )
        findings.append(("intent", detail))
    # S7B 7B.4 "Charge forms", cases 1 to 4.
    outside_execution = (
        settlement.get("execution") is None
        or settlement.get("t") is None
        or settlement.get("route") is None
        or target == "deny"
    )
    measured = duration_source.get("kind") == "measured"
    if outside_execution or not measured and transient(settlement):
        allowed = None  # cases 1 and 3
    elif measured:
        allowed = {"interval"}  # case 2
    elif "duration" in duration_source:
        allowed = {"duration"}  # case 4, a fixed duration
    else:
        allowed = {"duration", "by"}  # case 4, a duration by the target
    charge = settlement.get("charge", False)
    shape = set(charge) if type(charge) is dict else charge
    if shape != allowed:
        detail = (
            f"{where}: charge {charge!r:.60} on a {duration_source.get('kind')} route, "
            f"outcome {settlement.get('outcome')}"
        )
        findings += [("charge", detail), ("charge.settlement", detail)]
    elif shape == {"duration"} and Fraction(charge["duration"]) != Fraction(
        duration_source["duration"]
    ):
        detail = f"{where}: duration {charge['duration']}, the route declares {duration_source['duration']}"
        findings += [("charge", detail), ("charge.settlement", detail)]
    return findings
