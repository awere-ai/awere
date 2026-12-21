"""Runs with real host processes under the run controller.

Every run here launches Python SDK hosts through the local launcher and drives
them with `RunController` over a `ProcessHosts`: failure classes under each
preset, C2 catch-up, a crashed controller and its restore, dynamic instances,
planned and derived injections, object values, and a derive from a checkpoint
file.
"""

from __future__ import annotations

import asyncio
import os
import signal
import subprocess
import sys
from collections.abc import Coroutine
from fractions import Fraction
from pathlib import Path
from typing import Any, cast

import pytest

from awere.attempt.changes import Inject
from awere.attempt.preparation import list_checkpoints
from awere.attempt.records import (
    CATCH_UP,
    CHECKPOINT_PUBLISHED,
    COMMIT,
    FAILURE,
    RETRY,
    VIOLATION,
    Record,
)
from awere.attempt.store import RunStore, cited_object_from
from awere.attempt.values import AttemptEngineering
from awere.base.experiment_layout import STORE
from awere.export.checkpoint_file import create_checkpoint_file
from awere.export.construction import create_run_export
from awere.localrun.component_pool import PackageResolver
from awere.localrun.options import AttemptOptions
from awere.localrun.run import (
    LocalRun,
    RunResult,
    derive_from_file,
    derive_local,
    restore_local,
    run_local,
    start_local,
)
from awere.schedule.model import object_references
from awere.storage.objects.store import OBJECT_SCHEME
from awere.values.common import CitedObjectReference
from tests.support.run_summary import trajectory_summary
from tests.support.sdk_examples import resolver as sdk_resolver
from tests.support.sdk_examples import turn_based_spec

pytestmark = pytest.mark.integration

_REPO = Path(__file__).parents[2]
FAST = AttemptEngineering(backoff_base=0.0)
TIMEOUT = 180


def resolver() -> PackageResolver:
    return sdk_resolver()


def run(spec: dict[str, Any], root: Path, **kwargs: Any) -> RunResult:
    kwargs.setdefault("engineering", FAST)
    kwargs.setdefault("seed", 7)
    return asyncio.run(
        asyncio.wait_for(run_local(spec, resolver(), root, **kwargs), TIMEOUT)
    )


def drive(start: Coroutine[Any, Any, LocalRun]) -> RunResult:
    """Start a run (restore, derive), drive it and report, in one event loop."""

    async def main() -> RunResult:
        local = await start
        await asyncio.wait_for(local.drive(), TIMEOUT)
        return await local.finish()

    return asyncio.run(main())


def records(root: Path) -> list[tuple[str, Record]]:
    with RunStore(root / STORE, read_only=True) as store:
        return [
            (attempt_id, record)
            for attempt_id, _ in store.attempts()
            for _, record in store.read(attempt_id)
        ]


def summary(result: RunResult) -> dict[str, object]:
    return trajectory_summary(result.trajectory)


def instance(component: str, config: object = None, **fields: Any) -> dict[str, Any]:
    return {
        "component": component,
        "config": {} if config is None else config,
        "launch": {"launcher": "local"},
        **fields,
    }


def chaos_spec(
    mode: str = "none",
    *,
    at: int = 2,
    marker: Path | None = None,
    preset: str = "hold",
    end: str = "4",
    checkpoints: tuple[str, ...] = (),
    bulk: int = 0,
) -> dict[str, Any]:
    config: dict[str, object] = {"mode": mode, "at": at}
    if bulk:
        config["bulk"] = bulk
    if marker is not None:
        config["marker"] = str(marker)
    return {
        "format": "awere.run-spec",
        "version": 1,
        "components": {"chaos": {"path": "chaos"}},
        "instances": {
            "chaos": instance("chaos", config, watchdog={"advance": 1}),
        },
        "options": {
            "isolation": "debug",
            "end": {"logical_end": end},
            "failure_preset": preset,
            "checkpoints": list(checkpoints),
        },
    }


# Failure classes under each preset (S10 10.4, S5 5.12) ------------------------------------

CLASSES = {
    "error": "component_error",
    "exit": "host_lost",
    "hang": "watchdog_timeout",
    "violate": "protocol_violation",
}


@pytest.fixture(scope="module")
def chaos_reference(tmp_path_factory: pytest.TempPathFactory) -> dict[str, object]:
    return summary(run(chaos_spec(), tmp_path_factory.mktemp("reference")))


