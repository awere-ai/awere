"""SDK duties against the scheduler's checks, raw hosts that break them, and loading."""

from __future__ import annotations

import asyncio
import json
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any, cast

import pytest
from awere_sdk._load import ComponentLoadError, load_component, purge
from awere_sdk.canonical import parse_json_bytes

from awere.base.generated import host_protocol_1 as wire
from awere.base.launch.declarations import declarations_from_manifest
from awere.base.lock.manifest import Manifest
from awere.base.protocol.errors import ConnectionFailed
from awere.localrun.wire import advance_body, sched_result
from awere.schedule.engine import Scheduler
from awere.schedule.model import (
    ComponentDecl,
    Connection,
    ScheduleSpec,
    TimerSet,
)
from awere.schedule.model import (
    ReturnViolation as SchedViolation,
)
from tests.support.lock_fixtures import manifest as manifest_document
from tests.support.lock_fixtures import port
from tests.support.protocol import TEST_TIMEOUT, raw_connect, raw_start
from tests.support.schedule_harness import drive, summary
from tests.support.sdk_examples import ask_executor, turn_based_executor

# Duties hold under any legal scheduling (S4 4.14) -------------------------------------


@pytest.mark.parametrize("build", [turn_based_executor, ask_executor])
def test_results_are_legal_and_identical_under_any_bounds_and_order(
    example_path: None, build: Any
) -> None:
    """The scheduler checks every result (S4 4.5.5) and refuses a violation, so a
    run that completes shows that the SDK kept its duties for every bound."""
    reference = None
    for seed, bounds in [
        (None, "max"),
        (None, "min"),
        (1, "random"),
        (2, "random"),
        (3, "min"),
        (4, "max"),
    ]:
        executor = drive(build(), seed=seed, bounds=bounds)
        assert executor.violations == [], (seed, bounds)
        assert executor.scheduler.end is not None
        document = json.dumps(summary(executor), sort_keys=True)
        reference = reference or document
        assert document == reference, (seed, bounds)


# Raw hosts that break the duties are refused by the framework ---------------------------------


async def dispatch(
    framework: Any,
    scheduler: Scheduler,
    name: str,
    request: Any,
    failures: dict[str, wire.FailureBody],
) -> None:
    """One call as the runner makes it: the wire checks of the connection (S5
    5.14), then the scheduling checks of the scheduler (S4 4.5.5)."""
    try:
        answer = await framework.advance(advance_body(request))
    except ConnectionFailed as error:
        failures[name] = error.failure
        scheduler.fail(name, error.failure.class_)
        return
    try:
        scheduler.accept(name, sched_result(answer.answer.body))
    except SchedViolation as violation:
        failures[name] = wire.FailureBody(
            class_="protocol_violation",
            finder="framework",
            message=f"{violation.kind.value}: {violation.detail}",
        )
        scheduler.fail(name, violation.kind.value)


def violating_session(
    result: wire.AdvancedBody,
) -> tuple[dict[str, wire.FailureBody], Scheduler]:
    async def scenario() -> tuple[dict[str, wire.FailureBody], Scheduler]:
        spec = ScheduleSpec(
            instances=(ComponentDecl("a"), ComponentDecl("b")),
            connections=(Connection("b", "act", "a", "obs"),),
        )
        scheduler = Scheduler(spec, {"a": [TimerSet("t", 0)], "b": [TimerSet("x", 50)]})
        framework, raw, _ = await raw_connect()
        await raw_start(framework, raw)
        request = scheduler.build_call("a")
        assert request.bound == 50  # b may act at 50: a's bound is 50
        failures: dict[str, wire.FailureBody] = {}
        dispatching = asyncio.ensure_future(
            dispatch(framework, scheduler, "a", request, failures)
        )
        call = await raw.recv_kind("advance")
        await raw.send("advanced", result, re=call.id)
        await dispatching
        return failures, scheduler

    return asyncio.run(asyncio.wait_for(scenario(), TEST_TIMEOUT))


def out(port_name: str = "act", **fields: Any) -> wire.Output:
    return wire.Output(port=port_name, value=1, **fields)


