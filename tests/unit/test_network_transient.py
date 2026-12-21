"""Transient settlements on declared routes (S4 4.5.6–4.5.7)."""

from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import replace
from fractions import Fraction
from typing import Any, cast

import pytest

from awere.attempt.payloads import check_payload
from awere.attempt.records import NETWORK, NETWORK_RECORD_VERSION, RecordError
from awere.network.attempt import NetworkAttempt, Serving, cost_of, payload_of
from awere.network.confine import Role
from awere.network.replay import (
    Occurrences,
    Recording,
    Sequence_,
    entry_of,
    entry_of_exchange,
)
from awere.network.table import Route, RouteTable, computed_of
from awere.network.wire import Message, record
from awere.schedule.network import charge
from tests.unit.test_network_time import _Ends

DENIALS = """
absolute_form_on_base address_literal authority_invalid authority_mismatch
 authority_missing body_too_large credential_channel_refused
 credential_placeholder_required decoding_failed encoding_unsupported
 method_not_allowed no_route path_not_allowed placeholder_out_of_scope route_denied
 substitution_failed substitution_not_json substitution_type task_tag_invalid
 tunnel_required route_limit outside_execution task_tag_repeated
""".split()
CONDITIONS = [
    *(("denied", code) for code in DENIALS),
    *(
        ("failed", code)
        for code in (
            "resolve_failed",
            "connect_failed",
            "tls_unavailable",
            "upstream_certificate",
            "upstream_failed",
            "package_lost",
            "duration_invalid",
            "latency_model_failed",
        )
    ),
    ("timeout", "timeout"),
    ("not_delivered", "open_at_advanced"),
    ("mediator_lost", ""),
]
STATUSES = [408, 429, 502, 503, 504]


def settlement(outcome: str, status: int, code: str = "", **more: Any) -> Any:
    return record(
        network=1,
        phase="settled",
        source="a",
        execution="a:1",
        route=1,
        scheme="http",
        host="d.test",
        port=80,
        method="GET",
        target="/",
        outcome=outcome,
        code=code,
        status=status,
        start=100,
        end=900,
        first=300,
        last=500,
        **more,
    )


@pytest.mark.parametrize(("outcome", "code"), CONDITIONS)
@pytest.mark.parametrize("status", [0, 200])
def test_awere_conditions_have_no_declared_charge(
    outcome: str, code: str, status: int
) -> None:
    # Even a failure after segments with a 200 head is an AWERE condition.
    route = Route(0, "d.test", "http", "d.test", 80, duration=Fraction(2))
    payload = payload_of(
        settlement(outcome, status, code),
        RouteTable((route,), {"a": (0,)}),
        lambda _: {},
        t=0,
    )
    assert payload["charge"] is None and cost_of(payload) is None


@pytest.mark.parametrize("charge_field", [{}, {"charge": {"by": "model"}}])
def test_reader_refuses_a_settlement_without_a_current_charge(
    charge_field: dict[str, Any],
) -> None:
    route = Route(0, "d.test", "http", "d.test", 80, duration=Fraction(2))
    payload = payload_of(
        settlement("ok", 429),
        RouteTable((route,), {"a": (0,)}),
        lambda _: {},
        t=0,
    )
    payload.pop("charge", None)
    with pytest.raises(RecordError, match="/charge"):
        check_payload(NETWORK, NETWORK_RECORD_VERSION, payload | charge_field)


@pytest.mark.parametrize("status", [*STATUSES, 200, 400, 404, 500])
@pytest.mark.parametrize("measured", [False, True])
def test_upstream_statuses_and_measured_intervals(status: int, measured: bool) -> None:
    route = Route(
        0, "d.test", "http", "d.test", 80, duration=None if measured else Fraction(2)
    )
    payload = payload_of(
        settlement("ok", status), RouteTable((route,), {"a": (0,)}), lambda _: {}, t=0
    )
    if measured:
        assert payload["charge"] == {"interval": [300, 500]}
    elif status in STATUSES:
        assert payload["charge"] is None
    else:
        assert payload["charge"] == {"duration": "2"}


