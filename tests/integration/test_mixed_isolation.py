"""One run whose instances have different isolation levels (S9 9.4.2, S6A)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any, cast

import pytest

from awere.attempt.records import ATTEMPT_STARTED
from awere.attempt.store import RunStore
from awere.attempt.values import AttemptEngineering
from awere.base.experiment_layout import STORE
from awere.base.launch.containment import DEBUG_MODE_TAG
from awere.image.store import Store
from awere.localrun.run import run_local
from tests.support.packing import pack_sdk
from tests.support.sandbox_image import install_host_image, needs_bubblewrap
from tests.support.sdk_examples import local_resolver, turn_based_spec

pytestmark = pytest.mark.integration

TIMEOUT = 120


@needs_bubblewrap
def test_an_instance_in_a_sandbox_runs_beside_one_at_debug(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The level is chosen per instance: the lock and the attempt record keep each
    instance's own level, and one instance at debug tags the whole run."""
    store = Store(tmp_path / "images")
    digest = install_host_image(store, tmp_path / "image")
    monkeypatch.setenv("AWERE_IMAGE_STORE", str(store.root))
    sources = Path(__file__).resolve().parents[1] / "support" / "sdk_components"
    for name in ("view_world", "turn_agent"):
        target = pack_sdk(sources / name, tmp_path / "packages" / name)
        if name == "view_world":
            # An image sets a component's floor to L2; the agent declares none.
            path = target / "manifest.json"
            manifest = json.loads(path.read_text())
            manifest.update(image={"digest": digest})
            path.write_text(json.dumps(manifest))
    spec = turn_based_spec("3")
    spec["components"]["world"] = {"path": "packages/view_world"}
    spec["components"]["agent"] = {"path": "packages/turn_agent"}
    spec["options"]["isolation"] = "debug"
    spec["instances"]["world"]["isolation"] = "L2"

    root = tmp_path / "run"
    result = asyncio.run(
        asyncio.wait_for(
            run_local(
                spec,
                local_resolver(tmp_path),
                root,
                run_id="run",
                seed=3,
                engineering=AttemptEngineering(backoff_base=0.0),
            ),
            TIMEOUT,
        )
    )

    assert result.state == "succeeded"
    assert {name: i.isolation for name, i in result.lock.instances.items()} == {
        "world": "L2",
        "agent": "debug",
    }
    with RunStore(root / STORE, read_only=True) as records:
        assert DEBUG_MODE_TAG in cast(list[str], records.run()[1]["tags"])
        (attempt,) = [name for name, _ in records.attempts()]
        (started,) = [
            record.payload
            for _, record in records.iterate(attempt, only={ATTEMPT_STARTED})
        ]
    levels = cast(dict[str, dict[str, Any]], started["containment"])["instances"]
    assert {name: entry["level"] for name, entry in levels.items()} == {
        "world": "L2",
        "agent": "debug",
    }
    assert levels["world"]["backend"] == "bubblewrap"
