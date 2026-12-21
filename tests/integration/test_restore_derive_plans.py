"""Restore and derive run exactly the lock they record (S10 10.8, S6 6.6).

A change set is applied to the base lock (the latest attempt's for a restore,
the checkpoint's for a derive) and planned again; the hosts, the policy and the
scheduling view are made from that lock, so what an attempt records is what ran.
"""

from __future__ import annotations

import asyncio
import json
import shutil
from collections.abc import Coroutine
from fractions import Fraction
from pathlib import Path
from typing import Any, cast

import pytest

from awere import runs as runs
from awere.attempt.changes import Inject, Rebind, SetConfig, Settings
from awere.attempt.store import DEBUG_MODE_TAG, RunStore
from awere.attempt.values import AttemptEngineering
from awere.base.canonical import parse_json_bytes
from awere.base.experiment_layout import STORE
from awere.base.lock.manifest import manifest_digest
from awere.base.refusal import RefusalClass, Refused
from awere.localrun.component_pool import PackageResolver
from awere.localrun.plan import lock_manifests
from awere.localrun.run import (
    LocalRun,
    RunResult,
    derive_local,
    restore_local,
    run_local,
)
from awere.lock.lock import Lock
from examples.__main__ import packed_example
from tests.support.packing import bundle_files, change_bundle
from tests.support.releases import pool_from_releases
from tests.support.sdk_examples import ROOT, turn_based_spec
from tests.support.sdk_examples import resolver as sdk_resolver

pytestmark = pytest.mark.integration

FAST = AttemptEngineering(backoff_base=0.0)
TIMEOUT = 180
AGENT = ROOT / "turn_agent"


def drive(start: Coroutine[Any, Any, LocalRun]) -> RunResult:
    async def main() -> RunResult:
        local = await start
        await asyncio.wait_for(local.drive(), TIMEOUT)
        return await local.finish()

    return asyncio.run(main())


def package(packages: Path, name: str, manifest: dict[str, Any], code: str) -> Path:
    """A version of the test agent with another manifest or code."""
    directory = packages / name
    shutil.copytree(AGENT, directory, ignore=shutil.ignore_patterns("__pycache__"))
    document = json.loads((AGENT / "manifest.json").read_text("utf-8"))
    changed = {k: v for k, v in {**document, **manifest}.items() if v is not None}
    (directory / "manifest.json").write_text(json.dumps(changed), encoding="utf-8")
    source = bundle_files(AGENT)["turn_agent.py"][1].decode("utf-8")
    declarations = ""
    for field in ("lookahead", "deterministic", "retry"):
        if field in manifest:
            declarations += f"\nAgent.{field} = {manifest[field]!r}\n"
    change_bundle(directory, {"turn_agent.py": source + code + declarations})
    return directory


V2 = """
_observe = Agent.observe


def _versioned(self, ctx, item):
    ctx.evidence({"v": 2})
    _observe(self, ctx, item)


Agent.observe = _versioned  # the handler of `observation`, called by its name
"""


def rebind(resolver: PackageResolver, lock: Lock, directory: Path) -> Rebind:
    lock_manifests(lock, resolver)
    resolved = resolver.add(directory)
    digest = manifest_digest(
        parse_json_bytes((directory / "manifest.json").read_bytes())
    )
    return Rebind(
        "agent",
        resolved.package_digest,
        digest,
        resolver.manifest(digest),
        resolver.manifest(lock.instances["agent"].component.manifest),
    )


@pytest.fixture
def source(tmp_path: Path) -> tuple[Path, RunResult, PackageResolver]:
    resolver = sdk_resolver()
    (tmp_path / "packages").mkdir()
    spec = turn_based_spec(end="3", checkpoints=["1"])
    result = asyncio.run(
        asyncio.wait_for(
            run_local(spec, resolver, tmp_path / "run", seed=7, engineering=FAST),
            TIMEOUT,
        )
    )
    assert result.state == "succeeded"
    return tmp_path / "run", result, resolver


