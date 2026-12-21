"""The run exports that the independent verifier is checked on.

The runtime writes them and the verifier reads them; neither imports the other. Each
corpus entry is `(name, export, sources)`: a run export and the run exports of its
lineage, for `awere-verify EXPORT --source SOURCE...`.

- The committed turn-based run exports (`spec/vectors/exports/run-export-turn-based-*`): a fresh
  run, the same run restored, and a run derived from a checkpoint (planned, real hosts).
- In-process runs of the scheduling families (`graph`, `requests`, `population` with
  dynamic removals) under a lock whose scheduling spec is the function of
  the lock (S7B 7B.8.1): full and digest recording, measured components where the
  family draws them, a failure-boundary checkpoint of a held run, and a derive
  from it.
- `l2_corpus`: the L2 continuation cohort (restore, empty derive, routes served from a
  recording), where the L2 cohort runs.
- `network_corpus`: live `real` routes at L2 to a server on loopback (no public
  network): a reply of known length, a reply streamed in segments, and a derive from
  the streamed run, so that live intents (`wall` `[start, null]`) are in the corpus.

`python -m tests.support.verifier_corpus DIRECTORY` writes the in-process corpus.
"""

from __future__ import annotations

import asyncio
import shutil
import sys
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

from awere.attempt.preparation import start_run
from awere.attempt.values import AttemptEngineering
from awere.export.construction import create_run_export
from awere.localrun.options import AttemptOptions
from awere.localrun.plan import scheduler_spec
from awere.lock.lock import Lock, LockedDuration
from awere.schedule.model import ScheduleSpec
from tests.support.run_fakes import FakePool, Fault, fake_policy
from tests.support.run_fixture import PagedPool
from tests.support.run_properties import faithful_lock
from tests.support.run_runs import durations_of, pool_for
from tests.unit.test_sched_properties import FAMILIES, Scenario

EXPORTS = Path(__file__).resolve().parents[2] / "spec" / "vectors" / "exports"
FRESH, RESTORED, DERIVED = (
    EXPORTS / f"run-export-turn-based-{name}.awere-run"
    for name in ("fresh", "restored", "derived")
)

type Entry = tuple[str, Path, tuple[Path, ...]]


def lock_of(spec: ScheduleSpec, *, recording: str = "full") -> Lock:
    """A lock whose scheduling spec is `spec` (S6B B.2, S7B 7B.8.1).

    The test fixtures' locks leave port kinds and the timing of groups to manifests,
    which a run export does not carry; this one records them.

    Raises:
        ValueError: the spec has no faithful lock (`faithful_lock`).
    """
    lock, _ = faithful_lock(spec, recording=recording)
    decls = {d.name: d for d in spec.instances}
    groups = {g.id: g for g in spec.dynamic_instances}
    planned = replace(
        lock,
        instances={
            name: replace(
                instance,
                port_kinds={p: k.value for p, k in decls[name].ports.items()},
                deterministic=True,
            )
            for name, instance in lock.instances.items()
        },
        dynamic_instances=tuple(
            replace(
                group,
                lookahead=_ticks(groups[group.id].instance.lookahead, lock.timebase),
                duration_source=groups[group.id].instance.duration.value,
                port_kinds={
                    p: k.value for p, k in groups[group.id].instance.ports.items()
                },
                deterministic=True,
            )
            for group in lock.dynamic_instances
        ),
    )
    if scheduler_spec(planned) != spec:
        raise ValueError("the lock does not give the scheduling spec")
    return Lock.from_document(planned.to_document())


async def _no_sleep(seconds: float) -> None:
    return None


def _ticks(ticks: int, timebase: int) -> LockedDuration:
    from fractions import Fraction

    return LockedDuration(Fraction(ticks, timebase), ticks)


async def _run(
    root: Path,
    scenario: Scenario,
    pool: FakePool,
    *,
    recording: str = "full",
    hold: Callable[[Any], Any] | None = None,
    checkpoint: bool = True,
) -> None:
    names = {d.name for d in scenario.spec.instances}
    controller = await start_run(
        root,
        "R",
        lock_of(scenario.spec, recording=recording),
        scenario.spec,
        fake_policy(scenario.spec, recording=recording, snapshot=names),
        pool,
        engineering=AttemptEngineering(workers=3, backoff_base=0.0),
        sleep=_no_sleep,
    )
    task = asyncio.create_task(controller.run())
    await asyncio.sleep(0)
    if hold is None:
        if checkpoint:
            await controller.checkpoint()
        await task
    else:
        await hold(controller)
        task.cancel()
    controller.store.close()


