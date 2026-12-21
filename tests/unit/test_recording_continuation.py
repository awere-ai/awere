"""Recording targets continue consumed history; replay lists reuse it (S7 7.12)."""

from __future__ import annotations

import asyncio
import shutil
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from awere.attempt.history import replay_attempt
from awere.attempt.hosts import Containment
from awere.attempt.lockspec import scheduler_spec
from awere.attempt.netrecovery import NetworkChoice, configure, route_sources
from awere.attempt.preparation import (
    Planned,
    derive_from,
    derive_run,
    restore_run,
    start_run,
)
from awere.attempt.recordings import lock_recordings, recordings
from awere.export.checkpoint_file import create_checkpoint_file, open_checkpoint_file
from awere.export.construction import create_run_export
from awere.localrun.run import checkpoint_file_source
from awere.network.attempt import NetworkAttempt, Serving
from awere.network.confine import Role
from awere.network.replay import Recording, Sequence_
from awere.network.table import from_lock
from awere.network.wire import Message
from awere.runs.history import open_run
from tests.support.run_fakes import FakePool, fake_policy
from tests.support.run_properties import Action, Case, faithful_lock, schema_scope
from tests.support.run_property_requests import lookup_request
from tests.support.run_recordings import body_ref, make_recording


def _fixture(tmp_path: Path, *, tagged: bool = False, measured: bool = False):
    case = Case(
        nodes=1,
        edges=(),
        actions=(Action(1, 3), Action(3, 5), Action(5, 7)),
        horizon=7,
        extra_checkpoints=(4,),
        network="tagged" if tagged else "sequential",
        repeated_requests=True,
        statuses=(200,) * 6,
        bodies=("a", "b", "c", "d", "e", "f"),
        network_duration="0",
    )
    recording = make_recording(case)
    lock, _ = faithful_lock(case.spec())
    lock = replace(
        lock,
        network={
            "routes": {
                "plain.test": {
                    "target": {"recording": {"run": "prepare"}},
                    "scheme": "http",
                    "duration_source": {"kind": "measured"}
                    if measured
                    else {"kind": "declared", "duration": "0"},
                }
            }
        },
    )
    lock, _ = lock_recordings(
        lock, lambda selector, route, mode: (selector, None, recording)
    )
    installed = Recording(recording.entries("plain.test"), recording.body)
    table = from_lock(lock.network, {"n0": ["plain.test"]})

    def network():
        mediator = SimpleNamespace(
            start=lambda: None,
            shutdown=lambda: None,
            begin=lambda *args: None,
            end=lambda *args: (),
            upstream_trust=None,
            ca="",
        )
        return NetworkAttempt(
            table, 1, cast(Any, mediator), recordings={"plain.test": replace(installed)}
        )

    return case, lock, installed, network, recording