@pytest.mark.parametrize("preset", ["hold", "unattended", "strict"])
@pytest.mark.parametrize("mode", sorted(CLASSES))
def test_each_failure_class_under_each_preset_with_real_hosts(
    mode: str,
    preset: str,
    tmp_path: Path,
    chaos_reference: dict[str, object],
) -> None:
    """AttemptEngineering failures are retried after catch-up (except under `strict`);
    a protocol violation is a validity failure: held under `hold`, the end
    of the attempt otherwise, never retried."""
    result = run(
        chaos_spec(mode, marker=tmp_path / "marker", preset=preset), tmp_path / "run"
    )
    journal = [record for _, record in records(tmp_path / "run")]
    failures = [r for r in journal if r.record_type == FAILURE]
    assert failures and failures[0].payload["class"] == CLASSES[mode]
    assert result.failures["chaos"].class_ == CLASSES[mode]
    validity = mode == "violate"
    if validity:
        assert failures[0].payload["validity"] is True
        assert [r for r in journal if r.record_type == VIOLATION]
        assert not [r for r in journal if r.record_type == RETRY]
    if preset == "strict" or (validity and preset == "unattended"):
        assert result.state == "failed" and result.hold is None
        assert result.end is not None and result.end.condition == "failure"
    elif validity:
        assert result.hold is not None and not result.hold.resumable
        assert result.state == "stopped"
    else:
        assert result.state == "succeeded"
        assert [r.payload["retry"] for r in journal if r.record_type == RETRY] == [1]
        caught = [r for r in journal if r.record_type == CATCH_UP]
        assert [r.payload["phase"] for r in caught] == ["started", "finished"]
        # The retried run has the trajectory of a run without the fault.
        assert summary(result) == chaos_reference
    assert not (tmp_path / "run" / "attempts").exists() or not any(
        (tmp_path / "run" / "attempts").iterdir()
    )


def test_every_launch_journals_the_hosts_implementation_claim(tmp_path: Path) -> None:
    """The run record, each attempt and each launch say which versions ran."""
    from awere_sdk import _version as sdk_version

    from awere.attempt.records import ATTEMPT_STARTED, HOST_STARTED
    from awere.version import __version__

    spec = chaos_spec("error", at=4, marker=tmp_path / "marker", end="6")
    result = run(spec, tmp_path / "run")
    assert result.state == "succeeded"
    journal = [record for _, record in records(tmp_path / "run")]
    (started,) = [r for r in journal if r.record_type == ATTEMPT_STARTED]
    assert started.payload["framework_version"] == __version__
    launches = [r for r in journal if r.record_type == HOST_STARTED]
    # The failed host is launched again for the retry: one record per launch.
    assert len(launches) >= 2
    assert all(
        r.payload["implementation"]
        == {"name": "awere-python-sdk", "version": sdk_version.__version__}
        for r in launches
    )
    with RunStore(tmp_path / "run" / STORE, read_only=True) as store:
        assert store.run()[1]["framework_version"] == __version__


def test_catch_up_restores_the_last_snapshot_and_replays_with_a_real_host(
    tmp_path: Path,
) -> None:
    """Only the failed component is caught up: from its snapshot in the latest
    checkpoint, then the journaled calls since, labelled `caught_up` (S10 10.6)."""
    spec = chaos_spec("error", at=4, marker=tmp_path / "marker", end="6")
    spec["options"]["checkpoints"] = ["2"]
    result = run(spec, tmp_path / "run")
    assert result.state == "succeeded"
    journal = [record for _, record in records(tmp_path / "run")]
    started_record = next(
        r
        for r in journal
        if r.record_type == CATCH_UP and r.payload["phase"] == "started"
    )
    checkpoint = next(r for r in journal if r.record_type == CHECKPOINT_PUBLISHED)
    assert started_record.payload["snapshot"] == checkpoint.payload["name"]
    finished_record = next(
        r
        for r in journal
        if r.record_type == CATCH_UP and r.payload["phase"] == "finished"
    )
    replayed = cast(list[str], finished_record.payload["executions"])
    # The checkpoint at 2 s cuts at (2 s, 0): the ticks at 2 s and 3 s replay.
    assert len(replayed) == 2
    caught = [e for e in result.evidence if e.tag == "caught_up"]
    assert [e.record for e in caught] == [{"n": 2}, {"n": 3}]
    reference = summary(run(chaos_spec(end="6", checkpoints=("2",)), tmp_path / "ref"))
    assert summary(result) == reference


