"""Real planner and launcher for the fixed continuation workload."""

from __future__ import annotations

import asyncio
import json
import shutil
from dataclasses import asdict
from functools import cache
from pathlib import Path
from time import perf_counter
from typing import Any, cast

from awere import runs
from awere.attempt.checkpoints import read_state
from awere.attempt.history import attempt_spec, checkpoint_of
from awere.attempt.netrecovery import cited_object_from_ref
from awere.attempt.preparation import list_checkpoints
from awere.attempt.records import ATTEMPT_STARTED, CATCH_UP, NETWORK
from awere.attempt.store import RunStore, cited_object_from
from awere.attempt.values import AttemptEngineering
from awere.base.experiment_layout import STORE
from awere.base.launch.containment import DEBUG_MODE_TAG
from awere.localrun.component_pool import PackageResolver
from awere.localrun.plan import lock_manifests, scheduler_spec
from awere.localrun.run import derive_local, restore_local, start_local, store_lock
from awere.lock.lock import Lock
from awere.lock.planning import lock_spec, plan
from tests.support.packing import derived_manifest, packed
from tests.support.property_component.property_script import Config, Value
from tests.support.run_properties import Case
from tests.support.schema_packages import pool_of

SOURCE = Path(__file__).with_name("property_component")


@cache
def routed_manifest() -> dict:
    return derived_manifest(SOURCE, "routed.routed_script:Routed")


def prepare(root: Path, image: str, *, routed: bool = False) -> PackageResolver:
    """Packing is cached once per worker; only the image pin is copied per case."""
    target = root / "packages" / "script"
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(packed(SOURCE), target)
    manifest = target / "manifest.json"
    document = json.loads(manifest.read_text())
    document["image"] = {"digest": image}
    manifest.write_text(json.dumps(document))
    if routed:
        routed_target = root / "packages" / "routed"
        shutil.copytree(target, routed_target)
        routed_document = dict(routed_manifest())
        routed_document["image"] = {"digest": image}
        (routed_target / "manifest.json").write_text(json.dumps(routed_document))
    # The package contains code; the resolver receives the separate schema pool.
    from awere_sdk._schemas import root_of

    schemas = []
    for cls in (Config, Value):
        handle = root_of(cls)
        assert handle is not None
        schemas.append(handle.document())
    pool = pool_of(root / "schemas", schemas)
    return PackageResolver(None, root, pool)


def document(case: Case, *, checkpoints: bool) -> dict[str, Any]:
    if case.lookahead or case.sample is not None or case.priority:
        raise ValueError("L2 workload supports continuous zero-lookahead shuffle cases")
    instances = {
        f"n{i}": {
            "component": "script",
            "config": {
                "actions": [asdict(a) for a in case.actions] if i == 0 else [],
                "seed": case.behaviour_seed,
                "groups": [
                    "members" if index == 0 else f"members{index}"
                    for index in range(case.group_count)
                ],
                "group_size": case.group_size,
                "mode": {"graph": "message", "request": "request", "group": "group"}[
                    case.family
                ]
                if i == 0
                else "message",
            },
            "launch": {"launcher": "local"},
        }
        for i in range(case.nodes)
    }
    connections = [
        {"from": f"n{a}.outgoing", "to": f"n{b}.incoming"} for a, b in case.edges
    ]
    if case.family == "request":
        connections += [
            {"from": "n0.ask", "to": "n1.question"},
            {"from": "n1.reply", "to": "n0.answer"},
        ]
    groups = []
    if case.family == "group":
        groups = [
            {
                "id": "members" if index == 0 else f"members{index}",
                "component": "script",
                "max_instances": max(2, case.group_size),
                "managers": ["n0"],
                "connections": [
                    {"from": "n0.outgoing", "to": "instance.incoming"},
                    {"from": "instance.outgoing", "to": "n1.incoming"},
                ],
                "launch": {"launcher": "local"},
            }
            for index in range(case.group_count)
        ]
    return {
        "format": "awere.run-spec",
        "version": 1,
        "components": {"script": {"path": "packages/script"}},
        "instances": instances,
        "connections": connections,
        "dynamic_instances": groups,
        "options": {
            "isolation": "L2",
            "timebase": 1,
            "seed": case.shuffle_seed,
            "end": {
                "logical_end": str(case.horizon),
                "max_messages": {"total": 128, "per_instance": 32},
                "max_microsteps_per_instant": 32,
            },
            "checkpoints": [str(c) for c in (case.checkpoint, *case.extra_checkpoints)]
            if checkpoints
            else [],
        },
    }