async def _run_case(root: Path, case: Any, recording: str) -> None:
    """A property case (`tests.support.run_properties.Case`) run in process."""
    spec = case.spec()
    pool = FakePool(
        case.make, {"members": lambda added: case.component(1)}, seed=case.executor_seed
    )
    controller = await start_run(
        root,
        "R",
        lock_of(spec, recording=recording),
        spec,
        fake_policy(
            spec,
            recording=recording,
            snapshot={d.name for d in spec.instances} | {"template-members"},
        ),
        pool,
        engineering=AttemptEngineering(workers=case.workers, backoff_base=0.0),
        sleep=_no_sleep,
    )
    task = asyncio.create_task(controller.run())
    await asyncio.sleep(0)
    await controller.checkpoint()
    assert await task == "succeeded"
    controller.store.close()


def _held(scenario: Scenario, pool: FakePool) -> Callable[[Any], Any]:
    owner = scenario.spec.instances[0].name

    async def hold(controller: Any) -> None:
        await controller.checkpoint()
        pool.faults.append(Fault(owner, "component_error", call=None, times=10))
        assert await controller.run_until_held() is not None
        published = await controller.checkpoint()
        assert published.checkpoint.kind == "failure_boundary"
        controller.stop()

    return hold


def faithful(
    family: str, used: set[tuple[str, int]], *, measured: bool = False
) -> tuple[int, Scenario]:
    """The first draw of `family` not in `used` that has a faithful lock, with a
    measured component when `measured`."""
    for seed in range(1000):
        if (family, seed) in used:
            continue
        scenario = FAMILIES[family](seed)
        if measured and not any(
            d.duration.value == "measured" for d in scenario.spec.instances
        ):
            continue
        try:
            lock_of(scenario.spec)
        except ValueError:
            continue
        used.add((family, seed))
        return seed, scenario
    raise AssertionError(f"no faithful draw of {family}")


def write(directory: Path, scratch: Path) -> list[Entry]:
    """Write the in-process corpus into `directory`; return it with the turn-based exports."""
    directory.mkdir(parents=True, exist_ok=True)
    entries: list[Entry] = [
        ("turn-based-fresh", FRESH, ()),
        ("turn-based-restored", RESTORED, ()),
        ("turn-based-derived", DERIVED, (FRESH,)),
    ]
    used: set[tuple[str, int]] = set()
    graphs = [faithful("graph", used, measured=True), faithful("graph", used)]
    for (seed, scenario), recording in zip(
        graphs * 2, ("full", "full", "digest", "digest")
    ):
        name = f"graph-{seed}-{recording}"
        if (directory / f"{name}.awere-run").exists():
            continue
        root = scratch / name
        asyncio.run(_run(root, scenario, pool_for(scenario), recording=recording))
        create_run_export(root, directory / f"{name}.awere-run")
        entries.append((name, directory / f"{name}.awere-run", ()))
    from tests.support.run_properties import Action, Case

    cases = {
        "request": Case(
            family="request", actions=(Action(1, 3), Action(4, 5)), horizon=8
        ),
        "group": Case(
            family="group",
            actions=(Action(1, 3), Action(4, 5)),
            horizon=10,
            group_count=2,
            group_size=2,
        ),
    }
    for family, case in cases.items():
        for recording in ("full", "digest"):
            name = f"{family}-{recording}"
            root = scratch / name
            asyncio.run(_run_case(root, case, recording))
            create_run_export(root, directory / f"{name}.awere-run")
            entries.append((name, directory / f"{name}.awere-run", ()))
    seed, scenario = faithful("graph", used)
    pool = PagedPool(scenario.make, scenario.groups, durations=durations_of(scenario))
    root = scratch / "held"
    asyncio.run(_run(root, scenario, pool, hold=_held(scenario, pool)))
    name = f"graph-{seed}-failure-boundary"
    create_run_export(root, directory / f"{name}.awere-run")
    entries.append((name, directory / f"{name}.awere-run", ()))
    entries += after_end_corpus(directory, scratch)
    source = scratch / f"graph-{graphs[1][0]}-full"
    derived = _derive(source, scratch / "D", graphs[1][1])
    create_run_export(derived, directory / "graph-derived.awere-run")
    entries.append(
        (
            "graph-derived",
            directory / "graph-derived.awere-run",
            (directory / f"graph-{graphs[1][0]}-full.awere-run",),
        )
    )
    return entries


