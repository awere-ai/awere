"""Bound independent conformance work and join it before its resources go away."""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

MAX_PROCESSES = 8


def process_limit() -> int:
    """Use the CPUs available to this process, including its affinity on Linux."""
    affinity = getattr(os, "sched_getaffinity", None)
    if affinity is not None:
        return min(MAX_PROCESSES, len(affinity(0)) or 1)
    count = getattr(os, "process_cpu_count", os.cpu_count)
    return min(MAX_PROCESSES, count() or 1)


async def finish_on_cancel[T](work: Awaitable[T]) -> T:
    """Wait for resource setup or teardown that must finish before cleanup."""
    task = asyncio.ensure_future(work)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await asyncio.gather(task, return_exceptions=True)
        raise


class Slots:
    """Reserve a run's slots together, before starting its timeout."""

    def __init__(self, limit: int) -> None:
        self.limit = limit
        self.free = limit
        self.changed = asyncio.Condition()

    @asynccontextmanager
    async def reserve(self, count: int) -> AsyncIterator[None]:
        # A run needing more hosts than the limit keeps its own launch semantics
        # and gets exclusive use of the suite's slots.
        count = min(count, self.limit)
        async with self.changed:
            await self.changed.wait_for(lambda: self.free >= count)
            self.free -= count
        try:
            yield
        finally:
            async with self.changed:
                self.free += count
                self.changed.notify_all()


class Jobs:
    """Start work eagerly when possible, and let the caller consume it in order."""

    def __init__(self, slots: Slots) -> None:
        self.slots = slots
        self.tasks: list[asyncio.Task[Any]] = []

    async def __aenter__(self) -> Jobs:
        return self

    async def __aexit__(self, *exc: object) -> None:
        # Shield individual awaits so this scope delivers cancellation just once
        # and can join every job, including jobs still cleaning up.
        for task in self.tasks:
            if not task.done():
                task.cancel()
        if self.tasks:
            await finish_on_cancel(asyncio.gather(*self.tasks, return_exceptions=True))

    def start[T](
        self, work: Callable[[], Awaitable[T]], *, processes: int = 1
    ) -> Callable[[], Awaitable[T]]:
        async def run() -> T:
            async with self.slots.reserve(processes):
                return await work()

        if self.slots.limit == 1:
            return run
        task = asyncio.create_task(run())
        self.tasks.append(task)
        return lambda: asyncio.shield(task)
