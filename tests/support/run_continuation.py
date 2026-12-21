"""Check the eight run-continuation premises on a real L2 backend."""

from __future__ import annotations

import asyncio
import json
import os
import shlex
import shutil
import sys
import tempfile
import traceback
from dataclasses import replace
from pathlib import Path
from time import perf_counter
from typing import Any, cast
from unittest.mock import patch

from awere import runs
from awere.attempt.checkpoints import read_state
from awere.attempt.hosts import HostFailure
from awere.attempt.preparation import list_checkpoints
from awere.attempt.records import COMMIT, written_version
from awere.attempt.snapshots import JsonEntry, load_snapshot
from awere.attempt.store import RunStore, cited_object_from
from awere.attempt.values import AttemptEngineering
from awere.base.experiment_layout import STORE
from awere.image.store import Store
from awere.localrun.component_pool import ComponentPool, PackageResolver
from awere.localrun.network import NetworkTesting
from awere.localrun.options import AttemptOptions
from awere.localrun.run import derive_local, restore_local, start_local, store_lock
from awere.sandbox import planning
from tests.support.network_servers import Destination
from tests.support.run_fakes import Fault
from tests.support.run_journal import LiveJournal
from tests.support.run_l2 import check_hypotheses, document, prepare
from tests.support.run_properties import FORMAT_VERSION, Case, metadata, schema_scope
from tests.support.run_property_oracles import compare
from tests.support.run_recordings import (
    live_document,
    recorded_document,
    recording_from,
)
from tests.support.sandbox_image import BACKEND, install_host_image, sandbox_backend

PREPARATION_RUN = "20261023T220658-k3v9q2m7-prepare"


class ContinuationMismatch(AssertionError):
    """Digest inequality between a source and its continuation."""


async def complete(live):
    try:
        await asyncio.wait_for(live.drive(), 120)
        result = await live.finish()
        assert result.state == "succeeded", (result.failures, result.hold)
        return result
    finally:
        if live.controller.store.claimed:
            await live.finish()


def fixture(
    root: Path, image: str, case: Case, *, with_recording: bool = True
) -> tuple[PackageResolver, str]:
    resolver = prepare(root, image, routed=case.network in ("tagged", "open-task"))
    if case.network != "none":
        resolver.pool = ComponentPool(root / "components")
    return resolver, PREPARATION_RUN if case.network != "none" else ""


async def l2_fixture(
    root: Path, image: str, case: Case, evidence: dict[str, Any]
) -> tuple[PackageResolver, str]:
    """Record actual L2 traffic before the first compared execution.

    The preparation is outside U/P/R/E. Its source run survives in the full
    artifacts when requested. Only the loopback destination
    is live. All timing includes this additional execution.
    """
    started = perf_counter()
    resolver, digest = fixture(root, image, case, with_recording=False)
    if case.network == "none":
        evidence["setup_seconds"] = perf_counter() - started
        return resolver, digest
    preparation: dict[str, Any] = {"executions": 0, "requests": 0}
    evidence["preparation"] = preparation
    preparation_started = perf_counter()
    count = 0

    def answer(seen):
        nonlocal count
        index = count
        count += 1
        assert index < 2 * len(case.actions), "unexpected preparation request/retry"
        return (
            case.statuses[index % len(case.statuses)],
            [],
            case.bodies[index % len(case.bodies)].encode(),
        )

    server = Destination(answer)
    try:
        await complete(
            await start_local(
                live_document(case, document(case, checkpoints=False)),
                resolver,
                root / "preparation",
                run_id=PREPARATION_RUN,
                engineering=AttemptEngineering(workers=case.workers, backoff_base=0),
                options=AttemptOptions(
                    network_testing=NetworkTesting(
                        {"plain.test": ("127.0.0.1", server.port)}
                    )
                ),
            )
        )
        preparation["executions"] = 1
        assert count == len(case.actions) * 2
        recording = recording_from(root / "preparation")
        entries = recording.entries("plain.test")
        assert len(entries) == count
        assert [entry.status for entry in entries] == [
            case.statuses[i % len(case.statuses)] for i in range(count)
        ]
        assert [
            recording.body(cast(dict[str, Any], entry.response)["body"])
            for entry in entries
        ] == [case.bodies[i % len(case.bodies)].encode() for i in range(count)]
        from awere.base.digest import sha256_text

        preparation["recording_digest"] = sha256_text(recording.data)
        preparation["effective_requests"] = [
            dict(cast(dict[str, Any], entry.request)) for entry in entries
        ]
    finally:
        server.close()
        preparation["requests"] = count
        preparation["seconds"] = perf_counter() - preparation_started
        evidence["setup_seconds"] = perf_counter() - started
    return resolver, digest


