"""The network of an attempt that repeats history (spec S9 9.8, 9.14, S7 7.11.1,
7.12): the exchange shape of lists and recordings, the committed history a rerun
serves, recordings on disk, and the substitution key checks of planning."""

from __future__ import annotations

import hashlib
from types import SimpleNamespace
from typing import Any, cast

import pytest

from awere.attempt.captures import Captures
from awere.attempt.netrecovery import (
    NetworkChoice,
    absent_identities,
    committed_network,
    credential_destinations,
    effects_after,
    key_refusals,
    route_sources,
)
from awere.attempt.recordings import collect_recording
from awere.attempt.records import CATCH_UP, COMMIT, NETWORK
from awere.base.refusal import Refused
from awere.lock.lock import Lock
from awere.network.attempt import NetworkAttempt
from awere.network.policy import substitution_check
from awere.network.replay import entries, entry_of_exchange, recording_entry_of
from awere.network.table import Route, RouteTable, Substitution
from awere.runs.network import calls, record_tags
from awere.schemas.documents import REPLAY_LIST_FORMAT, read_document

BODY = b'{"id": "u-1"}'
BODY_HEX = hashlib.sha256(BODY).hexdigest()
BODY_REF: dict[str, Any] = {
    "digest": "sha256:" + BODY_HEX,
    "size": len(BODY),
    "media_type": "application/json",
}


def settled(number: int, execution: str | None, **members: Any) -> dict[str, Any]:
    return {
        "network": number,
        "phase": "settled",
        "source": "a",
        "execution": execution,
        "source_execution": None,
        "t": 1,
        "route": "api.test",
        "authority": "https://api.test:443",
        "source_mode": "live",
        "credential": None,
        "visibility": "full",
        "request": {
            "digest": "sha256:" + f"{number}" * 64,
            "method": "GET",
            "target": f"/{number}",
            "headers": [["host", "api.test"]],
            "body": None,
        },
        "response": {"status": 200, "headers": [["x", "1"]], "body": BODY_REF},
        "outcome": "ok",
        "code": None,
        "resolved": True,
        "address": "127.0.0.1:1",
        "wall": [10, 20],
        "bytes": {"request": 0, "response": len(BODY)},
        "charge": {"interval": [10, 20]},
        **members,
    }


def test_an_exchange_of_a_list_has_the_shape_of_its_settlement() -> None:
    (entry,) = entries([("1", settled(3, "e1"))], lambda ref: b"")
    exchange = entry.exchange()
    read_document(
        REPLAY_LIST_FORMAT,
        {
            "format": REPLAY_LIST_FORMAT,
            "version": 1,
            "tasks": [{"task": "t", "exchanges": [exchange]}],
        },
    )
    payload = settled(3, "e1")
    assert exchange["request"] == payload["request"]
    assert exchange["response"] == payload["response"]
    assert (exchange["network"], exchange["source_execution"]) == ("1/3", "e1")
    again = entry_of_exchange(exchange, lambda ref: b"")
    assert (again.content, again.response, again.interval) == (
        entry.content,
        entry.response,
        entry.interval,
    )
    # A reply served again names the execution that first received it.
    payload = settled(1, "e9", source_mode="recorded", source_execution="e1")
    (served,) = entries([("2", payload)], lambda ref: b"")
    assert (served.execution, served.exchange()["source_execution"]) == ("e9", "e1")
    recorded = recording_entry_of(payload, "2")
    assert recorded is not None and recorded.exchange()["source_execution"] == "e9"


class _Source:
    """One fresh attempt's records, as a store gives them."""

    def __init__(self, records: list[tuple[str, dict[str, Any]]]) -> None:
        self.records = records

    def attempts(self) -> list[tuple[str, dict[str, object]]]:
        return [("1", {"start": {"kind": "fresh"}})]

    def iterate(self, attempt: str, start: int = 1, only: Any = None) -> Any:
        for sequence, (kind, payload) in enumerate(self.records, 1):
            if sequence >= start and (only is None or kind in only):
                yield sequence, SimpleNamespace(record_type=kind, payload=payload)

    def get_json(self, cited: object) -> Any:
        raise AssertionError("a fresh attempt names no checkpoint")


