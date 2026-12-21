"""The object records of a connection stay bounded over distinct objects (S5 5.10).

Two `ObjectExchange` ends are wired to each other in memory, with a small `recent`
so that the bounds are reached quickly. The host references objects that the
framework fetches, and the framework references objects that the host fetches, as in
a long run with a new object at every step. The records kept in memory must not grow
with the number of objects, and the checks that need the connection's whole history
(scope of `want`, one size per digest) must still hold for the oldest objects.
"""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

import pytest

from awere.base.generated import host_protocol_1 as wire
from awere.base.protocol.errors import ProtocolViolation
from awere.base.protocol.objects import MemoryObjectBackend, ObjectExchange

RECENT = 8


class _Link:
    """Delivers what one end sends to the other end, as the connection would."""

    def __init__(self) -> None:
        self.peer: ObjectExchange | None = None
        self.next_id = 0
        self.errors: list[BaseException] = []

    async def send_body(
        self,
        kind: str,
        body: object,
        *,
        re: int | None = None,
        assigned: Callable[[int], None] | None = None,
    ) -> int:
        self.next_id += 1
        if assigned is not None:
            assigned(self.next_id)
        identifier = self.next_id
        peer = self.peer
        assert peer is not None
        loop = asyncio.get_running_loop()
        if kind == "want":
            assert isinstance(body, wire.DigestsBody)
            loop.create_task(self._guard(peer.on_want(identifier, re, body.digests)))
        elif kind == "offer":
            assert isinstance(body, wire.OfferBody)
            loop.create_task(self._guard(peer.on_offer(identifier, body.objects)))
        elif kind == "unavailable":
            assert isinstance(body, wire.DigestsBody) and re is not None
            peer.on_unavailable(re, body.digests)
        return identifier

    async def _guard(self, work: Awaitable[None]) -> None:
        try:
            await work
        except BaseException as error:  # noqa: BLE001 - kept for the assertion
            self.errors.append(error)

    async def send_chunk(self, digest: str, offset: int, data: bytes) -> None:
        assert self.peer is not None
        self.peer.on_chunk(bytes.fromhex(digest[7:]) + offset.to_bytes(8, "big") + data)


def _end(
    backend: MemoryObjectBackend, link: _Link, *, framework: bool
) -> ObjectExchange:
    return ObjectExchange(
        backend=backend,
        link=link,
        chunk_size=64,
        max_digests=16,
        max_object_size=1 << 20,
        progress_seconds=60.0,
        want_outside_scope_is_violation=framework,
        unavailable_is_violation=framework,
        on_stalled=lambda digests, seconds: None,
        on_error=link.errors.append,
        recent=RECENT,
    )


def _data(side: str, number: int) -> bytes:
    return f"{side} object {number} ".encode() * 7


def _sizes(exchange: ObjectExchange) -> dict[str, int]:
    return {
        "referenced": exchange.referenced.in_memory(),
        "peer_references": exchange.peer_references.in_memory(),
        "local": len(exchange.local),
        "peer_holds": len(exchange.peer_holds),
        "wants": len(exchange._wants),
        "want_of": len(exchange._want_of),
        "incoming": len(exchange._incoming),
    }


@dataclass
class _Pair:
    framework: ObjectExchange
    host: ObjectExchange
    host_store: MemoryObjectBackend
    sent: list[wire.ObjectReference]
    """What the framework referenced to the host, in order."""


async def _exchange_objects(count: int) -> _Pair:
    framework_link, host_link = _Link(), _Link()
    framework_store, host_store = MemoryObjectBackend(), MemoryObjectBackend()
    framework = _end(framework_store, framework_link, framework=True)
    host = _end(host_store, host_link, framework=False)
    framework_link.peer, host_link.peer = host, framework
    sent: list[wire.ObjectReference] = []
    for number in range(count):
        # The host answers a call with an object; the framework fetches it.
        produced = host_store.add(_data("host", number))
        host.reference([produced])
        framework.note_peer_references([produced])
        await framework.ensure([produced])
        # The framework sends an input with an object; the host fetches it.
        given = framework_store.add(_data("framework", number))
        framework.reference([given])
        host.note_peer_references([given])
        await host.ensure([given])
        sent.append(given)
    for _ in range(5):
        await asyncio.sleep(0)
    assert not framework_link.errors and not host_link.errors
    return _Pair(framework, host, host_store, sent)


