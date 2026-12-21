"""Compare effective request content when checking an L2 `recording_miss`."""

from dataclasses import replace
from fractions import Fraction
from pathlib import Path
from typing import cast

import pytest

from awere.lock.planning import plan
from awere.lock.runspec import RunSpec
from awere.network.replay import Occurrences, content
from awere.network.table import Route, RouteTable
from tests.support.run_continuation import fixture, spec
from tests.support.run_l2 import document
from tests.support.run_properties import Action, Case
from tests.support.run_property_requests import encoded_request, lookup_request
from tests.support.run_recordings import live_document, make_recording


@pytest.mark.parametrize("tag", (None, ("1", 1)))
def test_actual_client_and_mediator_match_observed_l2_request(
    tag, tmp_path: Path
) -> None:
    table = RouteTable(
        (Route(0, "plain.test", scheme="http", host="plain.test", port=80),),
        {"n0": (0,)},
    )
    sent = encoded_request(table, "GET", "http://plain.test/0/a", tag=tag)
    assert ("host", "plain.test") in sent.parsed.headers
    assert ("awere-mark", "1") in sent.parsed.headers
    assert sent.effective.headers == ()  # Host resolves authority; it is not forwarded.
    assert sent.effective.document() == {
        "authority": ["http", "plain.test", 80],
        "method": "GET",
        "target": "/0/a",
        "headers": [],
        "body": "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
    }
    # The expected content digest from the recorded settlement.
    digest = content(("http", "plain.test", 80), "GET", "/0/a", (), b"")
    assert (
        digest
        == "sha256:a03b572d6960a57b0f4f80fcf28325d6e4a0e1f07b7136bb6efb1d8fc11aa3d9"
    )
    case = Case(network="tagged" if tag else "sequential", actions=(Action(1, 3),))
    recording = make_recording(case)
    entry = Occurrences.of(recording.entries("plain.test")).take(digest, tag)
    assert entry is not None and entry.request is not None
    assert entry.request["headers"] == []
    lookup = lookup_request(
        table, "GET", "http://plain.test/0/a", tag=tag, network=1, execution="e"
    )
    assert lookup.pairs("headers") == ()
    # Restoring the original fixture's Host header must not match actual traffic.
    from awere.network.replay import entry_of_exchange

    wrong = entry.exchange()
    wrong["request"] = {
        **entry.request,
        "digest": content(
            ("http", "plain.test", 80), "GET", "/0/a", (("host", "plain.test"),), b""
        ),
    }
    assert (
        Occurrences.of([entry_of_exchange(wrong, recording.body)]).take(digest, tag)
        is None
    )


def test_actual_client_headers_and_body_are_in_the_matching_key() -> None:
    table = RouteTable(
        (Route(0, "plain.test", scheme="http", host="plain.test", port=80),),
        {"n0": (0,)},
    )
    sent = encoded_request(
        table,
        "post",
        "http://plain.test:80/0/a?x=1",
        headers={"X-Value": "7"},
        body=b"payload",
        tag=("2", 3),
    )
    assert sent.effective.method == "POST"
    assert sent.effective.target == "/0/a?x=1"
    assert sent.effective.headers == (("x-value", "7"),)
    assert sent.effective.body == b"payload"
    assert ("content-length", "7") in sent.parsed.headers
    assert ("awere-task", "2 3") in sent.parsed.headers
    assert (
        sent.effective.document() != replace(sent.effective, body=b"changed").document()
    )


@pytest.mark.parametrize("mode", ("sequential", "tagged", "open-task"))
@pytest.mark.parametrize("limit", ("none", 4))
def test_complete_live_route_is_planned_for_preparation_and_witnesses(
    mode: str, limit, tmp_path: Path
) -> None:
    case = Case(network=mode, actions=(Action(1, 3), Action(6, 5)), horizon=10)
    resolver, _ = fixture(tmp_path, "sha256:" + "0" * 64, case, with_recording=False)
    source = live_document(case, document(case, checkpoints=True), requests=limit)
    planned = plan(RunSpec.from_document(source), resolver)
    assert planned.lock is not None, planned.refusals
    route = source["network"]["routes"]["plain.test"]
    assert route["timeout"] == "5"
    assert route["limits"] == {"requests": limit, "bytes": "none"}
    assert route["side_effects"] is False and route["target"] == "real"
    assert planned.lock.instances["n0"].retry == "none"
    assert "miss" not in route


