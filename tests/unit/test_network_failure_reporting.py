"""Network failure paths preserve network divergence and optional report members."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest

from awere.attempt.bodies import NetworkBodies
from awere.attempt.captures import Captures
from awere.attempt.catchup import Replay, Script
from awere.attempt.catchup_run import CatchUpRunner, Diverged, diverged_reason
from awere.attempt.controller import RunController
from awere.attempt.hosts import HostFailure, Restored, RestoreRefused
from awere.attempt.records import FAILURE, NETWORK
from awere.base.refusal import Refusal
from awere.component_conformance.harness import Execution, Variant
from awere.network.attempt import Fenced
from awere.network.replay import BODY_DIGEST
from awere.runs.history import RunHistory
from awere.runs.network import failed_conditions
from awere.schedule.model import CallRequest, Result
from tests.support.cli_documents import check as check_document
from tests.unit.test_network_recovery import _Source, settled

REQUEST = CallRequest("a", "e1", 0, None, (), (), None, None)


def controller(missed: int = 1) -> Any:
    """A controller whose catch-up runner launches a host that fails its call."""
    made = cast(Any, object.__new__(RunController))
    made.network = SimpleNamespace(
        begin=AsyncMock(),
        end=AsyncMock(),
        fenced={"e1": Fenced(missed=missed)},
        ignore={},
        serves=lambda name: True,
    )
    made.bodies = NetworkBodies(
        cast(Any, SimpleNamespace(get=lambda ref: b"")), full=True
    )
    made.pool = SimpleNamespace(
        call=AsyncMock(side_effect=HostFailure("component_error", "connection failed"))
    )
    made.slots = {}
    made.records = []
    made.script = Script("a", steps=[Replay(REQUEST, Result(t_end=0))])
    made.catch_up = CatchUpRunner(
        store=cast(Any, None),
        attempt_id="1",
        policy=cast(Any, None),
        policy_of=cast(Any, None),
        pool=cast(Any, made.pool),
        slots=made.slots,
        dynamic_instances={},
        captures=cast(Any, SimpleNamespace(exchanges=lambda name: {})),
        bodies=made.bodies,
        network=cast(Any, made.network),
        journal=cast(Any, made.records.extend),
        launch=AsyncMock(return_value=object()),
        terminate=AsyncMock(),
    )
    cast(Any, made.catch_up).script = lambda name, stop: made.script
    made.call_sequence = {"a": 2}
    return made


@pytest.mark.parametrize("retry", [False, True])
def test_host_failure_after_a_missed_catch_up_request_prefers_divergence(
    retry: bool,
) -> None:
    made = controller()
    if retry:
        outcome = asyncio.run(made._retry("a", REQUEST, 1, 0, "failure"))
        assert outcome.diverged is not None and outcome.failure is None
        assert "not deterministic" in diverged_reason("a", outcome.diverged).why
        made.fold = object()
        made.views = None
        made.not_deterministic = set()
        made.attempt_id = "1"
        made.store = SimpleNamespace(update_attempt=lambda *args: None)
        made.open = {}
        holds = []
        made._hold_decision = lambda reason, **kwargs: (reason, kwargs)
        made._act_hold_or_end = lambda *args, **kwargs: holds.append((args, kwargs))
        asyncio.run(made._complete(outcome))
        assert made.not_deterministic == {"a"}
        reason, options = holds[0][0][1]
        assert reason.code == "replay_diverged" and options == {"resumable": False}
        assert holds[0][1] == {"kind": "diverged"}
    else:
        with pytest.raises(Diverged, match="1 network request"):
            asyncio.run(made.catch_up.execute("a", made.script))
    assert made.records[-1].payload["phase"] == "diverged"
    assert not made.network.fenced


def test_a_host_failure_without_a_network_miss_stays_a_failure() -> None:
    made = controller(missed=0)
    outcome = asyncio.run(made._retry("a", REQUEST, 1, 0, "failure"))
    assert outcome.failure is not None and outcome.diverged is None
    assert made.records[-1].payload["phase"] == "failed"


@pytest.mark.parametrize("preset", ["hold", "unattended", "strict"])
def test_recording_miss_ends_without_retry_hold_or_checkpoint(
    tmp_path: Path, preset: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from awere.runs import open_run
    from tests.support.run_runs import pool_for, start_scenario
    from tests.unit.test_runs_fakes import FAMILIES

    async def drive():
        scenario = FAMILIES["graph"](1)
        pool = pool_for(scenario)
        controller = await start_scenario(
            tmp_path / "store", scenario, pool, preset=preset
        )

        async def miss(_host, request, *, tag):
            controller.network = cast(
                Any,
                SimpleNamespace(
                    recording_miss=SimpleNamespace(
                        source=request.component,
                        execution=request.execution,
                        detail="wrong request",
                    ),
                    fence_open=AsyncMock(),
                    shutdown=AsyncMock(),
                ),
            )
            controller._wake.set()
            await asyncio.Future()

        monkeypatch.setattr(pool, "call", miss)
        try:
            await asyncio.wait_for(controller.run(), 5)
        finally:
            controller.store.close()

    asyncio.run(drive())
    with open_run(tmp_path) as history:
        (attempt,) = history.attempts()
        assert attempt.state == "failed" and attempt.hold is None
        assert not history.checkpoints()
        [(sequence, failure)] = [
            (sequence, record.payload)
            for sequence, record in history.records(attempt)
            if record.record_type == FAILURE
        ]
        assert sequence and failure["code"] == "recording_miss" and failure["validity"]


@pytest.mark.parametrize("compare", [False, True])
@pytest.mark.parametrize("missed", [False, True])
def test_conformance_tolerates_a_network_divergence_even_when_the_handler_fails(
    compare: bool, missed: bool
) -> None:
    pool = SimpleNamespace(
        variant=Variant(),
        launch=AsyncMock(return_value=object()),
        call=AsyncMock(side_effect=HostFailure("component_error", "connection failed")),
        close=AsyncMock(),
        terminate=AsyncMock(),
    )
    made = cast(Any, object.__new__(Execution))
    made.pool = pool
    made.network = SimpleNamespace(
        launched=AsyncMock(),
        begin=AsyncMock(),
        end=AsyncMock(
            return_value="network request absent from records" if missed else None
        ),
    )
    made.launch = SimpleNamespace(instance="a")
    made.script = Script("a", steps=[Replay(REQUEST, Result(t_end=0))])
    made.handles, made.renamed = set(), {}
    outcome = asyncio.run(made.run(compare=compare))
    if missed and not compare:
        assert outcome.problem is None and outcome.calls == 1
    else:
        assert outcome.problem is not None
        assert (
            "absent from records" if missed else "connection failed"
        ) in outcome.problem
    made.network.end.assert_awaited_once_with("a", "e1", "failed")


@pytest.mark.parametrize("missed", [0, 1])
@pytest.mark.parametrize(
    "answer",
    [
        Restored(),
        RestoreRefused("author_code: author's refusal"),
        RestoreRefused("task_diverged: author's explicit refusal"),
        RestoreRefused(
            "task_diverged: re-executing task, the handler returned before the end of its log"
        ),
        RestoreRefused(
            "task_diverged: re-executing task, the handler raised NetworkError: AWERE network condition: task_diverged"
        ),
    ],
)
def test_a_request_outside_the_list_during_a_restore_is_task_diverged(
    missed: int, answer: Restored | RestoreRefused
) -> None:
    network = SimpleNamespace(
        begin=AsyncMock(),
        end=AsyncMock(),
        fenced={"restore-1": Fenced(missed=missed)},
        ignore={},
        serves=lambda name: True,
    )
    captures = Captures(
        cast(Any, SimpleNamespace(get_json=lambda ref: {})),
        "1",
        cast(Any, SimpleNamespace(restore=AsyncMock(return_value=answer))),
        cast(Any, SimpleNamespace(stored=lambda ref: b"")),
        cast(Any, network),
        full=True,
    )
    checkpoint = SimpleNamespace(name="cp", components={})
    result = asyncio.run(captures.restore("a", object(), {}, 0, cast(Any, checkpoint)))
    # S7 7.12.5: whoever sent it, and whatever the host then answered
    if missed:
        assert isinstance(result, Refusal) and result.code == "task_diverged"
    else:
        assert result is answer


def history(records: list[tuple[str, dict[str, Any]]]) -> RunHistory:
    made = object.__new__(RunHistory)
    made._source = cast(Any, _Source(records))
    made.path = Path("test-run")
    made.kind = "run_directory"
    return made


def test_failure_without_a_code_and_no_route_denial_fit_cli_documents() -> None:
    made = history(
        [
            (NETWORK, settled(1, "e1", route=None, code="no_route")),
            (
                FAILURE,
                {
                    "instance": "a",
                    "class": "component_error",
                    "message": "failed",
                    "code": None,
                    "position": {"failed_execution": "e1"},
                },
            ),
        ]
    )
    (failure,) = made.failed_calls()
    assert "code" not in failure
    assert failure["conditions"] == [{"code": "no_route", "network": 1}]
    from awere_sdk import runs

    summary = runs.Summary(
        format="awere.cli.summary",
        version=1,
        protect_data=False,
        kind="run_directory",
        run_id="r",
        lock_digest="sha256:" + "0" * 64,
        state="failed",
        end=None,
        holds=(),
        attempts=(),
        checkpoints=(),
        tags=(),
        origin=None,
        content_root=None,
        source_export_root=None,
        framework_version="test",
        framework_digest=None,
        rerun_of=None,
        completeness=None,
        warnings=None,
        notices=(),
        failed_calls=(runs.FailedCall.decode(json.dumps(dict(failure)).encode()),),
    )
    check_document(json.loads(summary.encode()))
    document = runs.RunResult(
        format="awere.cli.run",
        version=1,
        run_id="r",
        state="failed",
        path="p",
        lock_digest="sha256:" + "0" * 64,
        failures={
            "a": runs.Failure(
                class_="component_error",
                finder="host",
                message="failed",
                conditions=(runs.NetworkCondition(code="no_route", network=1),),
            )
        },
        logs={},
        counts=runs.RunCounts(batches=0, outputs=0, evidence=0),
        notices=(),
    )
    check_document(json.loads(document.encode()))


def test_successful_run_skips_reading_network_records() -> None:
    made = history([])

    def iterate(attempt: str, *, only: set[str]) -> Any:
        assert only == {FAILURE}
        return iter(())

    made._source.iterate = iterate  # ty: ignore[invalid-assignment]
    assert made.failed_calls() == ()


def test_conditions_stream_keeps_only_failed_pairs_and_settlements() -> None:
    consumed = []

    def payloads() -> Any:
        for number in range(100):
            consumed.append(number)
            yield settled(number, "e1" if number == 50 else "other", code="timeout")
        yield settled(101, "e1", code="timeout", source="b")
        yield settled(102, "e1", code="timeout", phase="intent")

    assert failed_conditions(payloads(), set()) == {} and consumed == []
    assert failed_conditions(payloads(), {("a", "e1")}) == {
        ("a", "e1"): ({"code": "timeout", "network": 50, "route": "api.test"},)
    }
    assert len(consumed) == 100


SENT = {"source_mode": "live", "address": "203.0.113.5"}
REPLY = {"status": 200, "headers": [], "body": {"object": "sha256:" + "0" * 64}}
DIGEST = {"status": 200, "headers": [], "body": {BODY_DIGEST: "sha256:" + "0" * 64}}


@pytest.mark.parametrize(
    ("settlement", "target", "counts"),
    [
        ({"resolved": True, "outcome": "ok", "response": REPLY}, "real", (0, 0, 0)),
        ({"resolved": False, "outcome": "timeout"}, "real", (1, 0, 0)),
        (
            {"resolved": True, "outcome": "not_delivered", "response": REPLY},
            "real",
            (0, 1, 0),
        ),
        ({"resolved": True, "outcome": "ok", "response": DIGEST}, "real", (0, 0, 1)),
        (
            {"resolved": True, "outcome": "not_delivered", "response": REPLY},
            "package",
            (0, 0, 0),
        ),
        (
            {
                "resolved": True,
                "outcome": "ok",
                "response": DIGEST,
                "source_mode": "recorded",
            },
            "real",
            (0, 0, 0),
        ),
    ],
)
def test_the_fence_counts_the_requests_a_repeat_would_send_again(
    settlement: dict[str, Any], target: str, counts: tuple[int, int, int]
) -> None:
    """S10 10.5 item 3: an unanswered request, one answered after the call failed and
    one whose answer is kept as a digest only would go out again; a request served
    from a list or answered by a package would not."""
    from awere.network.attempt import NetworkAttempt, _Open
    from awere.network.table import Route

    route = Route(0, "api.test", target=target, side_effects=True)
    network = SimpleNamespace(table=SimpleNamespace(routes=[route]))
    opened = _Open("a", None)
    payload = {"route": "api.test", "phase": "settled", **SENT, **settlement}
    NetworkAttempt._settles(cast(Any, network), opened, payload)
    assert (opened.unanswered, opened.late, opened.digested) == counts
    assert opened.uncertain == counts[0]  # the route has side effects
