"""A host's memory does not grow with the bytes of the objects a stream carried.

The emitter of the soak components sends a 2 MiB object at every tick for 60 ticks (120
MiB); a host serves what it referenced until its next lifecycle call (S5 5.10.2), so
its resident memory stays near that of one object, not of the stream.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from tests.support.soak import drive_sampled, spec

pytestmark = pytest.mark.integration

MIB = 1 << 20


def test_a_stream_of_objects_does_not_accumulate_in_the_hosts(tmp_path: Path) -> None:
    async def peak(end: int) -> int:
        driven = await drive_sampled(
            spec(end=end, blob_bytes=2 * MIB),
            tmp_path / f"run-{end}",
            interval=0.05,
            store_size=False,
        )
        assert driven.result is not None and driven.result.state == "succeeded"
        return max(
            rss
            for sample in driven.samples
            if sample.running
            for rss in sample.host_rss
        )

    # Both runs warm the same Python allocators with the same object size.
    baseline = asyncio.run(peak(2))
    full = asyncio.run(peak(6))
    assert baseline > 0
    assert full - baseline < 32 * MIB, (
        f"host RSS grew from {baseline / MIB:.0f} to {full / MIB:.0f} MiB "
        "when the stream grew from 40 to 120 MiB"
    )