def latest_lock(root: Path) -> Lock:
    with RunStore(root / STORE, read_only=True) as store:
        _, attempt = store.attempts()[-1]
        return Lock.from_document(store.get_json(_cited_object(attempt["lock"])))


def _cited_object(document: object) -> Any:
    from awere.attempt.store import cited_object_from

    return cited_object_from(document)


def test_a_derive_runs_the_lock_of_its_checkpoint_not_the_latest_one(
    source: tuple[Path, RunResult, PackageResolver], tmp_path: Path
) -> None:
    """After a patched restore, a derive from an earlier checkpoint
    runs (and records) the checkpoint's version; each run reports the lock it
    wrote."""
    root, first, resolver = source
    v2 = package(tmp_path / "packages", "agent-v2", {}, V2)
    patch = rebind(resolver, first.lock, v2)
    restored = drive(
        restore_local(root, "cp-1-1", resolver, changes=[patch], engineering=FAST)
    )
    assert restored.state == "succeeded"
    assert any(
        e.record == {"v": 2} for e in restored.evidence if e.attempt.endswith("2")
    )

    arm = drive(
        derive_local(
            root, "cp-1-1", tmp_path / "arm", "arm", resolver, engineering=FAST
        )
    )
    assert arm.state == "succeeded"
    # The code that ran is the version the derived lock names: no v2 evidence.
    assert arm.evidence and not any(e.record == {"v": 2} for e in arm.evidence)
    assert latest_lock(tmp_path / "arm").digest == first.lock.digest
    assert runs.inspect(tmp_path / "arm").tags == (DEBUG_MODE_TAG, "derived")
    # Each run reports the lock it wrote.
    assert arm.lock == latest_lock(tmp_path / "arm")
    assert restored.lock == latest_lock(root)
    assert (
        restored.lock.instances["agent"].component.package_digest
        == patch.package_digest
    )


def test_a_restore_settings_change_is_the_lock_it_reports(
    source: tuple[Path, RunResult, PackageResolver],
) -> None:
    """`RunResult.lock` is the lock the attempt wrote, not the old one."""
    root, first, resolver = source
    restored = drive(
        restore_local(
            root,
            "cp-1-1",
            resolver,
            changes=[Settings(failure_preset="strict")],
            engineering=FAST,
        )
    )
    assert restored.lock.failure_preset == "strict"
    assert restored.lock == latest_lock(root) and restored.lock != first.lock


def test_a_derive_change_set_is_planned_again(
    source: tuple[Path, RunResult, PackageResolver], tmp_path: Path
) -> None:
    """A rebind takes the new manifest's declarations into the lock, a new
    configuration is validated with its defaults made explicit, and a change
    that does not plan is refused."""
    root, first, resolver = source
    other = package(
        tmp_path / "packages",
        "agent-world",
        {"lookahead": "1/8", "retry": None},
        "",
    )
    second = first.lock.timebase

    arm = drive(
        derive_local(
            root,
            "cp-1-1",
            tmp_path / "rebound",
            "rebound",
            resolver,
            changes=[rebind(resolver, first.lock, other)],
            engineering=FAST,
        )
    )
    assert arm.state == "succeeded" and arm.hold is None
    agent = arm.lock.instances["agent"]
    assert agent.lookahead.ticks == second // 8
    assert agent.retry == "single_step"  # the new manifest's default
    with RunStore(tmp_path / "rebound" / STORE, read_only=True) as store:
        ((_, attempt),) = store.attempts()
        spec = cast(dict[str, Any], attempt["spec"])
    (decl,) = [c for c in spec["instances"] if c["name"] == "agent"]
    assert decl["lookahead"] == second // 8

    defaults = drive(
        derive_local(
            root,
            "cp-1-1",
            tmp_path / "defaults",
            "defaults",
            resolver,
            changes=[SetConfig("agent", {})],
            engineering=FAST,
        )
    )
    assert defaults.lock.instances["agent"].config == {"name": "agent"}
    # An action the agent planned before the cut keeps its old name; every later
    # one carries the new configuration.
    named = [
        cast(dict[str, Any], o.value)["agent"]
        for o in defaults.trajectory.outputs
        if o.sender == "agent"
    ]
    assert named[-1] == "agent" and set(named) <= {"ada", "agent"}

    with pytest.raises(Refused) as invalid:
        drive(
            derive_local(
                root,
                "cp-1-1",
                tmp_path / "invalid",
                "invalid",
                resolver,
                changes=[SetConfig("agent", {"nonsense": 5})],
                engineering=FAST,
            )
        )
    assert invalid.value.refusal.code == "config_invalid"
    assert invalid.value.refusal.refusal_class is RefusalClass.VALIDITY
    assert not (tmp_path / "invalid" / STORE).exists()