def check_hypotheses(root: Path, resolver: PackageResolver) -> dict[str, object]:
    """Inspect every attempt, including superseded attempts, for this closed fixture.

    Completeness and determinism additionally require the Script author's state
    contract; assertions alone cannot prove arbitrary component implementations.
    Routes, where present, must target full recordings with deny misses.
    Declared author state and real-engine snapshot tests establish the fixture
    contract; these record checks cannot prove behavioral completeness.
    """
    checked = []
    with RunStore(root / STORE, read_only=True) as store:
        run = store.run()[1]
        tags = cast(list[str], run["tags"])
        assert DEBUG_MODE_TAG not in tags
        assert "insecure_plaintext" not in tags
        assert "code changed during a run" not in tags
        assert not any(
            n.get("code") == "bundle_modified"
            for n in cast(list[dict[str, Any]], run.get("notices", []))
        )
        for attempt_id, attempt in store.attempts():
            lock = Lock.from_document(
                store.get_json(cited_object_from(attempt["lock"]))
            )
            manifests = lock_manifests(lock, resolver)
            assert scheduler_spec(lock, manifests) == attempt_spec(attempt)
            replanned = plan(lock_spec(lock), resolver)
            assert replanned.lock is not None, replanned.refusals
            assert scheduler_spec(
                replanned.lock, lock_manifests(replanned.lock, resolver)
            ) == attempt_spec(attempt)
            for _, record in store.iterate(attempt_id):
                if record.record_type == CATCH_UP:
                    assert record.payload["phase"] != "diverged"
                if record.record_type == ATTEMPT_STARTED:
                    assert record.payload["lock_digest"] == lock.digest
                    containment = cast(dict[str, Any], record.payload["containment"])
                    assert all(
                        value["level"] == "L2"
                        for value in containment["instances"].values()
                    )
            assert lock.clock == "logical"
            routes = cast(dict[str, Any], lock.network.get("routes", {}))
            for route in routes.values():
                assert (
                    isinstance(route["target"], dict) and "recording" in route["target"]
                )
                assert route["duration_source"]["kind"] == "declared"
                assert not route.get("credentials")
                assert not route.get("substitutions")
            assert not lock.network.get("packages")
            sources = cast(dict[str, Any], attempt.get("route_sources", {}))
            assert set(sources) == set(routes)
            assert all(s == {"mode": "recorded"} for s in sources.values())
            for instance in [*lock.instances.values(), *lock.dynamic_instances]:
                assert instance.isolation == "L2"
                assert set(instance.network) <= set(routes)
                assert not instance.data_bindings and not instance.credentials
                manifest = manifests[instance.component.manifest]
                config = getattr(instance, "config", {})
                assert config.get("snapshot_mode", "complete") == "complete"
                assert manifest.deterministic
                assert manifest.duration_kind == "declared"
                assert manifest.snapshot
                assert not manifest.data and not manifest.snapshot_directories
            assert all(i.duration_source == "declared" for i in lock.instances.values())
            untagged: dict[object, list[tuple[int, int]]] = {}
            for _, record in store.iterate(attempt_id, only={NETWORK}):
                payload = record.payload
                if payload["phase"] != "settled":
                    continue
                assert payload["source_mode"] == "recorded"
                assert payload["outcome"] == "ok" and payload["code"] is None
                assert payload["visibility"] == "full"
                assert (
                    payload["execution"] is not None
                    or payload.get("source_execution") is not None
                )
                assert payload["address"] is None
                if not payload.get("task"):
                    begin, end = cast(list[int], payload["wall"])
                    assert end >= begin
                    untagged.setdefault(payload["execution"], []).append((begin, end))
                else:
                    task = cast(dict[str, Any], payload["task"])
                    assert task["sent"] > 0
                    assert task["taken"] is None or task["taken"] > task["sent"]
                if payload["response"] is not None:
                    ref = cast(dict[str, Any], payload["response"])["body"]
                    if ref is not None:
                        assert store.storage.objects.get(cited_object_from_ref(ref))
            for intervals in untagged.values():
                ordered = sorted(intervals)
                assert all(a[1] <= b[0] for a, b in zip(ordered, ordered[1:]))
            effects = cast(dict[str, Any], attempt.get("effects", {}))
            assert not effects.get("restore_duplicates_overlapped")
            checked.append(attempt_id)
        cuts = [listed.published.checkpoint for listed in list_checkpoints(store)]
        for _, attempt in store.attempts():
            start = cast(dict[str, Any], attempt["start"])
            if start["kind"] != "fresh":
                cuts.append(checkpoint_of(store, start["checkpoint"]))
        for checkpoint in cuts:
            state = read_state(store, checkpoint)
            live = set(cast(dict[str, Any], state["components"]))
            assert live <= checkpoint.components.keys()
            for name in live:
                capture = checkpoint.components[name]
                assert capture.capture == "author" and capture.snapshot is not None
        assert cuts or all(
            cast(dict[str, Any], a[1]["start"])["kind"] == "fresh"
            for a in store.attempts()
        )
    return {
        "attempts": checked,
        "hypotheses": [
            "logical_time",
            "deterministic_components",
            "complete_snapshots",
            "recorded_inputs",
            "route_limits_not_reached",
            "ordered_replies",
            "no_side_doors",
            "lock_as_planned",
        ],
    }


