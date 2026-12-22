"""The SDK's own object exchange (S5 5.10): an empty `unavailable` is a violation, and
a lifecycle call frees no object that a transfer or the call itself still needs."""

import asyncio
import dataclasses
import hashlib
import threading
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from engine_support import Blob, Holds, make

import awere_sdk as sdk
from awere_sdk._handler import SdkHandler
from awere_sdk._protocol.errors import ProtocolViolation
from awere_sdk._protocol.filestore import FileObjectBackend
from awere_sdk._protocol.host import CallContext, HostConnection
from awere_sdk._protocol.objects import (
    HostObjects,
    MemoryObjectBackend,
    ObjectExchange,
    ObjectWriter,
)
from awere_sdk._wire import host_protocol_1 as wire


class _Link:
    async def send_body(
        self,
        kind: str,
        body: object,
        *,
        re: int | None = None,
        assigned: Callable[[int], None] | None = None,
    ) -> int:
        if assigned is not None:
            assigned(1)
        return 1

    async def send_chunk(self, digest: str, offset: int, data: bytes) -> None:
        return None


@pytest.mark.parametrize("framework", [True, False])
def test_an_unavailable_that_names_no_digest_is_a_violation(framework: bool) -> None:
    errors: list[BaseException] = []
    end = ObjectExchange(
        backend=MemoryObjectBackend(),
        link=_Link(),
        chunk_size=64,
        max_digests=16,
        max_object_size=1 << 20,
        progress_seconds=60.0,
        want_outside_scope_is_violation=framework,
        unavailable_is_violation=framework,
        on_stalled=lambda digests, seconds: None,
        on_error=errors.append,
    )
    digest = "sha256:" + hashlib.sha256(b"x").hexdigest()
    end._wants[7] = frozenset({digest})
    end._want_of[digest] = 7
    with pytest.raises(ProtocolViolation) as refused:
        end.on_unavailable(7, frozenset())
    assert refused.value.code == "correlation_invalid"
    assert end._wants == {7: frozenset({digest})}


def test_one_bytes_may_be_referenced_with_two_media_types() -> None:
    """Digest consistency compares sizes: identical bytes under two media types are
    allowed, and two sizes stay refused."""
    end = ObjectExchange(
        backend=MemoryObjectBackend(),
        link=_Link(),
        chunk_size=64,
        max_digests=16,
        max_object_size=1 << 20,
        progress_seconds=60.0,
        want_outside_scope_is_violation=True,
        unavailable_is_violation=True,
        on_stalled=lambda digests, seconds: None,
        on_error=lambda error: None,
    )
    digest = "sha256:" + hashlib.sha256(b"x").hexdigest()
    png = wire.ObjectReference(digest=digest, media_type="image/png", size=1)
    text = wire.ObjectReference(digest=digest, media_type="text/plain", size=1)
    end.reference([png])
    end.reference([text])
    with pytest.raises(ValueError, match="two sizes"):
        end.reference(
            [wire.ObjectReference(digest=digest, media_type="image/png", size=2)]
        )


# A lifecycle call and the objects around it. The host frees earlier objects when a call
# starts, while an object that a `want` asked for can be between the backend's commit
# and the exchange's record of it. Each test holds one end of that interval open.

DATA = b"offered-object-" * 5000
REFERENCE = wire.ObjectReference(
    digest="sha256:" + hashlib.sha256(DATA).hexdigest(),
    media_type="application/octet-stream",
    size=len(DATA),
)


class _Takes(Holds):
    pic = sdk.In(Blob)

    def __init__(self) -> None:
        super().__init__()
        self.seen: list[bytes] = []

    @pic.handler
    def on_pic(self, ctx: sdk.Context, input: sdk.Input[sdk.Object]) -> None:
        self.seen.append(input.value.data)


class _OneWant(_Link):
    """Answers as a framework would; a second `want` of the object is a failed test
    (nothing here would serve it, so the call would wait for ever)."""

    def __init__(self) -> None:
        self.wants = 0

    async def send_body(
        self,
        kind: str,
        body: object,
        *,
        re: int | None = None,
        assigned: Callable[[int], None] | None = None,
    ) -> int:
        if kind == "want" and cast(wire.DigestsBody, body).digests:
            self.wants += 1
            assert self.wants == 1, "the host asked for an object it had received"
        if assigned is not None:
            assigned(self.wants)
        return self.wants


class _GatedWriter:
    def __init__(self, writer: ObjectWriter, backend: "_GatedCommit") -> None:
        self._writer = writer
        self._backend = backend
        self.write = writer.write
        self.abort = writer.abort

    def commit(self) -> None:
        self._writer.commit()
        self._backend.published.set()
        assert self._backend.finish.wait(60)


class _GatedCommit(FileObjectBackend):
    """A commit that has published the object and has not returned to the exchange."""

    def __init__(self, directory: Path) -> None:
        super().__init__(directory)
        self.published = threading.Event()
        self.finish = threading.Event()

    def begin(self, reference: wire.ObjectReference) -> ObjectWriter:
        return _GatedWriter(super().begin(reference), self)


