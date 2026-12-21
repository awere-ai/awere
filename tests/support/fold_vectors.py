"""The `apply` fold vectors of spec S7 7.8.5: ``spec/vectors/fold-1-*.json``.

A vector gives a scheduling lock, a start state (or none for a fresh attempt) and a
sequence of journal records. Its expected value is the framework state
(``awere.framework-state``) after the last record and the S1 digest of that state, or
the refusal of a record that does not match. The reference implementation is
`awere.attempt.fold.Fold`.

``python -m tests.support.fold_vectors`` writes the files. Each good case is a
scenario of the scheduling vectors (or one defined here) driven through the
operations the live controller uses, so the records are what a live attempt
journals; the expected values are what `Fold.apply` makes of them. The unit test
folds the committed files again and checks that the generator writes the same bytes.
"""

from __future__ import annotations

import json
import random
import sys
from collections.abc import Callable, Iterable, Mapping, Sequence
from copy import deepcopy
from pathlib import Path
from typing import cast

from awere.attempt.fold import CallMade, Fold
from awere.attempt.records import (
    ATTEMPT_STARTED,
    CHECKPOINT_PUBLISHED,
    EVIDENCE,
    INITIALIZED,
    PAUSED,
    RECORD_TYPES,
    RECORDING_SELECTED,
    RESUMED,
    Record,
    RecordError,
    decode_timers,
    encode_timers,
    value_digest,
    written_version,
)
from awere.base.canonical import canonical_bytes
from awere.logical_time.position import Position
from awere.schedule.engine import Bound, InstanceAdded
from awere.schedule.model import (
    CallRequest,
    DurationSource,
    Output,
    Result,
    ReturnViolation,
    SchedulerError,
    TimerSet,
    WakeOnReplies,
)
from awere.schedule.safetime import after
from awere.storage.record_roles import require_version
from tests.support.schedule_harness import (
    Component,
    spec_from_json,
    table_component,
)
from tests.support.vectors import VECTOR_DIRECTORY, load_vector_cases

type Case = dict[str, object]


# Evaluation: the reference implementation's answer --------------------------------


def fold_case(case: Mapping[str, object]) -> dict[str, object]:
    """Fold a vector's records and return its expected value.

    ``{"digest", "state"}`` after the last record, or ``{"error"}`` with the
    message of the record that `Fold.apply` refuses.
    """
    if case.get("verification"):
        from tests.support.replay_vectors import replay_case

        return replay_case(case)
    spec = spec_from_json(cast(Mapping[str, object], case["lock"]))
    full = bool(case.get("full", True))
    start = cast(Mapping[str, object] | None, case.get("start_state"))
    fold = None if start is None else Fold.from_state(spec, start, full=full).track()
    try:
        for item in cast(Sequence[Mapping[str, object]], case["records"]):
            record = Record(
                cast(str, item["record_type"]),
                cast(dict, item["payload"]),
            )
            try:
                require_version(record.record_type, cast(int, item["record_version"]))
            except ValueError as error:
                raise RecordError(str(error)) from error
            if fold is None:
                if record.record_type != INITIALIZED:
                    raise RecordError(
                        f"{record.record_type} before the attempt's start state"
                    )
                initial = {
                    name: decode_timers(value)
                    for name, value in cast(
                        Mapping[str, object], record.payload["timers"]
                    ).items()
                }
                fold = Fold.fresh(spec, initial, full=full).track()
            fold.apply(record)
        if fold is None:
            raise RecordError("no records")
        if fold.expected:
            raise RecordError(
                "the journal ends before the consequences of its last record"
            )
    except RecordError as error:
        return {"error": str(error)}
    return {"digest": fold.digest(), "state": _portable(fold.state())}


def _portable(value: object) -> dict[str, object]:
    """The state as the JSON document the vector file holds."""
    return cast(dict[str, object], json.loads(canonical_bytes(value)))


# Generation: live drivers ---------------------------------------------------------