@pytest.mark.parametrize(
    ("result", "reason"),
    [
        (wire.AdvancedBody(t_end=60), "t_end_beyond_bound"),
        (wire.AdvancedBody(t_end=50, outputs=(out(),)), "output_at_bound_time"),
        (
            wire.AdvancedBody(
                t_end=10, timers=wire.TimerChanges(set=(wire.Timer(at=5, id="early"),))
            ),
            "timer_before_t_end",
        ),
        (wire.AdvancedBody(t_end=0, end=wire.End(outcome="x", reason="")), None),
    ],
)
def test_a_result_that_breaks_the_scheduling_duties_is_refused(
    result: wire.AdvancedBody, reason: str | None
) -> None:
    failures, scheduler = violating_session(result)
    if reason is None:
        assert failures == {} and scheduler.end is None
        return
    assert (
        failures["a"].class_ == "protocol_violation"
        and failures["a"].finder == "framework"
    )
    assert reason in failures["a"].message
    assert scheduler.end is not None and scheduler.end.condition == "failure"
    assert scheduler.end.violations == {"a": 1}


@pytest.mark.parametrize(
    ("result", "code"),
    [
        (wire.AdvancedBody(), "end_time_invalid"),  # a model component returns t_end
        (
            wire.AdvancedBody(
                t_end=1,
                timers=wire.TimerChanges(
                    set=(wire.Timer(at=5, id="x"), wire.Timer(at=6, id="x"))
                ),
            ),
            "timers_invalid",
        ),
        (
            wire.AdvancedBody(t_end=1, outputs=(out(request_id="r"),)),
            "request_id_invalid",
        ),
        (wire.AdvancedBody(t_end=1, outputs=(out("obs"),)), "output_port_invalid"),
    ],
)
def test_a_result_that_breaks_the_wire_duties_is_refused_before_the_scheduler(
    result: wire.AdvancedBody, code: str
) -> None:
    failures, scheduler = violating_session(result)
    assert failures["a"].class_ == "protocol_violation"
    assert failures["a"].message.startswith(f"{code}:")
    assert scheduler.end is not None and scheduler.end.condition == "failure"


# Loading ------------------------------------------------------------------------------------
#
# The SDK reads no manifest: it derives the declarations from the class (the manifests
# that the framework locks are compared with what `hello` restates, in
# `test_pack_command.py` and `test_sdk_end_to_end.py`). What the class itself refuses at
# the moment it is made (removed declarations, a missing handler, a port name used
# twice) is in `packages/awere-sdk/tests/test_engine.py`
# (`test_declarations_that_break_the_contract_are_refused_when_the_class_is_made`).

HEAD = (
    "import awere_sdk as sdk\n"
    "Anything = sdk.alias('test.any', '1.0', sdk.JsonValue)\n"
    "class C(sdk.Component[Anything, None]):\n"
    "    def initialize(self, ctx, config): return None\n"
)
GOOD = (
    HEAD + "    inp = sdk.In(Anything, name='in')\n"
    "    out = sdk.Out(Anything)\n"
    "    @inp.handler\n"
    "    def handle(self, ctx, input): pass\n"
)


def package(tmp_path: Path, source: str) -> str:
    root = tmp_path / "pkg"
    root.mkdir(exist_ok=True)
    (root / "comp.py").write_text(source)
    sys.path.insert(0, str(root))
    return "comp:C"


@pytest.fixture(autouse=True)
def _clean_modules() -> Iterator[None]:
    saved = list(sys.path)
    yield
    sys.path[:] = saved
    purge("comp")


def test_a_component_loads_and_its_manifest_comes_from_its_class(
    tmp_path: Path,
) -> None:
    loaded = load_component(package(tmp_path, GOOD))
    assert loaded.manifest["entry"] == "comp:C" and loaded.root is None
    ports = cast(list[dict[str, Any]], loaded.manifest["ports"])
    assert [p["name"] for p in ports] == ["in", "out"]


def test_a_source_with_only_timer_handlers_loads(tmp_path: Path) -> None:
    """A world that is driven by its timers alone has no input handler (S2 2.4)."""
    source = (
        HEAD + "    tick = sdk.Timer()\n"
        "    @tick.handler\n"
        "    def on_tick(self, ctx, event): pass\n"
    )
    loaded = load_component(package(tmp_path, source))
    assert loaded.manifest["entry"] == "comp:C"