def test_derive_counts_injections_in_the_starting_checkpoint_as_port_use(
    tmp_path: Path,
) -> None:
    resolver = sdk_resolver()
    spec = turn_based_spec(end="3", checkpoints=["1"])
    spec["connections"] = []
    root = tmp_path / "run"
    base = asyncio.run(run_local(spec, resolver, root, seed=7, engineering=FAST))

    def unused(result: RunResult) -> set[str]:
        return {n.subjects[0] for n in result.notices if n.code == "port_unconnected"}

    assert {"agent.observation", "agent.action"} <= unused(base)
    arm = drive(
        derive_local(
            root,
            "cp-1-1",
            tmp_path / "arm",
            "arm",
            resolver,
            changes=[
                Inject("agent", "observation", {"turn": 0, "action": 0}, Fraction(2))
            ],
            engineering=FAST,
        )
    )
    assert arm.state == "succeeded"
    assert unused(arm) == unused(base) - {"agent.observation"}
    assert arm.lock.injections == base.lock.injections == ()

    continued = drive(
        derive_local(tmp_path / "arm", "start", tmp_path / "next", "next", resolver)
    )
    assert continued.state == "succeeded"
    assert unused(continued) == unused(arm)


def test_the_documented_derive_reaches_the_example_agent(tmp_path: Path) -> None:
    """The turn-based example derives with the change set of
    docs/guide/runs/restore-derive-rerun.md, and the new configuration applies."""
    example = packed_example("turn-based")
    spec = json.loads((example / "run-spec.json").read_text("utf-8"))
    spec["options"]["checkpoints"] = ["1"]
    pool = tmp_path / "components"
    pool_from_releases(tmp_path / "schemas", [example / "build"])
    first = runs.run(runs.read_spec(spec), tmp_path / "run", pool=pool, base=example)
    assert first.state == "succeeded"

    async def derived() -> runs.RunResult:
        live = await runs.derive(
            tmp_path / "run",
            tmp_path / "bob",
            checkpoint="cp-1-1",
            pool=pool,
            changes=[SetConfig("agent", {"agent_id": "bob"})],
        )
        await asyncio.wait_for(live.drive(), TIMEOUT)
        return await live.finish()

    result = asyncio.run(derived())
    assert result.state == "succeeded"
    actions = [
        o["value"]["agent"]
        for o in json.loads(result.trajectory_json())["outputs"]
        if o["port"] == "action"
    ]
    # An action planned before the cut keeps the old name; the later ones are bob's.
    assert actions[-1] == "bob" and actions.count("bob") >= 2


