"""Separate L2 negative witnesses: live counters/limits and deliberately bad authors."""

import asyncio
import os
from dataclasses import replace
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch

import pytest

from awere.attempt.netrecovery import NetworkChoice
from awere.attempt.preparation import list_checkpoints
from awere.attempt.records import NETWORK
from awere.attempt.store import RunStore
from awere.base.experiment_layout import STORE
from awere.localrun.network import NetworkTesting
from awere.localrun.options import AttemptOptions
from awere.localrun.run import restore_local, start_local
from tests.support.network_servers import Destination
from tests.support.run_continuation import complete, fixture, read, spec
from tests.support.run_l2 import document as base_document
from tests.support.run_l2_fixtures import property_image as property_image  # noqa: F401
from tests.support.run_properties import Action, Case, schema_scope
from tests.support.run_recordings import live_document
from tests.support.sandbox_image import network_backend as network_backend  # noqa: F401

pytestmark = pytest.mark.timeout(600)


@pytest.mark.parametrize("witness", ("counter", "limit", "wrong-task", "lossy"))
def test_live_and_incomplete_state_witnesses(
    witness: str, property_image, tmp_path: Path, record_property
) -> None:
    case = Case(
        actions=(Action(1, 3), Action(6, 5)),
        horizon=10,
        network="open-task" if witness == "wrong-task" else "sequential",
    )
    if witness == "lossy":
        case = replace(case, network="none")
    count = 0

    def answer(seen):
        nonlocal count
        count += 1
        return 200, [], str(count).encode()

    server = Destination(answer) if witness != "lossy" else None
    root = tmp_path / "P"
    try:
        with (
            schema_scope(),
            patch.dict(os.environ, {"AWERE_IMAGE_STORE": str(property_image[0])}),
        ):
            resolver, digest = fixture(
                tmp_path / "fixture", property_image[1], case, with_recording=False
            )
            document = spec(case, True, digest, False)
            if server is not None:
                document = live_document(
                    case,
                    base_document(case, checkpoints=True),
                    requests=4 if witness == "limit" else "none",
                )
            if witness in ("wrong-task", "lossy"):
                document["instances"]["n0"]["config"]["snapshot_mode"] = witness
            pins = (
                NetworkTesting({"plain.test": ("127.0.0.1", server.port)})
                if server is not None
                else None
            )

            async def execute():
                await complete(
                    await start_local(
                        document,
                        resolver,
                        root,
                        options=AttemptOptions(network_testing=pins),
                    )
                )
                before = read(root, {}, False)
                record_property("before_digest", before.digest())
                with RunStore(root / STORE, read_only=True) as store:
                    selected = list_checkpoints(store)[0].published
                    if witness == "wrong-task":
                        capture = selected.checkpoint.components["n0"]
                        assert capture.network is not None
                        listed = cast(dict[str, Any], store.get_json(capture.network))
                        assert any(t["exchanges"] for t in listed["tasks"])
                live = await restore_local(
                    root,
                    selected.checkpoint.name,
                    resolver,
                    options=AttemptOptions(
                        network_testing=pins,
                        network_choice=NetworkChoice(sources={"plain.test": "live"})
                        if server is not None
                        else None,
                    ),
                )
                try:
                    state = await asyncio.wait_for(live.drive(), 120)
                    if witness in ("limit", "wrong-task"):
                        assert state is None and live.hold is not None
                        code = "route_limit" if witness == "limit" else "task_diverged"
                        if witness == "wrong-task":
                            assert live.hold.reason.code == code
                        with RunStore(root / STORE, read_only=True) as store:
                            attempt = store.attempts()[-1][0]
                            assert any(
                                r.payload.get("code") == code
                                for _, r in store.iterate(attempt, only={NETWORK})
                            )
                        assert count == 4
                        record_property("refusal", code)
                        record_property("service_count", count)
                    else:
                        assert state == "succeeded"
                finally:
                    await live.finish()
                if witness in ("counter", "lossy"):
                    after = read(root, {}, False)
                    record_property("after_digest", after.digest())
                    record_property("service_count", count)
                    assert before.digest() != after.digest()
                    assert before.outputs[-1].value != after.outputs[-1].value
                    if witness == "counter":
                        assert count == 6

            asyncio.run(execute())
    finally:
        if server is not None:
            server.close()