def spec(
    case: Case, checkpoints: bool, digest: str, boundaries: bool
) -> dict[str, Any]:
    base = document(case, checkpoints=checkpoints)
    if checkpoints and boundaries:
        base["options"]["checkpoints"] = [str(case.checkpoint), "4"]
    return recorded_document(case, base, digest)


def inspect_cut(path: Path, published, evidence: dict[str, Any]) -> None:
    checkpoint = published.checkpoint
    with RunStore(path / STORE, read_only=True) as store:
        state = read_state(store, checkpoint)
        lists = {
            name: store.get_json(capture.network)
            for name, capture in checkpoint.components.items()
            if capture.network is not None
        }
        author_states = {}
        for name, capture in checkpoint.components.items():
            if capture.snapshot is not None:
                entries = load_snapshot(store.storage.objects, capture.snapshot)
                author = entries.get("author")
                if isinstance(author, JsonEntry):
                    author_states[name] = author.value
        snapshots = {
            name: store.get_json(capture.snapshot)
            for name, capture in checkpoint.components.items()
            if capture.snapshot is not None
        }
    evidence.setdefault("selected_cuts", []).append(
        {
            "source": path.name,
            "checkpoint": checkpoint.name,
            "content_digest": published.content_digest,
            "cut": dict(checkpoint.cut),
            "journal": dict(checkpoint.journal),
            "state": state,
            "restore_lists": lists,
            "snapshots": snapshots,
            "author_states": author_states,
        }
    )


def read(path: Path, sources: dict[str, Path], lineage: bool):
    with runs.open_run(path) as history:

        def locate(run_id: str, checkpoint: str):
            return [sources[run_id]]

        held = (
            history.lineage_trajectory(locate=locate)
            if lineage
            else history.trajectory()
        )
        assert (
            history.trajectory_digest(lineage=lineage, locate=locate) == held.digest()
        )
        return held