def test_a_rerun_serves_only_the_calls_of_committed_executions() -> None:
    source = _Source(
        [
            (NETWORK, settled(1, "e1")),
            (COMMIT, {"instance": "a", "execution": "e1"}),
            (NETWORK, settled(2, "e2")),  # failed, then retried
            (CATCH_UP, {"phase": "started", "instance": "a"}),
            (NETWORK, settled(6, "e1", source_mode="recorded", source_execution="e1")),
            (CATCH_UP, {"phase": "finished", "instance": "a"}),
            (NETWORK, settled(3, "e2.r1", source_mode="recorded")),
            (COMMIT, {"instance": "a", "execution": "e2.r1"}),
            (NETWORK, settled(4, None)),  # a package's own request
            (NETWORK, settled(5, None, source="p", source_mode="recorded")),
        ]
    )
    found = [payload["network"] for _, payload in committed_network(source)]
    assert found == [1, 3, 4]
    with_packages = committed_network(source, include_package_sources=frozenset({"p"}))
    assert [payload["network"] for _, payload in with_packages] == [1, 3, 4, 5]


def _network(
    target: str = "real",
    checks: dict[str, str] | None = None,
) -> NetworkAttempt:
    rule = Substitution(field="/id", key="ids", prefix="id-")
    route = Route(0, "api.test", target=target, substitutions=(rule,))
    return NetworkAttempt(
        RouteTable((route,)),
        1000,
        cast(Any, None),
        checks=checks or {},
    )


def test_a_live_route_with_a_derived_rule_needs_the_key_of_every_earlier_record() -> (
    None
):
    live = {"api.test": {"mode": "live"}}
    recorded = {"api.test": {"mode": "recorded"}}
    cached = {"api.test": {"mode": "cached"}}
    check = substitution_check("k" * 32)
    (missing,) = key_refusals(_network(), live)
    assert missing.code == "substitution_key_missing"
    assert [r.code for r in key_refusals(_network(), cached)] == [
        "substitution_key_missing"
    ]
    assert key_refusals(_network(), recorded) == []  # a lost key leaves recorded
    keyed = _network(checks={"ids": check})
    assert key_refusals(keyed, live, [("attempt 1", {"ids": check})]) == []
    assert key_refusals(keyed, live, [("attempt 1", {})]) == []
    (changed,) = key_refusals(keyed, live, [("attempt 1", {"ids": "0" * 64})])
    assert changed.code == "substitution_key_changed"
    assert "attempt 1" in changed.why and "0" * 64 not in str(changed)

    assert key_refusals(_network("recording"), recorded) == []


def test_absent_identities_are_those_only_routes_that_cannot_go_live_name() -> None:
    """Under S9 9.8, a route that never originates a request (a deny target,
    a recording target with a deny miss, or a real route taken recorded) needs none of
    its credentials, while a route that may still go live keeps needing them."""
    lock = cast(
        Lock,
        SimpleNamespace(
            network={
                "routes": {
                    "real.test": {"target": "real", "credentials": ["live-key"]},
                    "both.test": {"target": "real", "credentials": ["live-key"]},
                    "deny.test": {
                        "target": "deny",
                        "credentials": ["deny-key", "live-key"],
                    },
                    "rec.test": {
                        "target": {"recording": {"run": "source"}},
                        "credentials": ["rec-key"],
                    },
                }
            }
        ),
    )
    assert credential_destinations(lock, "run") == [
        ("live-key", "both.test"),
        ("live-key", "real.test"),
    ]
    assert credential_destinations(lock, "derive") == credential_destinations(
        lock, "run"
    )
    run_sources, _ = route_sources(lock, "run")
    assert absent_identities(lock, run_sources) == {"rec-key", "deny-key"}
    # Derive defaults to live. Strict recorded routes can leave their credentials absent.
    derive_sources, _ = route_sources(
        lock,
        "derive",
        NetworkChoice({"real.test": "recorded", "both.test": "recorded"}),
    )
    assert absent_identities(lock, derive_sources) == {
        "rec-key",
        "live-key",
        "deny-key",
    }
    # A live source on a real route still originates requests, so it keeps the value.
    live, _ = route_sources(
        lock, "derive", NetworkChoice({"real.test": "live", "both.test": "live"})
    )
    assert absent_identities(lock, live) == {"rec-key", "deny-key"}


