"""Replay verification vectors, S7 7.8.4; generated with the fold vectors."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator, Mapping, Sequence
from copy import deepcopy
from typing import cast

from awere.attempt.fold import Fold
from awere.attempt.history import replay_attempt
from awere.attempt.records import (
    CALL,
    CATCH_UP,
    COMMIT,
    FAILURE,
    FRAMEWORK_EVENT,
    INITIALIZED,
    NETWORK,
    RETRY,
    Record,
    RecordError,
    encode_timers,
    written_version,
)
from awere.attempt.specdoc import spec_document
from awere.base.canonical import (
    JsonValue,
    canonical_bytes,
    canonical_json_bytes,
    sha256_text,
)
from awere.network.policy import request_document
from awere.schedule.model import (
    ComponentDecl,
    DurationSource,
    End,
    Output,
    Result,
    ScheduleSpec,
    TimerSet,
    WakeOnTimers,
)
from awere.storage.record_roles import require_version
from awere.values.common import CitedObjectReference
from tests.support.schedule_harness import spec_from_json


class VectorSource:
    """In-memory history with a scheduling spec and a lock holding the timebase."""

    objects = None

    def __init__(self, case: Mapping[str, object]) -> None:
        self.lock = cast(Mapping[str, object], case["lock"])
        rows = cast(Sequence[Mapping[str, object]], case["records"])
        self.versions = [cast(int, row["record_version"]) for row in rows]
        self.records = [
            Record(
                cast(str, row["record_type"]),
                cast(Mapping[str, object], row["payload"]),
            )
            for row in rows
        ]
        self.attempt: dict[str, object] = {
            "spec": spec_document(spec_from_json(self.lock)),
            "recording": {"messages": "full" if case.get("full", True) else "digest"},
            "lock": {
                "scheme": "object",
                "locator": "vector-lock",
                "digest": None,
                "media_type": None,
                "size": None,
            },
        }

    def attempts(self) -> list[tuple[str, dict[str, object]]]:
        return [("vector", self.attempt)]

    def iterate(self, attempt_id: str, start: int = 1) -> Iterator[tuple[int, Record]]:
        for sequence, record in enumerate(self.records[start - 1 :], start):
            try:
                require_version(record.record_type, self.versions[sequence - 1])
            except ValueError as error:
                raise RecordError(str(error)) from error
            yield sequence, record

    def get_json(self, cited_object: CitedObjectReference) -> JsonValue:
        return cast(JsonValue, dict(self.lock))


def replay_case(case: Mapping[str, object]) -> dict[str, object]:
    source = VectorSource(case)
    try:
        replayed = replay_attempt(source, "vector", source.attempt)
    except RecordError as error:
        return {"error": str(error)}
    assert replayed.fold is not None
    return {
        "digest": replayed.fold.digest(),
        "state": json.loads(canonical_bytes(replayed.fold.state())),
    }


def _settled(execution: str, number: int, cost: Mapping[str, object]) -> Record:
    headers = (("host", "route.test"),)
    request = request_document(("https", "route.test", 443), "GET", "/", headers, b"")
    transient = cost.get("outcome") == "timeout"
    contribution = cost.get("charge")
    interval = (
        contribution.get("interval") if isinstance(contribution, Mapping) else None
    )
    return Record(
        NETWORK,
        {
            "network": number,
            "phase": "settled",
            "recording_entry": None,
            "source": "A",
            "execution": execution,
            "source_execution": None,
            "t": 0,
            "route": "route.test",
            "authority": "https://route.test:443",
            "source_mode": "recorded" if cost.get("source_execution") else "live",
            "credential": None,
            "visibility": "full",
            "request": {
                "digest": sha256_text(canonical_json_bytes(request)),
                "method": "GET",
                "target": "/",
                "headers": [list(h) for h in headers],
                "body": None,
            },
            "response": None
            if transient
            else {"status": 200, "headers": [], "body": None},
            "outcome": "ok",
            "code": None,
            "resolved": not transient,
            "address": None,
            "wall": interval
            if interval is not None and not cost.get("source_execution")
            else [0, 0],
            "bytes": {"request": 0, "response": 0},
            **cost,
        },
    )


def _scenario(
    settlements: Sequence[Mapping[str, object]],
    charge: int,
    *,
    measured: bool = False,
    retry: bool = False,
    elapsed: int | None = None,
) -> dict[str, object]:
    spec = ScheduleSpec(
        instances=(
            ComponentDecl(
                "A",
                duration=DurationSource.MEASURED
                if measured
                else DurationSource.DECLARED,
                routes=True,
            ),
        )
    )
    initial = {"A": (TimerSet("go", 0),)}
    fold = Fold.fresh(spec, initial)
    records = [
        Record(
            INITIALIZED,
            {
                "timers": {"A": encode_timers(initial["A"])},
                "state_digest": fold.digest(),
            },
        )
    ]
    call = fold.call("A")
    records.extend(call.records)
    execution = call.request.execution
    if elapsed is not None:
        # Retain this publication even when its execution fails and is retried.
        records.append(
            Record(
                FRAMEWORK_EVENT,
                {
                    "kind": "settle",
                    "position": None,
                    "elapsed": {"A": elapsed},
                    "removed": [],
                    "released": [],
                    "cut": None,
                },
            )
        )
    if retry:
        records.extend(
            [
                _settled(
                    execution,
                    1,
                    {
                        "charge": {"interval": [0, 99000000000]}
                        if measured
                        else {"duration": "99"},
                    },
                ),
                Record(
                    FAILURE,
                    {
                        "failure": "failure-1",
                        "position": {"failed_execution": execution},
                    },
                ),
                Record(
                    RETRY,
                    {
                        "execution": execution + "/retry-1",
                        "failed": execution,
                        "failure": "failure-1",
                        "retry": 1,
                        "backoff": 0,
                    },
                ),
            ]
        )
        execution += "/retry-1"
    for number, settlement in enumerate(settlements, 2 if retry else 1):
        records.append(_settled(execution, number, settlement))
    offered = fold.offer(
        "A",
        Result(None if measured else 0),
        execution=execution,
        measured_duration=5 if measured else None,
        charge=charge,
        elapsed={"A": 4} if measured else None,
    )
    assert offered.commit is not None
    records.extend(offered.records)
    case: dict[str, object] = {
        "verification": True,
        "lock": {
            "timebase": 10,
            "instances": {
                "A": {
                    "routes": True,
                    "duration": "measured" if measured else "declared",
                }
            },
        },
        "records": [
            {
                "record_type": r.record_type,
                "record_version": written_version(r),
                "payload": dict(r.payload),
            }
            for r in records
        ],
    }
    expected = replay_case(case)
    assert "error" not in expected, expected
    assert expected["digest"] == fold.digest()
    return case


def _concurrent() -> dict[str, object]:
    lock = {"timebase": 10, "instances": {"A": {"duration": "measured"}, "B": {}}}
    spec = spec_from_json(lock)
    timers = {name: (TimerSet("go", 0),) for name in ("A", "B")}
    fold = Fold.fresh(spec, timers)
    records = [
        Record(
            INITIALIZED,
            {
                "timers": {
                    name: encode_timers(value) for name, value in timers.items()
                },
                "state_digest": fold.digest(),
            },
        )
    ]
    a = fold.call("A")
    records.extend(a.records)
    b = fold.call("B", elapsed={"A": 4})
    records.extend(b.records)
    records.extend(
        fold.offer(
            "B", Result(0), execution=b.request.execution, elapsed={"A": 5}
        ).records
    )
    records.extend(
        fold.offer(
            "A", Result(None), execution=a.request.execution, measured_duration=5
        ).records
    )
    return {
        "verification": True,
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


def _removal_with_late_input(
    t_end: int, *, ended: bool = False, held: bool = False, full: bool = True
) -> dict[str, object]:
    """A named removal while a sender is in flight: legality is in the trajectory."""
    lock = {
        "timebase": 10,
        "instances": {
            "W": {
                "ports": {
                    "pop": "dynamic_instance_request",
                    "pop-reply": "dynamic_instance_reply",
                }
            },
            "A": {},
        },
        "dynamic_instances": [
            {
                "id": "t",
                "instance": {},
                "connections": [["A", "out", "$instance", "in"]],
                "max_instances": 1,
                "managers": ["W"],
            }
        ],
        "end_time": 20,
    }
    initial = {
        "W": (TimerSet("add", 1), TimerSet("remove", 4)),
        "A": (TimerSet("go", 2),),
    }
    fold = Fold.fresh(spec_from_json(lock), initial, full=full)
    records = [
        Record(
            INITIALIZED,
            {
                "timers": {n: encode_timers(ts) for n, ts in initial.items()},
                "state_digest": fold.digest(),
            },
        )
    ]
    call = fold.call("W")
    records.extend(call.records)
    offered = fold.offer(
        "W",
        Result(1, outputs=(Output("pop", {"kind": "add", "group": "t"}),)),
        execution=call.request.execution,
    )
    assert offered.commit is not None
    records.extend(offered.records)
    records.extend(
        fold.initialize_instance(
            offered.commit.added[0], (TimerSet("end", 1),) if ended or held else ()
        )
    )
    if ended or held:
        call = fold.call("t-1")
        records.extend(call.records)
        records.extend(
            fold.offer(
                "t-1",
                Result(1, end=End("done"))
                if ended
                else Result(1, wake_on=WakeOnTimers()),
                execution=call.request.execution,
            ).records
        )
    call = fold.call("W")
    records.extend(call.records)
    records.extend(
        fold.offer(
            "W", Result(call.request.t), execution=call.request.execution
        ).records
    )
    sender = fold.call("A")
    records.extend(sender.records)
    if held:
        records.extend(
            fold.offer(
                "A",
                Result(t_end, outputs=(Output("out", "held"),)),
                execution=sender.request.execution,
            ).records
        )
    call = fold.call("W")
    records.extend(call.records)
    records.extend(
        fold.offer(
            "W",
            Result(4, outputs=(Output("pop", {"kind": "remove", "instance": "t-1"}),)),
            execution=call.request.execution,
        ).records
    )
    settle = Record(
        FRAMEWORK_EVENT,
        {
            "kind": "settle",
            "position": None,
            "elapsed": {},
            "removed": ["t-1"],
            "released": [],
            "cut": None,
        },
    )
    if held:
        event, settled = fold.step()
        assert event is not None and settled[0] == settle
        records.extend(settled)
    else:
        # This is deliberately a recorded choice, not a new live safe-time decision.
        fold.apply(settle)
        records.append(settle)
        records.extend(
            fold.offer(
                "A",
                Result(t_end, outputs=(Output("out", "late"),)),
                execution=sender.request.execution,
            ).records
        )
    return {
        "verification": True,
        **({"full": False} if not full else {}),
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


def document(layout: Mapping[str, object]) -> dict[str, object]:
    cases: list[dict[str, object]] = []

    def good(name: str, given: dict[str, object]) -> dict[str, object]:
        cases.append(
            {
                "name": name,
                "note": "Valid journal, verified through replay_attempt.",
                "input": given,
                "expected": replay_case(given),
            }
        )
        return given

    def bad(
        name: str,
        given: Mapping[str, object],
        change: Callable[[list[dict[str, object]]], object],
        error: str,
    ) -> None:
        # A separate copy for every single mutation.
        mutated = deepcopy(dict(given))
        records = cast(list[dict[str, object]], mutated["records"])
        change(records)
        found = replay_case(mutated)
        assert error in str(found.get("error")), (name, found)
        cases.append(
            {
                "name": name,
                "note": "Altered journal; replay MUST refuse it.",
                "input": mutated,
                "expected": {"error": error},
            }
        )

    def payload(records: list[dict[str, object]], kind: str) -> dict[str, object]:
        return cast(
            dict[str, object],
            next(r["payload"] for r in records if r["record_type"] == kind),
        )

    good(
        "input-after-removal-position-arrives-after-settle", _removal_with_late_input(5)
    )
    for full in (True, False):
        given = _removal_with_late_input(2, held=True, full=full)
        assert "error" not in replay_case(given)
        good(
            "input-before-removal-position-held-until-settle-"
            + ("full" if full else "digest"),
            given,
        )
    good(
        "ended-retirement-does-not-wait-for-late-input",
        _removal_with_late_input(2, ended=True),
    )
    early = _removal_with_late_input(2)
    error = "arrived after t-1 was removed"
    assert error in str(replay_case(early).get("error"))
    cases.append(
        {
            "name": "input-before-removal-position-arrives-after-settle",
            "note": "The fold applies the recorded removal, but trajectory verification refuses the late input before it.",
            "input": early,
            "expected": {"error": error},
        }
    )

    declared = good(
        "declared-two-settlements",
        _scenario(
            [{"charge": {"duration": "1/3"}}, {"charge": {"duration": "1/3"}}], 7
        ),
    )
    bad(
        "wrong-charge",
        declared,
        lambda rs: payload(rs, COMMIT).__setitem__("charge", 8),
        "recorded charge 8, recomputed charge 7",
    )
    bad(
        "missing-charge",
        declared,
        lambda rs: payload(rs, COMMIT).pop("charge"),
        "recorded charge None, recomputed charge 7",
    )
    bad(
        "charge-without-settlements",
        declared,
        lambda rs: rs.__setitem__(
            slice(None), [r for r in rs if r["record_type"] != NETWORK]
        ),
        "recorded charge 7, recomputed charge 0",
    )
    zero = good(
        "transient-adds-nothing",
        _scenario(
            [
                {"outcome": "timeout", "charge": None},
                {"outcome": "failed", "charge": None},
            ],
            0,
        ),
    )
    bad(
        "explicit-zero-charge",
        zero,
        lambda rs: payload(rs, COMMIT).__setitem__("charge", 0),
        "recorded charge 0, recomputed charge 0",
    )
    fractional = good(
        "one-tick-charge", _scenario([{"charge": {"duration": "1/10"}}], 1)
    )
    bad(
        "missing-required-charge",
        fractional,
        lambda rs: payload(rs, COMMIT).__setitem__("charge", None),
        "recorded charge None, recomputed charge 1",
    )
    bad(
        "boolean-charge",
        fractional,
        lambda rs: payload(rs, COMMIT).__setitem__("charge", True),
        "recorded charge True, recomputed charge 1",
    )
    concurrent = good("call-and-other-commit-publish-elapsed", _concurrent())
    bad(
        "call-publication-above-d",
        concurrent,
        lambda rs: cast(dict, rs[2]["payload"]).__setitem__("elapsed", {"A": 6}),
        "published elapsed 6 exceeds committed measured_duration 5",
    )
    bad(
        "other-commit-publication-above-d",
        concurrent,
        lambda rs: payload(rs, COMMIT).__setitem__("elapsed", {"A": 6}),
        "published elapsed 6 exceeds committed measured_duration 5",
    )

    def after_commit(rs: list[dict[str, object]]) -> None:
        rs.append(
            {
                "record_type": FRAMEWORK_EVENT,
                "record_version": written_version(Record(FRAMEWORK_EVENT, {})),
                "payload": {
                    "kind": "settle",
                    "position": None,
                    "elapsed": {"A": 1},
                    "removed": [],
                    "released": [],
                    "cut": None,
                },
            }
        )

    bad(
        "elapsed-after-commit",
        concurrent,
        after_commit,
        "published elapsed 1, but no call in flight",
    )
    good(
        "tagged-critical-path",
        _scenario(
            [
                {
                    "charge": {"duration": "2"},
                    "task": {"id": "1", "sent": 1, "taken": 3},
                },
                {
                    "charge": {"duration": "3"},
                    "task": {"id": "1", "sent": 2, "taken": 4},
                },
            ],
            30,
        ),
    )
    good(
        "measured-groups-union",
        _scenario(
            [
                {"charge": {"interval": [0, 200000000]}},
                {"charge": {"interval": [100000000, 300000000]}},
                {"charge": {"interval": [0, 100000000]}, "source_execution": "old"},
            ],
            4,
        ),
    )
    measured = good(
        "measured-recorded-r-and-live",
        _scenario(
            [
                {"charge": {"interval": [0, 300000000]}},
                {"charge": {"interval": [0, 200000000]}, "source_execution": "old"},
            ],
            2,
            measured=True,
            elapsed=5,
        ),
    )
    bad(
        "wrong-measured-r",
        measured,
        lambda rs: payload(rs, COMMIT).__setitem__("charge", 5),
        "recorded charge 5, recomputed charge 2",
    )
    bad(
        "elapsed-above-d",
        measured,
        lambda rs: payload(rs, FRAMEWORK_EVENT).__setitem__("elapsed", {"A": 6}),
        "published elapsed 6 exceeds committed measured_duration 5",
    )
    bad(
        "commit-elapsed-above-d",
        measured,
        lambda rs: payload(rs, COMMIT).__setitem__("elapsed", {"A": 7}),
        "published elapsed 7 exceeds committed measured_duration 5",
    )
    bad(
        "elapsed-with-no-flight",
        measured,
        lambda rs: payload(rs, CALL).__setitem__("elapsed", {"A": 1}),
        "published elapsed 1, but no call in flight",
    )
    bad(
        "elapsed-for-unknown-instance",
        measured,
        lambda rs: payload(rs, FRAMEWORK_EVENT).__setitem__("elapsed", {"unknown": 1}),
        "call unknown: published elapsed 1, but no call in flight",
    )
    bad(
        "elapsed-for-declared-call",
        declared,
        lambda rs: payload(rs, COMMIT).__setitem__("elapsed", {"A": 1}),
        "published elapsed 1, but declared duration",
    )
    retried = good(
        "retry-charges-own-settlements",
        _scenario([{"charge": {"duration": "1"}}], 10, retry=True),
    )
    bad(
        "retry-before-failure",
        retried,
        lambda rs: rs.__setitem__(slice(3, 5), list(reversed(rs[3:5]))),
        "preceding failure failure-1 records None",
    )
    bad(
        "retry-missing-failure",
        retried,
        lambda rs: rs.__setitem__(
            slice(None), [r for r in rs if r["record_type"] != FAILURE]
        ),
        "preceding failure failure-1 records None",
    )
    bad(
        "retry-wrong-failure-execution",
        retried,
        lambda rs: cast(dict, payload(rs, FAILURE)["position"]).__setitem__(
            "failed_execution", "another"
        ),
        "preceding failure failure-1 records another",
    )
    bad(
        "retry-missing-control-record",
        retried,
        lambda rs: rs.__setitem__(
            slice(None), [r for r in rs if r["record_type"] != RETRY]
        ),
        "call in flight",
    )
    measured_retry = good(
        "measured-retry-retains-published-bound",
        _scenario([], 0, measured=True, retry=True, elapsed=5),
    )
    bad(
        "measured-retry-smaller-d",
        measured_retry,
        lambda rs: payload(rs, COMMIT).__setitem__("measured_duration", 4),
        "published elapsed 5 exceeds committed measured_duration 4",
    )

    def catch_up(phase: str = "finished") -> dict[str, object]:
        given = deepcopy(declared)
        rs = cast(list[dict[str, object]], given["records"])
        repeated = deepcopy(next(r for r in rs if r["record_type"] == NETWORK))
        repeated_payload = cast(dict[str, object], repeated["payload"])
        repeated_payload.update(
            network=len(rs) + 1,
            source="A",
            source_mode="recorded",
            source_execution=repeated_payload["execution"],
        )
        rs.extend(
            [
                {
                    "record_type": CATCH_UP,
                    "record_version": 1,
                    "payload": {
                        "instance": "A",
                        "phase": "started",
                        "snapshot": None,
                        "attempts": ["vector"],
                        "calls": 1,
                        "tag": "caught_up",
                    },
                },
                repeated,
                {
                    "record_type": CATCH_UP,
                    "record_version": 1,
                    "payload": {
                        "instance": "A",
                        "phase": phase,
                        "tag": "caught_up",
                        "executions": [repeated_payload["execution"]]
                        if phase == "finished"
                        else [],
                        **(
                            {
                                "execution": repeated_payload["execution"],
                                "differs": "outputs",
                            }
                            if phase == "diverged"
                            else {}
                        ),
                    },
                },
            ]
        )
        return given

    for phase in ("finished", "failed", "diverged"):
        repeated = good(
            f"catch-up-{phase}-repeats-committed-execution", catch_up(phase)
        )

        def outside_interval(rs: list[dict[str, object]]) -> None:
            rs.append(deepcopy(rs[-2]))

        bad(
            f"settlement-after-catch-up-{phase}",
            repeated,
            outside_interval,
            "settlement sequence",
        )
    repeated = catch_up()
    bad(
        "another-instance-catch-up-does-not-hide-late-settlement",
        repeated,
        lambda rs: cast(dict, rs[-3]["payload"]).__setitem__("instance", "B"),
        "settlement sequence",
    )

    def late(rs: list[dict[str, object]]) -> None:
        rs.append(deepcopy(next(r for r in rs if r["record_type"] == NETWORK)))

    bad("settlement-after-commit", declared, late, "settlement sequence")
    bad("transient-settlement-after-commit", zero, late, "settlement sequence")
    return {
        "description": "S7 7.8.4 replay verification: charge C and R, settlement fence, published elapsed bound, and failure before retry.",
        "chapter": "spec/S7-persistence.md section 7.8.4",
        "status": "Normative.",
        "layout": {
            **layout,
            "input": str(layout["input"])
            + " verification: true selects replay_attempt; lock.timebase gives ticks per second.",
        },
        "cases": cases,
    }
