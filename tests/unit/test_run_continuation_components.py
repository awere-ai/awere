"""Real author engine/snapshot and recording checks without sockets or containment."""

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import patch

import pytest
from awere_sdk import _engine, _network, _tasks
from awere_sdk.dynamic_instances import (
    DynamicInstanceAdd,
    DynamicInstanceAdded,
    DynamicInstanceRemove,
)
from awere_sdk.testing import Driver

from awere.lock.planning import plan
from awere.lock.runspec import RunSpec
from awere.network.attempt import NetworkAttempt
from awere.network.confine import Role
from awere.network.replay import Occurrences, content
from awere.network.table import Route, RouteTable, computed_of, from_lock
from awere.network.wire import record
from tests.support.property_component import property_script as script
from tests.support.run_continuation import fixture, spec
from tests.support.run_properties import Action, Case
from tests.support.run_property_requests import encoded_request, lookup_request
from tests.support.run_recordings import make_recording

with patch.dict(sys.modules, {"property_script": script}):
    from tests.support.property_component.routed.routed_script import Routed


@pytest.mark.parametrize("network", ("sequential", "tagged", "open-task"))
def test_recording_roundtrip_and_real_planning(network: str, tmp_path: Path) -> None:
    case = Case(network=network, actions=(Action(1, 3), Action(6, 5)), horizon=10)
    resolver, digest = fixture(tmp_path, "sha256:" + "0" * 64, case)
    for checkpoints in (False, True):
        planned = plan(
            RunSpec.from_document(spec(case, checkpoints, digest, False)), resolver
        )
        assert planned.lock is not None, planned.refusals
        route = cast(dict[str, Any], planned.lock.network["routes"])["plain.test"]
        assert "miss" not in route and route["target"] == {"recording": {"run": digest}}
        assert route["duration_source"] == {"kind": "declared", "duration": "1/3"}
    entries = make_recording(case).entries("plain.test")
    assert [entry.status for entry in entries] == list(case.statuses)
    assert all(entry.response and entry.response["body"] for entry in entries)
    assert [cast(dict[str, Any], entry.request)["target"] for entry in entries] == [
        "/0/a",
        "/0/b",
        "/1/a",
        "/1/b",
    ]


def test_author_snapshot_keeps_pending_request_and_release_timer() -> None:
    with Driver(script.Script, config=script.Config(actions=[]), timebase=1) as source:
        request = source.request(script.Script.question, script.Value(value=7), at=1)
        source.run_until(2)
        assert source.state.pending and source.timers["release"] == 3
        restored = source.restored(source.capture())
        assert len(restored.state.pending) == 1
        restored.run_until(4)
        source.run_until(4)
        assert restored.replies(request) == source.replies(request)
        assert restored.replies(request)[0].value.value == 14
        assert not restored.state.pending


def test_author_snapshot_keeps_member_for_retirement() -> None:
    config = script.Config(
        actions=[script.Action(at=1, value=3), script.Action(at=6, value=5)],
        mode="group",
    )
    with Driver(script.Script, config=config, timebase=1) as source:
        source.run_until(1)
        add = source.requests(script.Script.population)[0]
        source.reply(add, DynamicInstanceAdded(instance="members-1", name="m"), at=1)
        source.run_until(2)
        assert source.state.member == "members-1"
        restored = source.restored(source.capture())
        restored.run_until(7)
        remove = restored.requests(script.Script.population)[-1].value
        assert (
            isinstance(remove, DynamicInstanceRemove) and remove.instance == "members-1"
        )