def test_record_tags_count_live_calls_of_a_repeated_run_and_unacknowledged_ones() -> (
    None
):
    intent = {**settled(2, "e2"), "phase": "intent"}
    found = calls(
        [
            {**settled(1, "e1"), "source_mode": "recorded"},
            intent,
            {**settled(3, "e3"), "phase": "intent"},  # never settled: uncertain
            settled(3, "e3", outcome="timeout", resolved=False),
        ]
    )
    assert record_tags(found) == [{"tag": "non_restorable_external_state"}]
    assert record_tags(found, repeated=True, exempt=1, retried={"e3"}) == [
        {"tag": "non_restorable_external_state"},
        {"tag": "live_external_calls_in_rerun", "count": 2},
        {"tag": "uncertain_calls_unacknowledged", "count": 2},
    ]


def _lock(side_effects: bool = True) -> Any:
    route = {"target": "real", "side_effects": side_effects}
    return SimpleNamespace(network={"routes": {"api.test": route}})


@pytest.mark.parametrize("operation", ["rerun", "derive", "restore"])
def test_source_mode_defaults_keep_recording_targets(operation: str) -> None:
    lock = _lock()
    routes = lock.network["routes"]
    routes["api.test"]["recording"] = {}
    routes["cached.test"] = {"target": "real", "cache": {}}
    routes["playback.test"] = {"target": {"recording": {"run": "prior"}}}
    sources, refusals = route_sources(lock, operation)
    assert not refusals
    assert sources == {
        "api.test": {"mode": "recorded" if operation == "restore" else "live"},
        "cached.test": {"mode": "cached" if operation == "restore" else "live"},
        "playback.test": {"mode": "recorded"},
    }


def test_a_live_fallback_is_an_effect_and_a_cached_reply_is_not() -> None:
    records = [
        ("2", {**settled(1, "e1"), "phase": "intent"}),
        ("2", settled(1, "e1")),
        ("2", {**settled(2, "e1"), "phase": "intent"}),
        ("2", settled(3, "e1", source_mode="cached", source_execution="e0")),
    ]
    effects = effects_after(records, _lock())
    assert [(item["network"], item["uncertain"]) for item in effects.listed] == [
        (1, False),
        (2, True),
    ]
    exempt = effects_after(records, _lock(side_effects=False))
    assert (exempt.listed, exempt.exempt) == ((), 1)


def test_a_reply_served_again_keeps_its_original_interval_and_first_execution() -> None:
    """S4 4.5.6 item 3: a served record's wall is the instant it was served; its
    charge keeps the interval of the reply, which serving it again reads."""
    (entry,) = entries(
        [
            (
                "2",
                settled(
                    1,
                    "e2",
                    source_mode="recorded",
                    source_execution="e1",
                    wall=[50, 50],
                    charge={"interval": [10, 20]},
                ),
            )
        ],
        lambda ref: b"",
    )
    assert (entry.interval, entry.origin) == ((10, 20), "e1")
    (live,) = entries([("1", settled(2, "e1"))], lambda ref: b"")
    assert live.interval == (10, 20)  # a live record's wall, which its charge repeats