def test_an_advance_that_takes_the_batch_loads_without_handlers(
    tmp_path: Path,
) -> None:
    source = (
        HEAD + "    inp = sdk.In(Anything, name='in')\n"
        "    def advance(self, ctx, batch): pass\n"
    )
    loaded = load_component(package(tmp_path, source))
    assert loaded.manifest["entry"] == "comp:C"


@pytest.mark.parametrize(
    ("source", "message"),
    [
        (
            HEAD + "    inp = sdk.In(Anything, name='in')\n",
            "has no handler for port 'in'",
        ),
        (
            GOOD + "    @inp.handler\n    def again(self, ctx, input): pass\n",
            "has two handlers",
        ),
        (
            GOOD + "    def advance(self, ctx, batch): pass\n",
            "advance\\(\\), which replaces the SDK's dispatcher, so these handlers",
        ),
        (
            HEAD + "    tick = sdk.Timer()\n"
            "    @tick.handler\n"
            "    def on_tick(self, ctx, event): pass\n"
            "    def advance(self, ctx, batch): pass\n",
            "these handlers would never run: timer",
        ),
        (
            HEAD.replace("sdk.Component[Anything, None]", "sdk.Component")
            + "    pass\n",
            "C has no configuration schema",
        ),
    ],
)
def test_a_class_with_inconsistent_declarations_does_not_load(
    tmp_path: Path, source: str, message: str
) -> None:
    package(tmp_path, source)
    with pytest.raises(ComponentLoadError, match=message):
        load_component("comp:C")


def test_loading_failures(tmp_path: Path) -> None:
    with pytest.raises(ComponentLoadError, match="not 'module:Class'"):
        load_component("nocolon")
    with pytest.raises(ComponentLoadError, match="cannot import") as missing:
        load_component("no_such_module_anywhere:C")
    # The host names its interpreter and the fix (docs/reference/choose-a-host-interpreter.md).
    assert sys.executable in str(missing.value)
    assert (
        "Activate the environment that has the component's dependencies or set "
        "launch.environment.PATH in the run spec." in str(missing.value)
    )
    package(tmp_path, GOOD)
    with pytest.raises(ComponentLoadError, match="has no"):
        load_component("comp:Missing")
    with pytest.raises(ComponentLoadError, match="does not resolve inside"):
        load_component("comp:C", bundle=tmp_path)  # the module is in `pkg/`
    sys.path.pop(0)
    purge("comp")


def test_hello_declarations_restate_the_manifest() -> None:
    document = manifest_document(
        [port("in", "in"), port("out", "out")],
        entry="comp:C",
        snapshot=False,
        lookahead="1/4",
        deterministic=False,
    )
    manifest = Manifest.from_document(document)
    declarations = declarations_from_manifest(manifest, 10**9)
    assert declarations.lookahead == 250_000_000
    # The bootstrap states the run's timebase: the lookahead is exact at R (S5 5.2.2).
    assert declarations_from_manifest(manifest, 12).lookahead == 3
    # A component that is not deterministic is not retried by default (S2 2.3).
    assert declarations.retry == "none"
    assert [p.name for p in declarations.ports] == ["in", "out"]
    assert declarations.snapshot is False and declarations.category == "causal"
    plain = manifest_document(
        [port("in", "in"), port("out", "out")], entry="comp:C", snapshot=False
    )
    plain_declarations = declarations_from_manifest(
        Manifest.from_document(plain), 10**9
    )
    assert plain_declarations.retry == "single_step"
    assert plain_declarations.lookahead == 0
    # The lock records the manifest document unchanged: the document round-trips.
    assert parse_json_bytes(json.dumps(document).encode()) == document


def test_snapshot_search_spans_gzip_members(tmp_path: Path) -> None:
    import gzip
    from unittest.mock import Mock

    from awere.attempt.snapshots import BinaryEntry
    from awere.component_conformance.harness import Execution
    from awere.storage.objects.store import LocalObjectStore

    pool = Mock()
    pool.objects = LocalObjectStore(tmp_path)
    packed = gzip.compress(b"execution-") + gzip.compress(b"handle")
    ref = pool.objects.put(packed)
    entry = BinaryEntry(ref.locator, len(packed), "application/gzip")
    check = Execution(pool, Mock(), Mock())
    assert check._handle_in(entry, ["execution-handle"]) == "execution-handle"
