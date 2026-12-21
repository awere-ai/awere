"""Independent runs can finish out of order without changing their report."""

import asyncio
from pathlib import Path
from unittest.mock import Mock

import pytest

from awere.component_conformance.checks import Settings, _Suite
from awere.component_conformance.jobs import Slots
from awere.component_conformance.report import PASS, ComponentReport
from awere.component_conformance.signature import empty_signature


def test_parallel_results_keep_the_serial_text_and_json_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def exercise(limit: int) -> tuple[ComponentReport, list[str]]:
        report = ComponentReport(("subject",))
        settings = Settings(
            ("subject",),
            frozenset({"bound_invariance", "policy_invariance"}),
            {},
            1,
            tmp_path,
            thorough=True,
        )
        suite = _Suite({}, Mock(), settings, report)
        suite.lock = Mock(instances={})
        suite.slots = Slots(limit)
        base = Mock(state="succeeded", hold=None)
        base.trajectory.to_json.return_value = empty_signature()
        eager_finished = asyncio.Event()
        events = []

        async def run(role, engineering):
            events.append(f"start {role}")
            if limit > 1 and role == "smallest-bounds":
                await asyncio.wait_for(eager_finished.wait(), 2)
            if role == "eager-advance":
                eager_finished.set()
            events.append(f"finish {role}")
            return base

        async def replay(run):
            events.append("replays")
            results = ComponentReport(("subject",))
            results.add("determinism", "subject", PASS)
            return results

        monkeypatch.setattr(suite, "run_variant", run)
        monkeypatch.setattr(suite, "replays", replay)
        await suite.after_baseline(base, processes=1)
        return report, events

    serial, serial_events = asyncio.run(exercise(1))
    parallel, parallel_events = asyncio.run(exercise(3))
    assert serial_events == [
        "start smallest-bounds",
        "finish smallest-bounds",
        "start middle-bounds",
        "finish middle-bounds",
        "start eager-advance",
        "finish eager-advance",
        "replays",
    ]
    assert parallel_events.index("finish eager-advance") < parallel_events.index(
        "finish smallest-bounds"
    )
    assert parallel.to_json() == serial.to_json()
    assert parallel.format(verbose=True) == serial.format(verbose=True)
    assert list(parallel.runs) == list(serial.runs)