class _GatedHas(MemoryObjectBackend):
    """A look at the store that has its answer and has not returned to the exchange."""

    def __init__(self) -> None:
        super().__init__()
        self.answered = threading.Event()
        self.finish = threading.Event()

    def has(self, reference: wire.ObjectReference) -> bool:
        held = super().has(reference)
        self.answered.set()
        assert self.finish.wait(60)
        return held


def _host(backend: HostObjects) -> tuple[ObjectExchange, SdkHandler, _OneWant, _Takes]:
    link = _OneWant()
    exchange = ObjectExchange(
        backend=backend,
        link=link,
        chunk_size=1 << 20,
        max_digests=16,
        max_object_size=1 << 30,
        progress_seconds=60.0,
        want_outside_scope_is_violation=False,
        unavailable_is_violation=False,
        on_stalled=lambda digests, seconds: None,
        on_error=lambda error: None,
    )
    component = _Takes()
    return exchange, SdkHandler(make(component, objects=backend)), link, component


def _context(exchange: ObjectExchange, kind: str) -> CallContext:
    connection: Any = SimpleNamespace(exchange=exchange)
    return CallContext(cast(HostConnection, connection), kind, 1, "e")


def _advance(handler: SdkHandler, exchange: ObjectExchange) -> "asyncio.Task[Any]":
    body = wire.AdvanceBody(
        bound=wire.BoundNone(),
        execution="e",
        inputs=(
            wire.Input(
                effective=0,
                sender="peer",
                id="i",
                object_pointers=("",),
                port="pic",
                stamp=0,
                value=dataclasses.asdict(REFERENCE),
            ),
        ),
        t=0,
        timers_due=(),
    )
    return asyncio.create_task(handler.advance(_context(exchange, "advance"), body))


def _whole_object() -> bytes:
    digest = bytes.fromhex(REFERENCE.digest.removeprefix("sha256:"))
    return digest + (0).to_bytes(8, "big") + DATA


def test_a_call_keeps_its_object_when_the_commit_has_not_returned(
    tmp_path: Path,
) -> None:
    """The failure of `objects/offer` under load: the offered object is published when
    the call starts, and the exchange has it as incoming. The call's release may not
    drop it, or the call waits for the commit and then finds nothing."""

    async def run() -> None:
        backend = _GatedCommit(tmp_path / "objects")
        exchange, handler, link, component = _host(backend)
        await exchange.on_offer(1, (REFERENCE,))
        exchange.on_chunk(_whole_object())
        await asyncio.to_thread(backend.published.wait)
        advancing = _advance(handler, exchange)
        await asyncio.sleep(0)  # the call frees and waits for the object
        assert not advancing.done()
        backend.finish.set()
        await advancing
        assert component.seen == [DATA] and link.wants == 1

    asyncio.run(run())


def test_a_call_keeps_its_object_when_it_arrived_before_the_call() -> None:
    """An offered object that is complete when the call starts is not fetched twice."""

    async def run() -> None:
        exchange, handler, link, component = _host(MemoryObjectBackend())
        await exchange.on_offer(1, (REFERENCE,))
        exchange.on_chunk(_whole_object())
        await exchange.ensure((REFERENCE,))
        await _advance(handler, exchange)
        assert component.seen == [DATA] and link.wants == 1

    asyncio.run(run())


def test_another_call_does_not_free_an_object_in_transfer(tmp_path: Path) -> None:
    """A capture between the offer and the call that needs the object: the record says
    held, so the object has to be held."""

    async def run() -> None:
        backend = _GatedCommit(tmp_path / "objects")
        exchange, handler, link, component = _host(backend)
        await exchange.on_offer(1, (REFERENCE,))
        exchange.on_chunk(_whole_object())
        await asyncio.to_thread(backend.published.wait)
        await handler.capture(_context(exchange, "capture"))
        backend.finish.set()
        await exchange.ensure((REFERENCE,))
        assert REFERENCE.digest in exchange.local and backend.has(REFERENCE)
        await _advance(handler, exchange)
        assert component.seen == [DATA] and link.wants == 1

    asyncio.run(run())


def test_a_release_does_not_fall_between_a_plan_and_its_record() -> None:
    """A plan that found the object in the store records it as held: a release in
    between would leave a record that says held for an object that is gone."""

    async def run() -> None:
        backend = _GatedHas()
        exchange, handler, _, _ = _host(backend)
        MemoryObjectBackend.add(backend, DATA, digest=REFERENCE.digest)
        offering = asyncio.create_task(exchange.on_offer(1, (REFERENCE,)))
        await asyncio.to_thread(backend.answered.wait)
        capturing = asyncio.create_task(handler.capture(_context(exchange, "capture")))
        await asyncio.sleep(0)  # the call reaches its release
        backend.finish.set()
        await asyncio.gather(offering, capturing)
        assert (REFERENCE.digest in exchange.local) == backend.has(REFERENCE)

    asyncio.run(run())


def test_an_object_takes_bytes_and_refuses_text() -> None:
    assert sdk.Object(b"text", "text/plain").data == b"text"
    with pytest.raises(sdk.AuthorError, match="encode text first"):
        sdk.Object("text", "text/plain")  # ty: ignore[invalid-argument-type]
