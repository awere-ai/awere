"""The host handler of the Python SDK: the wire side of the engine.

Component code is synchronous and runs in a worker thread, one call at a time, so
that the event loop keeps serving `want` and receipts while it runs (S5 5.8 item 2).
Evidence sent from the component blocks that thread, not the loop, when the window
is full.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from awere_sdk._engine import Engine
from awere_sdk._errors import Fail, network_error
from awere_sdk._protocol.errors import ComponentFailure, ProtocolError
from awere_sdk._protocol.host import CallContext, HostHandler
from awere_sdk._protocol.objects import collect_references
from awere_sdk._protocol.snapshot import Entries
from awere_sdk._wire import host_protocol_1 as wire


async def _in_thread[T](function: Callable[..., T], *arguments: Any) -> T:
    """Run component code in a worker thread; an `sdk.Fail` becomes the protocol's
    `ComponentFailure`, which the host answers with its code and diagnosis."""

    def call() -> T:
        try:
            return function(*arguments)
        except Fail as error:
            raise ComponentFailure(
                error.message, error.code, error.diagnosis
            ) from error
        except (ProtocolError, ComponentFailure):
            raise
        except Exception as error:
            cause = network_error(error)
            if cause is not None:
                raise ComponentFailure(
                    f"{type(error).__name__}: {error}",
                    "network_condition",
                    {"network": cause.network, "code": cause.code},
                ) from error
            raise

    return await asyncio.to_thread(call)


class SdkHandler(HostHandler):
    def __init__(self, engine: Engine) -> None:
        self.engine = engine
        self._restorable = type(engine.component).restorable

    async def _release(
        self, context: CallContext, needed: Sequence[wire.ObjectReference] = ()
    ) -> None:
        """At a lifecycle call, free what earlier calls held. The objects that the
        call needs stay: an offer (S5 5.10.2) may have brought them before it."""
        exchange = context.connection.exchange
        assert exchange is not None
        digests = {reference.digest for reference in needed}
        await exchange.release(
            lambda moving: self.engine.release_objects(digests | moving)
        )

    async def credentials(self, needs: Mapping[str, str]) -> None:
        self.engine.credentials = dict(needs)

    async def initialize(
        self, context: CallContext, body: wire.InitializeBody
    ) -> Sequence[wire.Timer]:
        await self._release(context)
        return await _in_thread(self.engine.initialize, body)

    async def restore(self, context: CallContext, body: wire.RestoreBody) -> str | None:
        if not self._restorable:
            return "this component declares snapshot: false"
        held = [
            e.object
            for e in body.snapshot.entries.values()
            if isinstance(e, wire.SnapshotEntryBinary)
        ]
        await self._release(context, held)
        if held:
            await context.fetch(*held)  # binary entries are held before the restore
        return await _in_thread(self.engine.restore, body)

    async def advance(
        self, context: CallContext, body: wire.AdvanceBody
    ) -> wire.AdvancedBody:
        loop = asyncio.get_running_loop()
        objects = collect_references(body.inputs)
        await self._release(context, objects)
        if objects:
            await context.fetch(*objects)  # input objects are held before the call

        def evidence(record: object, objects: Sequence[str]) -> None:
            asyncio.run_coroutine_threadsafe(
                context.evidence(record, objects), loop
            ).result()

        def view(format: str, sync: bool, data: object) -> None:
            asyncio.run_coroutine_threadsafe(
                context.view(format, sync, data), loop
            ).result()

        return await _in_thread(self.engine.advance, body, evidence, view)

    async def capture(self, context: CallContext) -> Entries:
        if not self._restorable:
            raise ComponentFailure(
                "this component declares snapshot: false", "snapshot_unavailable"
            )
        await self._release(context)
        return await _in_thread(self.engine.capture)

    def open_tasks(self) -> tuple[str, ...]:
        return self.engine.tasks.open_ids()

    async def close(self, context: CallContext, reason: str) -> None:
        await self._release(context)
        await _in_thread(self.engine.close, reason)