def test_a_state_beyond_one_frame_is_captured_and_caught_up_through_objects(
    tmp_path: Path,
) -> None:
    """20 MiB of state exceeds the 16 MiB frame; the SDK sends it as a byte
    entry, the run keeps it in a checkpoint and a catch-up restores from it."""
    spec = chaos_spec("error", at=4, marker=tmp_path / "marker", end="6", bulk=20 << 20)
    spec["options"]["checkpoints"] = ["2"]
    spec["instances"]["chaos"]["watchdog"] = {"advance": 30, "capture": 60}
    result = run(spec, tmp_path / "run")
    assert result.state == "succeeded"
    journal = [record for _, record in records(tmp_path / "run")]
    checkpoint = next(r for r in journal if r.record_type == CHECKPOINT_PUBLISHED)
    started_record = next(
        r
        for r in journal
        if r.record_type == CATCH_UP and r.payload["phase"] == "started"
    )
    assert started_record.payload["snapshot"] == checkpoint.payload["name"]
    assert not [f for f in result.failures.values() if f.class_ == "host_lost"]


def test_a_host_is_asked_only_for_the_features_its_own_manifest_needs(
    tmp_path: Path,
) -> None:
    """The lock lists the features the run needs (here one that another
    component of the run would need); an SDK host that needs none is not refused."""
    from dataclasses import replace

    from awere.localrun.run import (
        _plan,  # noqa: PLC2701
        start_planned,
    )

    lock, notices, _, settings = _plan(chaos_spec(), resolver(), 7)
    lock = replace(lock, protocol_features=("measured",))

    async def main() -> RunResult:
        local = await start_planned(lock, notices, FAST, resolver(), tmp_path / "run")
        await local.drive()
        return await local.finish()

    assert asyncio.run(asyncio.wait_for(main(), TIMEOUT)).state == "succeeded"


# A crashed controller and its restore (S7 7.7, S10 10.8) ----------------------------------

_CHILD = """
import asyncio, os, signal, sys
from pathlib import Path
from awere.localrun.run import start_local
from awere.attempt.controller import AttemptEngineering
from tests.support.sdk_examples import turn_based_spec
from tests.integration.test_local_runtime import resolver

async def main():
    spec = turn_based_spec(end="6", checkpoints=["2"])
    local = await start_local(spec, resolver(), Path(sys.argv[1]), seed=7,
                              engineering=AttemptEngineering(backoff_base=0.0))
    task = asyncio.create_task(local.controller.run())
    while not local.controller.published:
        await asyncio.sleep(0.001)
    print("checkpointed", flush=True)
    os.kill(os.getpid(), signal.SIGKILL)
    await task

asyncio.run(main())
"""


def test_a_crashed_controller_restores_to_an_identical_trajectory(
    tmp_path: Path,
) -> None:
    root = tmp_path / "crashed"
    environment = dict(os.environ)
    environment["PYTHONPATH"] = os.pathsep.join(
        [str(_REPO), str(_REPO / "src"), environment.get("PYTHONPATH", "")]
    )
    process = subprocess.Popen(
        [sys.executable, "-c", _CHILD, str(root)],
        stdout=subprocess.PIPE,
        cwd=_REPO,
        env=environment,
        start_new_session=True,
    )
    try:
        assert process.stdout is not None
        assert process.stdout.readline().strip() == b"checkpointed"
        assert process.wait(30) == -signal.SIGKILL
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
    with RunStore(root / STORE, read_only=True) as store:
        ((_, attempt),) = store.attempts()
        assert attempt["state"] == "running"  # the crash left no end
        (listed,) = list_checkpoints(store)
        name = listed.published.checkpoint.name
    restored = drive(restore_local(root, name, resolver(), engineering=FAST))
    assert restored.state == "succeeded"
    with RunStore(root / STORE, read_only=True) as store:
        states = {a: p["state"] for a, p in store.attempts()}
    assert states == {"run:attempt-1": "interrupted", "run:attempt-2": "succeeded"}
    reference = run(turn_based_spec(end="6", checkpoints=["2"]), tmp_path / "ref")
    assert summary(restored) == summary(reference)