async def representative(
    root: Path, resolver: PackageResolver, case: Case
) -> dict[str, object]:
    """Time U/P/R/E and all digest reads, not merely one host startup."""
    started = perf_counter()

    async def complete(live):
        try:
            await asyncio.wait_for(live.drive(), 120)
            result = await live.finish()
            assert result.state == "succeeded", result.failures
        finally:
            if live.controller.store.claimed:
                await live.finish()

    uncut, parent, restored, child = (root / name for name in ("U", "P", "R", "E"))
    await complete(
        await start_local(
            document(case, checkpoints=False),
            resolver,
            uncut,
            run_id="U",
            engineering=AttemptEngineering(workers=case.workers),
        )
    )
    await complete(
        await start_local(
            document(case, checkpoints=True),
            resolver,
            parent,
            run_id="P",
            engineering=AttemptEngineering(workers=case.workers),
        )
    )
    with RunStore(parent / STORE, read_only=True) as store:
        selected = list_checkpoints(store)[0].published
        cut = selected.checkpoint.name
    shutil.copytree(parent, restored)
    await complete(
        await restore_local(
            restored, cut, resolver, engineering=AttemptEngineering(workers=1)
        )
    )
    await complete(
        await derive_local(
            parent,
            cut,
            child,
            "E",
            resolver,
            changes=[],
            engineering=AttemptEngineering(workers=1),
        )
    )
    source_lock = store_lock(parent)
    for path in (parent, restored, child):
        with RunStore(path / STORE, read_only=True) as store:
            for _, attempt in store.attempts():
                assert (
                    Lock.from_document(
                        store.get_json(cited_object_from(attempt["lock"]))
                    ).digest
                    == source_lock.digest
                )
    with RunStore(child / STORE, read_only=True) as store:
        origin = cast(dict[str, Any], store.run()[1]["origin"])
        assert origin["source_lock_digest"] == source_lock.digest
        assert origin["change_set"] == []

    checks = {
        name: check_hypotheses(path, resolver)
        for name, path in (("U", uncut), ("P", parent), ("R", restored), ("E", child))
    }
    digests = {}
    for name, path in (("U", uncut), ("P", parent), ("R", restored), ("E", child)):
        with runs.open_run(path) as history:

            def locate(run_id: str, checkpoint: str):
                return [parent]

            digest = history.trajectory_digest(lineage=name == "E", locate=locate)
            held = (
                history.lineage_trajectory(locate=locate)
                if name == "E"
                else history.trajectory()
            )
            assert digest == held.digest()
            digests[name] = digest
    assert len(set(digests.values())) == 1, digests
    return {
        "seconds": perf_counter() - started,
        "executions": 4,
        "digest_reads": 8,
        "digests": digests,
        "checks": checks,
        "checkpoint_digest": selected.content_digest,
        "cut": dict(selected.checkpoint.journal),
        "case": json.loads(case.to_json()),
    }