class Driver:
    """Drive a scenario through `Fold` with a seeded executor and keep the records.

    The executor starts calls and completes them in a seeded random order with up to
    `workers` calls in flight, publishes a checkpoint record whenever no call is in
    flight and `cut_every` commits have passed, and applies `stop_after` (a user
    stop after that many commits) when its commit count is reached. With
    `stop_open`, the stop waits for a call in flight and leaves the open calls out
    (`stop --now`): the run ends with open calls.
    """

    def __init__(
        self,
        case: Mapping[str, object],
        *,
        seed: int = 0,
        workers: int = 1,
        full: bool = True,
        cut_every: int = 0,
        stop_after: int | None = None,
        stop_open: bool = False,
        small_bounds: bool = False,
    ) -> None:
        self.case = case
        self.small_bounds = small_bounds
        self.stop_open = stop_open
        self.rng = random.Random(seed)
        self.workers = workers
        self.cut_every = cut_every
        self.stop_after = stop_after
        self.spec = spec_from_json(cast(Mapping[str, object], case["lock"]))
        behaviours = cast(Mapping[str, Mapping[str, object]], case["behaviours"])
        self.components: dict[str, Component] = {
            name: table_component(data) for name, data in behaviours.items()
        }
        self.groups = cast(
            Mapping[str, Mapping[str, object]], case.get("dynamic_instances", {})
        )
        self.durations = {
            name: list(values)
            for name, values in cast(
                Mapping[str, Sequence[int]], case.get("durations", {})
            ).items()
        }
        initial = {
            name: c.initialize(self.spec.start_time)
            for name, c in self.components.items()
        }
        self.initial = initial
        self.fold = Fold.fresh(self.spec, initial, full=full).track()
        self.full = full
        self.records: list[Record] = [
            Record(
                INITIALIZED,
                {
                    "timers": {n: encode_timers(initial[n]) for n in sorted(initial)},
                    "state_digest": self.fold.digest(),
                },
            )
        ]
        self.commits = 0
        self.cuts: list[tuple[int, dict[str, object]]] = []
        """Per checkpoint record: the number of records before it and the state."""
        self.flights: dict[str, tuple[CallRequest, Result, int | None]] = {}
        self.to_initialize: list[InstanceAdded] = []
        self.stopped = False
        self.cut_commits: int | None = None

    def _emit(self, records: Iterable[Record]) -> None:
        """Journal the records of a live operation and let the fold track them."""
        records = list(records)
        self.records.extend(records)
        self.fold.note(records)

    def _publish_cut(self) -> None:
        state = self.fold.state()
        self.cuts.append((len(self.records), state))
        self.records.append(
            Record(
                CHECKPOINT_PUBLISHED,
                {
                    "name": f"c{len(self.cuts)}",
                    "state_digest": self.fold.digest(),
                },
            )
        )
        if not self.fold.scheduler.in_flight():
            self.fold.rebase()

    def run(self) -> Driver:
        fold, rng = self.fold, self.rng
        for _ in range(100_000):
            while True:
                event, records = fold.step()
                self._emit(records)
                if event is None:
                    break
            if fold.scheduler.end is not None:
                # The state is taken with no call in flight: let the open calls finish.
                while self.flights:
                    if not self._complete(next(iter(self.flights))):
                        break
                return self
            idle = not self.flights and not self.to_initialize
            if (
                self.stop_after is not None
                and not self.stopped
                and self.commits >= self.stop_after
                and (not self.stop_open or self.flights)
            ):
                open_calls = sorted(
                    request.execution for request, _, _ in self.flights.values()
                )
                self.flights.clear()
                self._emit(fold.stop(excluded=open_calls))
                self.stopped = True
                continue
            if (
                self.cut_every
                and idle
                and self.commits % self.cut_every == 0
                and self.cut_commits != self.commits
            ):
                self.cut_commits = self.commits
                self._publish_cut()
            ready = [n for n in fold.scheduler.callable() if n not in self.flights]
            busy = len(self.flights) + len(self.to_initialize)
            if not ready and busy == 0:
                raise AssertionError("deadlock")
            if ready and busy < self.workers and (busy == 0 or rng.random() < 0.6):
                name = rng.choice(ready)
                bound: Bound | Position = Bound.DEFAULT
                if (
                    self.small_bounds
                    and fold.scheduler.declaration(name).duration
                    is DurationSource.DECLARED
                ):
                    batch = fold.scheduler.next_event(name)
                    assert batch is not None
                    bound = after(batch)
                self._start(name, fold.call(name, attempt="R:attempt-1", bound=bound))
                continue
            options = [("call", n) for n in self.flights]
            options += [("init", str(i)) for i in range(len(self.to_initialize))]
            kind, target = rng.choice(options)
            if kind == "call":
                if not self._complete(target):
                    return self
            else:
                added = self.to_initialize.pop(int(target))
                component = table_component(dict(self.groups[added.group]))
                self.components[added.instance] = component
                self._emit(
                    fold.initialize_instance(
                        added, component.initialize(added.add_time)
                    )
                )
        raise AssertionError("no end")

    def _start(self, name: str, made: CallMade) -> None:
        duration = None
        if made.request.measured:
            duration = self.durations[name].pop(0)
        self._emit(made.records)
        result = self.components[name].advance(made.request)
        self.flights[name] = (made.request, result, duration)

    def _complete(self, name: str) -> bool:
        """Complete a call; false when a protocol violation ended the run."""
        request, result, duration = self.flights.pop(name)
        offer = self.fold.offer(
            name, result, execution=request.execution, measured_duration=duration
        )
        self._emit(offer.records)
        if offer.commit is None:
            violation = cast(ReturnViolation, offer.violation)
            self._emit(
                self.fold.fail(name, violation.kind.value, excluded=[request.execution])
            )
            return False
        self.commits += 1
        self.to_initialize.extend(offer.commit.added)
        return True


def check_replay(driver: Driver) -> dict[str, object]:
    """The vector's expected value; it must equal the live fold's end state."""
    case = vector_input(driver)
    expected = fold_case(case)
    assert "error" not in expected, expected
    live = _portable(driver.fold.state())
    if driver.full:
        assert expected["state"] == live, "replay differs from the live state"
    # Under digest recording the journal holds digests, so the replayed state holds
    # them where the live state holds values; the state digests are equal.
    assert expected["digest"] == driver.fold.digest()
    return expected


def vector_input(
    driver: Driver, *, start: int = 0, records: Sequence[Record] | None = None
) -> Case:
    """The ``input`` member of a case for the driver's records from index `start`."""
    items = list(driver.records if records is None else records)
    document: Case = {
        "lock": driver.case["lock"],
        "records": [
            {
                "record_type": r.record_type,
                "record_version": written_version(r)
                if r.record_type in RECORD_TYPES
                else 1,
                "payload": json.loads(json.dumps(r.payload)),
            }
            for r in items[start:]
        ],
    }
    if not driver.full:
        document["full"] = False
    return document


# Scenarios ------------------------------------------------------------------------


def _scheduling(filename: str, name: str | None = None) -> dict[str, object]:
    """The input of a ``run`` case of a scheduling vector file."""
    for case in load_vector_cases(filename):
        if case.input["kind"] == "run" and (name is None or case.name == name):
            return deepcopy(case.input)
    raise KeyError((filename, name))


def _dynamic_instances() -> dict[str, object]:
    """A World that adds a dynamic instance, observes its acts and removes it (S3 3.8)."""
    pop = {"pop": "dynamic_instance_request", "pop-reply": "dynamic_instance_reply"}
    return {
        "lock": {
            "instances": {
                "W": {"ports": pop},
                "Log": {"run_ending": True},
            },
            "connections": [],
            "dynamic_instances": [
                {
                    "id": "agents",
                    "instance": {},
                    "connections": [
                        ["W", "obs", "$instance", "obs"],
                        ["$instance", "act", "W", "act"],
                        ["$instance", "act", "Log", "in"],
                    ],
                    "max_instances": 2,
                    "managers": ["W"],
                }
            ],
            "same_instant_order": {"seeded_shuffle": 5},
            "end_time": 20,
            "checkpoints": [6, 12],
            "injections": [
                {
                    "position": [9, 0],
                    "instance": "Log",
                    "port": "in",
                    "value": "planned",
                }
            ],
        },
        "behaviours": {
            "W": {
                "initial": [{"id": "tick", "at": 1}],
                "rules": [
                    {
                        "on": {"timer": "tick"},
                        "times": 1,
                        "do": {
                            "emit": [
                                {
                                    "port": "pop",
                                    "value": {
                                        "kind": "add",
                                        "group": "agents",
                                        "role": "a0",
                                    },
                                }
                            ],
                            "set": [{"id": "tick", "at": "+3"}],
                        },
                    },
                    {
                        "on": {"timer": "tick"},
                        "times": 3,
                        "do": {
                            "emit": [{"port": "obs", "value": "look"}],
                            "set": [{"id": "tick", "at": "+3"}],
                        },
                    },
                    {
                        "on": {"timer": "tick"},
                        "do": {"emit": [{"port": "obs", "value": "end"}]},
                    },
                    {"on": {"port": "act"}, "do": {}},
                    {"on": {"port": "pop-reply"}, "do": {}},
                ],
            },
            "Log": {
                "rules": [
                    {"on": {"input": "end"}, "do": {"end": {"outcome": "done"}}},
                    {"on": {"any": True}, "do": {}},
                ]
            },
        },
        "dynamic_instances": {
            "agents": {
                "rules": [
                    {
                        "on": {"port": "obs"},
                        "do": {"emit": [{"port": "act", "value": "ack"}]},
                    }
                ]
            }
        },
    }