@pytest.mark.parametrize("mode", ("sequential", "tagged", "open-task"))
def test_real_engine_recorded_bodies_tags_and_open_task_restore(
    mode: str, tmp_path: Path, monkeypatch
) -> None:
    case = Case(network=mode, actions=(Action(1, 3), Action(6, 5)), horizon=10)
    recording = make_recording(case)
    entries = recording.entries("plain.test")
    calls = []
    table = RouteTable(
        (Route(0, "plain.test", scheme="http", host="plain.test", port=80),),
        {"n0": (0,)},
    )

    def response(method, url, headers=None, body=None, tag=None):
        effective = encoded_request(
            table, method, url, headers=headers, body=body, tag=tag
        ).effective
        digest = content(
            (effective.scheme, effective.host, effective.port),
            effective.method,
            effective.target,
            effective.headers,
            effective.body,
        )
        entry = Occurrences.of(entries).take(digest, tag)
        assert entry is not None, (effective.document(), [e.request for e in entries])
        assert entry.response is not None
        return _network.Fetched(
            entry.status,
            (),
            recording.body(cast(dict[str, Any], entry.response["body"])),
        )

    def send(method, url, headers, body, tag):
        calls.append((url, tag))
        return SimpleNamespace(
            answer=response(method, url, headers, body, tag), close=lambda: None
        )

    def take(connection, tag=None):
        calls.append(("take", tag))
        return connection.answer

    monkeypatch.setattr(_tasks, "send", send)
    monkeypatch.setattr(_network, "take", take)
    monkeypatch.setattr(
        _engine,
        "fetch",
        lambda method, url, headers, body: response(method, url, headers, body),
    )
    cls = script.Script if mode == "sequential" else Routed
    config = script.Config(
        actions=[script.Action(at=a.at, value=a.value) for a in case.actions],
        mode="untagged" if mode == "sequential" else mode,
        url="http://plain.test/{n}/{step}",
    )
    with Driver(cls, config=config, timebase=1) as source:
        source.run_until(1)
        if mode == "open-task":
            assert source.tasks
        capture = source.capture()
        restored = source.restored(capture)
        restored.run_until(10)
        source.run_until(10)
        prefix = [output for output in source.outputs(cls.outgoing) if output.time <= 1]
        assert prefix + restored.outputs(cls.outgoing) == source.outputs(cls.outgoing)
        assert [o.value.value for o in source.outputs(cls.outgoing)] == (
            [5745, 9679] if mode == "sequential" else [5745, 41823]
        )
        if mode != "sequential":
            assert ("take", ("1", 2)) in calls and ("take", ("1", 4)) in calls
        if mode == "open-task":
            assert sum(url == "http://plain.test/0/a" for url, _ in calls) == 2