@pytest.mark.parametrize(("outcome", "code"), CONDITIONS)
def test_measured_conditions_keep_their_interval(outcome: str, code: str) -> None:
    route = Route(0, "d.test", "http", "d.test", 80)
    payload = payload_of(
        settlement(outcome, 0, code),
        RouteTable((route,), {"a": (0,)}),
        lambda _: {},
        t=0,
    )
    assert payload["charge"] == {"interval": [300, 500]}


class _LookupFlags(_Ends):
    def __init__(self) -> None:
        self.flags: list[bool] = []

    def begin(self, source: str, execution: str, lookup: bool = False) -> None:
        self.flags.append(lookup)


@pytest.mark.parametrize(
    "kind", ["catch_up", "retry", "restore", "cached", "recorded", "recording"]
)
@pytest.mark.parametrize("status", STATUSES)
@pytest.mark.parametrize("duration_source", ["constant", "package", "model"])
def test_every_replay_path_keeps_transient_settlements_void(
    kind: str, status: int, duration_source: str
) -> None:
    route = Route(0, "d.test", "http", "d.test", 80, duration=Fraction(2))
    if duration_source != "constant":
        route = replace(
            route,
            duration=None,
            computed=computed_of(duration_source, "m", "sha256:" + "1" * 64),
        )
    if kind == "recording":
        route = replace(route, target="recording")
    table = RouteTable((route,), {"a": (0,)})
    payload = payload_of(settlement("ok", status), table, lambda _: {}, t=0)
    entry = entry_of(payload, "1", lambda _: b"")
    assert entry is not None
    exported = entry.exchange()
    assert "duration" not in exported
    entry = entry_of_exchange(exported, lambda _: b"")
    written: list[dict[str, object]] = []
    mediator = _LookupFlags()
    attempt = NetworkAttempt(table, 10, cast(Any, mediator))
    attempt.attach(lambda p, _: written.append(p), lambda _: {})
    lookup = record(
        network=2,
        phase="lookup",
        source="a",
        execution="a:2",
        route=1,
        start=100,
        scheme="http",
        host="d.test",
        port=80,
        method="GET",
        target="/",
    )

    async def run() -> int:
        attempt._loop = asyncio.get_running_loop()
        serving = None
        if kind in ("catch_up", "retry", "restore"):
            listed = (
                Sequence_(deque([entry]))
                if kind == "restore"
                else Occurrences.of([entry])
            )
            serving = Serving(kind, listed, lambda _: b"")
        else:
            mode = "cached" if kind == "cached" else "recorded"
            attempt.modes[route.key] = mode
            attempt.recordings[route.key] = Recording(
                (entry,), lambda _: b"", cached=mode == "cached"
            )
            assert attempt.mode_of(route.key) == mode
        await attempt.begin("a", "a:2", 0, serving=serving)
        assert mediator.flags == [True]
        reply = await attempt._answer(Role.PARSING, lookup)
        assert isinstance(reply, Message)
        assert reply.integer("status") == status and reply.integer("known") == 1
        if route.computed is not None:
            await attempt._release(
                Role.PARSING,
                record(
                    network=2,
                    phase="release",
                    source="a",
                    execution="a:2",
                    route=1,
                    start=0,
                ),
            )
        return await attempt.end("a", "a:2", "advanced")

    assert asyncio.run(run()) == 0
    assert len(written) == 1 and written[0]["charge"] is None
    assert written[0]["source_mode"] == ("cached" if kind == "cached" else "recorded")


def test_a_void_tagged_reply_does_not_advance_the_clock() -> None:
    route = Route(0, "d.test", "http", "d.test", 80, duration=Fraction(2))
    table = RouteTable((route,), {"a": (0,)})
    exchanges = []
    for status, sent, taken in [(200, 1, 2), (429, 3, 4), (200, 5, 6)]:
        payload = payload_of(
            settlement("ok", status, task="1", sent=sent), table, lambda _: {}, t=0
        )
        payload["task"] = {"id": "1", "sent": sent, "taken": taken}
        cost = cost_of(payload)
        if cost is not None:
            exchanges.append(cost)
    assert charge(exchanges, 10) == 40


def test_an_export_drops_old_duration_metadata_from_a_transient_reply() -> None:
    route = Route(0, "d.test", "http", "d.test", 80, duration=Fraction(2))
    payload = payload_of(
        settlement("ok", 429), RouteTable((route,), {"a": (0,)}), lambda _: {}, t=0
    )
    # Export also handles older records which assigned a computed duration to 429.
    payload["charge"] = {"duration": "9", "by": "sha256:" + "1" * 64}
    entry = entry_of(payload, "1", lambda _: b"")
    assert entry is not None and entry.duration == "9"
    assert "duration" not in entry.exchange()


