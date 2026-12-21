"""S4-V18: canonical trajectory documents replayed from records alone.

Run `python -m tests.support.trajectory_vectors` to regenerate trajectory-1.json.
The compact lock has the scheduling-vector form. `attempts` holds each attempt's
records; `objects` holds the checkpoint and state documents cited by a continuation.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from copy import deepcopy
from typing import Any, cast

from awere.attempt.checkpoints import (
    Checkpoint,
    ComponentCapture,
    Published,
    published_record,
)
from awere.attempt.fold import state_digest
from awere.attempt.history import run_trajectory
from awere.attempt.records import ATTEMPT_STARTED, Record, written_version
from awere.attempt.specdoc import spec_document
from awere.base.canonical import JsonValue, canonical_bytes, sha256_text
from awere.values.common import CitedObjectReference
from tests.support.fold_vectors import Driver, _scheduling, render, vector_input
from tests.support.schedule_harness import spec_from_json
from tests.support.vectors import VECTOR_DIRECTORY


class TrajectorySource:
    """A self-contained vector's journals and cited documents, with no live component."""

    objects = None

    def __init__(self, case: Mapping[str, Any]) -> None:
        self.case = case
        self.records = {
            f"R:attempt-{index}": [
                Record(item["record_type"], item["payload"]) for item in records
            ]
            for index, records in enumerate(case["attempts"], 1)
        }

    def attempts(self) -> list[tuple[str, dict[str, object]]]:
        result = []
        for owner, records in self.records.items():
            start = next(
                (
                    record.payload["start"]
                    for record in records
                    if record.record_type == ATTEMPT_STARTED
                ),
                {"kind": "fresh"},
            )
            result.append(
                (
                    owner,
                    {
                        "spec": spec_document(spec_from_json(self.case["lock"])),
                        "recording": {
                            "messages": "full"
                            if self.case.get("full", True)
                            else "digest"
                        },
                        "start": start,
                    },
                )
            )
        return result

    def iterate(self, attempt_id: str, start: int = 1) -> Iterator[tuple[int, Record]]:
        yield from enumerate(self.records[attempt_id][start - 1 :], start)

    def get_json(self, cited_object: CitedObjectReference) -> JsonValue:
        return self.case["objects"][cited_object.digest]


def evaluate(case: Mapping[str, Any]) -> dict[str, object]:
    trajectory = run_trajectory(TrajectorySource(case))
    return {"document": trajectory.document(), "digest": trajectory.digest()}


def _record(record: Record) -> dict[str, object]:
    return {
        "record_type": record.record_type,
        "record_version": written_version(record),
        "payload": record.payload,
    }


def _input(driver: Driver) -> dict[str, Any]:
    value = vector_input(driver)
    records = cast(list[dict[str, object]], value["records"])
    data: dict[str, Any] = {
        "lock": value["lock"],
        "attempts": [records],
        **({"full": False} if not driver.full else {}),
    }
    objects: dict[str, object] = {}

    def keep(document: object, media: str) -> CitedObjectReference:
        encoded = canonical_bytes(document)
        digest = sha256_text(encoded)
        objects[digest] = document
        return CitedObjectReference(
            scheme="awere-object",
            locator=digest,
            digest=digest,
            size=len(encoded),
            media_type=media,
        )

    for index, state in driver.cuts:
        name = cast(str, driver.records[index].payload["name"])
        checkpoint = Checkpoint(
            run_id="R",
            attempt_id="R:attempt-1",
            name=name,
            kind="on_demand",
            lock_digest=sha256_text(canonical_bytes(data["lock"])),
            cut={
                "kind": "mixed_time",
                "components": {
                    name: {
                        "tau": component["tau"],
                        "status": component["status"],
                        "busy_until": None,
                    }
                    for name, component in cast(
                        Mapping[str, Any], state["components"]
                    ).items()
                },
            },
            framework_state=keep(state, "application/vnd.awere.framework-state+json"),
            state_digest=state_digest(state, full=driver.full),
            components={
                name: ComponentCapture("none")
                for name in cast(Mapping[str, object], state["components"])
            },
            recording={"messages": "full" if driver.full else "digest", "fidelity": {}},
            journal={"attempt": "R:attempt-1", "sequence": index + 1},
        )
        reference = keep(checkpoint.document(), "application/vnd.awere.checkpoint+json")
        records[index] = _record(published_record(Published(checkpoint, reference)))
    if objects:
        data["objects"] = objects
    return data


def _restored(driver: Driver) -> dict[str, Any]:
    """Continue an earlier cut, superseding the first attempt's suffix."""
    data = _input(driver)
    index, _ = driver.cuts[0]
    publication = data["attempts"][0][index]["payload"]
    resumed = Record(
        ATTEMPT_STARTED,
        {
            "run_id": "R",
            "attempt": "R:attempt-2",
            "start": {
                "kind": "restored",
                "checkpoint": publication["checkpoint"],
                "name": publication["name"],
                "content_digest": publication["content_digest"],
            },
            "state_digest": publication["state_digest"],
            "lock_digest": sha256_text(canonical_bytes(data["lock"])),
            "framework_version": "0.9.0",
            "framework_digest": sha256_text(b"trajectory-vector"),
            "sources": {},
            "engineering": {},
            "recording": {"messages": "full", "fidelity": {}},
            "durability": "strict",
            "failure_preset": "hold",
            "component_versions": {},
            "containment": {
                "instances": {
                    name: {"level": "debug"} for name in data["lock"]["instances"]
                },
                "network": None,
                "backends": {},
                "probes": {},
                "resources": "none",
            },
            "acknowledged_effects": [],
            "substitution_checks": {},
            "views": {},
        },
    )
    suffix = [
        record
        for record in deepcopy(data["attempts"][0][index + 1 :])
        if record["record_type"] != "run.checkpoint_published"
    ]
    for record in suffix:
        execution = record["payload"].get("execution")
        if isinstance(execution, str):
            record["payload"]["execution"] = execution.replace(
                "R:attempt-1:", "R:attempt-2:", 1
            )
    data["attempts"].append([_record(resumed), *suffix])
    return data


