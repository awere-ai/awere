"""Writes the export fixtures of annex S7A (`spec/vectors/exports/`).

Run `python -m tests.support.export_fixtures DIRECTORY` from the repository root to write
the fixtures again with the reference implementation: a run export, a checkpoint file,
an experiment export that carries both, the run export sealed under the key of the
annex, derived run exports with the source checkpoint, a fresh run without snapshots,
and the run exports of the turn-based example (`TURN_BASED`). `python -m tests.support.export_fixtures DIRECTORY
--turn-based` writes only the latter. Use an empty output directory. The generator
fixes release provenance, creation times and the sealed specimen's entropy, so the
annex examples come out the same byte for byte. The turn-based exports come from real
host processes, whose start records can change places between two writings: the
committed files are the examples.
"""

from __future__ import annotations

import asyncio
import json
import sys
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from awere.attempt.changes import Change
from awere.attempt.lockspec import scheduler_spec
from awere.base.experiment_layout import STORE
from awere.experiment.directory import Experiment
from awere.experiment.exchange import export_experiment
from awere.export import sealing
from awere.export.checkpoint_file import create_checkpoint_file
from awere.export.construction import create_run_export
from awere.export.experiment_export import ExportContent, write_experiment_export
from awere.export.protection import ExportProtection
from awere.export.verification import inspect_run_export
from awere.lock.lock import Lock
from awere.schedule.model import ScheduleSpec
from awere.values.keys import ExportKey, LocalKeyBindings
from tests.support.run_fakes import fake_lock
from tests.support.run_runs import pool_for, start_scenario
from tests.support.schema_packages import schema as schema_document
from tests.unit.test_sched_properties import FAMILIES

KEY = "5e" * 32
"""The master key of the sealed example (public: it protects nothing)."""
NAMES = {
    "run": "run-export-1.awere-run",
    "checkpoint": "checkpoint-file-1.awere-ckpt",
    "experiment": "experiment-export-annex-1.awere-exp",
    "experiment_load": "experiment-export-load-1.awere-exp",
    "sealed": "sealed-run-export-1.awere-run",
    "snapshotless": "run-export-snapshotless.awere-run",
    "end_only": "run-export-end-only.awere-run",
}
FIXTURE_VERSION = "0.9.0"
FIXTURE_TIME = 1_700_000_000_000_000_000
FIXTURE_FRAMEWORK = (
    "sha256:78af8db5f6cdbaf2017a2e4f16189d70b133515bd91172e87c0722d42f2c45c4"
)


@contextmanager
def _fixture_provenance() -> Iterator[None]:
    with ExitStack() as stack:
        stack.enter_context(patch("time.time_ns", return_value=FIXTURE_TIME))
        for module in (
            "attempt.controller",
            "attempt.store",
            "export.checkpoint_file",
            "export.construction",
            "export.experiment_export",
        ):
            stack.enter_context(patch(f"awere.{module}.__version__", FIXTURE_VERSION))
        for module in ("attempt.controller", "attempt.store"):
            stack.enter_context(
                patch(
                    f"awere.{module}.framework_digest", return_value=FIXTURE_FRAMEWORK
                )
            )
        yield


def export_key() -> ExportKey:
    return ExportKey("export-key", LocalKeyBindings({"export-key": lambda: KEY}))


def _annex_lock(spec: ScheduleSpec) -> Lock:
    """Keep the annex examples without a deterministic declaration."""
    lock = fake_lock(spec)
    return replace(
        lock,
        instances={
            name: replace(instance, deterministic=None)
            for name, instance in lock.instances.items()
        },
    )