@pytest.mark.parametrize(
    "operation",
    (
        "derive",
        "derive-export",
        "checkpoint-file",
        "restore-twice",
        "old-cut",
        "cache-restore",
        "cache-derive",
        "measured",
        "changed-interval",
    ),
)
@pytest.mark.parametrize("recording", ("full", "digest"))
def test_recording_cursor_uses_selected_history(
    operation: str, recording: str, tmp_path: Path
) -> None:
    """Real stores, commits, cuts and preparation; only hosts/transport are doubles."""
    case, lock, _, make_network, objects = _fixture(
        tmp_path, measured=operation in ("measured", "changed-interval")
    )
    if operation.startswith("cache-"):
        key = "plain.test"
        route = cast(dict[str, Any], lock.network["routes"])[key]
        route = {
            "target": "real",
            "cache": {"run": "prepare"},
            "scheme": "http",
            "duration_source": route["duration_source"],
            "timeout": "30",
            "side_effects": False,
            "limits": {"requests": "none", "bytes": "none"},
            "match_ignore": {"headers": ["x-ignored"]},
        }
        lock, found = lock_recordings(
            replace(lock, network={"routes": {key: route}}),
            lambda run, route, mode: (run, 1_000_000_000, objects),
        )
        objects = found[key]
    # The simulated mediator and the export must use the same locked grant.
    lock = replace(
        lock,
        recording_messages=recording,
        instances={"n0": replace(lock.instances["n0"], network=("plain.test",))},
    )
    schedule = scheduler_spec(lock)
    policy = fake_policy(schedule, snapshot={"n0"}, recording=recording)

    class Pool(FakePool):
        def __init__(self, network):
            super().__init__(case.make)
            self.network = network
            self.replies = []
            self.number = 0

        def containment_record(self) -> Containment:
            return Containment(
                {
                    "instances": {"n0": {"level": "debug"}},
                    "network": {"route": "proxy"},
                    "backends": {},
                    "probes": {},
                    "resources": "none",
                }
            )

        async def call(self, host, request, *, tag):
            answer = await super().call(host, request, tag=tag)
            if (
                request.batch_position is not None
                and request.batch_position.t_ticks in (1, 3, 5)
            ):
                for _ in range(2):
                    self.number += 1
                    reply = await self.network._answer(
                        Role.PARSING,
                        lookup_request(
                            self.network.table,
                            "GET",
                            "http://plain.test/value",
                            network=self.number,
                            execution=request.execution,
                        ),
                    )
                    assert (
                        isinstance(reply, Message) and reply.text("verdict") == "serve"
                    )
                    self.replies.append(reply.data("body"))
            return answer

    def planner(base, changes):
        assert not changes
        network = make_network()
        network.table = from_lock(base.network, {"n0": ["plain.test"]})
        return Planned(
            base, scheduler_spec(base), policy, Pool(network), network=network
        )

    async def finish(controller):
        try:
            assert await controller.run() == "succeeded"
            for attempt_id, document in controller.store.attempts():
                replay_attempt(controller.store, attempt_id, document)
            return controller.pool.replies
        finally:
            controller.store.close()

    async def run():
        network = make_network()
        if operation.startswith("cache-"):
            network.table = from_lock(lock.network, {"n0": ["plain.test"]})
            network.recordings = recordings(lock, {"plain.test": objects})
        pool = Pool(network)
        controller = await start_run(
            tmp_path / "source",
            "P",
            lock,
            schedule,
            policy,
            pool,
            network=network,
            recording_objects={"plain.test": objects},
        )
        if operation == "changed-interval":
            import awere.export.construction as construction
            from awere.attempt.records import RecordError
            from awere.base.refusal import Refused
            from awere.export.run_export import RunExportError

            # The mediator and commit agree on zero ticks for the first
            # call. The original intervals in the locked list cost one tick.
            served = network.recordings["plain.test"]
            first, second, *rest = served.entries
            served.entries = (
                replace(first, interval=(1, 1)),
                replace(second, interval=(11, 11)),
                *rest,
            )
            problem = "measured charge interval differs"
            with pytest.raises(RecordError, match=problem):
                await finish(controller)
            bad = tmp_path / "bad.awere-run"
            with pytest.raises(RunExportError, match=problem):
                create_run_export(tmp_path / "source", bad)
            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(construction, "check_run_references", lambda *a: None)
                create_run_export(tmp_path / "source", bad)
            with pytest.raises(Refused, match=problem) as error:
                with open_run(bad):
                    pass
            assert error.value.refusal.code == "run_export_unreadable"
            return
        assert await finish(controller) == [b"a", b"b", b"c", b"d", b"e", b"f"]
        from awere_verify.report import verify

        exported = tmp_path / "source.awere-run"
        create_run_export(tmp_path / "source", exported)
        verified = verify(str(exported))
        assert verified["verdict"] == "valid", verified
        if operation == "measured":
            with open_run(exported) as history:
                history.trajectory()
            return

        if operation == "cache-derive":
            from awere.base.refusal import Refused

            with open_run(exported) as history:
                material, _ = history.derive_source("cp-1-1")
                for mode in ("recorded", "cached"):

                    async def derive():
                        return await derive_from(
                            material,
                            tmp_path / mode,
                            mode,
                            planner,
                            network_choice=NetworkChoice({"plain.test": mode}),
                        )

                    if recording == "digest":
                        with pytest.raises(Refused, match="source_not_recorded"):
                            await derive()
                        continue
                    assert await finish(await derive()) == [b"c", b"d", b"e", b"f"]
                    path = tmp_path / f"{mode}.awere-run"
                    create_run_export(tmp_path / mode, path)
                    checked = verify(str(path))
                    assert checked["verdict"] == "valid", checked
        elif operation.startswith("derive"):
            controller = await derive_run(
                tmp_path / "source",
                "cp-1-1",
                tmp_path / "derived",
                "E",
                planner,
                changes=[],
            )
            assert await finish(controller) == [b"c", b"d", b"e", b"f"]
            source = tmp_path / "derived"
            if operation == "derive-export":
                source = tmp_path / "derived.awere-run"
                create_run_export(tmp_path / "derived", source)
            with open_run(source) as history:
                material, _ = history.derive_source("cp-1-1")
                controller = await derive_from(
                    material, tmp_path / "second-derived", "E2", planner
                )
                assert await finish(controller) == [b"e", b"f"]
            controller = await restore_run(tmp_path / "derived", "cp-1-1", planner)
            assert await finish(controller) == [b"e", b"f"]
            # Restoring the derived start also continues its consumed indices.
            controller = await restore_run(tmp_path / "derived", "start", planner)
            assert await finish(controller) == [b"c", b"d", b"e", b"f"]
            controller = await restore_run(tmp_path / "derived", "cp-3-1", planner)
            assert await finish(controller) == [b"e", b"f"]
        elif operation == "checkpoint-file":
            path = tmp_path / "cut.awere-ckpt"
            create_checkpoint_file(tmp_path / "source", "cp-1-1", path)
            shutil.rmtree(tmp_path / "source")
            with open_checkpoint_file(path) as mounted:
                controller = await derive_from(
                    checkpoint_file_source(mounted),
                    tmp_path / "file-derived",
                    "F",
                    planner,
                )
                assert await finish(controller) == [b"c", b"d", b"e", b"f"]
            controller = await restore_run(tmp_path / "file-derived", "cp-1-1", planner)
            assert await finish(controller) == [b"e", b"f"]
        else:
            controller = await restore_run(tmp_path / "source", "cp-1-1", planner)
            assert await finish(controller) == [b"c", b"d", b"e", b"f"]
            # The second cut belongs to the restored attempt. Its prefix includes
            # P up to 2 and R up to 4, excluding both attempts' obsolete suffixes.
            cut = "cp-2-1" if operation == "restore-twice" else "cp-1-1"
            controller = await restore_run(tmp_path / "source", cut, planner)
            assert await finish(controller) == (
                [b"e", b"f"]
                if operation == "restore-twice"
                else [b"c", b"d", b"e", b"f"]
            )

    with schema_scope():
        asyncio.run(run())