def test_recorded_computed_duration_keeps_provenance_and_rounds_sum_once(
    tmp_path: Path,
) -> None:
    # A fixed identity, no generated latency package or random model code.
    identity = computed_of(
        "model", "fixed", "sha256:" + "3" * 64, (8090, "/duration", {"base": "1"})
    )
    table = from_lock(
        {
            "routes": {
                "plain.test": {
                    "target": "real",
                    "scheme": "http",
                    "duration_source": {
                        "kind": "declared",
                        "model": {"package": "fixed"},
                    },
                }
            }
        },
        {"n0": ["plain.test"]},
        packages={"fixed": [8090]},
        models={"fixed": ("sha256:" + "3" * 64, (8090, "/duration", {"base": "1"}))},
    )
    # Make a real settlement through _journal/_release, then write/read it.
    mediator = SimpleNamespace(begin=lambda *args: None, end=lambda *args: ())
    attempt = NetworkAttempt(table, 1, cast(Any, mediator))
    written = []
    attempt.attach(lambda payload, durable: written.append(payload), lambda data: {})

    async def execute():
        await attempt.begin("n0", "e")
        for number in (1, 2):
            await attempt._journal(
                Role.PARSING,
                record(
                    network=number,
                    phase="settled",
                    source="n0",
                    execution="e",
                    route=1,
                    scheme="http",
                    host="plain.test",
                    port=80,
                    method="GET",
                    target=f"/{number}",
                    outcome="ok",
                    status=200,
                    start=1,
                    end=2,
                ),
            )
            await attempt._release(
                Role.PARSING,
                record(
                    network=number,
                    phase="release",
                    start=0,
                    source="n0",
                    execution="e",
                    route=1,
                    duration="1/4",
                ),
            )
        assert await attempt.end("n0", "e", "advanced") == 1

    asyncio.run(execute())
    from awere.network.replay import entries, entry_of_exchange
    from awere.network.wire import Message

    listed = [
        entry_of_exchange(entry.exchange(), lambda ref: b"")
        for entry in entries([("1", p) for p in written], lambda ref: b"")
    ]
    assert [(e.duration, e.by) for e in listed] == [("1/4", identity.by)] * 2
    # Same computation serves the recorded value, without invoking any model.
    replay = NetworkAttempt(table, 1, cast(Any, mediator))
    from awere.network.replay import Recording

    replay.recordings = {"plain.test": Recording(tuple(listed), lambda ref: b"")}
    replay.modes = {"plain.test": "recorded"}
    served = []
    replay.attach(lambda payload, durable: served.append(payload), lambda data: {})

    async def consume():
        await replay.begin("n0", "r")
        for number in (1, 2):
            answer = await replay._answer(
                Role.PARSING,
                record(
                    network=number,
                    phase="lookup",
                    start=0,
                    source="n0",
                    execution="r",
                    route=1,
                    scheme="http",
                    host="plain.test",
                    port=80,
                    method="GET",
                    target=f"/{number}",
                ),
            )
            assert isinstance(answer, Message) and answer.integer("known") == 1
        assert await replay.end("n0", "r", "advanced") == 1

    asyncio.run(consume())
    assert [p["charge"] for p in served] == [{"duration": "1/4", "by": identity.by}] * 2


def test_recording_position_survives_checkpoint(tmp_path: Path, monkeypatch) -> None:
    """Actual configure/matching plus author snapshot, with no socket double."""
    from awere.attempt.netrecovery import configure, route_sources
    from awere.attempt.recordings import recordings

    case = Case(
        network="sequential",
        repeated_requests=True,
        nodes=1,
        edges=(),
        actions=(Action(1, 3), Action(3, 5)),
        horizon=4,
    )
    resolver, digest = fixture(tmp_path / "fixture", "sha256:" + "0" * 64, case)
    planned = plan(RunSpec.from_document(spec(case, True, digest, False)), resolver)
    assert planned.lock is not None, planned.refusals
    lock = planned.lock
    table = from_lock(lock.network, {"n0": ["plain.test"]})
    mediator = SimpleNamespace(begin=lambda *args: None, end=lambda *args: ())
    blobs = {}

    def put(data):
        import hashlib

        key = "sha256:" + hashlib.sha256(data).hexdigest()
        blobs[key] = data
        return {
            "digest": key,
            "size": len(data),
            "media_type": "application/octet-stream",
        }

    journal = []

    def fresh(operation, consumed=None):
        network = NetworkAttempt(table, 1, cast(Any, mediator))
        network.recordings = recordings(lock, {"plain.test": make_recording(case)})
        sources, refusals = route_sources(lock, operation)
        assert not refusals
        configure(
            network,
            lock,
            sources,
            recording_state=consumed,
        )
        network.attach(
            lambda payload, durable: journal.append((operation, payload)), put
        )
        asyncio.run(network.begin("n0", operation))
        return network

    active: list[Any] = [fresh("run"), "run", 0]

    def fetch(method, url, headers, body):
        active[2] += 1
        answer = asyncio.run(
            active[0]._answer(
                Role.PARSING,
                lookup_request(
                    table,
                    method,
                    url,
                    network=active[2],
                    execution=active[1],
                    headers=headers,
                    body=body,
                ),
            )
        )
        assert answer is not None and answer.text("verdict") == "serve"
        return _network.Fetched(answer.integer("status"), (), answer.data("body"))

    monkeypatch.setattr(_engine, "fetch", fetch)
    config = script.Config(
        actions=[script.Action(at=a.at, value=a.value) for a in case.actions],
        mode="untagged",
        url="http://plain.test/value",
    )
    with Driver(script.Script, config=config, timebase=1) as source:
        source.run_until(2)
        checkpoint = source.capture()
        consumed = {"plain.test": len(journal)}
        source.run_until(10)
        active[:] = [fresh("restore", consumed), "restore", 0]
        restored = source.restored(checkpoint)
        restored.run_until(10)
        expected = source.outputs(script.Script.outgoing)[-1].value.value
        actual = restored.outputs(script.Script.outgoing)[-1].value.value
        assert expected == actual == 9679