def test_a_set_merges_into_the_source_lock_and_a_misspelt_member_points_into_it(
    tmp_path: Path,
) -> None:
    """`set_config` with `set` records the merged whole configuration; the schema
    check of the merged configuration points into `set`."""
    example = packed_example("turn-based")
    spec = json.loads((example / "run-spec.json").read_text("utf-8"))
    spec["options"]["checkpoints"] = ["1"]
    pool = tmp_path / "components"
    pool_from_releases(tmp_path / "schemas", [example / "build"])
    first = runs.run(runs.read_spec(spec), tmp_path / "run", pool=pool, base=example)
    locked = first.lock.instances["agent"].config
    assert isinstance(locked, dict)

    async def derived(name: str, changes: list[runs.Change]) -> runs.RunResult:
        live = await runs.derive(
            tmp_path / "run",
            tmp_path / name,
            checkpoint="cp-1-1",
            pool=pool,
            changes=changes,
        )
        await asyncio.wait_for(live.drive(), TIMEOUT)
        return await live.finish()

    result = asyncio.run(
        derived("bob", [runs.MergeConfig("agent", {"agent_id": "bob"})])
    )
    whole = {**locked, "agent_id": "bob"}
    assert result.lock.instances["agent"].config == whole
    with runs.open_run(tmp_path / "bob") as history:
        assert history.origin is not None
        assert list(history.origin.change_set) == [
            {"kind": "set_config", "instance": "agent", "config": whole}
        ]
    with pytest.raises(Refused) as misspelt:
        asyncio.run(
            derived(
                "typo",
                [
                    SetConfig("agent", locked),
                    runs.MergeConfig("agent", {"agent_idd": "bob"}),
                ],
            )
        )
    refusal = misspelt.value.refusal
    assert (refusal.code, refusal.pointer) == (
        "config_invalid",
        "/changes/1/set/agent_idd",
    )
    assert not (tmp_path / "typo").exists()


def test_bound_data_survives_restore_and_derive_and_missing_path_refuses_restore(
    tmp_path: Path,
) -> None:
    from tests.support.bound_data import prepare

    document, resolver, host = prepare(tmp_path, source_kind="path")
    root = tmp_path / "run"
    first = asyncio.run(run_local(document, resolver, root, seed=1))
    assert first.state == "succeeded", first.failures
    restored = drive(restore_local(root, "cp-1-1", resolver, engineering=FAST))
    derived = drive(
        derive_local(
            root, "cp-1-1", tmp_path / "arm", "arm", resolver, engineering=FAST
        )
    )
    assert restored.state == derived.state == "succeeded"
    assert restored.lock == derived.lock == first.lock
    assert restored.lock.to_document()["version"] == 1
    (host / "experimenter-notes").write_text("keep me")
    drive(restore_local(root, "cp-1-1", resolver, engineering=FAST))
    assert (host / "experimenter-notes").read_text() == "keep me"
    shutil.rmtree(host)
    with pytest.raises(Refused) as error:
        drive(restore_local(root, "cp-1-1", resolver, engineering=FAST))
    assert error.value.refusals[0].code == "data_unavailable"


def test_derive_rebind_to_component_without_bound_entry_is_refused(
    tmp_path: Path,
) -> None:
    from tests.support.bound_data import prepare
    from tests.support.packing import pack_sdk

    document, resolver, _ = prepare(tmp_path, source_kind="path")
    root = tmp_path / "run"
    first = asyncio.run(run_local(document, resolver, root, seed=1))
    assert first.state == "succeeded", first.failures
    source = tmp_path / "source"
    code = (source / "reader.py").read_text()
    (source / "reader.py").write_text(
        "\n".join(line for line in code.splitlines() if "corpus = sdk.Data" not in line)
    )
    replacement = pack_sdk(source, tmp_path / "packages" / "replacement")
    resolved = resolver.add(replacement)
    new_manifest = parse_json_bytes((replacement / "manifest.json").read_bytes())
    patch = Rebind(
        "reader",
        resolved.package_digest,
        manifest_digest(new_manifest),
        resolver.manifest(manifest_digest(new_manifest)),
        resolver.manifest(first.lock.instances["reader"].component.manifest),
    )
    with pytest.raises(Refused) as error:
        drive(
            derive_local(
                root,
                "cp-1-1",
                tmp_path / "arm",
                "arm",
                resolver,
                changes=[patch],
                engineering=FAST,
            )
        )
    assert "data_binding_undeclared" in [item.code for item in error.value.refusals]