def test_recorded_fixture_fails_fast_and_preserves_declared_duration(
    tmp_path: Path,
) -> None:
    case = Case(network="sequential")
    resolver, digest = fixture(tmp_path, "sha256:" + "0" * 64, case)
    source = spec(case, True, digest, False)
    planned = plan(RunSpec.from_document(source), resolver)
    assert planned.lock is not None, planned.refusals
    assert planned.lock.instances["n0"].retry == "none"
    route = source["network"]["routes"]["plain.test"]
    assert route["target"] == {"recording": {"run": digest}} and "miss" not in route
    assert Fraction(route["duration_source"]["duration"]) == Fraction(1, 3)


def test_recording_export_reads_full_bodies_from_committed_store(
    tmp_path: Path, monkeypatch
) -> None:
    """Use stored body references, not in-memory bodies or fabricated exchange JSON."""
    import asyncio

    from awere.attempt.controller import RunController
    from awere.attempt.records import COMMIT, NETWORK, Record
    from awere.base.experiment_layout import STORE
    from awere.network.attempt import payload_of
    from awere.network.wire import record
    from tests.support.run_properties import execute_case
    from tests.support.run_recordings import recording_from

    case = Case(nodes=1, edges=(), actions=(Action(1, 3), Action(3, 5)), horizon=4)
    table = RouteTable(
        (
            Route(
                0,
                "plain.test",
                scheme="http",
                host="plain.test",
                port=80,
                duration=Fraction(1, 3),
            ),
        ),
        {"n0": (0,)},
    )
    original = RunController._journal
    count = 0

    def journal(controller, records):
        nonlocal count
        for committed in records:
            if committed.record_type != COMMIT or not committed.payload["result"].get(
                "outputs"
            ):
                continue
            for step in ("a", "b"):
                index = count
                count += 1
                effective = encoded_request(
                    table, "GET", f"http://plain.test/{index // 2}/{step}"
                ).effective

                def put(data):
                    ref = controller.store.storage.objects.put(
                        data, media_type="application/octet-stream"
                    )
                    return {
                        "digest": ref.digest,
                        "size": ref.size,
                        "media_type": ref.media_type,
                    }

                payload = payload_of(
                    record(
                        network=count,
                        phase="settled",
                        source="n0",
                        execution=committed.payload["execution"],
                        route=1,
                        scheme=effective.scheme,
                        host=effective.host,
                        port=effective.port,
                        method=effective.method,
                        target=effective.target,
                        headers=(),
                        outcome="ok",
                        resolved=1,
                        status=case.statuses[index],
                        response_body=case.bodies[index].encode(),
                        start=count * 10,
                        end=count * 10 + 1,
                    ),
                    table,
                    put,
                    t=1,
                )
                original(controller, [Record(NETWORK, payload)])
        return original(controller, records)

    from tests.support import run_properties

    faithful_lock = run_properties.faithful_lock

    def lock_with_route(*args, **kwargs):
        lock, packages = faithful_lock(*args, **kwargs)
        return replace(
            lock, network={"routes": {"plain.test": {"target": "deny"}}}
        ), packages

    monkeypatch.setattr(run_properties, "faithful_lock", lock_with_route)
    monkeypatch.setattr(RunController, "_journal", journal)
    asyncio.run(execute_case(case, tmp_path / "source" / STORE))
    assert count == 4
    exported = recording_from(tmp_path / "source")
    entries = exported.entries("plain.test")
    assert len(entries) == 4
    assert [entry.status for entry in entries] == list(case.statuses)
    assert [exported.body(cast(dict, entry.response)["body"]) for entry in entries] == [
        body.encode() for body in case.bodies
    ]
    assert all(
        entry.request is not None and entry.request["headers"] == []
        for entry in entries
    )