@_fixture_provenance()
def write(directory: Path, scratch: Path) -> None:
    scenario = FAMILIES["graph"](2)
    lock = _annex_lock(scenario.spec)
    scenario = replace(scenario, spec=scheduler_spec(lock))
    names = {d.name for d in scenario.spec.instances}
    store = scratch / "store"

    async def main(root: Path, run_id: str) -> str:
        controller = await start_scenario(
            root, scenario, pool_for(scenario), run_id=run_id, snapshot=names, lock=lock
        )
        task = asyncio.create_task(controller.run())
        await asyncio.sleep(0)
        published = await controller.checkpoint()
        await task
        controller.store.close()
        return published.content_digest

    digest = asyncio.run(main(store, "R"))
    run = directory / NAMES["run"]
    checkpoint = directory / NAMES["checkpoint"]
    report = create_run_export(store, run)
    create_checkpoint_file(store, digest, checkpoint)
    # Scope the deterministic entropy to the specimen with a published key.
    seed = sha256(run.read_bytes()).digest()
    material = iter(
        sha256(purpose + seed).digest()
        for purpose in (b"awere annex salt\0", b"awere annex data key\0")
    )
    with patch.object(sealing, "os", SimpleNamespace(urandom=lambda _: next(material))):
        create_run_export(
            store,
            directory / NAMES["sealed"],
            protection=ExportProtection(key=export_key()),
        )
    inspect_run_export(run)
    write_derived(directory, scratch / "derive")
    _write_snapshotless(directory / NAMES["snapshotless"], scratch / "snapshotless")
    _write_end_only(directory / NAMES["end_only"], scratch / "end_only")
    schema = scratch / "1.0.json"
    schema.write_text(
        json.dumps(schema_document("example.document"), indent=2), encoding="utf-8"
    )
    note = scratch / "notes.txt"
    note.write_text("an attachment is carried as bytes\n", encoding="utf-8")
    write_experiment_export(
        directory / NAMES["experiment"],
        ExportContent(
            descriptor={"name": "example", "description": "the annex S7A example"},
            runs=[("R", run, report.content_root)],
            schemas=[("example.document/1.0.json", schema)],
            sources=[],
            attachments=[("notes.txt", note)],
        ),
    )
    annex_id = "20261218T000000-00000000"
    experiment = Experiment.create(scratch / "annex-study", name="example")
    asyncio.run(main(experiment.root / "runs" / annex_id / STORE, annex_id))
    export_experiment(experiment, directory / NAMES["experiment_load"], attach=[note])


def _write_snapshotless(path: Path, store: Path) -> None:
    from awere.attempt.preparation import list_checkpoints, start_run
    from awere.attempt.values import AttemptEngineering
    from tests.support.run_fakes import FakePool, fake_policy
    from tests.support.run_properties import Action, Case
    from tests.support.verifier_corpus import lock_of

    async def run() -> None:
        case = Case(nodes=1, edges=(), actions=(Action(1, 3),), horizon=4)
        spec = case.spec()
        controller = await start_run(
            store,
            "snapshotless",
            lock_of(spec),
            spec,
            fake_policy(spec),
            FakePool(case.make),
            engineering=AttemptEngineering(workers=1),
        )
        with controller.store:
            assert await controller.run() == "succeeded"
            (checkpoint,) = list_checkpoints(controller.store)
            assert checkpoint.published.checkpoint.components["n0"].capture == "none"

    asyncio.run(run())
    create_run_export(store, path)


def _write_end_only(path: Path, store: Path) -> None:
    """A planned run whose last call ends with no outputs at t_end > batch (S4 4.5.4)."""
    from awere.attempt.preparation import start_run
    from awere.attempt.values import AttemptEngineering
    from awere.schedule.model import ComponentDecl, End, ScheduleSpec, TimerSet
    from tests.support.run_fakes import FakePool, fake_policy
    from tests.support.schedule_harness import Reaction, Sdk, Step
    from tests.support.verifier_corpus import lock_of

    def end_later(
        state: object, _t: int, _timers: object, _inputs: object
    ) -> tuple[object, Reaction]:
        return state, Reaction(step=Step(at=2, end=End("done")))

    def make() -> dict[str, Sdk]:
        return {"n0": Sdk(end_later, initial=(TimerSet("start", 1),))}

    spec = ScheduleSpec(
        instances=(ComponentDecl("n0", run_ending=True),),
        connections=(),
        end_time=4,
    )

    async def run() -> None:
        controller = await start_run(
            store,
            "end-only",
            lock_of(spec),
            spec,
            fake_policy(spec, snapshot={"n0"}),
            FakePool(make),
            engineering=AttemptEngineering(workers=1),
        )
        with controller.store:
            assert await controller.run() == "succeeded"

    asyncio.run(run())
    create_run_export(store, path)