def test_a_body_kept_as_its_digest_serves_no_list() -> None:
    """S7 7.6.1 item 7: under digest recording a record keeps the digests of its
    bodies, not their bytes: its exchange cannot be served again, a recording of it
    cannot be exported, and a `recorded` route cannot take it as its source."""
    digest_only = {"awere.digest": BODY_REF["digest"]}
    payload = settled(
        1, "e1", response={"status": 200, "headers": [], "body": digest_only}
    )
    assert entries([("1", payload)], lambda ref: b"") == []
    (held,) = entries([("1", payload)], lambda ref: BODY, digests=True)
    assert held.response is not None and held.response["body"] == digest_only
    with pytest.raises(Refused) as refused:
        collect_recording(
            "api.test",
            "recording fixture",
            [("1", payload)],
            {},
            lambda _: BODY,
            frozenset(),
        )
    assert refused.value.refusal.code == "source_not_recorded"
    assert "options.recording.messages set to full" in refused.value.refusal.fix


def test_a_package_call_without_a_logical_position_explains_the_recording_refusal() -> (
    None
):
    payload = settled(1, None, source="proxy")
    with pytest.raises(Refused) as refused:
        collect_recording(
            "api.test",
            "recording fixture",
            [("1", payload)],
            {},
            lambda _: BODY,
            frozenset({"proxy"}),
        )
    assert refused.value.refusal.code == "source_not_recorded"
    assert "without a logical position" in refused.value.refusal.why
    assert "instances use to reach the package" in refused.value.refusal.fix


def test_the_exchanges_of_an_execution_leave_out_the_replies_a_catch_up_served() -> (
    None
):
    """S10 10.6: the replies a catch-up served again carry the execution they repeat;
    a later catch-up or retry is served the execution's own exchanges only, so a
    request repeated once more is a divergence, not a second occurrence."""
    source = _Source(
        [
            (NETWORK, settled(1, "e1")),
            (COMMIT, {"instance": "a", "execution": "e1"}),
            (CATCH_UP, {"phase": "started", "instance": "a"}),
            (NETWORK, settled(2, "e1", source_mode="recorded", source_execution="e1")),
            (CATCH_UP, {"phase": "finished", "instance": "a"}),
            (CATCH_UP, {"phase": "started", "instance": "b"}),  # another instance's
            (NETWORK, settled(3, "e2")),
            (CATCH_UP, {"phase": "finished", "instance": "b"}),
        ]
    )
    captures = Captures(
        cast(Any, source),
        "1",
        cast(Any, None),
        cast(Any, SimpleNamespace(stored=lambda ref: b"")),
        cast(Any, SimpleNamespace(ignore={})),
        full=True,
    )
    found = captures.exchanges("a")
    assert {key: [e.network for e in value] for key, value in found.items()} == {
        "e1": ["1/1"],
        "e2": ["1/3"],
    }


def test_suffix_recording_uses_only_committed_requests_after_the_cut() -> None:
    from awere.attempt.recordings import collect_recording

    source = _Source(
        [
            (NETWORK, settled(1, "e1")),
            (COMMIT, {"execution": "e1"}),
            (NETWORK, settled(2, "e2")),
            (CATCH_UP, {"phase": "started", "instance": "a"}),
            (NETWORK, settled(3, "e1", source_mode="recorded")),
            (CATCH_UP, {"phase": "finished", "instance": "a"}),
            (NETWORK, settled(4, "e2/retry-1")),
            (COMMIT, {"execution": "e2/retry-1"}),
        ]
    )
    held = collect_recording(
        "api.test",
        "from checkpoint",
        committed_network(source, after=("1", 2)),
        {("1", "e2"): (1, 0)},
        lambda ref: BODY,
        frozenset(),
    )
    assert [entry.network for entry in held.entries("api.test")] == ["1/4"]


def test_deep_json_request_uses_exact_bytes_in_replay_matching() -> None:
    from awere.network.replay import NO_IGNORE, content, difference

    # Whether a value this deep parses depends on the interpreter and, from Python 3.14,
    # on the stack limit of the process. The matching must hold either way.
    deep = b"[" * 100_000 + b"]" * 100_000
    authority = ("https", "api.test", 443)
    ignore = (frozenset(), ("/a",))
    assert content(authority, "POST", "/", (), deep, ignore) == content(
        authority, "POST", "/", (), deep, NO_IGNORE
    )
    (entry,) = entries([("1", settled(1, "e1"))], lambda ref: b"")
    request = settled(1, "e1")["request"]
    assert (
        difference(
            entry,
            lambda ref: b"",
            authority,
            "GET",
            request["target"],
            (("host", "api.test"),),
            deep,
            ignore,
        )
        == "the body differs"
    )


