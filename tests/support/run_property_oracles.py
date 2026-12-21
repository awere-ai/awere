"""Live/replay and changed-prefix oracles, also used by the JSON runner.

Only lock_as_planned is claimed: FakePool's debug containment is intentional.
No continuation equality is inferred from these in-process histories.
"""

from __future__ import annotations

import asyncio
import json
import os
import shlex
import shutil
import sys
import tempfile
import traceback
from copy import deepcopy
from dataclasses import replace
from fractions import Fraction
from pathlib import Path
from typing import Any, cast

from awere import runs
from awere.attempt.changes import Inject, ReplacePending
from awere.attempt.checkpoints import read_checkpoint, read_state
from awere.attempt.history import attempt_spec, journal_until
from awere.attempt.preparation import derive_run, list_checkpoints, start_run
from awere.attempt.records import COMMIT, REJECTED, STOP, written_version
from awere.attempt.store import RunStore, cited_object_from
from awere.attempt.values import AttemptEngineering
from awere.base.lock.manifest import Manifest
from awere.localrun.plan import scheduler_spec
from awere.lock.lock import Lock
from awere.logical_time.position import Position
from awere.schedule.model import DurationSource, Injection, ScheduleSpec
from awere.schedule.records import Journal, Trajectory
from tests.support.run_fakes import FakePool, Fault, fake_planner, fake_policy
from tests.support.run_journal import LiveJournal, join
from tests.support.run_properties import (
    FORMAT_VERSION,
    Case,
    faithful_lock,
    metadata,
    schema_scope,
)

PROPERTIES = (
    "replay",
    "replay-full",
    "replay-digest",
    "replay-measured",
    "replay-held",
    "replay-stopped",
    "replay-failed",
    "replay-rejected",
    "prefix",
    "prefix-mixed",
    "prefix-inject",
    "prefix-replace",
    "prefix-two-level",
)


def compare(
    expected: Trajectory, actual: Trajectory, evidence: dict[str, Any], label: str
) -> None:
    """Keep the canonical documents and the first difference before asserting."""
    left, right = expected.document(), actual.document()
    difference = None
    for part in left:
        if left[part] == right[part]:
            continue
        a, b = left[part], right[part]
        if isinstance(a, list) and isinstance(b, list):
            index = next(
                (i for i in range(min(len(a), len(b))) if a[i] != b[i]),
                min(len(a), len(b)),
            )
            difference = {
                "part": part,
                "index": index,
                "expected": a[index : index + 1],
                "actual": b[index : index + 1],
            }
        else:
            difference = {"part": part, "expected": a, "actual": b}
        break
    check = {
        "label": label,
        "expected_digest": expected.digest(),
        "actual_digest": actual.digest(),
        "first_difference": difference,
        "expected": left,
        "actual": right,
    }
    evidence.setdefault("comparisons", []).append(check)
    assert check["expected_digest"] == check["actual_digest"], json.dumps(
        check, indent=2
    )


def _read(
    root: Path,
    expected: Trajectory,
    evidence: dict[str, Any],
    *,
    sources: dict[str, Path] | None = None,
) -> str:
    # Hosts must never be called by either reader. Inspect calls as well at the caller.
    with runs.open_run(root) as history:
        if sources is None:
            held = history.trajectory()
            streamed = history.trajectory_digest()
        else:

            def locate(run_id: str, checkpoint: str):
                del checkpoint
                return [sources[run_id]]

            held = history.lineage_trajectory(locate=locate)
            streamed = history.trajectory_digest(lineage=True, locate=locate)
        compare(expected, held, evidence, str(root.name))
        assert streamed == held.digest(), (streamed, held.digest())
        return streamed