AFTER_END = {
    "after-end-max-messages": [["c", [2, 1], 0], ["c", [3, 1], 0]],
    "after-end-monitor": [["c", [2, 1], 0], ["c", [3, 1], 0]],
    "after-end-restored": [["c", [2, 1], 0], ["c", [3, 1], 0]],
}
"""After-end test runs and the keys of outputs that settled before the end.
The verifier must refuse these keys when the end record claims they were still open.
"""


class _Late(FakePool):
    """A pool that answers the live calls of `s` only after `c` has made two, so that
    `c` commits its outputs past the coming end first."""

    async def _call(self, host: Any, request: Any, *, tag: str | None) -> Any:
        if host.launch.instance == "s" and tag is None:
            for _ in range(10_000):
                if self.live_calls.get("c", 0) >= 2:
                    break
                await asyncio.sleep(0)
            for _ in range(100):
                await asyncio.sleep(0)
        return await super()._call(host, request, tag=tag)


def _after_end_scenario(monitor: bool) -> Scenario:
    """`c` emits at 2 and 3 to no receiver; `s` emits at 1 to `m`, whose lookahead of 5
    lets those outputs settle below the frontier before the end at `s`'s output: the
    run-wide limit of one message (`max_messages` at (1, 1)), or `m`, a run-ending
    monitor that ends at the batch time of that input (`end` at (1, 2))."""
    from awere.schedule.model import (
        ComponentDecl,
        Connection,
        End,
        Output,
        ScheduleSpec,
        SeededShuffle,
        TimerSet,
    )
    from tests.support.schedule_harness import Reaction, Sdk

    def emit(state: object, t: int, timers: Any, inputs: Any) -> Any:
        return state, Reaction(outputs=(Output("out", f"x{t}"),))

    def watch(state: object, t: int, timers: Any, inputs: Any) -> Any:
        return state, Reaction(end=End("done", "seen") if monitor else None)

    spec = ScheduleSpec(
        instances=(
            ComponentDecl(name="c", lookahead=0),
            ComponentDecl(name="m", lookahead=5, run_ending=monitor),
            ComponentDecl(name="s", lookahead=0),
        ),
        connections=(Connection("s", "out", "m", "in"),),
        same_instant_order=SeededShuffle(0),
        end_time=10,
        checkpoints=(),
        injections=(),
        max_messages=None if monitor else 1,
        max_microsteps_per_instant=None,
    )

    def make() -> dict[str, Any]:
        return {
            "c": Sdk(emit, initial=[TimerSet("a", 2), TimerSet("b", 3)]),
            "m": Sdk(watch),
            "s": Sdk(emit, initial=[TimerSet("a", 1)]),
        }

    return Scenario(spec, make, {}, {})