def _ended_then_removed() -> dict[str, object]:
    """An ended instance is retired before late broadcast and directed inputs."""
    return {
        "lock": {
            "instances": {
                "W": {
                    "ports": {
                        "pop": "dynamic_instance_request",
                        "pop-reply": "dynamic_instance_reply",
                    }
                }
            },
            "dynamic_instances": [
                {
                    "id": "agents",
                    "instance": {},
                    "connections": [["W", "obs", "$instance", "obs"]],
                    "max_instances": 1,
                    "managers": ["W"],
                }
            ],
            "end_time": 6,
        },
        "behaviours": {
            "W": {
                "initial": [{"id": "add", "at": 0}],
                "rules": [
                    {
                        "on": {"timer": "add"},
                        "do": {
                            "emit": [
                                {
                                    "port": "pop",
                                    "value": {"kind": "add", "group": "agents"},
                                }
                            ],
                            "set": [{"id": "remove", "at": 2}],
                        },
                    },
                    {
                        "on": {"timer": "remove"},
                        "do": {
                            "emit": [
                                {
                                    "port": "pop",
                                    "value": {"kind": "remove", "instance": "agents-1"},
                                },
                                {"port": "obs", "value": "same result"},
                            ],
                            "set": [{"id": "late", "at": 4}],
                        },
                    },
                    {
                        "on": {"timer": "late"},
                        "do": {
                            "emit": [
                                {"port": "obs", "value": "late"},
                                {
                                    "port": "obs",
                                    "value": "directed",
                                    "receiver": "agents-1",
                                },
                            ],
                        },
                    },
                ],
            }
        },
        "dynamic_instances": {
            "agents": {
                "initial": [{"id": "end", "at": 0}],
                "rules": [{"on": {"timer": "end"}, "do": {"end": {"outcome": "done"}}}],
            }
        },
    }


def _parked_outputs(*, remove: bool) -> dict[str, object]:
    """A measured dynamic call crosses its manager's next possible removal."""
    case = _scheduling("scheduling-1-v13.json", "busy-call-crosses-a-removal")
    lock = cast(dict, case["lock"])
    lock["dynamic_instances"][0]["instance"] = {"duration": "measured"}
    action = cast(dict, case["dynamic_instances"])["t"]["rules"][0]["do"]
    action.pop("network")
    if not remove:
        cast(dict, case["behaviours"])["W"]["rules"][2]["do"] = {}
    case["durations"] = {"t-1": [10]}
    return case


_IMAGE = {
    "digest": "sha256:" + "1" * 64,
    "media_type": "image/png",
    "size": 3,
}
_BLOB = {
    "digest": "sha256:" + "2" * 64,
    "media_type": "application/octet-stream",
    "size": 5,
}


def _objects() -> dict[str, object]:
    """A sender whose outputs hold objects: one inside a value, one whole value."""
    return {
        "lock": {
            "instances": {"A": {"lookahead": 10}, "B": {"lookahead": 10}},
            "connections": [["A", "out", "B", "in"]],
            "end_time": 100,
        },
        "behaviours": {
            "A": {
                "initial": [{"id": "go", "at": 0}],
                "rules": [
                    {
                        "on": {"timer": "go"},
                        "do": {
                            "step": {
                                "after": 10,
                                "emit": [
                                    {
                                        "port": "out",
                                        "value": {"caption": "c", "image": _IMAGE},
                                        "object_pointers": ["/image"],
                                    },
                                    {
                                        "port": "out",
                                        "value": _BLOB,
                                        "object_pointers": [""],
                                    },
                                ],
                            }
                        },
                    },
                    {"on": {"any": True}, "do": {}},
                ],
            },
            "B": {"rules": [{"on": {"any": True}, "do": {"step": {"after": 50}}}]},
        },
    }


BUSY_LOCK: dict[str, object] = {
    "instances": {"S": {"duration": "measured"}, "J": {"duration": "measured"}},
    "connections": [["S", "out", "J", "in"]],
    "end_time": 100,
}
"""Two measured instances, S sending to J: J's call is busy (S7 7.8.4 item 6)."""


def _busy_placement(sender_duration: int) -> tuple[list[Record], Record]:
    """S is called at 3, then J at 5 while S publishes w = 3; S commits with
    `sender_duration`, so its output to J lands at (3 + d, 1); J commits with d = 10.

    Returns the records before J's commit and J's commit. With d = 4 the output
    lands at (7, 1), after J's batch at (5, 0), and J's busy call moves it to τ;
    with d = 0 it lands at (3, 1), at or before that batch, which item 6 refuses.
    """
    spec = spec_from_json(BUSY_LOCK)
    initial = {"S": [TimerSet("go", 3)], "J": [TimerSet("go", 5)]}
    fold = Fold.fresh(spec, initial).track()
    records = [
        Record(
            INITIALIZED,
            {
                "timers": {n: encode_timers(initial[n]) for n in sorted(initial)},
                "state_digest": fold.digest(),
            },
        )
    ]
    sender = fold.call("S", attempt="R:attempt-1")
    records.extend(sender.records)
    receiver = fold.call("J", attempt="R:attempt-1", elapsed={"S": 3})
    records.extend(receiver.records)
    offer = fold.offer(
        "S",
        Result(None, (Output("out", "x"),)),
        execution=sender.request.execution,
        measured_duration=sender_duration,
    )
    records.extend(offer.records)
    if sender_duration == 0:
        # J's commit as a scheduler that respected safe time could not have
        # written it: the one of the run below, after S's earlier output.
        _, commit = _busy_placement(4)
        return records, commit
    commit = fold.offer(
        "J", Result(None), execution=receiver.request.execution, measured_duration=10
    )
    return records, commit.records[0]