async def replay(case: Case, root: Path, kind: str, evidence: dict[str, Any]) -> str:
    recording = (
        "digest"
        if kind == "replay-digest" or (kind == "replay" and case.executor_seed % 2)
        else "full"
    )
    spec = case.spec()
    measured = kind == "replay-measured"
    if measured:
        spec = replace(
            spec,
            instances=tuple(
                replace(d, duration=DurationSource.MEASURED) for d in spec.instances
            ),
            checkpoints=(),
        )
    lock, manifests = faithful_lock(spec, recording=recording)
    if kind == "replay-failed":
        lock = replace(lock, failure_preset="strict")
    # Check the stored projection over every attempt, including failure attempts.
    assert scheduler_spec(lock, manifests) == spec
    fault = None
    if kind in ("replay-held", "replay-stopped", "replay-failed", "replay-rejected"):
        fault = Fault(
            "n0",
            "bad_result"
            if kind == "replay-rejected"
            else "protocol_violation"
            if kind == "replay-failed"
            else "component_error",
            call=2,
        )
    pool = FakePool(
        case.make,
        {"members": lambda added: case.component(1)},
        seed=case.executor_seed,
        faults=[fault] if fault else [],
        durations=lambda name, request: 1 + case.behaviour_seed % 2,
    )
    policy = fake_policy(
        spec,
        snapshot={d.name for d in spec.instances} | {"template-members"},
        recording=recording,
        preset="strict" if kind == "replay-failed" else "hold",
        overrides={"n0": {"retry": "none"}} if fault else None,
    )
    collector = LiveJournal()
    controller = None
    try:
        with collector.install():
            controller = await start_run(
                root / "source",
                "P",
                lock,
                spec,
                policy,
                pool,
                engineering=AttemptEngineering(workers=case.workers, backoff_base=0),
            )
            if fault and kind != "replay-failed":
                hold = await asyncio.wait_for(controller.run_until_held(), 30)
                assert hold is not None and fault.fired == 1
                if kind in ("replay-stopped", "replay-rejected"):
                    controller.stop(now=True)
                    assert await controller.run() == "stopped"
                else:
                    assert controller.scheduler.end is None
            else:
                state = await asyncio.wait_for(controller.run(), 30)
                assert state == ("failed" if fault else "succeeded"), state
            # This is the live oracle, captured before either history reader runs.
            live = collector.trajectory(controller.attempt_id, controller.scheduler.end)
            evidence["live"] = live.document()
            evidence["dispatch"] = collector.dispatch
            evidence["cuts"] = collector.cut_documents()
            records = [r for _, r in controller.store.iterate(controller.attempt_id)]
            if fault:
                assert fault.fired == 1
                assert controller.fold is not None
                excluded = controller.fold.left_out
                if kind != "replay-held":
                    assert excluded and not excluded & {
                        b.execution for b in live.batches
                    }
            if kind == "replay-rejected":
                assert any(r.record_type == REJECTED for r in records)
            if kind == "replay-stopped":
                assert any(
                    r.record_type == STOP and r.payload["excluded"] for r in records
                )
            if measured:
                assert any(
                    r.record_type == COMMIT
                    and cast(int, r.payload.get("measured_duration", 0)) > 0
                    for r in records
                )
            if kind != "replay-held":
                controller.store.close()
            calls = list(pool.calls)
            digest = _read(root / "source", live, evidence)
            assert pool.calls == calls
            check_lock(root / "source", spec, manifests, evidence)
            return digest
    finally:
        evidence["dispatch"] = collector.dispatch
        evidence["cuts"] = collector.cut_documents()
        if controller is not None:
            if controller.end_state is None:
                controller.stop(now=True)
                await controller.run()
            controller.store.close()


def check_lock(
    root: Path,
    spec: ScheduleSpec,
    manifests: dict[str, Manifest],
    evidence: dict[str, Any],
) -> None:
    with RunStore(root, read_only=True) as store:
        for attempt_id, attempt in store.attempts():
            lock = Lock.from_document(
                store.get_json(cited_object_from(attempt["lock"]))
            )
            assert scheduler_spec(lock, manifests) == attempt_spec(attempt) == spec
            started = next(
                r
                for _, r in store.iterate(attempt_id)
                if r.record_type == "run.attempt_started"
            )
            assert started.payload["lock_digest"] == lock.digest
            evidence.setdefault("lock_as_planned", []).append(
                {"attempt": attempt_id, "lock_digest": lock.digest}
            )


def _source_prefix(child: Path, sources: dict[str, Path]) -> Journal:
    """Resolve the child's actual origin, then use its source's journal cut.

    Deliberately separate from RunHistory's lineage joining implementation.
    """
    with RunStore(child, read_only=True) as store:
        origin = cast(dict[str, Any] | None, store.run()[1].get("origin"))
        if origin is None:
            return Journal()
        source_root = sources[origin["source_run_id"]]
        checkpoint = read_checkpoint(
            store, cited_object_from(origin["source_checkpoint_object"])
        ).checkpoint
        with RunStore(source_root, read_only=True) as source:
            assert source.run()[0] == origin["source_run_id"]
            local = journal_until(source, checkpoint)
        return join(_source_prefix(source_root, sources), local)


