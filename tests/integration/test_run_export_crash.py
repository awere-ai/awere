"""A killed writer leaves an exportable committed prefix (S7B 7B.9.1)."""

from __future__ import annotations

import asyncio
import signal
import subprocess
import sys
from pathlib import Path

import pytest

from awere import runs
from awere.attempt.records import (
    ATTEMPT_ENDED,
    CHECKPOINT_PUBLISHED,
    COMMIT,
    EVIDENCE,
    INITIALIZED,
)
from awere.attempt.store import RunStore
from awere.base.refusal import Refused
from awere.export.verification import inspect_run_export
from awere.runs.records import record_of
from tests.integration.test_independent_verifier import failures, verify

pytestmark = pytest.mark.integration


@pytest.mark.parametrize(
    "point",
    [
        "before-attempt",
        "derived-before-attempt",
        "before-start",
        "before-initialization",
        "before-publication",
        "after-evidence",
        "uncommitted-tail",
        "after-commit",
        "catch-up",
        "before-attempt-update",
        "before-run-update",
    ],
)
def test_export_after_killing_writer(tmp_path: Path, point: str) -> None:
    root = tmp_path / "store"
    writer = subprocess.run(
        [sys.executable, "-m", "tests.support.export_writer", str(root), point],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert writer.returncode == -signal.SIGKILL, writer.stderr
    archive = tmp_path / "prefix.awere-run"
    runs.export(root, archive)
    inspect_run_export(archive)
    status, report = verify(archive)
    if point in ("before-attempt", "derived-before-attempt"):
        with runs.open_run(archive) as history:
            assert history.run_id == ("R" if point == "before-attempt" else "D")
            assert not history.attempts()
            for read in (history.trajectory, history.trajectory_digest):
                with pytest.raises(Refused, match="no attempt"):
                    read()
        assert status == 3 and report["verdict"] == "incomplete"
        assert all(not layer["claimable"] for layer in report["layers"].values())
        return

    with RunStore(root, read_only=True) as store:
        ((attempt, metadata),) = store.attempts()
        rows = list(store.read(attempt))
        kinds = [row.record_type for _, row in rows]
        if point == "before-start":
            assert not rows
        elif point == "before-initialization":
            assert kinds and INITIALIZED not in kinds
        elif point == "before-publication":
            assert INITIALIZED in kinds and CHECKPOINT_PUBLISHED not in kinds
        elif point in ("after-evidence", "uncommitted-tail"):
            assert EVIDENCE in kinds and COMMIT not in kinds
        elif point == "after-commit":
            assert COMMIT in kinds
        elif point == "catch-up":
            assert kinds[-1] == EVIDENCE and rows[-1][1].payload["tag"] == "caught_up"
        else:
            assert kinds[-1] == ATTEMPT_ENDED
            assert rows[-1][1].payload["retried"] == 1
            assert store.run()[1]["retried_executions"] == 0
            assert metadata["state"] == (
                "succeeded" if point == "before-run-update" else "running"
            )
    with runs.open_run(archive) as history:
        (current,) = history.attempts()
        assert history.records(current) == [(n, record_of(row)) for n, row in rows]
        if point == "before-publication":
            assert not history.checkpoints()
        if point == "before-start":
            for read in (history.trajectory, history.trajectory_digest):
                with pytest.raises(Refused, match="no journal start"):
                    read()
        else:
            assert history.trajectory().digest() == report["trajectory_digest"]
            assert history.trajectory_digest() == report["trajectory_digest"]
        if point in ("before-start", "before-run-update"):
            assert status == 3 and report["verdict"] == "incomplete", report
            assert all(not layer["claimable"] for layer in report["layers"].values())
        else:
            assert status == 0 and report["verdict"] == "valid", failures(report)

    if point == "before-run-update":
        asyncio.run(_restore(root))
        with RunStore(root, read_only=True) as restored:
            summary = restored.run()[1]
            assert summary["retried_executions"] == 1
            tags = summary["tags"]
            assert isinstance(tags, list) and "includes 1 retried executions" in tags
        second = tmp_path / "restored.awere-run"
        runs.export(root, second)
        assert verify(second)[0] == 0


async def _restore(root: Path) -> None:
    from awere.attempt.preparation import restore_run
    from tests.support.run_fakes import fake_planner, fake_policy
    from tests.support.run_runs import pool_for
    from tests.unit.test_sched_properties import FAMILIES

    scenario = FAMILIES["graph"](6)
    names = {d.name for d in scenario.spec.instances}
    planner = fake_planner(
        scenario.spec, fake_policy(scenario.spec, snapshot=names), pool_for(scenario)
    )
    controller = await restore_run(root, "cp-1-1", planner)
    try:
        assert await controller.run() == "succeeded"
    finally:
        controller.store.close()


@pytest.mark.parametrize("change", ["none", "second-fresh", "wrong-name"])
def test_attempt_is_checked_even_before_its_journal(
    tmp_path: Path, change: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from awere.export import construction
    from awere.export.run_export import RunExportError
    from tests.support.run_fixture import paged_run, starting_restore

    root = paged_run(tmp_path / "source", checkpoints=1).store
    with RunStore(root) as store:
        payload = starting_restore(store)
        if change == "second-fresh":
            payload["start"] = {"kind": "fresh"}
        elif change == "wrong-name":
            start = payload["start"]
            assert isinstance(start, dict)
            start["name"] = "different"
        store.new_attempt(payload)
    archive = tmp_path / "attempt.awere-run"
    if change == "none":
        runs.export(root, archive)
        inspect_run_export(archive)
        status, report = verify(archive)
        assert status == 3 and report["verdict"] == "incomplete"
        return
    with pytest.raises(Refused):
        runs.export(root, archive)
    # Rebuild the full chain and content root without the writer's comparison.
    with monkeypatch.context() as patch:
        patch.setattr(construction, "check_run_references", lambda *args: None)
        construction.create_run_export(root, archive)
    with pytest.raises(RunExportError):
        inspect_run_export(archive)
    status, report = verify(archive)
    assert status == 1 and report["verdict"] == "invalid"
    assert any(c["id"] == "start" and c["status"] == "fail" for c in report["checks"])