@pytest.mark.parametrize("duration_source", ["constant", "package", "model"])
def test_a_lost_mediator_settles_declared_intents_without_charge(
    duration_source: str,
) -> None:
    route = Route(0, "d.test", "http", "d.test", 80, duration=Fraction(2))
    if duration_source != "constant":
        route = replace(
            route,
            duration=None,
            computed=computed_of(duration_source, "m", "sha256:" + "1" * 64),
        )
    written: list[dict[str, object]] = []
    attempt = NetworkAttempt(RouteTable((route,), {"a": (0,)}), 10, cast(Any, _Ends()))
    attempt.attach(lambda p, _: written.append(p), lambda _: {})

    async def run() -> None:
        attempt._loop = asyncio.get_running_loop()
        await attempt.begin("a", "a:1", 0)
        await attempt._journal(
            Role.PARSING,
            record(
                network=1,
                phase="intent",
                source="a",
                execution="a:1",
                route=1,
                start=1,
            ),
        )
        assert attempt.settle_lost() == 1

    asyncio.run(run())
    assert written[-1]["outcome"] == "mediator_lost" and written[-1]["charge"] is None


@pytest.mark.parametrize("target", ["package", "real", "cached"])
def test_loss_preserves_released_stream_once(target: str) -> None:
    from awere.attempt.records import Record
    from awere.attempt.replay_checks import ReplayChecks

    route = Route(
        0,
        "d.test",
        "http",
        "d.test",
        80,
        target="real" if target == "cached" else target,
    )
    table = RouteTable((route,), {"a": (0,)})
    mediator = _LookupFlags()
    attempt = NetworkAttempt(table, 10, cast(Any, mediator))
    if target == "cached":
        payload = payload_of(settlement("ok", 408), table, lambda _: {}, t=0)
        entry = entry_of(payload, "1", lambda _: b"")
        assert entry is not None
        attempt.modes[route.key] = "cached"
        attempt.recordings[route.key] = Recording((entry,), lambda _: b"", cached=True)
    bodies: list[bytes] = []
    written: list[dict[str, Any]] = []

    def store(body: bytes) -> dict[str, object]:
        from awere.base.digest import sha256_text

        bodies.append(body)
        return {"awere.digest": sha256_text(body)}

    attempt.attach(lambda p, _: written.append(p), store)

    async def stream() -> None:
        await attempt.begin("a", "a:1", 0)
        facts: dict[str, Any] = dict(
            network=1, source="a", execution="a:1", route=1, start=1
        )
        assert mediator.flags == [target == "cached"]
        assert attempt.mode_of(route.key) == (
            "cached" if target == "cached" else "live"
        )
        if target == "cached":
            lookup = record(
                **facts,
                phase="lookup",
                scheme="http",
                host="d.test",
                port=80,
                method="GET",
                target="/cache-miss",
            )
            assert await attempt._answer(Role.PARSING, lookup) is None
            assert not written and not attempt.reused
        if target != "package":
            await attempt._journal(
                Role.PARSING,
                record(**facts, phase="intent", scheme="http", host="d.test", port=80),
            )
        for part in (b"abc", b"de"):
            await attempt._journal(
                Role.PARSING,
                record(**facts, phase="segment", status=200, response_body=part),
            )
        assert attempt.settle_lost() == 1
        assert attempt.settle_lost() == 0

    asyncio.run(stream())
    assert bodies == [b"abcde"]
    lost = written[-1]
    assert lost["outcome"] == "mediator_lost" and lost["resolved"] is False
    assert lost["response"]["segments"] == [0, 3]
    assert lost["bytes"]["response"] == 5
    assert lost["wall"][1] >= 1
    assert lost["charge"] == {"interval": [1, 1]}
    assert lost["source_mode"] == "live"
    routes = {
        "d.test": {"target": {target: "service"} if target == "package" else "real"}
    }

    def replay() -> ReplayChecks:
        return ReplayChecks(
            lambda: 1, lambda _: None, lambda _: None, routes, full=False
        )

    checks = replay()
    for i, p in enumerate(written):
        check_payload(NETWORK, NETWORK_RECORD_VERSION, p)
        checks.apply(i, Record(NETWORK, p), None)
    with pytest.raises(RecordError, match="no preceding intent"):
        replay().apply(1, Record(NETWORK, lost), None)
    if target == "package":
        checks = replay()
        checks.apply(1, Record(NETWORK, written[0]), None)
        with pytest.raises(RecordError, match="changed identity"):
            checks.apply(2, Record(NETWORK, dict(lost, source="other")), None)
    else:
        checks = replay()
        checks.apply(1, Record(NETWORK, written[0]), None)
        with pytest.raises(RecordError, match="bytes without preceding segments"):
            checks.apply(2, Record(NETWORK, dict(lost, response=None)), None)