# Dynamic instances (S3 3.8) ---------------------------------------------------------------------


def dynamic_spec() -> dict[str, Any]:
    return {
        "credential_identities": {
            "token": {"use": "insecure_plaintext", "scope": "external-resource"}
        },
        "format": "awere.run-spec",
        "version": 1,
        "components": {
            "spawner": {"path": "spawner"},
            "agent": {"path": "pop_member"},
        },
        "instances": {"world": instance("spawner")},
        "dynamic_instances": [
            {
                "id": "agents",
                "component": "agent",
                "connections": [
                    {"from": "world.obs", "to": "instance.obs"},
                    {"from": "instance.act", "to": "world.act"},
                ],
                "max_instances": 2,
                "managers": ["world"],
                "launch": {
                    "launcher": "local",
                    "environment": {"MEMBER_MODE": "group"},
                },
                "credentials": {"token": "token"},
                "allow_insecure_credentials": True,
            }
        ],
        "options": {
            "isolation": "debug",
            "end": {"logical_end": "5"},
            "checkpoints": ["2"],
        },
    }


def test_dynamic_instances_are_launched_wired_and_closed(tmp_path: Path) -> None:
    result = run(
        dynamic_spec(),
        tmp_path / "run",
        options=AttemptOptions(credentials={"token": "s3cret"}),
    )
    assert result.state == "succeeded"
    # Dynamic instances launch with the settings of their group (S6 6.3.3).
    (group,) = result.lock.dynamic_instances
    assert group.launch.environment == {"MEMBER_MODE": "group"}
    assert group.credentials == {"token": "token"}
    with RunStore(tmp_path / "run" / STORE, read_only=True) as store:
        assert "insecure_plaintext" in cast(list[str], store.run()[1]["tags"])
        assert store.run()[1]["credential_recipients"] == [
            {"instance": "agents-1", "need": "token", "credential_id": "token"}
        ]
    added = [
        (p.kind, p.instance, p.outcome) for p in result.trajectory.dynamic_instances
    ]
    assert added == [
        ("add", "agents-1", "added"),
        ("remove", "agents-1", "removed"),
    ]
    instance_batches = [
        b.position.t_ticks
        for b in result.trajectory.batches
        if b.component == "agents-1"
    ]
    second = result.lock.timebase
    assert instance_batches and all(second <= t < 3 * second for t in instance_batches)
    actions = [o for o in result.trajectory.outputs if o.sender == "agents-1"]
    assert actions and all(o.port == "act" for o in actions)
    assert {cast(Any, o.value)["agent"] for o in actions} == {"agents-1/m:group:6"}
    # The removed dynamic instance's host was closed gracefully, once.
    (log,) = result.logs["agents-1"]
    assert log.exit_status == 0
    # A restore from the checkpoint with the live dynamic instance continues identically.
    restored = drive(
        restore_local(
            tmp_path / "run",
            "cp-1-1",
            resolver(),
            engineering=FAST,
            options=AttemptOptions(credentials={"token": "s3cret"}),
        )
    )
    assert summary(restored) == summary(result)


