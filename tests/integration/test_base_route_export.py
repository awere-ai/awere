"""One base-listener request through planning, dispatch and both export readers."""

import asyncio
import json
from pathlib import Path
from typing import Any, cast
from unittest.mock import Mock

import pytest

from awere.attempt.hosts import Containment
from awere.attempt.preparation import start_run
from awere.export.construction import create_run_export
from awere.localrun.plan import scheduler_spec
from awere.lock.lock import Lock
from awere.network.attempt import NetworkAttempt
from awere.network.confine import Role
from awere.network.http import Request
from awere.network.parsing import Parsing, _Execution, _RequestState
from awere.network.policy import Effective, admit
from awere.network.serve import Budget, Holding
from awere.network.table import from_lock
from awere.runs.history import open_run
from awere.schedule.model import Result, TimerSet
from tests.integration.test_independent_verifier import verify
from tests.support.lock_fixtures import config_schema_document, instance, stub_resolver
from tests.support.run_fakes import FakePool, fake_policy
from tests.support.schedule_harness import Raw
from tests.unit.test_network_release import _Recorder
from tests.unit.test_planning_network import component, planned, real

pytestmark = pytest.mark.integration


@pytest.mark.parametrize(
    "key,private", [("Api-2.Test.", False), ("10.2.3.4", True), ("fd01::2", True)]
)
def test_base_route_from_plan_to_export(
    tmp_path: Path, key: str, private: bool
) -> None:
    route = real(scheme="http", port=8080, base={"port": 18100}, private=private)
    result = planned(
        {"x": instance("a", network=[key])},
        stub_resolver(a=component({"name": key}, ports=[])),
        network={"routes": {key: route}},
    )
    assert result.lock is not None, result.refusals
    lock = Lock.from_document(result.lock.to_document())
    spec = scheduler_spec(lock)
    table = from_lock(lock.network, {"x": lock.instances["x"].network})
    effective = admit(table, "x", 18100, Request("GET", "/", (), b""))
    assert isinstance(effective, Effective)
    broker = Mock()
    broker.connect.return_value = "connect_failed"
    recorder = _Recorder()
    parser = Parsing(table, broker, None, cast(Any, recorder))
    network = NetworkAttempt(table, lock.timebase, Mock(upstream_trust=None, ca=""))

    class Pool(FakePool):
        def containment_record(self) -> Containment:
            return Containment(
                {
                    "instances": {"x": {"level": "debug"}},
                    "network": {"route": "proxy"},
                    "backends": {},
                    "probes": {},
                    "resources": "none",
                }
            )

        async def _call(self, host: Any, request: Any, *, tag: str | None):
            parser._live(
                cast(Any, None),
                _RequestState(),
                _Execution("x", request.execution),
                effective,
                1,
                Holding(Budget(), "x"),
            )
            for message in recorder.records:
                await network._journal(Role.PARSING, message)
            return await super()._call(host, request, tag=tag)

    schema = tmp_path / "schemas/test.config/1.0.json"
    schema.parent.mkdir(parents=True)
    schema.write_text(json.dumps(config_schema_document()))
    root = tmp_path / "store"
    pool = Pool(lambda: {"x": Raw([Result(t_end=0)], [TimerSet("start", 0)])})

    async def run() -> None:
        controller = await start_run(
            root, "R", lock, spec, fake_policy(spec), pool, network=network
        )
        try:
            assert await controller.run() == "succeeded"
        finally:
            controller.store.close()

    asyncio.run(run())
    archive = tmp_path / "base.awere-run"
    create_run_export(root, archive)
    with open_run(archive) as history:
        history.trajectory_digest()
        rows = [p for _, p in history.iter_network()]
        assert [p["phase"] for p in rows] == ["intent", "settled"]
        assert all(
            p["authority"] == f"http://{key.lower().rstrip('.')}:8080" for p in rows
        )
    status, report = verify(archive)
    assert status == 0, report["checks"]