async def continuation(
    root: Path,
    resolver: PackageResolver,
    case: Case,
    digest: str,
    evidence: dict[str, Any],
    *,
    boundaries: bool = False,
) -> None:
    started = perf_counter()
    paths = {name: root / name for name in ("U", "P", "R", "E")}
    collector = LiveJournal()
    # Different worker counts and legal bounds are engineering changes only.
    schedules = (
        AttemptEngineering(workers=case.workers, bounds="largest", backoff_base=0),
        AttemptEngineering(workers=1, bounds="smallest", backoff_base=0),
    )
    evidence.update(
        executions=0,
        digest_reads=0,
        schedules=[s.document(1) | {"bounds": s.bounds} for s in schedules],
    )

    async def execute(name, operation):
        try:
            live = await operation
            original_call = live.pool.call
            fault = Fault("n0", "host_lost", call=None) if name == "R-second" else None
            calls = 0

            async def scheduled(host, request, *, tag):
                nonlocal calls
                calls += 1
                # Zero-time yields vary dispatch/completion pressure constructively.
                seed = (
                    case.executor_seed
                    if name in ("U", "P", "R-second")
                    else case.executor_seed ^ 255
                )
                for _ in range((seed + calls) % 3):
                    await asyncio.sleep(0)
                if (
                    fault is not None
                    and not fault.fired
                    and tag is None
                    and request.component == "n0"
                    and any(timer.at == 6 for timer in request.timers)
                ):
                    fault.fired += 1
                    evidence["fault"] = {
                        "kind": fault.kind,
                        "fired": fault.fired,
                        "instance": "n0",
                        "action_tick": 6,
                    }
                    raise HostFailure(
                        "host_lost",
                        "external fault at action tick 6",
                        finder="launcher",
                    )
                return await original_call(host, request, tag=tag)

            live.pool.call = scheduled
            if boundaries and name == "R":
                # Stop a restored attempt after a named committed suffix action.
                # Its old checkpoint and obsolete suffix survive a second restore.
                captured = collector.capture
                barrier = asyncio.Event()

                def at_commit(attempt, sequence, fold, records):
                    captured(attempt, sequence, fold, records)
                    if not barrier.is_set() and any(
                        r.record_type == COMMIT
                        and r.payload["instance"] == "n0"
                        and r.payload["position"][0] >= 6
                        for r in records
                    ):
                        live.controller.pause()
                        barrier.set()

                with patch.object(collector, "capture", at_commit):
                    driving = asyncio.create_task(live.drive())
                    try:
                        await asyncio.wait_for(barrier.wait(), 30)
                        evidence["interrupted_suffix"] = True
                        live.controller.stop(now=True)
                        await asyncio.wait_for(driving, 30)
                        await live.finish()
                    finally:
                        if not driving.done():
                            live.controller.stop(now=True)
                            await driving
                        if live.controller.store.claimed:
                            await live.finish()
            else:
                await complete(live)
            if fault is not None:
                assert fault.fired == 1
            live.pool.call = original_call
            evidence["executions"] += 1
        finally:
            evidence.setdefault("dispatch", {})[name] = list(collector.dispatch)
            collector.dispatch.clear()

    with collector.install():
        for name in ("U", "P"):
            await execute(
                name,
                start_local(
                    spec(case, name == "P", digest, boundaries),
                    resolver,
                    paths[name],
                    run_id=name,
                    engineering=schedules[0],
                    **(
                        {
                            "resolve_recording": lambda selector, route, mode: (
                                selector,
                                None,
                                recording_from(root / "fixture" / "preparation"),
                            ),
                        }
                        if case.network != "none"
                        else {}
                    ),
                ),
            )
        with RunStore(paths["P"] / STORE, read_only=True) as store:
            cuts = [c.published for c in list_checkpoints(store)]
            selected = cuts[0]
            assert selected.checkpoint.cut["time"] == case.checkpoint
            if boundaries:
                assert len(cuts) >= 2  # Choose the older cut, never the latest.
        inspect_cut(paths["P"], selected, evidence)
        captured_states = evidence["selected_cuts"][-1]["author_states"]
        if captured_states and case.network == "none":
            if case.family == "request":
                assert captured_states["n1"]["value"]["pending"]
            if case.family == "group":
                assert captured_states["n0"]["value"]["member"]
        if case.network == "open-task":
            lists = evidence["selected_cuts"][-1]["restore_lists"]
            assert lists and any(
                task["exchanges"]
                for listed in lists.values()
                for task in listed["tasks"]
            )
            assert all(
                not task.get("unattributed")
                for listed in lists.values()
                for task in listed["tasks"]
            )
        cut = selected.checkpoint.name
        shutil.copytree(paths["P"], paths["R"])
        await execute(
            "R", restore_local(paths["R"], cut, resolver, engineering=schedules[1])
        )
        await execute(
            "E",
            derive_local(
                paths["P"],
                cut,
                paths["E"],
                "E",
                resolver,
                changes=[],
                engineering=schedules[1],
            ),
        )
        if boundaries:
            # The first restored attempt has a closed obsolete suffix too.
            await execute(
                "R-second",
                restore_local(paths["R"], cut, resolver, engineering=schedules[0]),
            )
            with RunStore(paths["E"] / STORE, read_only=True) as store:
                later = [
                    c.published
                    for c in list_checkpoints(store)
                    if c.published.checkpoint.cut["time"] == 4
                ]
                assert later
            paths["E2"] = root / "E2"
            inspect_cut(paths["E"], later[-1], evidence)
            await execute(
                "E2",
                derive_local(
                    paths["E"],
                    later[-1].checkpoint.name,
                    paths["E2"],
                    "E2",
                    resolver,
                    changes=[],
                    engineering=schedules[0],
                ),
            )
    # Every original and superseded attempt is inspected independently.
    evidence["checks"] = {
        name: check_hypotheses(path, resolver) for name, path in paths.items()
    }
    parent_lock = store_lock(paths["P"])
    assert (
        replace(store_lock(paths["U"]), checkpoints=parent_lock.checkpoints).digest
        == parent_lock.digest
    )
    source_lock = parent_lock.digest
    for name, path in paths.items():
        with RunStore(path / STORE, read_only=True) as store:
            for _, attempt in store.attempts():
                assert attempt["change_set"] == []
                from awere.lock.lock import Lock

                if name != "U":
                    assert (
                        Lock.from_document(
                            store.get_json(cited_object_from(attempt["lock"]))
                        ).digest
                        == source_lock
                    )
            if name.startswith("E"):
                origin = cast(dict[str, Any], store.run()[1]["origin"])
                assert origin["change_set"] == []
                assert origin["source_lock_digest"] == source_lock
            if name == "R":
                assert len(store.attempts()) == (3 if boundaries else 2)
    trajectories = {
        name: read(path, paths, name.startswith("E")) for name, path in paths.items()
    }
    evidence["digest_reads"] = 2 * len(trajectories)
    evidence["digests"] = {
        name: trajectory.digest() for name, trajectory in trajectories.items()
    }
    for name, trajectory in trajectories.items():
        if name != "U":
            try:
                compare(trajectories["U"], trajectory, evidence, name)
            except AssertionError as error:
                raise ContinuationMismatch(str(error)) from error
    assert trajectories["U"].outputs
    if case.network != "none":
        witness = []
        for cursor in range(len(case.actions)):
            i = 2 * cursor
            a = case.statuses[i % len(case.statuses)] + sum(
                case.bodies[i % len(case.bodies)].encode()
            )
            b = case.statuses[(i + 1) % len(case.statuses)] + sum(
                case.bodies[(i + 1) % len(case.bodies)].encode()
            )
            value = a * 17 + b
            witness.append(
                value
                if case.network == "sequential"
                else ((witness[-1] if witness else 0) * 17 + value) % 65521
            )
        actual = [o.value for o in trajectories["U"].outputs if o.sender == "n0"]
        assert actual == [{"value": value} for value in witness], (actual, witness)
        evidence["reply_outputs"] = witness
    if case.family == "group":
        events = trajectories["U"].dynamic_instances
        assert any(e.kind == "add" and e.outcome == "added" for e in events)
        assert any(e.kind == "remove" and e.outcome == "removed" for e in events)
    if boundaries:
        assert trajectories["E2"].digest() == trajectories["E"].digest()
    evidence["seconds"] = perf_counter() - started