@pytest.mark.parametrize("tagged", (False, True))
def test_recording_state_and_restore_list_compose(
    tagged: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from awere.network import attempt as attempts

    calls = 0
    content = attempts.content

    def counted(*args, **kwargs):
        nonlocal calls
        calls += 1
        return content(*args, **kwargs)

    monkeypatch.setattr(attempts, "content", counted)
    from collections import deque

    from awere.network.wire import record

    _, lock, installed, make_network, _ = _fixture(tmp_path, tagged=tagged)
    blobs = {}
    journal = []

    def put(data):
        ref = body_ref(data)
        blobs[ref["digest"]] = data
        return ref

    def configured(consumed=None):
        network = make_network()
        sources, refusals = route_sources(lock, "restore")
        assert not refusals
        configure(
            network,
            lock,
            sources,
            recording_state=consumed,
        )
        network.attach(lambda payload, durable: journal.append(("P", payload)), put)
        return network

    async def take(network, number, execution, tag):
        reply = await network._answer(
            Role.PARSING,
            lookup_request(
                network.table,
                "GET",
                "http://plain.test/value",
                network=number,
                execution=execution,
                tag=tag,
            ),
        )
        assert isinstance(reply, Message) and reply.text("verdict") == "serve"
        if tag is not None:
            await network._release(
                Role.PARSING,
                record(
                    network=number,
                    phase="release",
                    start=0,
                    source="n0",
                    execution=execution,
                    route=1,
                ),
            )
        return reply.data("body")

    async def run():
        source = configured()
        await source.begin("n0", "prefix")
        tag1, tag2 = (("1", 1), ("1", 3)) if tagged else (None, None)
        # Ordered matching compares content even when the send number differs.
        assert await take(source, 1, "prefix", tag2) == b"a"
        assert await take(source, 2, "prefix", tag1) == b"b"
        await source.end("n0", "prefix", "advanced")
        consumed = {"plain.test": 2}
        restored = configured(consumed)
        replay = Serving(
            "restore", Sequence_(deque(installed.entries[:2])), installed.body
        )
        await restored.begin("n0", "rebuild", None, replay)
        assert await take(restored, 1, "rebuild", tag1) == b"a"
        assert await take(restored, 2, "rebuild", tag2) == b"b"
        await restored.end("n0", "rebuild", "advanced")
        await restored.begin("n0", "suffix")
        assert await take(restored, 3, "suffix", ("2", 1) if tagged else None) == b"c"
        # A rerun has no prefix and starts at the first occurrence again.
        rerun = configured()
        await rerun.begin("n0", "rerun")
        assert await take(rerun, 1, "rerun", tag1) == b"a"

    asyncio.run(run())


@pytest.mark.parametrize("entry", (None, 0, 1))
def test_recording_consumption_uses_current_state_format(entry: int | None) -> None:
    from awere.attempt.fold import Fold
    from awere.attempt.records import RECORDING_SELECTED, Record
    from awere.schedule.model import ComponentDecl, Result, ScheduleSpec, TimerSet

    spec = ScheduleSpec(instances=(ComponentDecl("a"),))
    original = Fold.fresh(spec, {"a": [TimerSet("go", 0)]})
    fold = Fold.from_state(spec, original.state())
    made = fold.call("a", attempt="R:attempt-1")
    if entry is not None:
        fold.note(
            [
                Record(
                    RECORDING_SELECTED,
                    {
                        "network": 1,
                        "execution": made.request.execution,
                        "route": "api.test",
                        "entry": entry,
                    },
                )
            ]
        )
    assert (
        fold.offer("a", Result(0), execution=made.request.execution).commit is not None
    )
    state = fold.state()
    assert state["version"] == 1
    expected = {} if entry is None else {"api.test": 1 if entry == 0 else [0, 1]}
    assert state.get("recording_positions", {}) == expected
    assert Fold.from_state(spec, state).state() == state


@pytest.mark.parametrize("protected", (False, True))
def test_plan_resolves_recording_run_and_owns_no_objects(
    tmp_path: Path, protected: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    from awere import evidence
    from awere.attempt import netrecovery
    from awere.attempt.store import RunStore
    from awere.base.canonical import canonical_bytes
    from awere.base.experiment_layout import STORE
    from awere.base.refusal import Refused
    from awere.experiment import operations
    from awere.experiment.directory import Experiment
    from awere.runs import AttemptOptions, export
    from awere.runs import history as histories
    from awere.schedule.model import ScheduleSpec
    from tests.support.run_fakes import fake_lock

    source = Experiment.create(tmp_path / "source", protect_data=protected)
    destination = Experiment.create(tmp_path / "destination", protect_data=protected)
    spec = ScheduleSpec(())
    base = replace(
        fake_lock(spec),
        network={
            "routes": {
                "old.test": {"target": "deny"},
                "other.test": {"target": "deny"},
            }
        },
    )

    async def record(root, run_id):
        controller = await start_run(
            root / STORE,
            run_id,
            base,
            spec,
            fake_policy(spec),
            FakePool(dict),
            protect_data=protected,
        )
        try:
            assert await controller.run() == "succeeded"
        finally:
            controller.store.close()

    with source.starting_run("baseline") as (run_id, root):
        asyncio.run(record(root, run_id))
    file = tmp_path / "baseline.awere-run"
    key = "77" * 32 if protected else None
    export(root, file, key=key)
    destination.import_path(file, key=key)

    draft = tmp_path / "replica.json"
    document: dict[str, Any] = {
        "format": "awere.run-spec",
        "version": 1,
        "components": {},
        "instances": {},
        "options": {"isolation": "debug", "seed": 1},
        "network": {
            "routes": {
                "new.test": {
                    "target": {"recording": {"run": run_id, "route": "old.test"}},
                    "duration_source": {"kind": "measured"},
                },
                "old.test": {
                    "target": "real",
                    "cache": {"run": run_id},
                    "duration_source": {"kind": "measured"},
                    "timeout": "5",
                    "limits": {"requests": 1, "bytes": "none"},
                    "side_effects": False,
                },
            }
        },
    }
    draft.write_bytes(canonical_bytes(document))
    if protected:
        unprotected = Experiment.create(tmp_path / "unprotected")
        unprotected.import_path(file, key=key)
        with pytest.raises(Refused, match="protection_required"):
            operations.plan_run(unprotected, draft, source_key=key)

    before = tuple(sorted(destination.root.rglob("*")))
    imported = operations.plan_run(destination, draft, source_key=key)
    local = operations.plan_run(source, draft)
    assert imported.lock is not None and local.lock is not None
    assert imported.lock.digest == local.lock.digest
    assert tuple(sorted(destination.root.rglob("*"))) == before
    routes = cast(Any, imported.lock.network)["routes"]
    selected = routes["new.test"]["target"]["recording"]
    assert (selected["run"], selected["route"]) == (run_id, "old.test")
    assert routes["old.test"]["cache"] == selected
    assert selected["list"]["size"] == 2
    with RunStore(root / STORE, read_only=True) as store:
        assert store.storage.objects.size(selected["list"]["digest"]) is None
        with histories.open_run(root) as history:
            assert selected["created"] == history.created() == store.created()

    empty = Experiment.create(tmp_path / "empty")
    with pytest.raises(Refused, match="run_unknown"):
        operations.plan_run(empty, draft)
    # This prefix has the shape of an unnamed run's full id.
    route: Any = document["network"]["routes"]["new.test"]
    route["target"]["recording"]["run"] = run_id.removesuffix("-baseline")
    draft.write_bytes(canonical_bytes(document))
    with pytest.raises(Refused, match="run_unknown"):
        operations.plan_run(destination, draft)

    verified = 0
    original_open = evidence.open_verified_run_export

    def counted_open(*args, **kwargs):
        nonlocal verified
        verified += 1
        return original_open(*args, **kwargs)

    monkeypatch.setattr(evidence, "open_verified_run_export", counted_open)
    for plan_only in (True, False):
        prepare = operations._prepare_again
        prepared, _ = prepare(
            destination,
            run_id,
            None,
            key,
            AttemptOptions(),
            plan_only=plan_only,
        )
        routes = prepared.local.planned.lock.network["routes"]
        assert isinstance(routes, dict) and routes.keys() == {"old.test", "other.test"}
    assert verified == 2

    from unittest.mock import patch

    with open_run(file, key=key) as history:
        with (
            patch.object(
                netrecovery, "committed_network", wraps=netrecovery.committed_network
            ) as committed,
            patch.object(
                histories, "batches_of", wraps=histories.batches_of
            ) as batches,
        ):
            reader = histories.recording_reader_for(history)
            committed.assert_not_called()
            batches.assert_not_called()
            assert (
                reader("old.test", True).data
                == reader("other.test", False).data
                == b"[]"
            )
            committed.assert_called_once()
            batches.assert_called_once()


def test_a_tagged_mismatch_aborts_the_lookup_immediately(tmp_path: Path) -> None:
    _, lock, _, make_network, _ = _fixture(tmp_path, tagged=True)
    network = make_network()
    sources, _ = route_sources(lock, "run")
    configure(network, lock, sources)
    selections = []
    network.attach(lambda *_: None, lambda _: {}, select=selections.append)

    async def run():
        await network.begin("n0", "call")
        reply = await network._answer(
            Role.PARSING,
            lookup_request(
                network.table,
                "GET",
                "http://plain.test/missing",
                execution="call",
                network=1,
                tag=("1", 5),
            ),
        )
        assert reply is not None and reply.text("verdict") == "abort"
        assert network.recording_miss is not None
        assert "request 1:" in network.recording_miss.detail
        assert not selections

    asyncio.run(run())


def test_cache_shares_equal_replies_and_restores_the_next_occurrence(
    tmp_path: Path,
) -> None:
    from awere.network.wire import record

    _, lock, _, make_network, held = _fixture(tmp_path, tagged=True)
    key = "plain.test"
    route = cast(dict[str, Any], lock.network["routes"])[key]
    lock = replace(
        lock,
        network={
            "routes": {
                key: {
                    **route,
                    "target": "real",
                    "cache": route["target"]["recording"],
                }
            }
        },
    )
    table = from_lock(lock.network, {"n0": [key], "n1": [key]})
    selections = []
    journal = []

    def make(positions=None):
        attempt = make_network()
        attempt.table = table
        attempt.recordings = recordings(lock, {key: held})
        choices, refusals = route_sources(lock, "restore")
        assert not refusals
        configure(attempt, lock, choices, recording_state=positions)
        attempt.attach(
            lambda p, durable: journal.append(p), body_ref, select=selections.append
        )
        return attempt

    def request(number, source, execution, target):
        return record(
            network=number,
            phase="lookup",
            start=0,
            source=source,
            execution=execution,
            route=1,
            scheme="http",
            host=key,
            port=80,
            method="GET",
            target=target,
            task="different",
            sent=9,
        )

    async def consume():
        attempt = make()
        await attempt.begin("n0", "a")
        await attempt.begin("n1", "b")
        for number, name, execution, body in [
            (1, "n1", "b", b"a"),
            (2, "n0", "a", b"b"),
        ]:
            hit = await attempt._answer(
                Role.PARSING, request(number, name, execution, "/value")
            )
            assert isinstance(hit, Message) and hit.data("body") == body
            await attempt._release(
                Role.PARSING,
                record(
                    network=number,
                    phase="release",
                    start=0,
                    source=name,
                    execution=execution,
                    route=1,
                ),
            )
        assert (
            await attempt._answer(Role.PARSING, request(3, "n0", "a", "/missing"))
            is None
        )
        await attempt._journal(
            Role.PARSING,
            record(
                network=3,
                phase="intent",
                start=0,
                source="n0",
                execution="a",
                route=1,
                scheme="http",
                host=key,
                port=80,
                method="GET",
                target="/missing",
            ),
        )
        assert [p["source_mode"] for p in journal] == ["cached", "cached", "live"]
        assert attempt.reused == {key: 2} and attempt.live == {key: 1}
        latest = selections[-1]
        assert [p["entry"] for p in selections] == [0, 1]
        restored = make({latest["cursor"]: latest["position"] + 1})
        await restored.begin("n1", "c")
        hit = await restored._answer(Role.PARSING, request(1, "n1", "c", "/value"))
        assert isinstance(hit, Message) and hit.data("body") == b"c"

    asyncio.run(consume())


def test_ordered_selection_journals_the_request_match_after_omissions(tmp_path):
    from awere.base.canonical import require_canonical_json
    from awere.network.replay import ignore_of

    _, lock, _, make_network, held = _fixture(tmp_path)
    key = "plain.test"
    route = cast(dict[str, Any], lock.network["routes"])[key]
    route = {
        **route,
        "target": {"recording": {"run": "prepare"}},
        "match_ignore": {"headers": ["x-ignored"], "fields": ["/nonce"]},
    }
    locked, objects = lock_recordings(
        replace(lock, network={"routes": {key: route}}),
        lambda run, route, mode: (run, None, held),
    )
    network = make_network()
    network.recordings = recordings(locked, objects)
    network.ignore = {key: ignore_of(route)}
    saved = []
    network.attach(lambda payload, _: saved.append(payload), body_ref)

    async def run():
        await network.begin("n0", "call", 1)
        selected = await network._answer(
            Role.PARSING,
            lookup_request(
                network.table,
                "GET",
                "http://plain.test/value",
                network=1,
                execution="call",
                headers=(("x-ignored", "different"),),
            ),
        )

        await network._answer(
            Role.PARSING,
            lookup_request(
                network.table,
                "GET",
                "http://plain.test/value",
                network=2,
                execution="call",
                body=b"[" * 100_000 + b"]" * 100_000,
            ),
        )
        assert network.recording_miss is not None
        assert "body differs" in network.recording_miss.detail
        return selected

    reply = asyncio.run(run())
    assert isinstance(reply, Message) and reply.text("verdict") == "serve"
    first = require_canonical_json(objects[key].data)
    assert isinstance(first, list)
    actual = cast(dict, saved[0]["request"])
    expected = first[0]["request"]
    assert actual["match"] == expected["match"]
    assert actual["digest"] != expected["digest"]


@pytest.mark.parametrize("reader", ["export", "replay"])
def test_measured_selection_preserves_the_original_interval(tmp_path, reader):
    from awere.attempt.recordings import check_recording_selections
    from awere.attempt.records import CALL, NETWORK, RECORDING_SELECTED, Record
    from awere.attempt.replay_checks import ReplayChecks
    from awere.export.completeness import JournalFacts
    from tests.unit.test_network_recovery import settled

    _, lock, installed, _, objects = _fixture(tmp_path)
    key = "plain.test"
    route = dict(lock.network["routes"][key], duration_source={"kind": "measured"})
    routes = {key: route}
    entry = installed.entries[0]
    assert entry.interval == (1, 2)
    selected = dict(network=1, route=key, entry=0, execution="n0:1")

    def read(ref):
        return (
            objects.bodies[ref.digest][1]
            if ref.digest in objects.bodies
            else objects.data
        )

    def check(interval, index=0):
        payload = settled(
            1,
            "n0:1",
            source="n0",
            route=key,
            request=entry.request,
            response=entry.response,
            recording_entry=index,
            source_mode="recorded",
            source_execution=entry.execution,
            charge={"interval": interval},
        )
        if reader == "export":
            facts = JournalFacts()
            facts.observe(CALL, dict(instance="n0", execution="n0:1", t=1))
            facts.observe(RECORDING_SELECTED, selected)
            facts.observe(NETWORK, payload)
            check_recording_selections(
                routes, facts.recording_selections.values(), {}, read
            )
        else:
            checks = ReplayChecks(
                lambda: 1,
                lambda _: None,
                lambda _: None,
                routes,
                objects=cast(Any, SimpleNamespace(get_document=read)),
            )
            checks.apply(1, Record(RECORDING_SELECTED, selected), None)
            checks.apply(2, Record(NETWORK, payload), None)

    check([1, 2])
    # The same duration gives the same commit charge, but the wrong endpoints.
    with pytest.raises(ValueError, match="interval"):
        check([11, 12])
    # Substituting the second entry along with its interval is still wrong.
    with pytest.raises(ValueError, match="recording selection"):
        check([11, 12], index=1)
