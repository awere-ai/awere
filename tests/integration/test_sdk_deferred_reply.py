"""With real hosts, a `Serve` handler keeps the `sdk.Requested` in
its state and answers in a later batch; a checkpoint between the request and the answer
holds it, and a restore, a derive and a derive from the checkpoint file answer it."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, cast

import pytest

from awere.attempt.checkpoints import Checkpoint
from awere.attempt.records import CHECKPOINT_PUBLISHED
from awere.attempt.snapshots import load_snapshot
from awere.attempt.store import RunStore, cited_object_from
from awere.attempt.values import AttemptEngineering
from awere.base.experiment_layout import STORE
from awere.export.checkpoint_file import create_checkpoint_file
from awere.localrun.run import (
    LocalRun,
    RunResult,
    derive_from_file,
    derive_local,
    restore_local,
    run_local,
)
from tests.support.sdk_examples import ask_spec
from tests.support.sdk_examples import resolver as sdk_resolver

pytestmark = pytest.mark.integration

FAST = AttemptEngineering(backoff_base=0.0)
TIMEOUT = 180


def spec() -> dict[str, Any]:
    document = ask_spec(checkpoints=["5/4"])
    document["components"]["server"] = {"path": "deferred_server"}
    return document


def run(root: Path) -> RunResult:
    return asyncio.run(
        asyncio.wait_for(
            run_local(spec(), sdk_resolver(), root, seed=7, engineering=FAST), TIMEOUT
        )
    )


def drive(start: Any) -> RunResult:
    async def main() -> RunResult:
        local: LocalRun = await start
        await asyncio.wait_for(local.drive(), TIMEOUT)
        return await local.finish()

    return asyncio.run(main())


def outputs(result: RunResult) -> list[tuple[str, str, Any]]:
    return [(o.sender, o.port, o.value) for o in result.trajectory.outputs]


def server_snapshot(root: Path) -> tuple[str, dict[str, Any]]:
    """The checkpoint's name and the entries of the server's snapshot."""
    with RunStore(root / STORE) as store:
        for attempt_id, _ in store.attempts():
            for _, record in store.read(attempt_id):
                if record.record_type != CHECKPOINT_PUBLISHED:
                    continue
                checkpoint = Checkpoint.from_document(
                    store.get_json(cited_object_from(record.payload["checkpoint"]))
                )
                manifest = checkpoint.components["server"].snapshot
                assert manifest is not None
                return checkpoint.name, cast(
                    dict[str, Any], load_snapshot(store.storage.objects, manifest)
                )
    raise AssertionError("no checkpoint was published")


def test_a_request_held_across_a_checkpoint_is_answered_after_restore_and_derive(
    tmp_path: Path,
) -> None:
    root = tmp_path / "run"
    result = run(root)
    assert result.state == "succeeded" and result.failures == {}
    assert result.end is not None and result.end.ends[0].reason == "life=42"
    expected = [
        ("client", "ask", {"q": 21}),
        ("server", "reply", {"a": 42}),
    ]
    assert [(s, p, v) for s, p, v in outputs(result)] == expected
    cut, entries = server_snapshot(root)
    records = entries["author"].value["records"]
    held = [r for r in records if r["kind"] == "fraction"]
    assert held, "the checkpoint holds the request: its times are fractions"
    assert any(r["kind"] == "dataclass" for r in records)

    restored = drive(restore_local(root, cut, sdk_resolver(), engineering=FAST))
    assert outputs(restored) == expected
    assert restored.end is not None and restored.end.ends[0].reason == "life=42"
    derived = drive(
        derive_local(
            root, cut, tmp_path / "derived", "derived", sdk_resolver(), engineering=FAST
        )
    )
    assert derived.end is not None and derived.end.ends[0].reason == "life=42"
    assert [o for o in outputs(derived) if o[0] == "server"] == [expected[1]]
    file = tmp_path / "cp.awere-ckpt"
    create_checkpoint_file(root / STORE, cut, file)
    from_file = drive(
        derive_from_file(
            file, tmp_path / "from-file", "from-file", sdk_resolver(), engineering=FAST
        )
    )
    assert from_file.end is not None and from_file.end.ends[0].reason == "life=42"