def _write_evidence(destination: Path, case: Case, evidence: dict[str, Any]) -> None:
    destination.mkdir(parents=True, exist_ok=True)
    (destination / "case.json").write_text(case.to_json())
    (destination / "result.json").write_text(json.dumps(evidence, indent=2) + "\n")


def retain(root: Path, destination: Path, case: Case, evidence: dict[str, Any]) -> None:
    _write_evidence(destination, case, evidence)
    shutil.copytree(root, destination / "work", dirs_exist_ok=True)
    for path in root.iterdir():
        if not (path / STORE).is_dir():
            continue
        with RunStore(path / STORE, read_only=True) as store:
            records = [
                {
                    "attempt": aid,
                    "sequence": seq,
                    "type": r.record_type,
                    "version": written_version(r),
                    "payload": dict(r.payload),
                }
                for aid, _ in store.attempts()
                for seq, r in store.iterate(aid)
            ]
        (destination / f"{path.name}-records.json").write_text(
            json.dumps(records, indent=2) + "\n"
        )
        runs.export(
            path, destination / f"{path.name}.awere-run", allow_unencrypted=True
        )


def run_continuation(
    case: Case,
    property_name: str = "restore",
    *,
    artifacts: Path | None = None,
    image: tuple[Path, str] | None = None,
) -> dict[str, Any]:
    evidence: dict[str, Any] = {
        "metadata": metadata() | {"backend": BACKEND},
        "fixture_version": FORMAT_VERSION,
        "property": property_name,
        "stratum": case.network,
        "test_node": os.environ.get("PYTEST_CURRENT_TEST"),
        "case": json.loads(case.to_json()),
    }
    with tempfile.TemporaryDirectory(prefix="continuation-property-") as directory:
        root = Path(directory)
        try:
            with schema_scope():
                if image is None:
                    store = Store(root / "images")
                    image = (
                        store.root,
                        install_host_image(store, root / "image-build"),
                    )
                with (
                    patch.dict(os.environ, {"AWERE_IMAGE_STORE": str(image[0])}),
                    patch.object(planning, "BACKENDS", (sandbox_backend,)),
                ):

                    async def execute():
                        resolver, digest = await l2_fixture(
                            root / "fixture", image[1], case, evidence
                        )
                        await continuation(
                            root,
                            resolver,
                            case,
                            digest,
                            evidence,
                            boundaries=property_name == "restore-boundaries",
                        )
                        evidence["total_seconds"] = (
                            evidence["setup_seconds"] + evidence["seconds"]
                        )

                    asyncio.run(execute())
        except Exception:
            evidence["error"] = traceback.format_exc()
            artifact_root = os.environ.get("AWERE_PROPERTY_ARTIFACTS")
            if artifacts is None:
                cache = Path(os.environ.get("XDG_CACHE_HOME", ""))
                if not cache.is_absolute():
                    cache = Path.home() / ".cache"
                base = (
                    Path(artifact_root)
                    if artifact_root is not None
                    else cache / "awere-properties"
                )
                base.mkdir(parents=True, exist_ok=True)
                destination = Path(
                    tempfile.mkdtemp(prefix="continuation-failure-", dir=base)
                )
            else:
                destination = artifacts
            # Hypothesis can rerun and shrink many failures. Keep the case and
            # traceback by default, with full trees available for explicit reproductions.
            if artifacts is not None or artifact_root is not None:
                retain(root, destination, case, evidence)
            else:
                _write_evidence(destination, case, evidence)
            command = [
                sys.executable,
                "-B",
                "-m",
                "tests.support.run_properties",
                "--case",
                str(destination / "case.json"),
                "--property",
                property_name,
                "--artifacts",
                str(destination.with_name(destination.name + "-reproduced")),
            ]
            print(json.dumps(evidence, indent=2), file=sys.stderr)
            print(case.to_json() + shlex.join(command), file=sys.stderr)
            raise
        if artifacts is not None:
            retain(root, artifacts, case, evidence)
        elif "AWERE_PROPERTY_ARTIFACTS" in os.environ:
            base = (
                Path(os.environ["AWERE_PROPERTY_ARTIFACTS"]) / "continuation-successes"
            )
            base.mkdir(parents=True, exist_ok=True)
            destination = Path(
                tempfile.mkdtemp(prefix=f"{case.family}-{case.network}-", dir=base)
            )
            _write_evidence(destination, case, evidence)
    return evidence
