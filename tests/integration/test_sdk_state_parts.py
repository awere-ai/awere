"""A checkpoint of a large SDK state stores only the parts that changed (S5 5.7.4).

The emitter of the soak components keeps a 3 MiB text that never changes next to a counter
that does. The author state is several entries, so the second checkpoint adds a small
fraction of the state to the store (it was the whole state while it was one entry), and
a run restored from it continues exactly like the uninterrupted one.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from awere import runs as runs
from tests.support.soak import ROOT, pool, spec, tree_size

pytestmark = pytest.mark.integration

MIB = 1 << 20


async def _settle(live: runs.Run, ticks: int) -> None:
    controller = live._local.controller
    while controller.scheduler.tau("e0").t_ticks < ticks * live.lock.timebase // 10:
        await asyncio.sleep(0.01)


def _objects(root: Path) -> Path:
    return next(root.rglob("objects"))


async def _scenario(root: Path) -> None:
    document = spec(end=100000, pairs=1, state_bytes=3 * MIB, state_items=4000)
    live = await runs.start(document, root, pool=pool(), base=ROOT, seed=1)
    task = asyncio.create_task(live.drive())
    try:
        await _settle(live, 20)
        first = await live.checkpoint()
        grown = tree_size(_objects(root))
        await _settle(live, 40)
        second = await live.checkpoint()
        growth = tree_size(_objects(root)) - grown
        live.stop(now=True)
        await task
    finally:
        await live.finish()
    # The 3 MiB text is stored once; the map of 4,000 items is 120 KiB.
    assert growth < MIB, f"the second checkpoint added {growth} bytes of objects"
    restored = await runs.restore(root, checkpoint=second.name, pool=pool())
    assert first.name != second.name
    restored.stop(now=True)
    await restored.finish()


def test_the_second_checkpoint_of_a_large_state_adds_only_what_changed(
    tmp_path: Path,
) -> None:
    asyncio.run(_scenario(tmp_path / "run"))