def test_live_destination_vectors() -> None:
    import json
    from types import SimpleNamespace

    from awere.attempt.replay_checks import check_destination
    from awere.base.lock.credentials import CredentialIdentity
    from tests.support.vectors import VECTOR_DIRECTORY

    cases = json.loads((VECTOR_DIRECTORY / "live-destination-1.json").read_bytes())
    for name, row in cases.items():
        key = row["key"]
        routes = {"api.test": {}, key: dict(target="real", **row["route"])}
        identity = CredentialIdentity("mediated", row.get("scope"))
        instance = SimpleNamespace(
            network=[key], credentials={"need": "key"} if row.get("granted") else {}
        )
        lock = SimpleNamespace(
            network={"routes": routes},
            instances={"a": instance},
            credential_identities={"key": identity},
        )
        try:
            check_destination(
                cast(Any, lock),
                "a",
                key,
                row["authority"],
                row["credential"],
                lost=False,
            )
            valid = True
        except RecordError:
            valid = False
        assert valid == row["valid"], name


def _live_payload():
    route = Route(0, "d.test", "http", "d.test", 80)
    return payload_of(
        settlement("ok", 200), RouteTable((route,), {"a": (0,)}), lambda _: {}, t=0
    )


@pytest.mark.parametrize(
    ("side", "field", "value"),
    [
        ("response", "extra", False),
        ("response", "status", "200"),
        ("response", "status", 1000),
        ("response", "headers", [["x", "yes", "no"]]),
        ("response", "headers", [["x", "snow ☃"]]),
        ("response", "body", {"awere.digest": "bad"}),
        ("request", "headers", [[1, "yes"]]),
        ("request", "method", ""),
        ("request", "match", "bad"),
        ("request", "body", {"digest": "sha256:" + "1" * 64}),
    ],
)
def test_network_reader_checks_http_members(side, field, value):
    payload = _live_payload()
    payload[side][field] = value
    with pytest.raises(RecordError, match=f"/{side}/{field}"):
        check_payload(NETWORK, NETWORK_RECORD_VERSION, payload)


@pytest.mark.parametrize(
    ("phase", "field", "value"),
    [
        ("intent", "resolved", False),
        ("intent", "response", {"status": 200, "headers": [], "body": None}),
        ("intent", "outcome", "ok"),
        ("intent", "code", "timeout"),
        ("intent", "source_execution", "previous"),
        ("intent", "charge", {"interval": [100, 200]}),
        ("intent", "bytes", {"request": 0, "response": 1}),
        ("settled", "resolved", 1),
    ],
)
def test_exchange_members_match_the_phase(phase, field, value):
    payload = _live_payload()
    if phase == "intent":
        payload.pop("recording_entry")
        payload.update(
            phase=phase,
            response=None,
            outcome=None,
            resolved=None,
            charge=None,
            wall=[100, None],
        )
    check_payload(NETWORK, NETWORK_RECORD_VERSION, payload)
    with pytest.raises(RecordError, match=f"/{field}"):
        check_payload(NETWORK, NETWORK_RECORD_VERSION, payload | {field: value})


def test_tagged_settlement_cannot_reverse_its_charge():
    payload = _live_payload()
    payload.update(
        task={"id": "1", "sent": 1, "taken": 2}, charge={"interval": [500, 300]}
    )
    with pytest.raises(RecordError, match="/charge/interval"):
        check_payload(NETWORK, NETWORK_RECORD_VERSION, payload)
