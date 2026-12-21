"""Small structural programs shared by property tests and the JSON reproducer.

This is test infrastructure, not a public hypothesis report. The JSON runner
shares its builders and live/replay oracles with the generated tests.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import platform
import shlex
import shutil
import sys
import tempfile
import traceback
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any

from awere.attempt.preparation import start_run
from awere.attempt.records import written_version
from awere.attempt.values import AttemptEngineering
from awere.base.lock.manifest import Manifest
from awere.localrun.plan import scheduler_spec
from awere.lock.lock import Lock, LockedOrder
from awere.lock.runspec import OrderVariant
from awere.schedule.model import (
    INSTANCE,
    ComponentDecl,
    Connection,
    DynamicGroup,
    Output,
    PortKind,
    Priority,
    ScheduleSpec,
    SeededShuffle,
    TimerSet,
    WakeOnReplies,
    WakeOnTimers,
)
from tests.support.git_checkout import checkout_head
from tests.support.run_fakes import FakePool, fake_lock, fake_policy
from tests.support.run_journal import LiveJournal
from tests.support.schedule_harness import Reaction, Sdk, Step

FORMAT_VERSION = 1
FAMILIES = ("graph", "request", "group")


@dataclass(frozen=True)
class Action:
    at: int
    value: int


@dataclass(frozen=True)
class Case:
    family: str = "graph"
    nodes: int = 2
    edges: tuple[tuple[int, int], ...] = ((0, 1),)
    actions: tuple[Action, ...] = (Action(1, 3), Action(3, 5))
    horizon: int = 6
    shuffle_seed: int = 1
    behaviour_seed: int = 2
    executor_seed: int = 3
    workers: int = 2
    lookahead: int = 0
    sample: int | None = None
    priority: bool = False
    checkpoint: int = 2
    group_count: int = 1
    group_size: int = 1
    extra_checkpoints: tuple[int, ...] = ()
    network: str = "none"
    statuses: tuple[int, ...] = (200, 500, 429, 503)
    bodies: tuple[str, ...] = ("a", "bb", "c", "dd")
    network_duration: str = "1/3"
    repeated_requests: bool = False
    version: int = FORMAT_VERSION

    def __post_init__(self) -> None:
        if not 1 <= self.group_count <= 2 or not 1 <= self.group_size <= 3:
            raise ValueError("invalid dynamic group size")
        if self.version != FORMAT_VERSION or self.family not in FAMILIES:
            raise ValueError("unsupported Case version/family")
        if not 1 <= self.nodes <= 8 or not 4 <= self.horizon <= 40:
            raise ValueError("invalid Case size")
        if self.family != "graph" and self.nodes < 2:
            raise ValueError("request/group needs a manager/client and receiver")
        if not self.actions or any(not 0 <= a.at < self.horizon for a in self.actions):
            raise ValueError("actions must precede the locked end")
        if any(not 0 <= x < self.nodes for e in self.edges for x in e):
            raise ValueError("edge references an absent node")
        if len(set(self.edges)) != len(self.edges):
            raise ValueError("duplicate edge")
        if not 0 < self.checkpoint < self.horizon:
            raise ValueError("checkpoint must be interior")
        if not 1 <= self.workers <= 3 or not 0 <= self.lookahead <= 2:
            raise ValueError("invalid engineering/timing setting")
        if (
            any(not self.checkpoint < c < self.horizon for c in self.extra_checkpoints)
            or tuple(sorted(set(self.extra_checkpoints))) != self.extra_checkpoints
        ):
            raise ValueError("extra checkpoints must be ascending and interior")
        if self.network not in ("none", "sequential", "tagged", "open-task"):
            raise ValueError("invalid network stratum")
        if not self.statuses or len(self.statuses) != len(self.bodies):
            raise ValueError("network replies must have statuses and bodies")
        if any(status not in (200, 201, 429, 500, 503) for status in self.statuses):
            raise ValueError("unsupported fixture status")
        from fractions import Fraction

        if Fraction(self.network_duration) < 0:
            raise ValueError("negative network duration")
        if self.sample not in (None, 2, 3):
            raise ValueError("invalid sampling period")

    def to_json(self) -> str:
        return json.dumps(asdict(self), sort_keys=True, indent=2) + "\n"

    @classmethod
    def from_json(cls, text: str) -> Case:
        data = json.loads(text)
        data["edges"] = tuple(tuple(edge) for edge in data["edges"])
        data["actions"] = tuple(Action(**action) for action in data["actions"])
        for key in ("statuses", "bodies", "extra_checkpoints"):
            if key in data:
                data[key] = tuple(data[key])
        return cls(**data)

    def spec(self, *, checkpoints: bool = True) -> ScheduleSpec:
        ports = {"ask": PortKind.REQUEST, "reply": PortKind.REPLY}
        if self.family == "group":
            ports |= {
                "pop": PortKind.DYNAMIC_INSTANCE_REQUEST,
                "pop_reply": PortKind.DYNAMIC_INSTANCE_REPLY,
            }
        instances = tuple(
            ComponentDecl(
                f"n{i}",
                lookahead=self.lookahead,
                sampled=self.sample,
                ports=ports,
                max_messages=32,
                same_instant_order=Priority(("n0",), self.shuffle_seed)
                if self.priority and i == self.nodes - 1
                else None,
            )
            for i in range(self.nodes)
        )
        edges = tuple(Connection(f"n{a}", "out", f"n{b}", "in") for a, b in self.edges)
        groups = ()
        if self.family == "request":
            edges += (
                Connection("n0", "ask", "n1", "question"),
                Connection("n1", "reply", "n0", "answer"),
            )
        if self.family == "group":
            groups = (
                DynamicGroup(
                    "members",
                    ComponentDecl(INSTANCE, ports=ports, max_messages=32),
                    (
                        Connection(INSTANCE, "out", "n1", "in"),
                        Connection("n0", "out", INSTANCE, "in"),
                    ),
                    2,
                    ("n0",),
                ),
            )
        return ScheduleSpec(
            instances,
            tuple(
                sorted(
                    edges, key=lambda c: (c.sender, c.out_port, c.receiver, c.in_port)
                )
            ),
            groups,
            SeededShuffle(self.shuffle_seed),
            self.horizon,
            (self.checkpoint, *self.extra_checkpoints) if checkpoints else (),
            max_messages=128,
            max_microsteps_per_instant=32,
        )

    def make(self) -> dict[str, Sdk]:
        return {f"n{i}": self.component(i) for i in range(self.nodes)}

    def component(self, index: int) -> Sdk:
        """All causal mutable state lives in `Sdk.state`/pending, hence in snapshots."""

        def behaviour(state, t, timers, inputs):
            accumulator, counter, member = state
            outputs = []
            step = None
            wait = None
            for timer in timers:
                action = self.actions[int(timer.id[1:])]
                accumulator = (
                    accumulator * 17 + action.value + self.behaviour_seed
                ) % 65521
                if self.family == "request" and index == 0:
                    outputs.append(Output("ask", accumulator, request_id=f"q{counter}"))
                    wait = (
                        WakeOnReplies(frozenset({f"q{counter}"}))
                        if self.behaviour_seed % 2 == 0
                        else WakeOnTimers()
                    )
                elif self.family == "group" and index == 0:
                    if counter == 0:
                        outputs.append(
                            Output(
                                "pop",
                                {
                                    "kind": "add",
                                    "group": "members",
                                    "name": "m",
                                    "config": {},
                                },
                            )
                        )
                    elif counter == 1:
                        outputs.append(
                            Output(
                                "pop",
                                {
                                    "kind": "remove",
                                    "instance": member or "missing",
                                    "reason": "done",
                                },
                            )
                        )
                outputs.append(Output("out", accumulator))
                counter += 1
            for item in inputs:
                if (
                    item.port == "pop_reply"
                    and isinstance(item.value, dict)
                    and item.value.get("kind") == "added"
                ):
                    member = item.value["instance"]
                if isinstance(item.value, int):
                    accumulator = (accumulator * 17 + item.value) % 65521
                if item.port == "question":
                    step = Step(
                        t + self.lookahead + 1,
                        outputs=(Output("reply", accumulator, reply_to=item.id),),
                    )
                elif (
                    counter < len(self.actions) + 2 or item.sender == "awere"
                ) and item.port in ("in", "answer"):
                    outputs.append(Output("out", accumulator))
                    counter += 1
            if inputs and outputs and self.lookahead:
                step = Step(t + self.lookahead, outputs=tuple(outputs), then=step)
                outputs = []
            return (accumulator, counter, member), Reaction(
                outputs=tuple(outputs), step=step, wake_on=wait
            )

        return Sdk(
            behaviour,
            state=(0, 0, None),
            initial=tuple(TimerSet(f"a{i}", a.at) for i, a in enumerate(self.actions))
            if index == 0
            else (),
        )


def faithful_lock(
    spec: ScheduleSpec, *, recording: str = "full"
) -> tuple[Lock, dict[str, Manifest]]:
    """Project the representable subset and refuse losses instead of hiding them.

    Planned injections have microstep zero. One seed and one per-instance cap
    are run-wide in the lock. Routed cases must use the real package planner.
    The production scheduler projection is the final check, field for field.
    """
    decls = [*spec.instances, *(g.instance for g in spec.dynamic_instances)]
    if spec.start_time or any(d.routes for d in decls):
        raise ValueError("use real planning for routes/legacy/nonzero start")
    if any(i.position.microstep for i in spec.injections):
        raise ValueError("planned injections have microstep zero")
    caps = {d.max_messages for d in decls}
    if len(caps) != 1:
        raise ValueError("the lock has one per-instance message cap")
    seed = spec.same_instant_order.seed

    def variant(order):
        if order.seed != seed:
            raise ValueError("the lock has one shuffle seed")
        return (
            OrderVariant("priority", order.senders)
            if isinstance(order, Priority)
            else OrderVariant("seeded_shuffle")
        )

    lock = fake_lock(spec, recording=recording)
    lock = replace(
        lock,
        end=replace(lock.end, max_messages_per_instance=next(iter(caps))),
        same_instant_order=LockedOrder(
            seed,
            variant(spec.same_instant_order),
            {
                d.name: variant(d.same_instant_order)
                for d in spec.instances
                if d.same_instant_order is not None
            },
        ),
        instances={
            name: replace(instance, concurrency_limit=decl.concurrency_limit)
            for (name, instance), decl in zip(
                lock.instances.items(), spec.instances, strict=True
            )
        },
    )
    from tests.support.lock_fixtures import manifest, port

    manifests = {}
    for decl, component in [
        *((d, lock.instances[d.name].component) for d in spec.instances),
        *(
            (g.instance, locked.component)
            for g, locked in zip(
                spec.dynamic_instances, lock.dynamic_instances, strict=True
            )
        ),
    ]:
        ports = [
            port(
                name,
                "in" if kind is PortKind.DYNAMIC_INSTANCE_REPLY else "out",
                role=kind.value
                if kind in (PortKind.REQUEST, PortKind.REPLY)
                else "data",
                schema="awere.dynamic-instances"
                if kind
                in (PortKind.DYNAMIC_INSTANCE_REQUEST, PortKind.DYNAMIC_INSTANCE_REPLY)
                else "test.msg",
            )
            for name, kind in decl.ports.items()
        ]
        document = manifest(
            ports,
            lookahead=str(decl.lookahead),
            duration_source=decl.duration.value,
        )
        manifests[component.manifest] = Manifest.from_document(document)
    if scheduler_spec(lock, manifests) != spec:
        raise ValueError("scheduling fields cannot be represented faithfully")
    return lock, manifests


@contextmanager
def schema_scope() -> Iterator[None]:
    """Schema violations belong to one example, including during shrinking."""
    from tests.support import format_schemas

    assert not format_schemas.VIOLATIONS, "schema violations before the example"
    try:
        yield
    finally:
        found = list(format_schemas.VIOLATIONS)
        format_schemas.VIOLATIONS.clear()
        assert not found, "\n".join(found[:5])


async def execute_case(
    case: Case, root: Path, *, artifacts: Path | None = None
) -> dict[str, Any]:
    with schema_scope():
        return await _execute_case(case, root, artifacts=artifacts)


async def _execute_case(
    case: Case, root: Path, *, artifacts: Path | None = None
) -> dict[str, Any]:
    spec = case.spec()
    lock, _ = faithful_lock(spec)
    collector = LiveJournal()
    pool = FakePool(
        case.make, {"members": lambda added: case.component(1)}, seed=case.executor_seed
    )
    controller = None
    try:
        with collector.install():
            controller = await start_run(
                root,
                "case",
                lock,
                spec,
                fake_policy(
                    spec,
                    snapshot={d.name for d in spec.instances} | {"template-members"},
                ),
                pool,
                engineering=AttemptEngineering(workers=case.workers, backoff_base=0),
            )
            result = await asyncio.wait_for(controller.run(), 30)
        assert result == "succeeded", result
        trajectory = collector.trajectory(
            controller.attempt_id, controller.scheduler.end
        )
        return {
            "digest": trajectory.digest(),
            "trajectory": trajectory.document(),
            "dispatch": collector.dispatch,
            "cuts": collector.cut_documents(),
        }
    finally:
        if controller is not None:
            try:
                if controller.end_state is None:
                    controller.stop()
                    await controller.run()
            finally:
                controller.store.close()
                if artifacts is not None:
                    artifacts.mkdir(parents=True, exist_ok=True)
                    shutil.copytree(root, artifacts / "run")
                    from awere import runs
                    from awere.attempt.store import RunStore

                    with RunStore(root, read_only=True) as store:
                        records = [
                            {
                                "attempt": attempt,
                                "sequence": sequence,
                                "type": record.record_type,
                                "version": written_version(record),
                                "payload": dict(record.payload),
                            }
                            for attempt, _ in store.attempts()
                            for sequence, record in store.iterate(attempt)
                        ]
                    (artifacts / "records.json").write_text(
                        json.dumps(records, indent=2) + "\n"
                    )
                    (artifacts / "live.json").write_text(
                        json.dumps(
                            {
                                "dispatch": collector.dispatch,
                                "cuts": collector.cut_documents(),
                                "trajectory": collector.trajectory(
                                    controller.attempt_id, controller.scheduler.end
                                ).document(),
                            },
                            indent=2,
                        )
                        + "\n"
                    )
                    runs.export(
                        root, artifacts / "run.awere-run", allow_unencrypted=True
                    )


def metadata() -> dict[str, str]:
    from importlib.metadata import PackageNotFoundError, version

    try:
        hypothesis_version = version("hypothesis")
    except PackageNotFoundError:
        hypothesis_version = "unavailable"

    return {
        "revision": checkout_head() or "unavailable",
        "python": platform.python_version(),
        "hypothesis": hypothesis_version,
        "backend": os.environ.get("AWERE_TEST_BACKEND", "bubblewrap"),
    }


def main() -> None:
    from tests.support.run_property_oracles import PROPERTIES, run_property

    parser = argparse.ArgumentParser(__doc__)
    parser.add_argument("--case", type=Path, required=True)
    parser.add_argument(
        "--property",
        choices=("foundation", "restore", "restore-boundaries", *PROPERTIES),
        default="foundation",
    )
    parser.add_argument("--artifacts", type=Path, required=True)
    args = parser.parse_args()
    case = Case.from_json(args.case.read_text())
    if args.property.startswith("restore"):
        from tests.support.run_continuation import run_continuation

        result = run_continuation(case, args.property, artifacts=args.artifacts)
        print(json.dumps(result["digests"], sort_keys=True))
        return
    if args.property != "foundation":
        result = run_property(case, args.property, artifacts=args.artifacts)
        print(json.dumps(result["digest"], sort_keys=True))
        return
    args.artifacts.mkdir(parents=True, exist_ok=True)
    (args.artifacts / "case.json").write_text(case.to_json())
    details = {
        "metadata": metadata(),
        "property": args.property,
        "test_node": os.environ.get("PYTEST_CURRENT_TEST"),
        "fixture_version": FORMAT_VERSION,
        "case": json.loads(case.to_json()),
    }
    (args.artifacts / "metadata.json").write_text(json.dumps(details, indent=2) + "\n")
    command = [
        sys.executable,
        "-B",
        "-m",
        "tests.support.run_properties",
        "--case",
        str(args.artifacts / "case.json"),
        "--property",
        args.property,
        "--artifacts",
        str(args.artifacts.with_name(args.artifacts.name + "-reproduced")),
    ]
    try:
        with tempfile.TemporaryDirectory(prefix="property-") as work:
            result = asyncio.run(
                execute_case(case, Path(work) / "run", artifacts=args.artifacts)
            )
    except BaseException:
        details["error"] = traceback.format_exc()
        (args.artifacts / "failure.json").write_text(
            json.dumps(details, indent=2) + "\n"
        )
        print(case.to_json(), file=sys.stderr)
        print(shlex.join(command), file=sys.stderr)
        raise
    result.update(details)
    (args.artifacts / "result.json").write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps(result["digest"], sort_keys=True))


if __name__ == "__main__":
    main()