def after_end_corpus(directory: Path, scratch: Path) -> list[Entry]:
    """The after-end runs (`AFTER_END`): an end at `max_messages` and at a
    positive-lookahead monitor, and the monitor's run held at `s`'s failure, stopped at
    a failure-boundary checkpoint that holds `c`'s outputs unsettled, and restored."""
    from awere.attempt.preparation import restore_run
    from tests.support.run_fakes import fake_planner

    entries: list[Entry] = []
    for name, monitor in (
        ("after-end-max-messages", False),
        ("after-end-monitor", True),
    ):
        scenario = _after_end_scenario(monitor)
        pool = _Late(scenario.make)
        asyncio.run(_run(scratch / name, scenario, pool, checkpoint=False))
        create_run_export(scratch / name, directory / f"{name}.awere-run")
        entries.append((name, directory / f"{name}.awere-run", ()))
    scenario, root = _after_end_scenario(True), scratch / "after-end-restored"
    pool = _Late(scenario.make, faults=[Fault("s", call=None, times=10)])
    published: list[str] = []

    async def hold(controller: Any) -> None:
        assert await controller.run_until_held() is not None
        checkpoint = (await controller.checkpoint()).checkpoint
        assert checkpoint.kind == "failure_boundary"
        published.append(checkpoint.name)
        controller.stop()

    asyncio.run(_run(root, scenario, pool, hold=hold))
    names = {d.name for d in scenario.spec.instances}

    async def restore() -> None:
        controller = await restore_run(
            root,
            published[0],
            fake_planner(
                scenario.spec,
                fake_policy(scenario.spec, snapshot=names),
                FakePool(scenario.make),
            ),
            sleep=_no_sleep,
        )
        assert await controller.run() == "succeeded"
        controller.store.close()

    asyncio.run(restore())
    create_run_export(root, directory / "after-end-restored.awere-run")
    entries.append(
        ("after-end-restored", directory / "after-end-restored.awere-run", ())
    )
    return entries


def _derive(source: Path, target: Path, scenario: Scenario) -> Path:
    """A run derived from `source`'s first checkpoint with an injection."""
    from awere.attempt.changes import Inject
    from awere.attempt.preparation import derive_run, list_checkpoints
    from awere.attempt.store import RunStore
    from tests.support.run_fakes import fake_planner

    with RunStore(source, read_only=True) as store:
        name = list_checkpoints(store)[0].published.checkpoint.name
    names = {d.name for d in scenario.spec.instances}
    first = scenario.spec.instances[0].name

    async def build() -> None:
        controller = await derive_run(
            source,
            name,
            target,
            "D",
            fake_planner(
                scenario.spec,
                fake_policy(scenario.spec, snapshot=names),
                pool_for(scenario),
            ),
            changes=(Inject(first, "in", 7),),
        )
        await controller.run()
        controller.store.close()

    asyncio.run(build())
    return target


def l2_corpus(directory: Path, image: tuple[Path, str]) -> list[Entry]:
    """The L2 continuation cohort's run exports (`run_continuation`): a source restored
    from its checkpoint, an empty derive with its source, and with the
    `sequential` stratum routes served from a recording."""
    from tests.support.run_continuation import run_continuation
    from tests.support.run_properties import Action, Case

    entries: list[Entry] = []
    cases = {
        "l2-request": Case(
            family="request", actions=(Action(1, 3), Action(6, 5)), horizon=10
        ),
        "l2-recorded": Case(
            network="sequential",
            nodes=1,
            edges=(),
            actions=(Action(1, 3), Action(3, 5)),
            horizon=6,
        ),
    }
    for name, case in cases.items():
        artifacts = directory / name
        run_continuation(case, artifacts=artifacts, image=image)
        _remove(artifacts / "work")  # the copied run directories; the exports stay
        exports = sorted(artifacts.glob("*.awere-run"))
        by_run = {path.stem: path for path in exports}
        for path in exports:
            sources = tuple(p for stem, p in by_run.items() if stem != path.stem)
            entries.append((f"{name}-{path.stem}", path, sources))
    return entries


STREAMER = Path(__file__).resolve().parent / "network_stream"
EVENTS = [f"data: {word}\n\n".encode() for word in ("one", "two", "three")]


def _answer(seen: dict[str, object]) -> tuple[int, list[tuple[str, str]], Any]:
    """`/events` streams its events in parts, a little apart, so that the mediator
    journals segments; anything else is echoed with a content length."""
    from tests.support.network_servers import echo

    if seen["path"] == "/events":
        return 200, [("content-type", "text/event-stream")], [(0.2, e) for e in EVENTS]
    return echo(seen)


def _live_spec(url: str) -> dict[str, Any]:
    """One streamer instance that calls `url` once, at 1 s, on a live route, with a
    checkpoint before the call."""
    import json

    return {
        "format": "awere.run-spec",
        "version": 1,
        "components": {"streamer": {"path": "packages/streamer"}},
        "instances": {
            "a": {
                "component": "streamer",
                "config": {"name": json.dumps([["stream", url]])},
                "launch": {"launcher": "local"},
                "network": ["plain.test"],
            }
        },
        "network": {
            "routes": {
                "plain.test": {
                    "target": "real",
                    "scheme": "http",
                    "duration_source": {"kind": "declared", "duration": "1"},
                    "timeout": "30",
                    "limits": {"requests": "none", "bytes": "none"},
                    "side_effects": False,
                }
            }
        },
        "options": {
            "isolation": "L2",
            "end": {"logical_end": "2"},
            "checkpoints": ["1/2"],
        },
    }


