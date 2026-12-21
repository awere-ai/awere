"""Reading the network records of an attempt (spec S9 9.10, S7 7.7.1): each request's
outcome, and the tags and counts the records give (S9 9.16.3, 9.11).

A request has an `intent` when it went live to a `real` route and one `settled` record;
a streamed reply has `segment` records before it, which its settlement holds whole.
An intent with no settlement, which a framework that died mid-request leaves, reads the
same way as a `mediator_lost` settlement (S7 7.7.1 item 5): settled by nobody, unresolved,
an uncertain outcome (S9 9.10.7). Pure: payloads in, calls and tags out.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping
from typing import cast

OUTSIDE_CODES = frozenset({"outside_execution", "open_at_advanced"})
"""The codes that `network_outside_execution` counts (S9 9.6.8, S7 7.7.1 item 4)."""


def calls(payloads: Iterable[Mapping[str, object]]) -> list[dict[str, object]]:
    """Each request of one attempt, in the order of its first record: its settlement,
    or for an intent with none an unresolved `mediator_lost` with `unsettled` true."""
    found: dict[int, dict[str, object]] = {}
    for payload in payloads:
        number = cast(int, payload["network"])
        if payload["phase"] == "segment":  # its settlement holds the whole reply
            continue
        if payload["phase"] == "intent":
            found.setdefault(
                number,
                {
                    **payload,
                    "phase": "settled",
                    "outcome": "mediator_lost",
                    "resolved": False,
                    "unsettled": True,
                    "live": True,
                },
            )
        else:
            live = number in found
            found[number] = {**payload, "unsettled": False, "live": live}
    return list(found.values())


def uncertain(call: Mapping[str, object]) -> bool:
    """Whether a request may have had an external effect of unknown outcome."""
    return call["resolved"] is False


def record_tags(
    attempt_calls: Iterable[Mapping[str, object]],
    *,
    repeated: bool = False,
    exempt: int = 0,
    retried: Collection[object] = (),
) -> list[dict[str, object]]:
    """The tags that the records give: `network_outside_execution` per instance with
    its count, `non_restorable_external_state` once a `real` route went live,
    `live_external_calls_in_rerun` with the count of live requests in a derived run
    or rerun (`repeated`, S9 9.14 item 3), and `uncertain_calls_unacknowledged` with
    the uncertain calls repeated without acknowledgement (S9 9.10.7 item 3): `exempt`,
    those a restore or derive counted in its attempt, and the uncertain calls of the
    failed executions `retried`, which only an operator's reissue repeats, on a
    `side_effects: false` route: an unresolved request blocks the automatic retry
    (S10 10.5 item 3)."""
    outside: dict[str, int] = {}
    live = 0
    uncertain = exempt
    for call in attempt_calls:
        live += call["live"] is True
        if call.get("code") in OUTSIDE_CODES:
            source = cast(str, call["source"])
            outside[source] = outside.get(source, 0) + 1
        if call["resolved"] is False and call.get("execution") in retried:
            uncertain += 1
    tags: list[dict[str, object]] = [
        {"tag": "network_outside_execution", "instance": source, "count": count}
        for source, count in sorted(outside.items())
    ]
    if live:
        tags.append({"tag": "non_restorable_external_state"})
    if live and repeated:
        tags.append({"tag": "live_external_calls_in_rerun", "count": live})
    if uncertain:
        tags.append({"tag": "uncertain_calls_unacknowledged", "count": uncertain})
    return tags


def controlled_bits(intent: Mapping[str, object]) -> int:
    """The instance-controlled bits of one live request (S9 9.11 item 3): its request
    line, its headers, its body and the upstream name."""
    request = intent.get("request")
    if not isinstance(request, Mapping):
        return 0
    headers = cast(list[list[str]], request["headers"])
    size = len(cast(str, request["method"])) + len(cast(str, request["target"]))
    size += sum(len(k) + len(v) for k, v in headers)
    size += cast(Mapping[str, int], intent["bytes"])["request"]
    authority = intent.get("authority")
    if isinstance(authority, str):
        size += len(authority.partition("://")[2].rpartition(":")[0])
    return 8 * size


def conditions(
    payloads: Iterable[Mapping[str, object]], source: str, execution: str | None
) -> tuple[dict[str, object], ...]:
    """AWERE conditions met by a call, derived from its settlements, in order."""
    if execution is None:
        return ()
    return tuple(
        {
            "code": p["code"],
            "network": p["network"],
            **({"route": p["route"]} if p.get("route") is not None else {}),
        }
        for p in payloads
        if p.get("phase") == "settled"
        and p.get("source") == source
        and p.get("execution") == execution
        and p.get("code")
    )


def failed_conditions(
    payloads: Iterable[Mapping[str, object]],
    failed: Collection[tuple[str, str]],
) -> dict[tuple[str, str], tuple[dict[str, object], ...]]:
    """Stream settlements, retaining only conditions of the failed executions."""
    found: dict[tuple[str, str], list[dict[str, object]]] = {}
    if not failed:
        return {}
    for payload in payloads:
        pair = (str(payload.get("source")), str(payload.get("execution")))
        if pair in failed and payload.get("phase") == "settled" and payload.get("code"):
            found.setdefault(pair, []).extend(conditions((payload,), *pair))
    return {pair: tuple(items) for pair, items in found.items()}