@pytest.mark.parametrize("held", [False, True])
def test_dynamic_retirement_checkpoint_round_trip_l2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, held: bool
) -> None:
    """Explicit removal of an L2 host closes it and leaves no tombstone."""
    import json
    import shutil

    from awere.image.store import Store
    from tests.support.sandbox_image import install_host_image
    from tests.support.sdk_examples import ROOT, local_resolver

    if shutil.which("bwrap") is None:
        pytest.skip("bubblewrap is not installed here")
    images = Store(tmp_path / "images")
    digest = install_host_image(images, tmp_path / "image")
    monkeypatch.setenv("AWERE_IMAGE_STORE", str(images.root))
    packages = tmp_path / "packages"
    for name in ("spawner", "pop_member"):
        package = packages / name
        shutil.copytree(ROOT / name, package)
        path = package / "manifest.json"
        manifest = json.loads(path.read_text())
        manifest["image"] = {"digest": digest}
        path.write_text(json.dumps(manifest))
    package_resolver = local_resolver(packages)
    spec = dynamic_spec()
    if held:
        spec["dynamic_instances"][0]["launch"]["environment"]["MEMBER_MODE"] = "held"
    spec["options"]["isolation"] = "L2"
    spec["options"]["checkpoints"] = ["2", "4"]
    root = tmp_path / "run"
    result = asyncio.run(
        run_local(
            spec,
            package_resolver,
            root,
            engineering=FAST,
            seed=7,
            options=AttemptOptions(credentials={"token": "s3cret"}),
        )
    )
    assert result.state == "succeeded"
    (log,) = result.logs["agents-1"]
    assert log.exit_status == 0
    events = [
        record
        for _, record in records(root)
        if record.record_type == "run.framework_event"
    ]
    removals = [record for record in events if record.payload.get("removed")]
    assert len(removals) == 1
    assert removals[0].payload == {
        "kind": "settle",
        "position": None,
        "elapsed": {},
        "removed": ["agents-1"],
        "released": [],
        "cut": None,
    }
    assert all(
        not record.payload["removed"] and not record.payload["released"]
        for record in events
        if record.payload["kind"] != "settle"
    )
    if held:
        journal = [record for _, record in records(root)]
        at = journal.index(removals[0])
        drops = []
        for record in journal[at + 1 :]:
            if record.record_type != "run.dropped":
                break
            drops.append(record)
        # These observations arrived before removal and waited in wake_on.
        assert drops and all(
            record.payload["receiver"] == "agents-1"
            and record.payload["reason"] == "receiver_removed"
            and cast(list[int], record.payload["effective"])[0]
            < 3 * result.lock.timebase
            for record in drops
        )
    with RunStore(root / STORE, read_only=True) as store:
        initialized = [
            record
            for _, record in records(root)
            if record.record_type == "run.initialized"
        ]
        assert initialized and all(
            isinstance(timer, dict)
            for record in initialized
            for timers in cast(dict, record.payload["timers"]).values()
            for timer in timers
        )
        published = [
            record
            for _, record in records(root)
            if record.record_type == CHECKPOINT_PUBLISHED
        ]
        checkpoint: Any = store.get_json(
            cited_object_from(published[-1].payload["checkpoint"])
        )
        state: Any = store.get_json(cited_object_from(checkpoint["framework_state"]))
        assert state["version"] == 1
        assert "agents-1" not in state["components"]
        assert state["dynamic_instances"] == []
        assert state["dynamic_instance_counts"] == {"agents": 1}
    restored = drive(
        restore_local(
            root,
            "cp-1-2",
            package_resolver,
            engineering=FAST,
            options=AttemptOptions(credentials={"token": "s3cret"}),
        )
    )
    assert summary(restored) == summary(result)
    if held:
        restored_live = drive(
            restore_local(
                root,
                "cp-1-1",
                package_resolver,
                engineering=FAST,
                options=AttemptOptions(credentials={"token": "s3cret"}),
            )
        )
        assert summary(restored_live) == summary(result)
        exported = tmp_path / "held.awere-run"
        create_run_export(root / STORE, exported)
        from awere import runs

        with runs.open_run(exported) as opened:
            assert trajectory_summary(opened.trajectory()) == summary(result)


def reference_spec(component: str, max_instances: int = 1) -> dict[str, Any]:
    """The dynamic-instance run of `dynamic_spec` with another world, whose group holds
    `max_instances` dynamic instances."""
    spec = dynamic_spec()
    spec["components"]["world"] = {"path": component}
    del spec["components"]["spawner"]
    spec["instances"] = {"world": instance("world")}
    spec["dynamic_instances"][0]["max_instances"] = max_instances
    spec["options"] = {
        "isolation": "debug",
        "end": {"logical_end": "5"},
        "checkpoints": ["1"],
    }
    return spec


def dynamic_replies(result: RunResult) -> list[dict[str, Any]]:
    """The values of the framework's dynamic-instance replies, in delivery order."""
    return [
        cast(dict[str, Any], i.value)
        for b in result.trajectory.batches
        for i in b.inputs
        if i.sender == "awere"
    ]