def document() -> dict[str, object]:
    cases: list[dict[str, object]] = []

    def add(
        name: str, driver: Driver, *, group: str | None = None, restored: bool = False
    ) -> None:
        data = _restored(driver) if restored else _input(driver)
        expected = evaluate(data)
        assert expected["digest"] == driver.fold.trajectory().digest()
        cases.append(
            {
                "name": name,
                **({"same_trajectory": group} if group else {}),
                "input": data,
                "expected": expected,
            }
        )

    # B can finish at 5 and discard a held input before R reports the end
    # at 1. Its earlier request stays open. The ordinary map is a full value.
    beyond: dict[str, Any] = {
        "lock": {
            "instances": {
                "A": {},
                "B": {"ports": {"ask": "request"}},
                "S": {"ports": {"answer": "reply"}},
                "R": {"run_ending": True},
            },
            "connections": [
                ["A", "out", "B", "in"],
                ["B", "ask", "S", "q"],
                ["S", "answer", "B", "reply"],
            ],
        },
        "behaviours": {
            "A": {
                "initial": [{"id": "go", "at": 0}],
                "rules": [
                    {
                        "on": {"timer": "go"},
                        "do": {
                            "emit": [
                                {
                                    "port": "out",
                                    "value": {"awere.digest": "sha256:" + "0" * 64},
                                }
                            ]
                        },
                    }
                ],
            },
            "B": {
                "initial": [{"id": "go", "at": 0}, {"id": "later", "at": 5}],
                "rules": [
                    {
                        "on": {"timer": "go"},
                        "do": {
                            "emit": [{"port": "ask", "request_id": "open", "value": 2}],
                            "wake_on": {"replies": ["open"]},
                        },
                    },
                    {
                        "on": {"timer": "later"},
                        "do": {
                            "emit": [{"port": "ask", "request_id": "x", "value": 2}],
                            "end": {"outcome": "done"},
                        },
                    },
                ],
            },
            "S": {},
            "R": {
                "initial": [{"id": "stop", "at": 1}],
                "rules": [
                    {"on": {"timer": "stop"}, "do": {"end": {"outcome": "done"}}}
                ],
            },
        },
    }

    for seed, full in ((0, True), (9, True), (9, False)):
        driver = Driver(beyond, seed=seed, workers=3, full=full).run()
        assert bool(
            driver.fold.scheduler.journal.drops
            or any(r.record_type == "run.dropped" for r in driver.records)
        ) == (seed == 9)
        add(
            f"drain-wait-{seed}-{'full' if full else 'digest'}",
            driver,
            group="drain-wait",
        )
    base = _scheduling("scheduling-1-v1.json")
    add("three-component-example", Driver(base, seed=2).run(), group="three-component")
    add(
        "three-component-digest-recording",
        Driver(base, seed=2, full=False).run(),
        group="three-component",
    )
    add(
        "restored-at-checkpoint",
        Driver(base, seed=2, cut_every=1).run(),
        group="three-component",
        restored=True,
    )
    partitioned = _scheduling("scheduling-1-v7.json")
    for small in (False, True):
        for seed in (2, 5):
            add(
                f"bound-{'small' if small else 'large'}-order-{seed}",
                Driver(partitioned, seed=seed, workers=3, small_bounds=small).run(),
                group="partitioned-step",
            )
    # Includes directed delivery, dynamic adds and drops that depend on activation order.
    directed = _scheduling("scheduling-1-v12.json", "predicted-before-activation")
    for seed in (2, 5):
        add(
            f"directed-order-{seed}",
            Driver(directed, seed=seed, workers=3).run(),
            group="directed",
        )
    add(
        "draining-end-with-after-end-outputs",
        Driver(
            _scheduling("scheduling-1-v5.json", "two-monitors-any-order"),
            seed=5,
            workers=3,
        ).run(),
    )
    add(
        "failure-boundary-excludes-open-call",
        Driver(base, seed=5, workers=2, stop_after=2, stop_open=True).run(),
    )
    groups: dict[str, str] = {}
    for case in cases:
        group = cast(str | None, case.get("same_trajectory"))
        if group:
            expected = cast(dict[str, str], case["expected"])
            assert groups.setdefault(group, expected["digest"]) == expected["digest"], (
                case["name"]
            )
    return {
        "description": "S4-V18: the normative trajectory document and its S1 digest (S4 4.19). Values are digests; timers, batches, cuts and execution ids are absent.",
        "layout": {
            "case": "{name, same_trajectory?, input: {lock, attempts: [records], full?, objects?}, expected: {document, digest}}. Records are {record_type, record_version, payload}; attempts are in order, starting at R:attempt-1. objects holds cited checkpoint and state documents by their S1 digests. lock uses the compact scheduling-vector form. No component runs during replay.",
            "same_trajectory": "Cases with the same group must have identical documents and digests, including full versus digest recording and continuation from a checkpoint.",
        },
        "cases": cases,
    }


def main() -> None:
    (VECTOR_DIRECTORY / "trajectory-1.json").write_text(
        render(document()), encoding="utf-8"
    )


if __name__ == "__main__":
    main()