def _advance_case(kind: str) -> Case:
    """Live calls and commits checking the two folds at the next call boundary."""
    busy = kind in ("measured", "charged")
    if kind == "wrong-reply":
        lock: Case = {
            "instances": {
                "A": {"ports": {"ask": "request"}},
                "B": {"ports": {"answer": "reply", "other": "reply"}},
                "C": {"ports": {"ask": "request"}},
            },
            "connections": [
                ["A", "ask", "B", "q"],
                ["B", "answer", "A", "reply"],
                ["C", "ask", "B", "q"],
                ["B", "other", "C", "reply"],
            ],
        }
        initial = {"A": [TimerSet("go", 0)], "B": [], "C": []}
    elif busy:
        lock = {
            "instances": {
                "A": {
                    "duration": "measured" if kind == "measured" else "declared",
                    "routes": kind == "charged",
                    "ports": {"ask": "request"},
                },
                "B": {"ports": {"answer": "reply"}},
            },
            "connections": [["A", "ask", "B", "q"], ["B", "answer", "A", "reply"]],
            "injections": [
                {"position": [1, 0], "instance": "A", "port": "in", "value": 1}
            ],
            "end_time": 20,
        }
        initial = {"A": [TimerSet("go", 0), TimerSet("again", 2)], "B": []}
    else:
        lock = {
            "instances": {"A": {}, "B": {}},
            "connections": [["B", "out", "A", "in"]],
            "end_time": 20,
        }
        initial = {"A": [], "B": [TimerSet("go", 10)]}
    fold = Fold.fresh(spec_from_json(lock), initial).track()
    records = [
        Record(
            INITIALIZED,
            {
                "timers": {n: encode_timers(t) for n, t in initial.items()},
                "state_digest": fold.digest(),
            },
        )
    ]

    def advance(
        name: str,
        result: Result,
        *,
        duration: int | None = None,
        charge: int = 0,
        eager: bool = False,
    ) -> None:
        called = fold.call(
            name, attempt="R:attempt-1", eager_bound=Position(5, 0) if eager else None
        )
        records.extend(called.records)
        records.extend(
            fold.offer(
                name,
                result,
                execution=called.request.execution,
                measured_duration=duration,
                charge=charge,
            ).records
        )

    if kind == "wrong-reply":
        advance("A", Result(0, (Output("ask", 1, request_id="x"),)))
        called = fold.call("B", attempt="R:attempt-1")
        records.extend(called.records)
        for port in ("other", "answer"):
            output = Output(port, 2, reply_to=called.request.inputs[0].id)
            records.extend(
                fold.offer(
                    "B", Result(0, (output,)), execution=fold.calls["B"].execution
                ).records
            )
        assert any(r.record_type == "run.rejected" for r in records)
    elif busy:
        measured = kind == "measured"
        advance(
            "A",
            Result(
                None if measured else 0,
                (Output("ask", 1, request_id="x"),),
                wake_on=WakeOnReplies(frozenset({"x"})),
            ),
            duration=0 if measured else None,
        )
        advance("B", Result(0))
        records.extend(fold.step()[1])
        advance(
            "A",
            Result(None if measured else 2),
            duration=5 if measured else None,
            charge=0 if measured else 5,
        )
        records.append(
            Record(
                CHECKPOINT_PUBLISHED, {"name": "busy", "state_digest": fold.digest()}
            )
        )
        advance("A", Result(None if measured else 7), duration=0 if measured else None)
    else:
        b = fold.call("B", attempt="R:attempt-1")
        records.extend(b.records)
        advance(
            "A",
            Result(
                0 if kind == "stationary" else 5,
                timers=(TimerSet("future", 12),) if kind == "rejected" else (),
            ),
            eager=True,
        )
        if kind == "rejected":
            records.extend(
                fold.offer("A", Result(5), execution=fold.calls["A"].execution).records
            )
        records.extend(
            fold.offer("B", Result(10), execution=b.request.execution).records
        )
    data: Case = {
        "lock": lock,
        "records": [
            {
                "record_type": r.record_type,
                "record_version": written_version(r),
                "payload": dict(r.payload),
            }
            for r in records
        ],
    }
    expected = fold_case(data)
    assert "error" not in expected, expected
    return {
        "name": "advance-" + kind,
        "note": "Reject a reply to the wrong requester and retry on the right port."
        if kind == "wrong-reply"
        else "A busy timer releases held input at tau."
        if busy
        else "Batchless calls use the resulting tau and next event infinity.",
        "input": data,
        "expected": expected,
    }


def _busy_case(name: str, note: str, sender_duration: int) -> Case:
    records, commit = _busy_placement(sender_duration)
    items = [*records, commit]
    document: Case = {
        "lock": BUSY_LOCK,
        "records": [
            {
                "record_type": r.record_type,
                "record_version": written_version(r),
                "payload": json.loads(json.dumps(r.payload)),
            }
            for r in items
        ],
    }
    return {
        "name": name,
        "note": note,
        "input": document,
        "expected": fold_case(document),
    }


def _corrupt(
    records: list[Record], index: int, change: Callable[[dict[str, object]], None]
) -> list[Record]:
    payload = deepcopy(dict(records[index].payload))
    change(payload)
    return [
        *records[:index],
        Record(records[index].record_type, payload),
        *records[index + 1 :],
    ]


def _first(records: Sequence[Record], kind: str, after: int = 0) -> int:
    return next(
        i for i, r in enumerate(records) if i >= after and r.record_type == kind
    )


def _good(name: str, driver: Driver, note: str, **extra: object) -> Case:
    case: Case = {"name": name, "note": note, "input": vector_input(driver)}
    case["input"].update(extra)  # type: ignore[union-attr]
    case["expected"] = check_replay(driver)
    return case


def _recording_driver(*, cache: bool = False) -> Driver:
    """Selection order is recorded before the network settlements."""

    class Recorded(Driver):
        emitted = False

        def _start(self, name: str, made: CallMade) -> None:
            super()._start(name, made)
            if self.emitted:
                return
            self.emitted = True
            self._emit(
                [
                    Record(
                        RECORDING_SELECTED,
                        {
                            "network": number,
                            "route": "api.test",
                            "execution": made.request.execution,
                            "entry": entry,
                            **(
                                {
                                    "cursor": f"api.test/sha256:{'a' * 64}/sha256:{'b' * 64}",
                                    "position": number - 1,
                                }
                                if cache
                                else {}
                            ),
                        },
                    )
                    for number, entry in enumerate((1, 3) if cache else (0, 1), 1)
                ]
            )

    if cache:
        return Recorded(_objects(), stop_after=1).run()
    return Recorded(_scheduling("scheduling-1-v3.json"), cut_every=1).run()