async def prefix(case: Case, root: Path, kind: str, evidence: dict[str, Any]) -> str:
    # Construct a real pending input. Its id is resolved again for every shrunk
    # example; it is never persisted as a causal selector in Case JSON.
    target_name = f"n{case.nodes - 1}"
    change_tick = case.horizon - 1 - case.lookahead
    if case.sample:
        change_tick = (change_tick // case.sample) * case.sample
    spec = replace(
        case.spec(),
        checkpoints=(case.checkpoint, case.checkpoint + 2),
        injections=(Injection(Position(change_tick, 0), target_name, "in", 41),),
    )
    if kind == "prefix-replace":
        spec = replace(
            spec, injections=(Injection(Position(1, 0), target_name, "in", 41),)
        )
    assert case.checkpoint + 2 < change_tick
    lock, manifests = faithful_lock(spec)
    policy = fake_policy(
        spec, snapshot={d.name for d in spec.instances} | {"template-members"}
    )
    collector = LiveJournal()
    barrier = asyncio.Event()
    original_capture = collector.capture
    controller = None
    mixed = kind == "prefix-mixed"

    def capture(attempt, sequence, fold, records):
        original_capture(attempt, sequence, fold, records)
        if (
            mixed
            and not barrier.is_set()
            and any(
                r.record_type == COMMIT and r.payload["instance"] == "n0"
                for r in records
            )
        ):
            assert controller is not None
            controller.pause()
            barrier.set()

    from unittest.mock import patch

    capture_patch = patch.object(collector, "capture", capture)
    pools = []
    sources: dict[str, Path] = {"P": root / "source"}
    ancestors = Journal()
    source = root / "source"
    try:
        with capture_patch, collector.install():
            pool = FakePool(
                case.make,
                {"members": lambda added: case.component(1)},
                seed=case.executor_seed,
            )
            pools.append(pool)
            controller = await start_run(
                source,
                "P",
                lock,
                spec,
                policy,
                pool,
                engineering=AttemptEngineering(workers=1 if mixed else case.workers),
            )
            if mixed:
                task = asyncio.create_task(controller.run())
                try:
                    await asyncio.wait_for(barrier.wait(), 30)
                    selected = await controller.checkpoint()
                    assert selected.checkpoint.kind == "on_demand"
                    assert (
                        len(
                            {
                                tuple(v["tau"])
                                for v in cast(
                                    dict[str, Any],
                                    selected.checkpoint.cut["components"],
                                ).values()
                            }
                        )
                        > 1
                    )
                    await controller.resume()
                    assert await asyncio.wait_for(task, 30) == "succeeded"
                finally:
                    if not task.done():
                        controller.stop(now=True)
                        await task
            else:
                assert await asyncio.wait_for(controller.run(), 30) == "succeeded"
                selected = list_checkpoints(controller.store)[0].published
            saved = deepcopy(
                collector.cuts[
                    controller.attempt_id,
                    next(
                        c.sequence
                        for c in list_checkpoints(controller.store)
                        if c.published.content_digest == selected.content_digest
                    ),
                ]
            )
            parent_live = collector.trajectory(
                controller.attempt_id, controller.scheduler.end
            )
            controller.store.close()
            _read(source, parent_live, evidence)
            check_lock(source, spec, manifests, evidence)
            for level in range(2 if kind == "prefix-two-level" else 1):
                with RunStore(source, read_only=True) as store:
                    state = cast(dict[str, Any], read_state(store, selected.checkpoint))
                # Pending inputs are selected from the captured state, not from
                # guessed ids or a scalar interpretation of a mixed-time cut.
                if kind == "prefix-replace":
                    pending = state["components"][target_name]["pending"]
                    item = next(i for i in pending if i["value"] == 41)
                    change = ReplacePending(item["id"], value=100, replace_value=True)
                else:
                    change = Inject(
                        target_name, "in", 100 + level, at=Fraction(change_tick - level)
                    )
                target = root / f"child-{level}"
                pool = FakePool(
                    case.make,
                    {"members": lambda added: case.component(1)},
                    seed=case.executor_seed + level + 1,
                )
                pools.append(pool)
                controller = await derive_run(
                    source,
                    selected.checkpoint.name,
                    target,
                    f"X{level}",
                    fake_planner(spec, policy, pool),
                    changes=[change],
                    engineering=AttemptEngineering(workers=1 + (case.workers % 3)),
                )
                assert await asyncio.wait_for(controller.run(), 30) == "succeeded"
                expected_prefix = join(ancestors, saved)
                evidence.setdefault("selected_cuts", []).append(
                    {
                        "digest": selected.content_digest,
                        "cut": dict(selected.checkpoint.cut),
                        "journal": dict(selected.checkpoint.journal),
                    }
                )
                check_lock(target, spec, manifests, evidence)
                with RunStore(target, read_only=True) as store:
                    origin = cast(dict[str, Any], store.run()[1]["origin"])
                    assert origin["source_lock_digest"] == lock.digest
                    assert origin["change_set"] == [change.document()]
                    assert (
                        Lock.from_document(
                            store.get_json(
                                cited_object_from(store.attempts()[0][1]["lock"])
                            )
                        ).digest
                        == lock.digest
                    )
                # Saved live journal versus resolved source contribution; end=null.
                compare(
                    Trajectory.of(expected_prefix, None),
                    Trajectory.of(_source_prefix(target, sources), None),
                    evidence,
                    "source-prefix",
                )
                suffix = deepcopy(collector.journals[controller.attempt_id])
                expected = Trajectory.of(
                    join(expected_prefix, suffix), controller.scheduler.end
                )
                calls = [list(p.calls) for p in pools]
                digest = _read(target, expected, evidence, sources=sources)
                assert [p.calls for p in pools] == calls
                assert [o.value for o in expected.outputs] != [
                    o.value for o in parent_live.outputs
                ]
                with runs.open_run(source) as history:
                    parent_digest = history.trajectory_digest(
                        lineage=level > 0,
                        locate=lambda run_id, checkpoint: [sources[run_id]],
                    )
                assert digest != parent_digest
                if level == 0 and kind == "prefix-two-level":
                    cuts = [
                        c
                        for c in list_checkpoints(controller.store)
                        if c.published.checkpoint.kind == "scheduled"
                    ]
                    assert cuts
                    selected = cuts[0].published
                    saved = deepcopy(
                        collector.cuts[controller.attempt_id, cuts[0].sequence]
                    )
                    ancestors = expected_prefix
                    parent_live = expected
                controller.store.close()
                sources[f"X{level}"] = target
                source = target
            return digest
    finally:
        evidence["dispatch"] = collector.dispatch
        evidence["cuts"] = collector.cut_documents()
        evidence["live_journals"] = {
            key: Trajectory.of(value, None).document()
            for key, value in collector.journals.items()
        }
        if controller is not None:
            if controller.end_state is None:
                controller.stop(now=True)
                await controller.run()
            controller.store.close()


def retain(
    root: Path,
    destination: Path,
    case: Case,
    property_name: str,
    evidence: dict[str, Any],
) -> None:
    destination.mkdir(parents=True, exist_ok=True)
    (destination / "case.json").write_text(case.to_json())
    runtime_metadata = metadata()
    runtime_metadata["backend"] = "inprocess"
    evidence.update(
        metadata=runtime_metadata,
        fixture_version=FORMAT_VERSION,
        property=property_name,
        stratum="lock_as_planned",
        test_node=os.environ.get("PYTEST_CURRENT_TEST"),
        case=json.loads(case.to_json()),
    )
    (destination / "result.json").write_text(json.dumps(evidence, indent=2) + "\n")
    shutil.copytree(root, destination / "stores", dirs_exist_ok=True)
    for store_root in root.iterdir():
        if not store_root.is_dir():
            continue
        try:
            with RunStore(store_root, read_only=True) as store:
                records = [
                    {
                        "attempt": attempt,
                        "sequence": seq,
                        "type": r.record_type,
                        "version": written_version(r),
                        "payload": dict(r.payload),
                    }
                    for attempt, _ in store.attempts()
                    for seq, r in store.iterate(attempt)
                ]
            (destination / f"{store_root.name}-records.json").write_text(
                json.dumps(records, indent=2) + "\n"
            )
            runs.export(
                store_root,
                destination / f"{store_root.name}.awere-run",
                allow_unencrypted=True,
            )
        except Exception as error:
            (destination / f"{store_root.name}-export-error.txt").write_text(str(error))


def run_property(
    case: Case, property_name: str, *, artifacts: Path | None = None
) -> dict[str, Any]:
    evidence: dict[str, Any] = {}
    with tempfile.TemporaryDirectory(prefix="run-property-") as directory:
        root = Path(directory)
        try:
            with schema_scope():
                operation = prefix if property_name.startswith("prefix") else replay
                evidence["digest"] = asyncio.run(
                    operation(case, root, property_name, evidence)
                )
        except Exception:
            evidence["error"] = traceback.format_exc()
            artifact_root = (
                Path(os.environ["AWERE_PROPERTY_ARTIFACTS"])
                if "AWERE_PROPERTY_ARTIFACTS" in os.environ
                else Path.home() / ".cache" / "awere-properties"
            )
            artifact_root.mkdir(parents=True, exist_ok=True)
            destination = artifacts or Path(
                tempfile.mkdtemp(prefix=f"{property_name}-", dir=artifact_root)
            )
            retain(root, destination, case, property_name, evidence)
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
            diagnostic = {
                key: evidence.get(key)
                for key in (
                    "test_node",
                    "fixture_version",
                    "stratum",
                    "selected_cuts",
                    "cuts",
                    "dispatch",
                    "metadata",
                )
            }
            diagnostic["comparisons"] = [
                {
                    key: value
                    for key, value in comparison.items()
                    if key not in ("expected", "actual")
                }
                for comparison in evidence.get("comparisons", [])
            ]
            print(json.dumps(diagnostic, indent=2), file=sys.stderr)
            print(
                f"{property_name}:\n{case.to_json()}\n{shlex.join(command)}",
                file=sys.stderr,
            )
            raise
        if artifacts is not None:
            retain(root, artifacts, case, property_name, evidence)
    return evidence
