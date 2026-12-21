"""Measured progress is journaled and replayable across real host processes (S4 4.8)."""

from __future__ import annotations

import asyncio
import json
import shutil
from collections.abc import Mapping
from pathlib import Path
from typing import Any, cast

import pytest

from awere.attempt.records import CALL, COMMIT
from awere.attempt.values import AttemptEngineering
from awere.image.store import Store
from awere.localrun.hosts import ProcessHost, ProcessHosts
from awere.localrun.run import run_local
from tests.support import format_schemas
from tests.support.packing import pack_sdk
from tests.support.sandbox_image import install_host_image, needs_bubblewrap
from tests.support.sdk_examples import SOURCE, local_resolver

COMPONENT = """import time
from dataclasses import dataclass
import awere_sdk as sdk
from fixture_schemas import ExampleConfigRoot as Config

@dataclass
class State:
    slow: bool
    calls: int = 0

class Measured(sdk.Component[Config, State]):
    duration_source = "measured"
    tick = sdk.Timer()

    def initialize(self, ctx: sdk.Context, config: Config) -> State:
        ctx.set_timer(self.tick, after=0)
        return State(config.name == "slow")

    @tick.handler
    def on_tick(self, ctx: sdk.Context, event: sdk.TimerEvent) -> None:
        time.sleep(0.5 if self.state.slow else 0.02)
        self.state.calls += 1
        ctx.evidence({"calls": self.state.calls})
        if self.state.calls == 2:
            ctx.end("done")
        else:
            ctx.set_timer(self.tick, after="1/1000")
"""


def overlap_the_first_calls(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Makes the progress of a call in flight visible to the journal whatever the
    hosts' start-up takes: the first call of `slow` is sent once that of `fast` is, and
    the answer of `fast` is taken once the call of `slow` has been in flight for a tick,
    so that the record of `fast`'s commit sees it. The progress seen is appended to the
    list returned."""
    real = ProcessHosts.call
    hosts: dict[str, ProcessHost] = {}
    fast_sent = asyncio.Event()  # bound to the run's loop when first awaited
    seen: list[int] = []

    async def overlapping(
        self: ProcessHosts, host: ProcessHost, request: Any, *, tag: str | None
    ) -> Any:
        instance = host.launch.instance
        hosts.setdefault(instance, host)
        if instance == "slow" and not fast_sent.is_set():
            await asyncio.wait_for(fast_sent.wait(), 60)
        if instance == "fast":
            fast_sent.set()
        answer = await real(self, host, request, tag=tag)
        if instance == "fast" and not seen:
            async with asyncio.timeout(60):
                while not (progress := slow_progress(self)):
                    await asyncio.sleep(0.001)
            seen.append(progress)
        return answer

    def slow_progress(pool: ProcessHosts) -> int:
        slow = hosts.get("slow")
        return (pool.elapsed(slow) or 0) if slow is not None else 0

    monkeypatch.setattr(ProcessHosts, "call", overlapping)
    return seen


@pytest.mark.parametrize("level", ["debug", pytest.param("L2", marks=needs_bubblewrap)])
def test_measured_progress_is_recorded_and_replays_with_process_hosts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, level: str
) -> None:
    states: list[object] = []
    check_state = format_schemas.check_state

    def observed_state(document, where) -> None:
        states.append(document)
        check_state(document, where)

    monkeypatch.setattr(format_schemas, "check_state", observed_state)
    overlapped = overlap_the_first_calls(monkeypatch)
    source = tmp_path / "source" / "measured"
    source.mkdir(parents=True)
    (source / "measured.py").write_text(COMPONENT)
    shutil.copyfile(SOURCE / "fixture_schemas.py", source.parent / "fixture_schemas.py")
    package = pack_sdk(source, tmp_path / "packages" / "measured")
    if level == "L2":
        images = Store(tmp_path / "images")
        digest = install_host_image(images, tmp_path / "image")
        monkeypatch.setenv("AWERE_IMAGE_STORE", str(images.root))
        path = package / "manifest.json"
        manifest = json.loads(path.read_text())
        manifest["image"] = {"digest": digest}
        path.write_text(json.dumps(manifest))
    spec = {
        "format": "awere.run-spec",
        "version": 1,
        "components": {"m": {"path": "packages/measured"}},
        "instances": {
            name: {
                "component": "m",
                "config": {"name": name},
                "launch": {"launcher": "local"},
            }
            for name in ("fast", "slow")
        },
        "connections": [],
        "options": {"isolation": level, "timebase": 1000},
    }

    async def main() -> None:
        from awere.attempt.store import RunStore
        from awere.base.experiment_layout import STORE

        root = tmp_path / "run"
        result = await run_local(
            spec,
            local_resolver(tmp_path),
            root,
            engineering=AttemptEngineering(workers=2, backoff_base=0.0),
            seed=7,
        )
        assert result.state == "succeeded"
        assert overlapped and overlapped[0] > 0
        # run_local reads the trajectory by folding the completed journal.
        with RunStore(root / STORE, read_only=True) as store:
            attempt, _ = store.attempts()[0]
            records = [record for _, record in store.read(attempt)]
        for record in records:
            format_schemas.validate_record(format_schemas.record_document(record))
        evidence = [
            record for record in records if record.record_type == "run.evidence"
        ]
        assert len(evidence) == 4
        assert all(record.payload["tag"] is None for record in evidence)
        assert states, "the framework-state schema hook did not run"
        for kind in (CALL, COMMIT):
            assert any(
                record.record_type == kind
                and any(
                    value > 0
                    for value in cast(
                        Mapping[str, int], record.payload["elapsed"]
                    ).values()
                )
                for record in records
            )

    asyncio.run(asyncio.wait_for(main(), 120))