def files() -> dict[str, dict[str, object]]:
    """The vector files by name: description, layout and cases."""
    documents: dict[str, dict[str, object]] = {}
    layout = {
        "case": "{name, note, input, expected}. input.lock is the lock member of the "
        "scheduling vectors (spec/vectors/README.md). Positions are [t, m]; times are "
        "ticks of the run's timebase.",
        "input": "{lock, records, full?, start_state?}. records: journal records in order "
        "as {record_type, record_version, payload} (S7B 7B.6). A fresh attempt "
        "(start_state absent) starts with a run.initialized record, whose timers give each "
        "instance's initialize timers; otherwise start_state is a framework-state document "
        "(awere.framework-state) and the first record is run.attempt_started with its "
        "state_digest. full is false when messages are recorded as digests (S7 7.6.1 "
        "item 6); default true.",
        "expected": "{digest, state}: the framework state after the last record and the "
        "S1 section 1.7 digest of its canonical encoding (the state digest of a "
        "checkpoint, S7 7.8.5); or {error}: a substring of the message with which the "
        "reference implementation refuses the sequence (an implementation only has to "
        "refuse it). Folding stops at the first refused record.",
    }

    # fold-1-1: commits and their consequences, from the scheduling scenarios.
    sources = [
        ("ping-pong-measured", ("scheduling-1-v1.json", None), 1, 2, 0),
        ("sampled-receiver", ("scheduling-1-v3.json", None), 2, 1, 2),
        (
            "reply-releases-into-reply-batch",
            ("scheduling-1-v4.json", "reply-releases-into-reply-batch"),
            3,
            2,
            1,
        ),
        (
            "timers-fire-while-waiting-for-a-reply",
            ("scheduling-1-v4.json", "timers-fire-while-waiting-for-a-reply"),
            4,
            3,
            2,
        ),
        (
            "two-monitors",
            ("scheduling-1-v5.json", "two-monitors-any-order"),
            5,
            3,
            1,
        ),
        (
            "max-messages-per-component",
            ("scheduling-1-v10.json", "per-component-limit"),
            6,
            1,
            5,
        ),
        (
            "microstep-cap",
            ("scheduling-1-v10.json", "microstep-cap"),
            7,
            2,
            0,
        ),
    ]
    cases: list[Case] = []
    notes = {
        "ping-pong-measured": "A cycle with a measured component: recorded durations, calls with bounds, "
        "commits with their deliveries, a checkpoint time and the run's end.",
        "sampled-receiver": "A sampled receiver (S4 4.6): delivery at sample points and collapsed batches.",
        "reply-releases-into-reply-batch": "A request and its reply: the reply is released into a reply batch.",
        "timers-fire-while-waiting-for-a-reply": "Timers fire while a component waits for a reply (wake_on).",
        "two-monitors": "Monitors tap a connection and end the run (S2 2.11): pending ends and the end record.",
        "max-messages-per-component": "A per-component message limit ends the run (condition component_max_messages).",
        "microstep-cap": "The microstep cap ends the run (condition max_microsteps_per_instant).",
    }
    for name, (filename, case_name), seed, workers, cut_every in sources:
        driver = Driver(
            _scheduling(filename, case_name),
            seed=seed,
            workers=workers,
            cut_every=cut_every,
        ).run()
        cases.append(_good(name, driver, notes[name]))
    cases.append(
        _busy_case(
            "busy-call-moves-a-late-input",
            "Busy placement (S7 7.8.4 item 6): S's output reaches J at (7, 1) while J's "
            "measured call from (5, 0) is in flight; J's commit moves it to tau (15, 0).",
            4,
        )
    )
    cases.extend(
        _advance_case(k)
        for k in (
            "advancing",
            "stationary",
            "rejected",
            "measured",
            "charged",
            "wrong-reply",
        )
    )
    documents["fold-1-1.json"] = {
        "description": "S7 7.8: folding journal records of fresh attempts through apply. Each case "
        "is a scheduling scenario run through the live operations (calls, commits, "
        "framework events); apply re-executes the causal records, checks the "
        "consequence records and gives the end state. tests/unit/test_fold_vectors.py "
        "runs every vector against the reference implementation.",
        "chapter": "spec/S7-persistence.md section 7.8",
        "status": "Normative (S7 7.8.5, S7B 7B.6): records are {record_type, record_version, payload}. "
        "The vectors pin the current fold and state formats.",
        "layout": layout,
        "cases": cases,
    }

    # fold-1-2: what else a journal holds.
    cases = []
    base = Driver(
        _scheduling("scheduling-1-v4.json", "reply-releases-into-reply-batch"),
        seed=3,
        workers=2,
    ).run()
    dynamic = Driver(_dynamic_instances(), seed=11, workers=2, cut_every=1).run()
    cases.append(
        _good(
            "dynamic-instances",
            dynamic,
            "A manager adds a dynamic instance (initialized after its add time), the instance acts, "
            "checkpoints at published cuts verify the fold, a planned injection and the "
            "run's end.",
        )
    )
    retired = Driver(_ended_then_removed(), seed=19, workers=1, cut_every=1).run()
    cases.append(
        _good(
            "ended-instance-retired-before-late-inputs",
            retired,
            "An instance ends, its manager removes it, and late broadcast and directed "
            "inputs are dropped as receiver_removed. Checkpoint states retain only the "
            "group counter; the component end remains in journal history.",
        )
    )
    parked_runs: list[Driver] = []
    for remove in (False, True):
        for full in (True, False):
            parked = Driver(
                _parked_outputs(remove=remove), seed=2, workers=2, full=full
            ).run()
            parked_runs.append(parked)
            assert any(r.payload.get("released") for r in parked.records)
            cases.append(
                _good(
                    "parked-outputs-"
                    + ("dropped" if remove else "released")
                    + ("-digest" if not full else ""),
                    parked,
                    "A busy measured dynamic instance parks its output. A settle "
                    "record names its release; the recorded removal position "
                    "decides whether it is delivered or dropped as sender_removed.",
                )
            )
    # Continue from the state of a checkpoint.
    index, state = next(
        (at, state) for at, state in dynamic.cuts if state["dynamic_instances"]
    )
    cut_digest = cast(str, dynamic.records[index].payload["state_digest"])
    start_records = [Record(ATTEMPT_STARTED, {"state_digest": cut_digest})]
    case: Case = {
        "name": "continue-from-a-checkpoint-state",
        "note": "The same attempt continued from the framework state of a checkpoint that holds a dynamic instance; "
        "the end state equals that of the fresh fold.",
        "input": {
            **vector_input(
                dynamic, records=start_records + dynamic.records[index + 1 :]
            ),
            "start_state": state,
        },
    }
    case["expected"] = fold_case(cast(Mapping[str, object], case["input"]))
    assert case["expected"] == check_replay(dynamic)
    cases.append(case)
    digest_run = Driver(
        _scheduling("scheduling-1-v1.json"),
        seed=2,
        workers=1,
        full=False,
        cut_every=1,
        stop_after=3,
    ).run()
    cases.append(
        _good(
            "messages-recorded-as-digests",
            digest_run,
            "Message values are recorded as digests only (S7 7.6.1 item 6) and the attempt is stopped "
            "with messages pending: the state holds digests where it held values, and its "
            "digest is the digest of the state with every message value replaced by its digest.",
        )
    )
    for full in (True, False):
        carried = Driver(_objects(), seed=1, workers=1, full=full, stop_after=1).run()
        cases.append(
            _good(
                "objects-inside-values" if full else "objects-inside-digest-values",
                carried,
                "Outputs whose values hold objects (S5 5.7.2): the commit records each "
                "value with the pointers of its objects, and the pending inputs of the "
                "state carry the same list"
                + (
                    "."
                    if full
                    else " while their values are digests (S7 7.6.1 item 6): the "
                    "pointers stay, and the references are covered by the value digest."
                ),
                **({} if full else {"full": False}),
            )
        )
    stopped = Driver(
        _scheduling("scheduling-1-v1.json"), seed=4, workers=1, stop_after=2
    ).run()
    cases.append(
        _good(
            "user-stop",
            stopped,
            "A user stop after two commits: the stop record and its consequences end the run (S10 10.2).",
        )
    )
    open_end = Driver(
        _scheduling("scheduling-1-v1.json"),
        seed=5,
        workers=2,
        stop_after=2,
        stop_open=True,
    ).run()
    cases.append(
        _good(
            "stop-with-open-calls",
            open_end,
            "A user stop while calls are in flight (`stop --now`): the run ends with open "
            "calls. The stop record names them as excluded, their `run.called` records stay "
            "in the journal, and the end state is the state without them (their batches "
            "are pending again, S10 10.2, 10.3 item 4).",
        )
    )
    violation = Driver(
        _scheduling("scheduling-1-v8.json", "t-end-beyond-bound"), seed=0
    ).run()
    cases.append(
        _good(
            "refused-result-ends-the-run",
            violation,
            "A result that breaks S4 4.5.5 is journaled as run.rejected, counted as framework state, "
            "and the failure ends the run.",
        )
    )
    # Records that change nothing: control and evidence records, anywhere.
    quiet = base.records[:]
    inserts = [
        (2, Record(PAUSED, {})),
        (3, Record(RESUMED, {"from": "pause"})),
        (
            4,
            Record(
                EVIDENCE,
                {
                    "instance": "A",
                    "execution": None,
                    "sequence": 1,
                    "tag": None,
                    "record": {
                        "scheme": "awere-object",
                        "locator": "sha256:" + "a" * 64,
                        "digest": "sha256:" + "a" * 64,
                        "media_type": "application/vnd.awere.evidence+json",
                        "size": 2,
                    },
                    "object_pointers": [],
                },
            ),
        ),
    ]
    for offset, (at, record) in enumerate(inserts):
        quiet.insert(at + offset, record)
    quiet_case: Case = {
        "name": "control-and-evidence-records-change-nothing",
        "note": "Pause, resume and evidence records between causal records (S7 7.5.1): the end "
        "state equals that of the journal without them.",
        "input": vector_input(base, records=quiet),
    }
    quiet_case["expected"] = fold_case(cast(Mapping[str, object], quiet_case["input"]))
    assert quiet_case["expected"] == check_replay(base)
    cases.append(quiet_case)
    documents["fold-1-2.json"] = {
        "description": "S7 7.8: dynamic instances, planned injections, checkpoint verification, "
        "continuation from a checkpoint state, digest recording, stops, "
        "refused results and the records that change nothing.",
        "chapter": "spec/S7-persistence.md section 7.8",
        "status": documents["fold-1-1.json"]["status"],
        "layout": layout,
        "cases": cases,
    }

    # fold-1-3: sequences that apply refuses.
    cases = []
    sound = dynamic
    records = sound.records
    commit = _first(records, "run.committed")
    call = _first(records, "run.called")
    cut = _first(records, CHECKPOINT_PUBLISHED)

    def refused(name: str, note: str, items: list[Record], **extra: object) -> Case:
        """A case for the shortest prefix of `items` that gives the refusal."""
        document = vector_input(sound, records=items)
        document.update(extra)
        result = fold_case(document)
        assert "error" in result, name
        all_records = cast(list[object], document["records"])
        for length in range(1, len(all_records) + 1):
            document["records"] = all_records[:length]
            try:
                found = fold_case(document)
            except SchedulerError:  # a call is still in flight: no state yet
                continue
            if found == result:
                break
        return {"name": name, "note": note, "input": document, "expected": result}

    def conceal_framework_request(payload: dict[str, object]) -> None:
        result = cast(Case, payload["result"])
        output = cast(list[Case], result["outputs"])[0]
        output["value_digest"] = value_digest(output.pop("value"))

    cases.append(
        refused(
            "digest-in-place-of-framework-request",
            "A framework request always carries its full value.",
            _corrupt(records, commit, conceal_framework_request),
        )
    )
    cases.append(
        refused(
            "commit-with-another-time",
            "A commit whose tau differs from the one the fold computes.",
            _corrupt(records, commit, lambda p: p.update(tau=[10**6, 0])),
        )
    )
    cases.append(
        refused(
            "commit-with-other-deliveries",
            "A commit whose deliveries differ from the fold's.",
            _corrupt(records, commit, lambda p: p.update(deliveries=[[["X", "y"]]])),
        )
    )
    cases.append(
        refused(
            "call-with-another-batch",
            "A call record whose batch position is not the one the fold builds.",
            _corrupt(records, call, lambda p: p.update(batch=[10**6, 0])),
        )
    )
    cases.append(
        refused(
            "checkpoint-state-differs",
            "A published checkpoint whose state digest differs from the fold's state.",
            _corrupt(
                records, cut, lambda p: p.update(state_digest="sha256:" + "0" * 64)
            ),
        )
    )
    cases.append(
        refused(
            "start-state-differs",
            "The initialized record names a state digest that is not the fold's initial state.",
            _corrupt(records, 0, lambda p: p.update(state_digest="sha256:" + "1" * 64)),
        )
    )
    cases.append(
        refused(
            "consequence-the-fold-did-not-produce",
            "A dropped-input record after the initialized record, which no operation produced.",
            [records[0], Record("run.dropped", {"id": "x"})],
        )
    )
    consequence = _first(records, "run.dynamic_instance")
    cases.append(
        refused(
            "consequence-missing",
            "The journal omits a consequence record that the fold produces.",
            [r for i, r in enumerate(records) if i != consequence],
        )
    )
    cases.append(
        refused(
            "commit-without-a-call",
            "A commit for an instance that has no call in flight.",
            [r for i, r in enumerate(records) if i != call],
        )
    )
    cases.append(
        refused(
            "unknown-record-type",
            "A record type that is not a contract 1.0 record type.",
            [records[0], Record("run.unknown", {})],
        )
    )
    mutations: list[tuple[str, str, int, Callable[[dict[str, object]], None]]] = [
        (
            "call-with-another-supplied-time",
            "run.called.t",
            call,
            lambda p: p.update(t=10**6),
        ),
        (
            "commit-with-other-added-instances",
            "run.committed.added",
            commit,
            lambda p: p.update(added=["unknown"]),
        ),
        (
            "commit-with-another-result-digest",
            "run.committed.result_digest",
            commit,
            lambda p: p.update(result_digest="sha256:" + "0" * 64),
        ),
    ]
    event = next(
        i
        for i, r in enumerate(records)
        if r.record_type == "run.framework_event" and "cut" in r.payload
    )
    mutations.append(
        (
            "framework-event-with-another-cut",
            "run.framework_event.cut",
            event,
            lambda p: p.update(cut={"time": 10**6, "components": {}}),
        )
    )
    initialized = _first(records, "run.instance_initialized")
    for member, value in (
        ("group", "unknown"),
        ("name", "another"),
        ("config", {"changed": True}),
        ("add_time", 10**6),
    ):
        mutations.append(
            (
                f"instance-initialized-with-another-{member}",
                f"run.instance_initialized.{member}",
                initialized,
                lambda p, key=member, changed=value: p.update({key: changed}),
            )
        )
    for name, member, at, mutate in mutations:
        cases.append(
            refused(
                name,
                f"The checked member {member} differs from the fold.",
                _corrupt(records, at, mutate),
            )
        )
    # Decisions are checked structurally and against known state, without
    # recomputing whether the live safe time would have chosen them.
    for driver, member in ((retired, "removed"), (parked_runs[0], "released")):
        sound = driver
        at = next(i for i, r in enumerate(driver.records) if r.payload.get(member))
        for suffix, value in (
            ("unknown", ["unknown"]),
            (
                "duplicate",
                list(cast(Sequence[str], driver.records[at].payload[member])) * 2,
            ),
        ):
            cases.append(
                refused(
                    f"settle-{member}-{suffix}",
                    f"A settle decision names {suffix} {member} entries.",
                    _corrupt(
                        driver.records, at, lambda p, v=value: p.update({member: v})
                    ),
                )
            )
        for suffix, patch in (
            ("wrong-kind", {"kind": "checkpoint"}),
            ("with-position", {"position": [1, 0]}),
            ("empty", {"removed": [], "released": []}),
            ("extra-member", {"unknown": True}),
        ):
            cases.append(
                refused(
                    f"settle-{member}-{suffix}",
                    "A settle must name at least one decision at a settle with null position.",
                    _corrupt(driver.records, at, lambda p, v=patch: p.update(v)),
                )
            )
    sound = parked_runs[2]
    records = sound.records
    call = next(
        i
        for i, r in enumerate(records)
        if r.record_type == "run.called" and r.payload["instance"] == "t-1"
    )
    commit = next(
        i
        for i, r in enumerate(records)
        if r.record_type == "run.committed" and r.payload["instance"] == "t-1"
    )
    premature = Record(
        "run.framework_event",
        {
            "kind": "settle",
            "position": None,
            "elapsed": {},
            "removed": ["t-1"],
            "released": [],
            "cut": None,
        },
    )
    for suffix, at in (("before-pending-input", call), ("with-call-in-flight", commit)):
        cases.append(
            refused(
                "settle-removal-" + suffix,
                "A recorded removal must respect known pending inputs and open calls.",
                [*records[:at], premature],
            )
        )
    cases.append(
        _busy_case(
            "busy-call-with-an-input-at-its-batch",
            "Busy placement (S7 7.8.4 item 6): S's output reaches J at (3, 1), before "
            "the batch (5, 0) of J's busy measured call, so the busy rule cannot move it: "
            "safe time excludes such an input, and the fold refuses J's commit. (S "
            "published w = 3 and committed d = 0, which replay verification refuses too, "
            "S7 7.8.4 item 3; this file folds only.)",
            0,
        )
    )
    documents["fold-1-3.json"] = {
        "description": "S7 7.8.1: sequences that apply refuses. The records are those of a sound "
        "attempt with one record changed or removed; the fold stops at the first record "
        "that does not match.",
        "chapter": "spec/S7-persistence.md section 7.8",
        "status": documents["fold-1-1.json"]["status"],
        "layout": layout,
        "cases": cases,
    }

    # fold-1-4: directed delivery.
    cases = []
    source = _scheduling("scheduling-1-v12.json", "instance-receiver-and-sender")
    directed = Driver(source, seed=2, workers=2).run()
    cases.append(
        _good(
            "directed-outputs",
            directed,
            "A commit whose outputs name a receiver: the fold routes them as the "
            "record says, with the current record form (S7 7.4.4).",
        )
    )
    cases.append(
        _good(
            "directed-outputs-under-digest-recording",
            Driver(source, seed=2, workers=2, full=False).run(),
            "The value of a directed output is a digest while its receiver stays in "
            "clear (S7 7.6.1), and the fold reproduces the delivery.",
            full=False,
        )
    )
    predicted = _scheduling("scheduling-1-v12.json", "predicted-instance")
    ahead = next(
        driver
        for driver in (
            Driver(predicted, seed=seed, workers=2, cut_every=1).run()
            for seed in range(32)
        )
        if any("'receiver': '" in str(state["feed"]) for _, state in driver.cuts)
    )
    index, state = next(
        (at, state) for at, state in ahead.cuts if "'receiver': '" in str(state["feed"])
    )
    cut_digest = cast(str, ahead.records[index].payload["state_digest"])
    cases.append(
        _good(
            "a-directed-feed-entry-in-a-checkpoint",
            ahead,
            "A sender commits an output for a dynamic instance that does not exist yet: the "
            "checkpoints up to the add hold it in the feed, at framework state "
            "version 1.",
        )
    )
    case = {
        "name": "continue-from-a-directed-feed-entry",
        "note": "The same attempt continued from a checkpointed state: the dynamic instance, added "
        "after the cut, receives the output of the feed entry.",
        "input": {
            **vector_input(
                ahead,
                records=[
                    Record(ATTEMPT_STARTED, {"state_digest": cut_digest}),
                    *ahead.records[index + 1 :],
                ],
            ),
            "start_state": state,
        },
    }
    case["expected"] = fold_case(cast(Mapping[str, object], case["input"]))
    assert case["expected"] == check_replay(ahead)
    cases.append(case)
    refused_run = Driver(
        _scheduling("scheduling-1-v8.json", "output-receiver-unknown"),
        seed=1,
        workers=1,
    ).run()
    cases.append(
        _good(
            "a-receiver-without-a-connection",
            refused_run,
            "A result that names a receiver with no connection from the port is "
            "refused (S4 4.5.5 check 8): the rejected record keeps the receiver and "
            "the output is not committed.",
        )
    )
    commit = _first(directed.records, "run.committed")
    while not _directed(directed.records[commit]):
        commit = _first(directed.records, "run.committed", commit + 1)

    def another_receiver(payload: dict[str, object]) -> None:
        result = cast(dict[str, object], payload["result"])
        for output in cast(list[dict[str, object]], result["outputs"]):
            if output.get("receiver") is not None:
                output["receiver"] = "t-1"

    cases.append(
        {
            "name": "commit-with-another-receiver",
            "note": "A commit whose output names another receiver than the one its "
            "deliveries were made for.",
            "input": vector_input(
                directed,
                records=_corrupt(directed.records, commit, another_receiver)[
                    : commit + 1
                ],
            ),
        }
    )
    cases[-1]["expected"] = fold_case(cast(Mapping[str, object], cases[-1]["input"]))
    assert "error" in cast(Mapping[str, object], cases[-1]["expected"])
    documents["fold-1-4.json"] = {
        "description": "S7 7.8: directed delivery (S3 3.3 item 5): outputs that name a "
        "receiver in commits and rejected results, digest recording, and a framework state "
        "that holds a directed feed entry.",
        "chapter": "spec/S7-persistence.md section 7.8",
        "status": documents["fold-1-1.json"]["status"],
        "layout": layout,
        "cases": cases,
    }
    from tests.support.replay_vectors import document

    documents["fold-1-5.json"] = document(layout)
    driver = _recording_driver()
    case = _good(
        "recording-position",
        driver,
        "Ordered selections advance the cursor.",
    )
    expected = cast(Mapping[str, object], case["expected"])
    assert cast(Mapping[str, object], expected["state"])["recording_positions"] == {
        "api.test": 2
    }
    idle = {"instances": {"A": {}}}
    initial: dict[str, tuple[TimerSet, ...]] = {"A": ()}
    _, premature = Fold.fresh(spec_from_json(idle), initial).step({})
    tied = {**idle, "checkpoints": [10], "end_time": 10}
    digest = Fold.fresh(spec_from_json(tied), initial).digest()
    tie_input = {
        "lock": tied,
        "records": [
            {
                "record_type": INITIALIZED,
                "record_version": 1,
                "payload": {"timers": {"A": []}, "state_digest": digest},
            },
            *(
                {
                    "record_type": record.record_type,
                    "record_version": 1,
                    "payload": record.payload,
                }
                for record in premature
            ),
        ],
    }
    tie_error = fold_case(tie_input)
    assert "error" in tie_error
    documents["fold-1-6.json"] = {
        "description": "S7B 7B.5: ordered positions and cache occurrences are framework state.",
        "chapter": "spec/S7B-record-formats.md section 7B.5",
        "status": documents["fold-1-1.json"]["status"],
        "layout": layout,
        "cases": [
            case,
            {
                "name": "quiescence-before-checkpoint-at-end",
                "note": "The checkpoint at the logical end time is still pending.",
                "input": tie_input,
                "expected": tie_error,
            },
            _good(
                "cache-position",
                _recording_driver(cache=True),
                "A cache advances the occurrence of a content even when the list indices are nonconsecutive.",
            ),
        ],
    }
    return documents