def test_author_open_task_with_a_changed_request_refuses(monkeypatch) -> None:
    """Force the wrong request during the actual author engine's task rebuild."""
    import secrets

    from awere_sdk._errors import AuthorError

    tokens = iter(("original", "changed"))
    monkeypatch.setattr(secrets, "token_hex", lambda size: next(tokens))

    def send(method, url, headers, body, tag):
        if "changed" in url:
            raise _network.NetworkError("task_diverged", 403, 1)
        return SimpleNamespace(close=lambda: None)

    monkeypatch.setattr(_tasks, "send", send)
    monkeypatch.setattr(
        _network, "take", lambda connection, tag: _network.Fetched(200, (), b"a")
    )
    config = script.Config(
        actions=[script.Action(at=1, value=3)],
        mode="open-task",
        snapshot_mode="wrong-task",
        url="http://plain.test/{n}/{step}",
    )
    with Driver(Routed, config=config, timebase=1) as source:
        source.run_until(1)
        assert source.tasks
        with pytest.raises(AuthorError, match="task_diverged"):
            source.restored(source.capture())


def test_extended_groups_plan_and_capture_all_six_members(tmp_path: Path) -> None:
    case = Case(
        family="group",
        group_count=2,
        group_size=3,
        nodes=8,
        actions=(Action(1, 3), Action(6, 5)),
        horizon=40,
        extra_checkpoints=(4, 8, 12),
    )
    resolver, digest = fixture(tmp_path / "fixture", "sha256:" + "0" * 64, case)
    planned = plan(RunSpec.from_document(spec(case, True, digest, False)), resolver)
    assert planned.lock is not None, planned.refusals
    assert len(planned.lock.dynamic_instances) == 2
    assert sum(g.max_instances for g in planned.lock.dynamic_instances) == 6
    config = script.Config(
        actions=[script.Action(at=1, value=3), script.Action(at=6, value=5)],
        groups=["members", "members1"],
        group_size=3,
        mode="group",
    )
    with Driver(script.Script, config=config, timebase=1) as source:
        source.run_until(1)
        requests = source.requests(script.Script.population)
        assert len(requests) == 6
        for index, request in enumerate(requests):
            assert isinstance(request.value, DynamicInstanceAdd)
            source.reply(
                request,
                DynamicInstanceAdded(
                    instance=f"{request.value.group}-{index + 1}",
                    name=request.value.name or "",
                ),
                at=1,
            )
        source.run_until(2)
        restored = source.restored(source.capture())
        assert len(restored.state.members) == 6
        restored.run_until(7)
        removes = [
            r.value.instance
            for r in restored.requests(script.Script.population)
            if isinstance(r.value, DynamicInstanceRemove)
        ]
        assert sorted(removes) == sorted(source.state.members)


def test_real_time_execution_projection_is_refused(tmp_path: Path) -> None:
    from awere.localrun.plan import lock_manifests, scheduler_spec

    resolver, digest = fixture(tmp_path, "sha256:" + "0" * 64, Case())
    planned = plan(RunSpec.from_document(spec(Case(), True, digest, False)), resolver)
    assert planned.lock is not None
    from dataclasses import replace

    with pytest.raises(NotImplementedError, match="real-time"):
        scheduler_spec(
            replace(planned.lock, clock="real_time"),
            lock_manifests(planned.lock, resolver),
        )