def derived_store(
    scratch: Path,
    *,
    run_id: str = "D",
    source: Path | None = None,
    checkpoint: str | None = None,
    changes: tuple[Change, ...] = (),
    declare_deterministic: bool = True,
) -> Path:
    """A derived store made with fake hosts, including its source document."""
    from awere.attempt.preparation import derive_run
    from tests.support.run_fakes import fake_planner, fake_policy

    scenario = FAMILIES["graph"](2)
    lock = None if declare_deterministic else _annex_lock(scenario.spec)
    scenario = replace(scenario, spec=scheduler_spec(lock or fake_lock(scenario.spec)))
    names = {d.name for d in scenario.spec.instances}

    async def build() -> Path:
        source_root = source or scratch / "source"
        name = checkpoint
        if source is None:
            controller = await start_scenario(
                source_root, scenario, pool_for(scenario), snapshot=names, lock=lock
            )
            task = asyncio.create_task(controller.run())
            await asyncio.sleep(0)
            published = await controller.checkpoint()
            await task
            controller.store.close()
            name = published.checkpoint.name
        assert name is not None
        target = scratch / run_id
        controller = await derive_run(
            source_root,
            name,
            target,
            run_id,
            fake_planner(
                scenario.spec,
                fake_policy(scenario.spec, snapshot=names),
                pool_for(scenario),
            ),
            changes=changes,
        )
        await controller.run()
        controller.store.close()
        return target

    return asyncio.run(build())


def write_derived(directory: Path, scratch: Path) -> None:
    """Write a derived example with its source checkpoint closure."""
    from awere.attempt.changes import Inject

    root = derived_store(
        scratch, changes=(Inject("c0", "in", 7),), declare_deterministic=False
    )
    create_run_export(root, directory / "derived-run-export-1.awere-run")


TURN_BASED = {
    "fresh": "run-export-turn-based-fresh.awere-run",
    "restored": "run-export-turn-based-restored.awere-run",
    "derived": "run-export-turn-based-derived.awere-run",
}
"""Run exports from planned runs of real hosts in debug mode: a fresh
run, the same run restored from its checkpoint (two attempts), and a run derived from
that checkpoint with a configuration change. Their scheduling specs are the
function of their locks (S7B 7B.8.1)."""


@_fixture_provenance()
def write_turn_based(directory: Path, scratch: Path) -> None:
    """Write the run exports of `TURN_BASED` from the turn-based SDK example (S7A, S7B)."""
    import shutil

    from awere.attempt.changes import SetConfig
    from awere.attempt.values import AttemptEngineering
    from awere.localrun.run import derive_local, restore_local, run_local
    from tests.support.sdk_examples import resolver as sdk_resolver
    from tests.support.sdk_examples import turn_based_spec

    fast = AttemptEngineering(backoff_base=0.0)
    resolver = sdk_resolver()
    source = scratch / "R"

    async def drive(start: Any) -> None:
        local = await start
        await asyncio.wait_for(local.drive(), 180)
        result = await local.finish()
        assert result.state == "succeeded", (result.failures, result.hold)

    async def main() -> None:
        result = await run_local(
            turn_based_spec(end="3", checkpoints=["1"]),
            resolver,
            source,
            run_id="R",
            seed=7,
            engineering=fast,
        )
        assert result.state == "succeeded", (result.failures, result.hold)
        create_run_export(source / STORE, directory / TURN_BASED["fresh"])
        restored = scratch / "R-restored"
        shutil.copytree(source, restored)
        await drive(restore_local(restored, "cp-1-1", resolver, engineering=fast))
        create_run_export(restored / STORE, directory / TURN_BASED["restored"])
        derived = scratch / "D"
        await drive(
            derive_local(
                source,
                "cp-1-1",
                derived,
                "D",
                resolver,
                changes=[SetConfig("agent", {"name": "bea"})],
                engineering=fast,
            )
        )
        create_run_export(derived / STORE, directory / TURN_BASED["derived"])

    asyncio.run(main())
    for name in TURN_BASED.values():
        inspect_run_export(directory / name)
    scratch_left = directory / ".awere-scratch"
    if scratch_left.is_dir() and not any(scratch_left.iterdir()):
        scratch_left.rmdir()  # the exporter's empty workspace


if __name__ == "__main__":
    import tempfile

    target = Path(sys.argv[1])
    target.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as scratch:
        if sys.argv[2:] == ["--turn-based"]:
            write_turn_based(target, Path(scratch))
        else:
            write(target, Path(scratch))
            write_turn_based(target, Path(scratch) / "turn-based")