def network_corpus(directory: Path, image: tuple[Path, str]) -> list[Entry]:
    """Run exports with live network exchanges at L2 on the test backend:
    `net-length` (a reply with a content length), `net-stream` (a streamed reply: an
    intent, segments and the settlement) and `net-derived`, derived from `net-stream`'s
    checkpoint before the call with the destination stopped, so that its call is served
    from the source's record (S7 7.12.3), with `net-stream` as its source."""
    import json
    import os
    from unittest.mock import patch

    from awere import runs
    from awere.attempt.netrecovery import NetworkChoice
    from awere.localrun.network import NetworkTesting
    from awere.localrun.run import derive_local, run_local
    from awere.sandbox import planning
    from tests.support.network_servers import Destination
    from tests.support.packing import pack_sdk
    from tests.support.run_runs import run
    from tests.support.sandbox_image import sandbox_backend
    from tests.support.sdk_examples import local_resolver

    work = directory / "network-work"
    source = work / "source"
    shutil.copytree(STREAMER, source, ignore=shutil.ignore_patterns("__pycache__"))
    text = (source / "streamer.py").read_text()
    line = 'IMAGE = "sha256:" + "0" * 64'
    assert text.count(line) == 1
    (source / "streamer.py").write_text(text.replace(line, f'IMAGE = "{image[1]}"'))
    packed = pack_sdk(source, work / "packages" / "streamer")
    manifest = json.loads((packed / "manifest.json").read_text())
    manifest["network"] = [{"name": "plain.test", "optional": True}]
    (packed / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    resolver = local_resolver(work)
    server = Destination(_answer)
    pins = NetworkTesting({"plain.test": ("127.0.0.1", server.port)})
    entries: list[Entry] = []
    with (
        patch.dict(os.environ, {"AWERE_IMAGE_STORE": str(image[0])}),
        patch.object(planning, "BACKENDS", (sandbox_backend,)),
    ):
        try:
            for name, url in (
                ("net-length", "http://plain.test/hello"),
                ("net-stream", "http://plain.test/events"),
            ):
                root = work / name
                result = run(
                    run_local(
                        _live_spec(url),
                        resolver,
                        root,
                        seed=1,
                        options=AttemptOptions(network_testing=pins),
                    )
                )
                assert result.state == "succeeded", (result.failures, result.hold)
                export = directory / f"{name}.awere-run"
                runs.export(root, export, allow_unencrypted=True)
                entries.append((name, export, ()))
        finally:
            server.close()

        async def derive() -> Any:
            local = await derive_local(
                work / "net-stream",
                "cp-1-1",
                work / "net-derived",
                "net-derived",
                resolver,
                options=AttemptOptions(
                    network_testing=pins,
                    network_choice=NetworkChoice(
                        {"plain.test": "recorded"}, acknowledge_effects=True
                    ),
                ),
            )
            await local.drive()
            return await local.finish()

        derived = run(derive())
        assert derived.state == "succeeded", (derived.failures, derived.hold)
        export = directory / "net-derived.awere-run"
        runs.export(work / "net-derived", export, allow_unencrypted=True)
        entries.append(("net-derived", export, (directory / "net-stream.awere-run",)))
    _remove(work)
    return entries


def _remove(tree: Path) -> None:
    """Remove a copied run directory, whose sealed data parts are read-only."""
    if not tree.exists():
        return
    for path in [tree, *tree.rglob("*")]:
        if path.is_dir() and not path.is_symlink():
            path.chmod(0o700)
    shutil.rmtree(tree)


if __name__ == "__main__":
    import tempfile

    target = Path(sys.argv[1])
    with tempfile.TemporaryDirectory() as scratch:
        for name, path, _ in write(target, Path(scratch)):
            print(name, path)
    shutil.rmtree(target / ".awere-scratch", ignore_errors=True)
