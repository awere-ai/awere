"""The framework governs transfers to the SDK host over the protocol socket."""

from __future__ import annotations

import asyncio
import socket

import awere_sdk as sdk
import pytest
from awere_sdk import host as sdk_host
from awere_sdk._launch.bootstrap import Bootstrap, Connection
from awere_sdk._load import Loaded
from awere_sdk._protocol.objects import ObjectExchange as SdkExchange

from awere.base.generated import host_protocol_1 as wire
from awere.base.protocol.connection import open_socket_streams
from awere.base.protocol.errors import ConnectionFailed
from awere.base.protocol.handshake import FrameworkProfile
from awere.base.protocol.objects import MemoryObjectBackend
from awere.protocol.framework import FrameworkConnection


class Receiver(sdk.Component[None, None]):
    def initialize(self, ctx: sdk.Context, config: None) -> None:
        pass


@pytest.mark.parametrize(
    ("limit", "first_delay"),
    [(100, 0), (600, 250), (None, 0)],
    ids=["short", "long", "none"],
)
def test_framework_owns_transfer_watchdog_to_sdk_host(
    limit: int | None,
    first_delay: int,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    async def scenario() -> None:
        loop = asyncio.get_running_loop()
        clock = loop.time
        elapsed = 0.0
        monkeypatch.setattr(loop, "time", lambda: clock() + elapsed)
        received = asyncio.Event()
        on_chunk = SdkExchange.on_chunk

        def receive_chunk(exchange: SdkExchange, payload: bytes) -> None:
            on_chunk(exchange, payload)
            received.set()

        monkeypatch.setattr(SdkExchange, "on_chunk", receive_chunk)
        here, there = socket.socketpair()
        reader, writer = await open_socket_streams(here)
        backend = MemoryObjectBackend()
        chunk_size = 64 << 10
        page = backend.add(b"x" * (chunk_size + 1))
        framework = FrameworkConnection(
            reader,
            writer,
            FrameworkProfile(expected_instance="receiver", chunk_size=chunk_size),
            backend,
            progress_seconds=limit,
        )
        send_chunk = framework.send_chunk
        ready = asyncio.Event()
        send_first = asyncio.Event()
        stalled = asyncio.Event()

        async def stall_after_first_chunk(
            digest: str, offset: int, data: bytes
        ) -> None:
            if offset:
                stalled.set()
                await asyncio.Future[None]()
            ready.set()
            await send_first.wait()
            await send_chunk(digest, offset, data)

        monkeypatch.setattr(framework, "send_chunk", stall_after_first_chunk)
        bootstrap = Bootstrap(
            1,
            0,
            0,
            Connection("fd", fd=there.detach()),
            1 << 20,
            "receiver",
            "test:Receiver",
            1,
        )
        serving = asyncio.create_task(
            sdk_host.serve(Loaded(Receiver(), {}, None), bootstrap)
        )
        restoring = None
        try:
            await asyncio.wait_for(framework.accept(), 5)
            await framework.send_credentials({})
            snapshot = wire.Snapshot(
                entries={"page": wire.SnapshotEntryBinary(object=page)}
            )
            restoring = asyncio.create_task(
                framework.restore(
                    wire.RestoreBody(
                        config=None,
                        environment=wire.Environment(),
                        snapshot=snapshot,
                        t=0,
                        timebase=1,
                    )
                )
            )
            await asyncio.wait_for(ready.wait(), 5)
            elapsed = float(first_delay)
            send_first.set()
            await asyncio.wait_for(received.wait(), 5)
            await asyncio.wait_for(stalled.wait(), 5)
            if limit is None or first_delay:
                # The long case passes the initial deadline but is within the
                # deadline measured from the first chunk.
                elapsed += 351.0 if limit is not None else 1e9 + 1
                await asyncio.sleep(0.001)  # let any due timer run after the clock jump
                assert not serving.done()
                assert not restoring.done()
                assert framework.failure is None
            if limit is None:
                writer.transport.abort()  # the framework disappears mid-transfer
                expected = "host_lost"
            else:
                elapsed = first_delay + limit + 1.0
                expected = "watchdog_timeout"
            with pytest.raises(ConnectionFailed) as failed:
                await asyncio.wait_for(restoring, 5)
            assert failed.value.failure.class_ == expected
            assert failed.value.failure.finder == "framework"
            if limit is not None:
                assert f"no progress for {limit} s" in failed.value.failure.message
            assert await asyncio.wait_for(serving, 5) == 1
        finally:
            await framework.shutdown()
            if restoring is not None:
                restoring.cancel()
                await asyncio.gather(restoring, return_exceptions=True)
            serving.cancel()
            await asyncio.gather(serving, return_exceptions=True)

    asyncio.run(scenario())
    assert capsys.readouterr().err == ""
