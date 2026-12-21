"""Conformance must replay directory state as part of a captured boundary."""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from awere.attempt.catchup import Initialize, Script
from awere.attempt.hosts import Captured, Launch, Restored
from awere.component_conformance.harness import Execution, Variant
from awere.directories.capture import capture_tree
from awere.directories.tree import Place, store_directory
from awere.storage.objects.store import LocalObjectStore


@pytest.mark.parametrize("difference", ["contents", "socket"])
def test_conformance_restores_and_compares_checkpoint_directories(
    tmp_path: Path,
    difference: str,
) -> None:
    async def run() -> None:
        (tmp_path / "objects").mkdir()
        store = LocalObjectStore(tmp_path / "objects")
        work = tmp_path / "work"
        results = work / "results"
        results.mkdir(parents=True)
        output = results / "output.txt"
        output.write_text("before")
        place = Place(work, ("results",))
        if difference == "contents":
            original = {"results": capture_tree(place, store, sandboxed=False)}
            output.write_text("after")
            changed = {"results": capture_tree(place, store, sandboxed=False)}
        else:
            original = {
                "results": store_directory(
                    store, 0o755, [{"name": "control.sock", "kind": "socket"}]
                )
            }
            changed = {"results": store_directory(store, 0o755, [])}
        pool = Mock(
            launch=AsyncMock(),
            objects=store,
            initialize=AsyncMock(return_value=()),
            restore=AsyncMock(return_value=Restored()),
            capture=AsyncMock(
                side_effect=[
                    Captured(directories=original),
                    Captured(directories=changed),
                ]
            ),
            captured_ok=AsyncMock(),
            close=AsyncMock(),
            terminate=AsyncMock(),
            variant=Variant(),
        )
        launch = Launch("world", "a", ("package", "manifest"), {})
        execution = Execution(pool, launch, Script("world", steps=[Initialize(0, ())]))
        outcome = await execution.run(capture=True)
        assert len(outcome.boundaries) == 1
        result = await execution.from_boundary(outcome.boundaries[0])
        assert pool.launch.await_args.args[0].directories == original
        if difference == "contents":
            assert result.problem is not None and "results" in result.problem
        else:
            assert result.problem is None

    asyncio.run(run())


@pytest.mark.parametrize("leak", ["file", "name", "target", "over_budget"])
def test_varied_host_cannot_hide_a_handle_in_a_directory(
    tmp_path: Path, leak: str
) -> None:
    async def run() -> None:
        (tmp_path / "objects").mkdir()
        store = LocalObjectStore(tmp_path / "objects")
        work = tmp_path / "work"
        folder = work / "workspace/sub"
        folder.mkdir(parents=True)
        handle = "other-execution"
        if leak == "target":
            (folder / "link").symlink_to(handle)
        elif leak == "name":
            (folder / handle).mkdir()
        else:
            (folder / "file").write_bytes(b"x" * (2**20 - 3) + handle.encode())
        tree = capture_tree(Place(work, ("workspace",)), store, sandboxed=False)
        host = Mock()
        host.handle.scratch = work
        host.handle.component_scratch = str(work)
        pool = Mock(
            launch=AsyncMock(return_value=host),
            objects=store,
            initialize=AsyncMock(return_value=()),
            capture=AsyncMock(return_value=Captured(directories={"workspace": tree})),
            captured_ok=AsyncMock(),
            close=AsyncMock(),
            variant=Variant(execution_prefix="other-"),
        )
        pool.lock.snapshot_directory_bytes = 1 if leak == "over_budget" else 2**21
        launch = Launch("world", "a", ("package", "manifest"), {})
        execution = Execution(pool, launch, Script("world", steps=[Initialize(0, ())]))
        execution.handles.add(handle)
        outcome = await execution.run(capture=True)
        assert outcome.leak and "workspace" in outcome.leak
        assert ("cannot be read" if leak == "over_budget" else handle) in outcome.leak

    asyncio.run(run())