def test_a_requester_is_answered_with_its_references(
    tmp_path: Path,
) -> None:
    """The world sends `late` (after one second) before `early`, to a group of one dynamic instance.
    The framework answers `early` first, with `added`, and `late` with `refused`; each
    reply repeats the reference that the SDK set (the request id), so the world matches
    the reply to its tag, which the order of the numbers could not. A restore at the
    checkpoint between the two emissions continues identically."""
    result = run(
        reference_spec("requester"),
        tmp_path / "run",
        options=AttemptOptions(credentials={"token": "s3cret"}),
    )
    assert result.state == "succeeded"
    assert dynamic_replies(result) == [
        {
            "kind": "added",
            "instance": "agents-1",
            "name": "early",
            "reference": "world-rq2",
        },
        {
            "kind": "refused",
            "request": "add",
            "reason": "max_instances",
            "reference": "world-rq1",
        },
    ]
    assert [(p.kind, p.outcome) for p in result.trajectory.dynamic_instances] == [
        ("add", "added"),
        ("add", "refused"),
    ]
    answers = [cast(dict[str, str], e.record)["answer"] for e in result.evidence]
    assert answers == [
        "early:DynamicInstanceAdded:world-rq2",
        "late:DynamicInstanceRefused:world-rq1",
    ]
    restored = drive(
        restore_local(
            tmp_path / "run",
            "cp-1-1",
            resolver(),
            engineering=FAST,
            options=AttemptOptions(credentials={"token": "s3cret"}),
        )
    )
    assert summary(restored) == summary(result)


# Injections (S10 10.9) --------------------------------------------------------------------