def test_the_records_of_a_connection_stay_bounded_over_distinct_objects() -> None:
    async def scenario() -> None:
        sizes = []
        for count in (5 * RECENT, 10 * RECENT):
            pair = await _exchange_objects(count)
            sizes.append((_sizes(pair.framework), _sizes(pair.host)))
        for end in (0, 1):
            short, long = sizes[0][end], sizes[1][end]
            assert long == short, f"the records grew with the objects: {short} {long}"
            assert all(size <= RECENT for size in long.values()), long
            assert long["wants"] == long["want_of"] == long["incoming"] == 0

    asyncio.run(scenario())


def test_the_checks_that_need_the_whole_connection_hold_for_old_objects() -> None:
    async def scenario() -> None:
        pair = await _exchange_objects(10 * RECENT)
        framework, host, sent = pair.framework, pair.host, pair.sent
        oldest = sent[0]
        assert oldest.digest not in framework.referenced._recent  # it moved to disk
        assert framework.referenced.get(oldest.digest) == oldest
        # A want for the oldest object that the framework referenced is served.
        host.local.intersection_update(())
        pair.host_store.drop(oldest.digest)
        await host.ensure([oldest])
        assert pair.host_store.holds(oldest.digest)
        # A want for an object never referenced to the host stays a violation.
        stranger = "sha256:" + hashlib.sha256(b"never referenced").hexdigest()
        with pytest.raises(ProtocolViolation) as outside:
            await framework.on_want(9999, None, frozenset({stranger}))
        assert outside.value.code == "want_scope_invalid"
        # The first object the host referenced keeps its one size.
        first = pair.host_store.add(_data("host", 0))
        assert first.digest not in framework.peer_references._recent
        with pytest.raises(ProtocolViolation) as resized:
            framework.note_peer_references(
                [
                    wire.ObjectReference(
                        digest=first.digest,
                        media_type=first.media_type,
                        size=first.size + 1,
                    )
                ]
            )
        assert resized.value.code == "reference_invalid"
        # A want whose objects all arrived is retired: `unavailable` cannot answer it.
        with pytest.raises(ProtocolViolation) as late:
            framework.on_unavailable(1, frozenset({first.digest}))  # its first want
        assert late.value.code == "correlation_invalid"

    asyncio.run(scenario())


@pytest.mark.parametrize("framework", [True, False])
def test_an_unavailable_that_names_no_digest_is_a_violation(framework: bool) -> None:
    """`unavailable{digests: []}` answers no want: it is refused as a protocol
    violation (before, the framework's end indexed the empty set) and the want stays
    outstanding."""
    end = _end(MemoryObjectBackend(), _Link(), framework=framework)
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


@pytest.mark.parametrize("event", ["want", "unavailable", "chunk", "failure"])
def test_object_correlation_before_write_drain(event: str) -> None:
    from awere.base.protocol.errors import ObjectUnavailable

    class Early(_Link):
        async def send_body(self, kind, body, *, re=None, assigned=None):
            if assigned:
                assigned(1)
            if event == "failure":
                raise OSError("write")
            if event == "want":
                await exchange.on_want(2, 1, frozenset())
            elif event == "unavailable":
                exchange.on_unavailable(1, body.digests)
            else:
                exchange.on_chunk(bytes.fromhex(ref.digest[7:]) + bytes(8) + b"x")
                await asyncio.gather(*(i.future for i in exchange._incoming.values()))
            return 1

    source = MemoryObjectBackend()
    ref = source.add(b"x")
    exchange = _end(MemoryObjectBackend(), Early(), framework=False)

    async def scenario() -> None:
        if event == "want":
            await exchange.offer([ref])
            assert ref.digest in exchange.peer_holds
        elif event == "failure":
            with pytest.raises(OSError):
                await exchange.offer([ref])
            with pytest.raises(OSError):
                await exchange.ensure([ref])
        elif event == "unavailable":
            with pytest.raises(ObjectUnavailable):
                await exchange.ensure([ref])
        else:
            await exchange.ensure([ref])
        assert not exchange._offers and not exchange._wants and not exchange._want_of
        assert not exchange._incoming

    asyncio.run(scenario())