def _directed(record: Record) -> bool:
    result = cast(Mapping[str, object], record.payload["result"])
    outputs = cast(Sequence[Mapping[str, object]], result["outputs"])
    return any(output.get("receiver") is not None for output in outputs)


def _inline(value: object) -> str | None:
    """A short one-line form of a value that holds no objects, or None."""
    if isinstance(value, dict):
        return None
    if isinstance(value, list):
        parts = [_inline(item) for item in value]
        if any(part is None for part in parts):
            return None
        line = "[" + ", ".join(cast(list[str], parts)) + "]"
        return line if len(line) <= 90 else None
    return json.dumps(value, ensure_ascii=False)


def _dump(value: object, depth: int) -> str:
    line = _inline(value)
    if line is not None:
        return line
    pad = "  " * (depth + 1)
    if isinstance(value, dict):
        items = [
            f"{pad}{json.dumps(key)}: {_dump(item, depth + 1)}"
            for key, item in value.items()
        ]
        return "{\n" + ",\n".join(items) + "\n" + "  " * depth + "}"
    assert isinstance(value, list)
    items = [pad + _dump(item, depth + 1) for item in value]
    return "[\n" + ",\n".join(items) + "\n" + "  " * depth + "]"


def render(document: Mapping[str, object]) -> str:
    """The file text: JSON with short arrays of scalars on one line."""
    return _dump(document, 0) + "\n"


def main(argv: Sequence[str]) -> int:
    target = Path(argv[1]) if len(argv) > 1 else VECTOR_DIRECTORY
    for name, document in files().items():
        (target / name).write_text(render(document), encoding="utf-8")
        print(name, len(cast(list, document["cases"])), "cases")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