def test_planned_and_derived_injections_reach_real_hosts(tmp_path: Path) -> None:
    spec = turn_based_spec(
        end="4",
        checkpoints=["2"],
        injections=[
            {
                "at": "1/2",
                "instance": "world",
                "port": "action",
                "value": {"agent": "planned", "action": 99, "observed": 0},
            }
        ],
    )
    result = run(spec, tmp_path / "run")
    assert result.state == "succeeded"
    second = result.lock.timebase
    injected = [
        (b.component, b.position.t_ticks, i.value)
        for b in result.trajectory.batches
        for i in b.inputs
        if i.sender == "awere"
    ]
    assert injected == [
        ("world", second // 2, {"agent": "planned", "action": 99, "observed": 0})
    ]
    derived = drive(
        derive_local(
            tmp_path / "run",
            "cp-1-1",
            tmp_path / "derived",
            "derived",
            resolver(),
            changes=[
                Inject(
                    "world",
                    "action",
                    {"agent": "adhoc", "action": 7, "observed": 0},
                    at=Fraction(3),
                )
            ],
            engineering=FAST,
        )
    )
    assert derived.state == "succeeded"
    adhoc = [
        (b.component, b.position.t_ticks, cast(Any, i.value)["agent"])
        for b in derived.trajectory.batches
        for i in b.inputs
        if i.sender == "awere"
    ]
    assert adhoc == [("world", 3 * second, "adhoc")]
    with RunStore(tmp_path / "derived" / STORE, read_only=True) as store:
        _, run_record = store.run()
        record: Any = run_record["origin"]
        assert record["change_set"][0]["kind"] == "inject"


# Object values (S5 5.10) ------------------------------------------------------------------


def blob_spec() -> dict[str, Any]:
    return {
        "format": "awere.run-spec",
        "version": 1,
        "components": {
            "source": {"path": "blob_source"},
            "sink": {"path": "blob_sink"},
        },
        "instances": {"source": instance("source"), "sink": instance("sink")},
        "connections": [{"from": "source.blob", "to": "sink.blob"}],
        "options": {
            "isolation": "debug",
            "end": {"logical_end": "4"},
            "checkpoints": ["2"],
        },
    }


def test_object_values_travel_by_reference_between_real_hosts(tmp_path: Path) -> None:
    root = tmp_path / "run"
    result = run(blob_spec(), root)
    assert result.state == "succeeded"
    sent = [o for o in result.trajectory.outputs if o.sender == "source"]
    # A whole object: the value is its reference, listed at the pointer "".
    assert sent and all(
        o.object_pointers == ("",)
        and object_references(o.value, o.object_pointers)[0].to_json() == o.value
        for o in sent
    )
    seen = [o.value for o in result.trajectory.outputs if o.sender == "sink"]
    assert seen == [
        {"turn": 200_000, "action": n} for n in range(1, len(seen) + 1)
    ] and len(seen) == len(sent)
    commits = [
        r
        for _, r in records(root)
        if r.record_type == COMMIT and r.payload["instance"] == "source"
    ]
    refs = [
        item
        for c in commits
        for o in cast(
            list[dict[str, Any]], cast(dict[str, Any], c.payload["result"])["outputs"]
        )
        for item in object_references(o["value"], o["object_pointers"])
    ]
    assert refs and all(r.size == 200_000 for r in refs)
    with RunStore(root / STORE, read_only=True) as store:
        for ref in refs:
            cited_object = CitedObjectReference(
                OBJECT_SCHEME,
                ref.digest,
                digest=ref.digest,
                media_type=ref.media_type,
                size=ref.size,
            )
            assert len(store.storage.objects.get(cited_object)) == 200_000
    # The archive owns the objects by role (run.committed), and a restore from
    # the checkpoint gives the same trajectory.
    report = create_run_export(root / STORE, tmp_path / "run.awere-run")
    assert report.counts["journal_records"]
    restored = drive(restore_local(root, "cp-1-1", resolver(), engineering=FAST))
    assert summary(restored) == summary(result)


# Derive from a checkpoint file (S7 7.4.5) -------------------------------------------------


def test_derive_from_a_checkpoint_file_equals_derive_from_the_store(
    tmp_path: Path,
) -> None:
    spec = turn_based_spec(end="4", checkpoints=["2"])
    original = run(spec, tmp_path / "run")
    with RunStore(tmp_path / "run" / STORE, read_only=True) as store:
        (listed,) = list_checkpoints(store)
    file = tmp_path / "cp.awere-ckpt"
    create_checkpoint_file(tmp_path / "run" / STORE, "cp-1-1", file)
    from_file = drive(
        derive_from_file(
            file, tmp_path / "from-file", "derived", resolver(), engineering=FAST
        )
    )
    from_store = drive(
        derive_local(
            tmp_path / "run",
            "cp-1-1",
            tmp_path / "from-store",
            "derived",
            resolver(),
            engineering=FAST,
        )
    )
    assert from_file.state == from_store.state == "succeeded"
    assert summary(from_file) == summary(from_store)
    # Without changes, the derived run continues the source after the cut.
    cut = cast(int, listed.published.checkpoint.cut["time"])
    after = [
        [o.sender, o.port, o.value]
        for o in original.trajectory.outputs
        if o.position.t_ticks >= cut
    ]
    assert after == [[o.sender, o.port, o.value] for o in from_file.trajectory.outputs]
    with RunStore(tmp_path / "from-file" / STORE, read_only=True) as store:
        _, run_record = store.run()
        origin: Any = cast(Any, run_record["origin"])
        assert origin["source_checkpoint"] == listed.published.content_digest
        assert origin["source_run_id"] == "run"


def _unused() -> tuple[object, ...]:
    return (start_local,)


# Evidence persists in the run's store (S7 7.5.1, S2 2.8) ----------------------------------


def test_evidence_of_real_hosts_is_journaled_owned_and_protected(
    tmp_path: Path,
) -> None:
    import warnings

    from awere.evidence import open_evidence
    from awere.export.protection import ExportProtection
    from awere.export.run_export import RunExportError
    from awere.export.verification import inspect_run_export
    from awere.values.recording import WeakerSettingWarning

    spec = turn_based_spec(end="2")
    root = tmp_path / "run"
    result = asyncio.run(run_local(spec, sdk_resolver(), root, protect_data=True))
    assert result.state == "succeeded"
    mine = [e for e in result.evidence if e.instance == "agent"]
    assert [e.record for e in mine][:2] == [
        {"thought": 1, "seen": 0},
        {"thought": 2, "seen": 1},
    ]
    evidence_records = [r for _, r in records(root) if r.record_type == "run.evidence"]
    assert len(evidence_records) == len(mine)
    documents = {
        cast(dict[str, Any], r.payload["record"])["digest"] for r in evidence_records
    }
    with RunStore(root / STORE, read_only=True) as store:
        _, run_record = store.run()
    assert run_record["protect_data"] is True
    # The protected run requires a key unless plaintext is explicitly accepted.
    with pytest.raises(RunExportError, match="protected data"):
        create_run_export(root / STORE, tmp_path / "refused.awere-run")
    archive = tmp_path / "run.awere-run"
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        create_run_export(
            root / STORE,
            archive,
            protection=ExportProtection(accept_unprotected=True),
        )
    assert any(
        issubclass(w.category, WeakerSettingWarning)
        and "protected data, unprotected export" in str(w.message)
        for w in caught
    )
    inspect_run_export(archive)
    with open_evidence(archive) as opened:
        held = {reference.digest for reference in opened.objects()}
    assert documents <= held  # the archive carries the evidence by role


# Capacity: no memory grows with run length --------------------------------------------------


def _controller_memory(root: Path, leak: int = 0) -> dict[str, Any]:
    """The measurement of `tests.support.controller_memory`, in a fresh interpreter."""
    import json

    done = subprocess.run(
        [
            sys.executable,
            "-m",
            "tests.support.controller_memory",
            str(root),
            *(["--leak", str(leak)] if leak else []),
        ],
        cwd=_REPO,
        capture_output=True,
        text=True,
        timeout=600,
        check=False,
    )
    assert done.returncode == 0, done.stderr[-4000:]
    return cast(dict[str, Any], json.loads(done.stdout.splitlines()[-1]))


MEMORY_ALLOWANCE = 16 * 1024
"""The second-smallest window growth that counts as flat (bytes)."""


def test_a_long_run_keeps_the_controller_memory_flat(tmp_path: Path) -> None:
    """The scheduler hands its records to the run's journal, the fold keeps none,
    and the connections forget receipts and evidence sequences of finished
    calls: traced memory stays flat over a long run.

    The run is measured in a fresh interpreter (`tests.support.controller_memory`), so
    that what earlier tests left in this process does not move the result. After a
    warm-up the run is paused at equal steps of journal records, and at each pause,
    once no call is in flight, traced memory is read: seven equivalent boundaries,
    six windows. A leak grows in every window. A one-off (a cache filling, a table
    resizing) falls into one window, or two, so the second-smallest growth is the one
    that counts. Measured without a leak, windows grow by -15 to +7 KiB and the
    second-smallest by at most 3 KiB; the next test shows that a leak fails."""
    measured = _controller_memory(tmp_path / "run")
    growths = cast(list[int], measured["growths"])
    print(f"traced growth per window of {measured['step']} records: {growths}")
    assert measured["held"] <= 8  # the records of one operation at most
    assert all(count <= 2 for count in measured["receipts"])
    assert sorted(growths)[1] < MEMORY_ALLOWANCE, (
        f"traced memory grew by {growths} bytes per window of {measured['step']}"
        f" records; the largest allocations of each window: {measured['diffs']}"
    )


def test_the_controller_memory_check_catches_a_leak(tmp_path: Path) -> None:
    """The same measurement with a leak of one 32-byte object per journal record
    (about 70 traced bytes with its list slot): every window grows past the
    allowance, so the check above would fail."""
    measured = _controller_memory(tmp_path / "run", leak=32)
    growths = cast(list[int], measured["growths"])
    print(f"traced growth per window with the leak: {growths}")
    assert sorted(growths)[1] >= MEMORY_ALLOWANCE, growths


def test_snapshotless_sdk_component_catches_up_by_replaying_from_start(
    tmp_path: Path,
) -> None:
    from tests.support.packing import pack_sdk
    from tests.support.sdk_examples import local_resolver

    source = tmp_path / "source"
    source.mkdir()
    fixtures = _REPO / "tests/support/sdk_components"
    original = (fixtures / "chaos/chaos.py").read_text()
    (source / "fixture_schemas.py").write_bytes(
        (fixtures / "fixture_schemas.py").read_bytes()
    )
    before, restore, after = original.partition("    def restore(")
    assert restore
    after = after[after.index("    def armed(") :]
    (source / "chaos.py").write_text(
        (before + after).replace(
            "    deterministic = True",
            "    deterministic = True\n    restorable = False",
        )
    )
    pack_sdk(source, tmp_path / "chaos")
    spec = chaos_spec(
        "error", at=4, marker=tmp_path / "marker", end="6", checkpoints=("2",)
    )
    root = tmp_path / "run"
    result = asyncio.run(
        run_local(spec, local_resolver(tmp_path), root, seed=7, engineering=FAST)
    )
    assert result.state == "succeeded", (result.failures, result.hold)
    caught = [e.record for e in result.evidence if e.tag == "caught_up"]
    assert caught == [{"n": n} for n in (1, 2, 3)]
    with RunStore(root / STORE, read_only=True) as store:
        (checkpoint,) = list_checkpoints(store)
    assert checkpoint.published.checkpoint.components["chaos"].capture == "none"