def test_recording_refuses_invalid_reply_heads_and_reframes_mixed_case() -> None:
    import pytest

    from awere.attempt.recordings import RecordingObjects
    from awere.base.canonical import canonical_bytes
    from awere.base.refusal import Refused
    from awere.network.http import response_bytes, stream_head

    for status, headers in (
        (199, [["x", "value"]]),
        (600, []),
        (200, [["not a token", "ok"]]),
        (200, [["x", "new\r\nline"]]),
        (200, [["x", "\u1234"]]),
    ):
        with pytest.raises(Refused, match="invalid HTTP status or header"):
            RecordingObjects(
                canonical_bytes([{"response": {"status": status, "headers": headers}}]),
                {},
            )
    nominated_coding = {
        "status": 200,
        "headers": [["Connection", "Content-Encoding"], ["Content-Encoding", "br"]],
    }
    with pytest.raises(Refused, match="content coding would lose its header"):
        RecordingObjects(canonical_bytes([{"response": nominated_coding}]), {})
    headers = (
        ("Content-Length", "200"),
        ("Transfer-Encoding", "identity"),
        ("Connection", "X-Hop"),
        ("X-Hop", "local"),
    )
    RecordingObjects(
        canonical_bytes(
            [{"response": {"status": 200, "headers": [list(h) for h in headers]}}]
        ),
        {},
    )
    whole = response_bytes(200, headers, b"body").lower()
    streamed = stream_head(200, headers).lower()
    assert whole.count(b"content-length:") == 1
    assert streamed.count(b"transfer-encoding:") == 1
    assert b"x-hop:" not in whole and b"x-hop:" not in streamed


@pytest.mark.parametrize(
    ("method", "status"), [("HEAD", 200), ("GET", 204), ("GET", 304)]
)
@pytest.mark.parametrize("content", ["buffered", "streamed", "segments_only"])
def test_bodyless_recording_is_refused_before_selection(method, status, content):
    payload = settled(1, "e1")
    payload["request"]["method"] = method
    payload["response"]["status"] = status
    if content != "buffered":
        payload["response"]["segments"] = [0]
    if content == "segments_only":
        payload["response"]["body"] = None
    with pytest.raises(Refused, match="source_not_recorded"):
        collect_recording(
            "api.test",
            "test",
            [("1", payload)],
            {("1", "e1"): (1, 0)},
            lambda ref: BODY,
            frozenset(),
        )


def test_reply_lists_decode_only_when_read(monkeypatch):
    from unittest.mock import Mock

    from awere.attempt import recordings

    decode = Mock(wraps=recordings.require_canonical_json)
    monkeypatch.setattr(recordings, "require_canonical_json", decode)
    held = collect_recording(
        "api.test",
        "test",
        [("1", settled(1, "e1"))],
        {("1", "e1"): (1, 0)},
        lambda ref: BODY,
        frozenset(),
    )
    decode.assert_not_called()
    route = {"recording": recordings.locked_binding("r", "api.test", None, held)}
    lock = cast(Lock, SimpleNamespace(network={"routes": {"api.test": route}}))
    loaded = recordings.load_recordings(
        lock, lambda ref: BODY if ref == BODY_REF else held.data
    )["api.test"]
    decode.assert_called_once_with(held.data)
    assert loaded == held and loaded.entries("api.test") == held.entries("api.test")


@pytest.mark.parametrize("change", [{"format": "other"}, {"version": 2}])
def test_restore_reads_the_replay_list_header(change):
    from awere.attempt.netrecovery import cited_object_from_ref
    from awere.attempt.tasklists import read_lists

    document = {"format": REPLAY_LIST_FORMAT, "version": 1, "tasks": []}
    with pytest.raises(ValueError, match=REPLAY_LIST_FORMAT):
        read_lists(lambda _: document | change, cited_object_from_ref(BODY_REF))
