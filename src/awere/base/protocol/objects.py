"""Object offer, want and chunks (spec S5 5.10).

`ObjectExchange` is the object half of one connection end. It keeps the
per-connection records (what this end referenced to the peer, what the peer
referenced to it, what the peer holds), serves `want` only for what it referenced,
and receives chunks only for what it asked for. A chunk must continue the object
in progress at exactly the next offset, carry bytes, and stay within the declared
size; the digest and size are verified before the object is committed to the
backend. The framework watches progress in each direction using the lock's
limit. Hosts use the exchange without a progress limit.

The records stay bounded however many distinct objects a long connection moves.
What the scope and size checks need for the connection's whole life (what this
end referenced, what the peer referenced) is a `ReferenceIndex`: the most recent
references in memory, older ones in a private on-disk database. What only saves
work (what is held here, what the peer holds) keeps the most recent digests, and
forgetting one costs a store lookup or a repeated offer, never a check. A want is
retired once its objects are committed or refused.

Backends are small synchronous interfaces so that large objects stream: the source
yields byte ranges, the sink takes chunks and commits at the end. `open`, `has` and
`commit` run in a worker thread.
"""

from __future__ import annotations

import asyncio
import hashlib
import re
import sqlite3
from collections.abc import Awaitable, Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from typing import Protocol, cast

from awere.base.canonical import JsonValue
from awere.base.generated import host_protocol_1 as wire
from awere.base.protocol.errors import (
    ObjectUnavailable,
    ProtocolViolation,
    TransferStalled,
)
from awere.base.schema.model import Schema
from awere.base.schema.validate import ValidationError, find_objects, resolve_pointer

_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
_MEDIA_TYPE = re.compile(r"[a-z0-9][a-z0-9!#$&^_.+-]*/[a-z0-9][a-z0-9!#$&^_.+-]*")
EMPTY_DIGEST = "sha256:" + hashlib.sha256(b"").hexdigest()


class ObjectReader(Protocol):
    """Byte-range access to one object that this end holds."""

    def read(self, offset: int, length: int) -> bytes: ...

    def close(self) -> None: ...


class ObjectWriter(Protocol):
    """Receives the bytes of one object and publishes them atomically."""

    def write(self, data: bytes) -> None: ...

    def commit(self) -> None: ...

    def abort(self) -> None: ...


class ObjectBackend(Protocol):
    """The object store of one connection end."""

    def has(self, reference: wire.ObjectReference) -> bool: ...

    def open(self, reference: wire.ObjectReference) -> ObjectReader | None: ...

    def begin(self, reference: wire.ObjectReference) -> ObjectWriter: ...


class HostObjects(ObjectBackend, Protocol):
    """What a host's engine needs from the object store of its host: the exchange
    interface plus adding objects (from bytes, from a file, from a stream), asking
    what is held and dropping objects that no call can still need."""

    def add(
        self,
        data: bytes,
        media_type: str = "application/octet-stream",
        digest: str | None = None,
    ) -> wire.ObjectReference:
        """Hold `data`; `digest` is its digest when the caller already knows it."""
        ...

    def add_path(
        self,
        path: str,
        media_type: str = "application/octet-stream",
        known: tuple[str, int, tuple[int, ...]] | None = None,
    ) -> wire.ObjectReference:
        """Hold a regular file as an object. `known` is ``(digest, size, signature)``
        from an earlier read of the file, so that it is not read again."""
        ...

    def sink(self) -> ObjectSink: ...

    def holds(self, digest: str) -> bool: ...

    def drop(self, digest: str) -> None: ...

    def digests(self) -> set[str]: ...


class ObjectSink(Protocol):
    """Builds one object from written bytes, hashing as it goes."""

    def write(self, data: bytes) -> int: ...

    def flush(self) -> None: ...

    def finish(self, media_type: str) -> wire.ObjectReference: ...

    def abort(self) -> None: ...


class MemoryObjectBackend:
    """Objects in a dictionary; for hosts in tests and for small deployments."""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}

    def add(
        self,
        data: bytes,
        media_type: str = "application/octet-stream",
        digest: str | None = None,
    ) -> wire.ObjectReference:
        digest = digest or "sha256:" + hashlib.sha256(data).hexdigest()
        self.objects[digest] = data
        return wire.ObjectReference(
            digest=digest, media_type=media_type, size=len(data)
        )

    def add_path(
        self,
        path: str,
        media_type: str = "application/octet-stream",
        known: tuple[str, int, tuple[int, ...]] | None = None,
    ) -> wire.ObjectReference:
        with open(path, "rb") as source:
            return self.add(source.read(), media_type)

    def sink(self) -> ObjectSink:
        return _MemorySink(self)

    def holds(self, digest: str) -> bool:
        return digest in self.objects

    def drop(self, digest: str) -> None:
        self.objects.pop(digest, None)

    def digests(self) -> set[str]:
        return set(self.objects)

    def has(self, reference: wire.ObjectReference) -> bool:
        return reference.digest in self.objects

    def open(self, reference: wire.ObjectReference) -> ObjectReader | None:
        data = self.objects.get(reference.digest)
        return None if data is None else MemoryReader(data)

    def begin(self, reference: wire.ObjectReference) -> ObjectWriter:
        return _MemoryWriter(self, reference.digest)


class _MemorySink:
    def __init__(self, backend: MemoryObjectBackend) -> None:
        self._backend = backend
        self._parts: list[bytes] = []

    def write(self, data: bytes) -> int:
        self._parts.append(bytes(data))
        return len(data)

    def flush(self) -> None:
        pass

    def finish(self, media_type: str) -> wire.ObjectReference:
        return self._backend.add(b"".join(self._parts), media_type)

    def abort(self) -> None:
        self._parts.clear()


class MemoryReader:
    def __init__(self, data: bytes) -> None:
        self._data = data

    def read(self, offset: int, length: int) -> bytes:
        return self._data[offset : offset + length]

    def close(self) -> None:
        pass


class _MemoryWriter:
    def __init__(self, backend: MemoryObjectBackend, digest: str) -> None:
        self._backend = backend
        self._digest = digest
        self._parts: list[bytes] = []

    def write(self, data: bytes) -> None:
        self._parts.append(data)

    def commit(self) -> None:
        self._backend.objects[self._digest] = b"".join(self._parts)

    def abort(self) -> None:
        self._parts.clear()


def check_reference(reference: wire.ObjectReference, *, max_size: int) -> None:
    """Refuse a reference that cannot be honoured, before any `want` (5.10.2 item 4)."""
    if reference.size < 0:
        raise ProtocolViolation(
            "reference_invalid", f"{reference.digest}: negative size"
        )
    if reference.size > max_size:
        raise ProtocolViolation(
            "reference_oversized",
            f"{reference.digest}: size {reference.size} exceeds the limit {max_size}",
        )
    if _MEDIA_TYPE.fullmatch(reference.media_type) is None:
        raise ProtocolViolation(
            "reference_invalid",
            f"{reference.digest}: media type {reference.media_type!r} is not type/subtype",
        )
    if reference.size == 0 and reference.digest != EMPTY_DIGEST:
        raise ProtocolViolation(
            "reference_invalid", f"{reference.digest}: empty object with another digest"
        )


def listed_objects(
    value: object, pointers: Sequence[str], what: str = "the value"
) -> list[tuple[str, wire.ObjectReference]]:
    """The objects inside a value: each listed pointer with the reference at it.

    The pointers are sorted by code point without repeats, and the member at each is
    a well-formed reference `{digest, size, media_type}` (S5 5.7.2 item 1).

    Raises:
        ValueError: The list breaks one of these rules; the text says which.
    """
    found: list[tuple[str, wire.ObjectReference]] = []
    previous: str | None = None
    for at in pointers:
        if not isinstance(at, str):
            raise ValueError(f"{what}: an object pointer is not a string")
        if previous is not None and not previous < at:
            raise ValueError(
                f"{what}: objects are not sorted by pointer without repeats "
                f"({at!r} after {previous!r})"
            )
        previous = at
        try:
            member = resolve_pointer(cast(JsonValue, value), at)
        except KeyError as error:
            raise ValueError(f"{what}: {error.args[0]}") from None
        reference = as_reference(member)
        if reference is None:
            raise ValueError(f"{what}: the member at {at!r} is not an object reference")
        found.append((at, reference))
    return found


def as_reference(member: object) -> wire.ObjectReference | None:
    """`member` as a reference if it is exactly `{digest, media_type, size}` with a
    `sha256:` digest, a non-negative int size and a string media type, else None."""
    if not isinstance(member, dict) or set(member) != {"digest", "media_type", "size"}:
        return None
    digest, media_type, size = member["digest"], member["media_type"], member["size"]
    if (
        not isinstance(digest, str)
        or _DIGEST.fullmatch(digest) is None
        or not isinstance(media_type, str)
        or type(size) is not int
        or size < 0
    ):
        return None
    return wire.ObjectReference(digest=digest, media_type=media_type, size=size)


def reference_value(reference: wire.ObjectReference) -> dict[str, object]:
    """The portable value of a reference, as it stands inside a value."""
    return {
        "digest": reference.digest,
        "media_type": reference.media_type,
        "size": reference.size,
    }


def check_port_value(schema: Schema, root: str | None, output: wire.Output) -> None:
    """An output conforms to its port's schema (S5 5.14): its value to the root
    type (`root` names another type of the schema if it is given), and its `objects` are exactly the references at the positions where the
    schema declares an object, in pointer order (5.5.2, 5.7.2).

    Raises:
        ProtocolViolation: `output_schema_invalid` for a value that does not conform,
            `output_objects_invalid` for a list that differs from what the schema finds.
    """
    try:
        found = find_objects(schema, cast(JsonValue, output.value), root)
    except ValidationError as error:
        raise ProtocolViolation(
            "output_schema_invalid", f"output on {output.port!r}: {error}"
        ) from None
    try:
        listed = [
            (at, reference_value(reference))
            for at, reference in listed_objects(output.value, output.object_pointers)
        ]
    except ValueError as error:
        raise ProtocolViolation(
            "output_objects_invalid", f"output on {output.port!r}: {error}"
        ) from None
    if listed != found:
        raise ProtocolViolation(
            "output_objects_invalid",
            f"the objects listed with the output on {output.port!r} are "
            f"{_pointers(listed)}, but its schema finds {_pointers(found)}",
        )


def _pointers(objects: Sequence[tuple[str, object]]) -> str:
    return "[" + ", ".join(repr(at) for at, _ in objects) + "]" if objects else "none"


def collect_references(value: object) -> list[wire.ObjectReference]:
    """Every object reference inside a typed message, snapshot or body: typed
    references, and the listed objects of input, output and evidence values."""
    found: list[wire.ObjectReference] = []

    def walk(item: object) -> None:
        if isinstance(item, wire.ObjectReference):
            found.append(item)
        elif isinstance(item, (wire.Input, wire.Output)):
            found.extend(
                ref for _, ref in listed_objects(item.value, item.object_pointers)
            )
        elif isinstance(item, wire.EvidenceBody):
            found.extend(
                ref for _, ref in listed_objects(item.record, item.object_pointers)
            )
        elif isinstance(item, (tuple, list, frozenset, set)):
            for element in item:
                walk(element)
        elif isinstance(item, dict):
            for element in item.values():
                walk(element)
        elif hasattr(item, "_schema_key"):
            for name in getattr(item, "__dataclass_fields__"):
                if name != "record":  # portable evidence record: plain data
                    walk(getattr(item, name))

    walk(value)
    return found


RECENT = 256
"""How many entries each record of an exchange keeps in memory.

The bound only limits memory: a `ReferenceIndex` moves older references to a temporary
SQLite database and still finds them, and the digest sets are advisory (they only spare
offers and backend reads). 256 keeps a long exchange's memory steady, and throughput
equals that of 1024 (measured in the soak tier). Both ends of a connection use the
same value; `tests/unit/test_shared_copies.py` compares the two copies of this file."""


class RecentDigests:
    """An advisory set of digests that keeps the `limit` most recently added."""

    __slots__ = ("_items", "_limit")

    def __init__(self, limit: int = RECENT) -> None:
        self._items: dict[str, None] = {}
        self._limit = limit

    def add(self, digest: str) -> None:
        items = self._items
        items.pop(digest, None)
        items[digest] = None
        if len(items) > self._limit:
            del items[next(iter(items))]

    def update(self, digests: Iterable[str]) -> None:
        for digest in digests:
            self.add(digest)

    def intersection_update(self, digests: Iterable[str]) -> None:
        keep = set(digests)
        for digest in [d for d in self._items if d not in keep]:
            del self._items[digest]

    def __contains__(self, digest: object) -> bool:
        return digest in self._items

    def __iter__(self) -> Iterator[str]:
        return iter(list(self._items))

    def __len__(self) -> int:
        return len(self._items)


class ReferenceIndex:
    """References by digest for the life of a connection, newest wins.

    The `limit` most recent stay in memory. Older ones move, half the memory at a
    time, to a private temporary SQLite database, which SQLite keeps on disk beyond
    a small page cache and deletes when the index is cleared or closed. Lookups see
    both, so no reference is ever forgotten."""

    __slots__ = ("_db", "_limit", "_recent")

    def __init__(self, limit: int = RECENT) -> None:
        self._recent: dict[str, wire.ObjectReference] = {}
        self._limit = limit
        self._db: sqlite3.Connection | None = None

    def get(self, digest: str) -> wire.ObjectReference | None:
        found = self._recent.get(digest)
        if found is None and self._db is not None:
            row = self._db.execute(
                "SELECT media_type, size FROM refs WHERE digest = ?", (digest,)
            ).fetchone()
            if row is not None:
                found = wire.ObjectReference(
                    digest=digest, media_type=row[0], size=row[1]
                )
        return found

    def put(self, reference: wire.ObjectReference) -> None:
        recent = self._recent
        recent.pop(reference.digest, None)
        recent[reference.digest] = reference
        if len(recent) > self._limit:
            self._spill()

    def _spill(self) -> None:
        recent = self._recent
        oldest = [recent.pop(digest) for digest in list(recent)[: len(recent) // 2]]
        if self._db is None:
            db = sqlite3.connect("", isolation_level=None, check_same_thread=False)
            db.execute("PRAGMA journal_mode = OFF")
            db.execute("PRAGMA synchronous = OFF")
            db.execute("PRAGMA cache_size = -256")
            db.execute(
                "CREATE TABLE refs (digest TEXT PRIMARY KEY, media_type TEXT NOT NULL,"
                " size INTEGER NOT NULL) WITHOUT ROWID"
            )
            self._db = db
        self._db.executemany(
            "INSERT OR REPLACE INTO refs VALUES (?, ?, ?)",
            [(r.digest, r.media_type, r.size) for r in oldest],
        )

    def __contains__(self, digest: object) -> bool:
        return isinstance(digest, str) and self.get(digest) is not None

    def in_memory(self) -> int:
        """How many references are held in memory (at most `limit`)."""
        return len(self._recent)

    def clear(self) -> None:
        self._recent.clear()
        if self._db is not None:
            self._db.close()
            self._db = None

    close = clear


@dataclass
class _Incoming:
    reference: wire.ObjectReference
    future: asyncio.Future[None]
    hasher: hashlib._Hash = field(default_factory=hashlib.sha256)
    writer: ObjectWriter | None = None
    received: int = 0
    done: bool = False


class ObjectLink(Protocol):
    """What the exchange needs from the connection end that owns it."""

    async def send_body(
        self,
        kind: str,
        body: object,
        *,
        re: int | None = None,
        assigned: Callable[[int], None] | None = None,
    ) -> int: ...

    async def send_chunk(self, digest: str, offset: int, data: bytes) -> None: ...


StallHandler = Callable[[frozenset[str], float], Awaitable[None] | None]


class ObjectExchange:
    """Per-connection object records and the transfer state machine."""

    def __init__(
        self,
        *,
        backend: ObjectBackend,
        link: ObjectLink,
        chunk_size: int,
        max_digests: int,
        max_object_size: int,
        want_outside_scope_is_violation: bool,
        unavailable_is_violation: bool,
        on_error: Callable[[BaseException], None],
        progress_seconds: float | None = None,
        on_stalled: StallHandler | None = None,
        recent: int = RECENT,
    ) -> None:
        self._backend = backend
        self._link = link
        self.chunk_size = chunk_size
        self.max_digests = max_digests
        self.max_object_size = max_object_size
        self.progress_seconds = progress_seconds
        self._scope_violation = want_outside_scope_is_violation
        self._unavailable_violation = unavailable_is_violation
        self._on_stalled = on_stalled
        self._on_error = on_error
        self.referenced = ReferenceIndex(recent)
        """What this end referenced to the peer: the only objects it serves."""
        self.peer_references = ReferenceIndex(recent)
        """What the peer referenced to this end: one size per digest."""
        self.unserved: set[str] = set()
        """Referenced objects that this end could not read from its store when the
        peer asked for them (it answered `unavailable`, 5.10.2 item 5)."""
        self.peer_holds = RecentDigests(recent)
        """Digests that the peer is known to hold (it sent them, or declined an
        offer); advisory, it only spares offers."""
        self.local = RecentDigests(recent)
        """Digests held here; advisory, it only spares asking the backend."""
        self._incoming: dict[str, _Incoming] = {}
        self._current: str | None = None
        self._offers: dict[int, frozenset[str]] = {}
        self._wants: dict[int, frozenset[str]] = {}
        """Outstanding wants by message id, until all their objects are committed or
        the peer answers `unavailable`."""
        self._want_of: dict[str, int] = {}
        """The want that asked for each object in progress."""
        self._plan_lock = asyncio.Lock()
        self._serve_queue: asyncio.Queue[tuple[wire.ObjectReference, int]] = (
            asyncio.Queue()
        )
        self._queued: set[str] = set()
        self._server: asyncio.Task[None] | None = None
        self._timer: asyncio.TimerHandle | None = None
        self._deadline = 0.0
        self._closed = False

    # Records -----------------------------------------------------------------------

    def reference(self, references: Iterable[wire.ObjectReference]) -> None:
        """Record that these objects are referenced to the peer (and so served)."""
        for reference in references:
            check_reference(reference, max_size=1 << 62)
            known = self.referenced.get(reference.digest)
            # S5 5.10: bytes are named by digest and size; one bytes may be referenced
            # with several media types.
            if known is not None and known.size != reference.size:
                raise ValueError(f"{reference.digest} is referenced with two sizes")
            self.referenced.put(reference)

    def forget_references(self) -> None:
        """Host side: objects are served until the next lifecycle call (5.10.2)."""
        self.referenced.clear()

    async def release(self, free: Callable[[frozenset[str]], Iterable[str]]) -> None:
        """Host side: `free` drops objects from the backend and returns the digests
        still held, so a later reference to a freed object is fetched again. It gets
        the digests in transfer, which it has to keep: `_commit` publishes an object
        before it records it. The plan lock keeps `_plan`'s look at the backend and
        its record together in the same way."""
        async with self._plan_lock:
            self.local.intersection_update(free(self.outstanding))

    def note_peer_references(
        self, references: Iterable[wire.ObjectReference]
    ) -> list[wire.ObjectReference]:
        """Check and record references from the peer; oversize ones are refused here,
        before any `want`."""
        accepted: dict[str, wire.ObjectReference] = {}
        for reference in references:
            check_reference(reference, max_size=self.max_object_size)
            known = self.peer_references.get(reference.digest)
            if known is not None and known.size != reference.size:
                raise ProtocolViolation(
                    "reference_invalid",
                    f"{reference.digest} is referenced with two sizes",
                )
            self.peer_references.put(reference)
            accepted[reference.digest] = reference
        return list(accepted.values())

    # Sending side ------------------------------------------------------------------

    async def offer(self, references: Iterable[wire.ObjectReference]) -> None:
        """Announce objects before the message that references them (5.10.2 item 1)."""
        fresh = [
            r for r in dict.fromkeys(references) if r.digest not in self.peer_holds
        ]
        self.reference(fresh)
        for start in range(0, len(fresh), self.max_digests):
            batch = fresh[start : start + self.max_digests]
            await self._announce(
                "offer",
                wire.OfferBody(objects=tuple(batch)),
                frozenset(r.digest for r in batch),
            )

    async def _announce(
        self, kind: str, body: object, digests: frozenset[str], re: int | None = None
    ) -> None:
        """Register under the write lock. A reply can arrive during drain()."""

        def assigned(identifier: int) -> None:
            if kind == "offer":
                self._offers[identifier] = digests
            elif digests:
                self._wants[identifier] = digests
                for digest in digests:
                    self._want_of[digest] = identifier

        try:
            await self._link.send_body(kind, body, re=re, assigned=assigned)
        except BaseException as error:
            # The frame may be partially written. Release every outstanding
            # transfer, including later batches already queued by _plan.
            self.fail(error)
            raise

    async def on_want(
        self, message_id: int, re: int | None, digests: frozenset[str]
    ) -> None:
        """The peer asks for objects: serve those referenced, refuse the others."""
        if len(digests) > self.max_digests:
            raise ProtocolViolation(
                "bounds_exceeded",
                f"want of {len(digests)} digests above {self.max_digests}",
            )
        if re is not None:
            offered = self._offers.pop(re, None)
            if offered is None:
                raise ProtocolViolation(
                    "correlation_invalid",
                    f"want answers {re}, which is no outstanding offer",
                )
            if not digests <= offered:
                raise ProtocolViolation(
                    "want_scope_invalid",
                    "a want answering an offer lists digests that were not offered",
                )
            self.peer_holds.update(offered - digests)
        outside = sorted(d for d in digests if d not in self.referenced)
        if outside and self._scope_violation:
            raise ProtocolViolation(
                "want_scope_invalid",
                f"want for objects never referenced to this host: {outside[0]}",
            )
        if outside:
            await self._link.send_body(
                "unavailable",
                wire.DigestsBody(digests=frozenset(outside)),
                re=message_id,
            )
        for digest in sorted(digests - set(outside)):
            reference = self.referenced.get(digest)
            assert reference is not None
            if reference.size == 0:
                raise ProtocolViolation(
                    "want_scope_invalid", "want for an empty object"
                )
            if digest not in self._queued:
                self._queued.add(digest)
                self._serve_queue.put_nowait((reference, message_id))
        if self._server is None and not self._serve_queue.empty():
            self._server = asyncio.get_running_loop().create_task(self._serve())

    async def _serve(self) -> None:
        try:
            while not self._serve_queue.empty() and not self._closed:
                reference, message_id = self._serve_queue.get_nowait()
                try:
                    async with asyncio.timeout(self.progress_seconds) as progress:
                        await self._send_object(reference, message_id, progress)
                except TimeoutError:
                    if not progress.expired():
                        raise
                    self._stall(frozenset({reference.digest}))
                    return
                finally:
                    self._queued.discard(reference.digest)
        except asyncio.CancelledError:
            raise
        except BaseException as error:
            self._on_error(error)
        finally:
            self._server = None
            if not self._serve_queue.empty() and not self._closed:
                self._server = asyncio.get_running_loop().create_task(self._serve())

    async def _send_object(
        self,
        reference: wire.ObjectReference,
        message_id: int,
        progress: asyncio.Timeout,
    ) -> None:
        reader = await asyncio.to_thread(self._backend.open, reference)
        if reader is None:
            # Referenced, but the store cannot produce it (a restore page that was
            # lost): the peer is told, and it is no violation of the peer (5.10.2).
            self.unserved.add(reference.digest)
            await self._link.send_body(
                "unavailable",
                wire.DigestsBody(digests=frozenset({reference.digest})),
                re=message_id,
            )
            return
        try:
            loop = asyncio.get_running_loop()
            seconds = self.progress_seconds
            offset = 0
            while offset < reference.size:
                length = min(self.chunk_size, reference.size - offset)
                data = await asyncio.to_thread(reader.read, offset, length)
                if len(data) != length:
                    raise ProtocolViolation(
                        "source_invalid",
                        f"{reference.digest}: source returned {len(data)} of {length} bytes",
                    )
                await self._link.send_chunk(reference.digest, offset, data)
                if seconds is not None:
                    progress.reschedule(loop.time() + seconds)
                offset += length
        finally:
            reader.close()
        self.peer_holds.add(reference.digest)

    # Receiving side ----------------------------------------------------------------

    async def on_offer(
        self, message_id: int, references: tuple[wire.ObjectReference, ...]
    ) -> None:
        """The peer announces objects: record them and want those that are missing."""
        if len(references) > self.max_digests:
            raise ProtocolViolation(
                "bounds_exceeded",
                f"offer of {len(references)} objects above {self.max_digests}",
            )
        accepted = self.note_peer_references(references)
        await self._plan(accepted, answering=message_id)

    async def ensure(self, references: Iterable[wire.ObjectReference]) -> None:
        """Hold every object: want what is missing and wait until it is verified."""
        unique = list(dict.fromkeys(references))
        waits = await self._plan(unique, answering=None)
        if waits:
            await asyncio.gather(*waits)

    async def _plan(
        self, references: list[wire.ObjectReference], *, answering: int | None
    ) -> list[asyncio.Future[None]]:
        waits: list[asyncio.Future[None]] = []
        wanted: list[str] = []
        async with self._plan_lock:
            for reference in references:
                digest = reference.digest
                if digest in self.local:
                    continue
                incoming = self._incoming.get(digest)
                if incoming is not None:
                    waits.append(incoming.future)
                    continue
                if await asyncio.to_thread(self._backend.has, reference):
                    self.local.add(digest)
                    continue
                if reference.size == 0:
                    writer = self._backend.begin(reference)
                    await asyncio.to_thread(writer.commit)
                    self.local.add(digest)
                    continue
                future: asyncio.Future[None] = (
                    asyncio.get_running_loop().create_future()
                )
                future.add_done_callback(lambda f: f.cancelled() or f.exception())
                self._incoming[digest] = _Incoming(reference, future)
                waits.append(future)
                wanted.append(digest)
            if wanted:
                self._touch()
            batches = [
                wanted[i : i + self.max_digests]
                for i in range(0, len(wanted), self.max_digests)
            ]
            for index, batch in enumerate(
                batches or ([[]] if answering is not None else [])
            ):
                digests = frozenset(batch)
                await self._announce(
                    "want",
                    wire.DigestsBody(digests=digests),
                    digests,
                    re=answering if index == 0 else None,
                )
        return waits

    def on_chunk(self, payload: bytes) -> None:
        """Check one chunk frame (5.10.3) and add its bytes to the object in progress."""
        if len(payload) <= 40:
            raise ProtocolViolation(
                "chunk_invalid",
                "a chunk needs a 32-byte digest, an 8-byte offset and at least one byte",
            )
        digest = "sha256:" + payload[:32].hex()
        offset = int.from_bytes(payload[32:40], "big")
        data = payload[40:]
        incoming = self._incoming.get(digest)
        if incoming is None or incoming.done:
            raise ProtocolViolation(
                "chunk_unsolicited", f"chunk of {digest}, which no want asked for"
            )
        if self._current is not None and self._current != digest:
            raise ProtocolViolation(
                "chunk_interleaved", f"chunk of {digest} inside {self._current}"
            )
        if offset != incoming.received:
            raise ProtocolViolation(
                "chunk_offset_invalid",
                f"{digest}: chunk at {offset}, expected {incoming.received}",
            )
        if len(data) > self.chunk_size:
            raise ProtocolViolation(
                "chunk_size_invalid",
                f"chunk of {len(data)} bytes above {self.chunk_size}",
            )
        size = incoming.reference.size
        if incoming.received + len(data) > size:
            raise ProtocolViolation(
                "chunk_overrun", f"{digest}: more bytes than the declared {size}"
            )
        if incoming.writer is None:
            incoming.writer = self._backend.begin(incoming.reference)
        self._current = digest
        incoming.writer.write(data)
        incoming.hasher.update(data)
        incoming.received += len(data)
        self._touch()
        if incoming.received < size:
            return
        self._current = None
        actual = "sha256:" + incoming.hasher.hexdigest()
        if actual != digest:
            incoming.writer.abort()
            raise ProtocolViolation(
                "object_digest_invalid", f"{digest}: the bytes hash to {actual}"
            )
        incoming.done = True
        asyncio.get_running_loop().create_task(self._commit(incoming))

    async def _commit(self, incoming: _Incoming) -> None:
        digest = incoming.reference.digest
        assert incoming.writer is not None
        try:
            await asyncio.to_thread(incoming.writer.commit)
        except BaseException as error:
            self._incoming.pop(digest, None)
            self._retire(digest)
            if not incoming.future.done():
                incoming.future.set_exception(error)
            self._on_error(error)
            return
        self.local.add(digest)
        self.peer_holds.add(digest)
        self._incoming.pop(digest, None)
        self._retire(digest)
        if not incoming.future.done():
            incoming.future.set_result(None)
        if not self._incoming:
            self._cancel_timer()

    def _retire(self, digest: str) -> None:
        """The object of `digest` is committed or failed: its want is done with it,
        and a want with no object left is retired."""
        identifier = self._want_of.pop(digest, None)
        asked = None if identifier is None else self._wants.get(identifier)
        if identifier is not None and asked is not None:
            if all(self._want_of.get(d) != identifier for d in asked):
                del self._wants[identifier]

    def on_unavailable(self, re: int, digests: frozenset[str]) -> None:
        """The peer cannot serve a want (5.10.2 item 5)."""
        if not digests:
            # It names nothing it cannot serve: it is no answer to a want, and it
            # leaves the want outstanding.
            raise ProtocolViolation(
                "correlation_invalid", "unavailable names no digest of a want"
            )
        asked = self._wants.get(re)
        if asked is None or not digests <= asked:
            raise ProtocolViolation(
                "correlation_invalid", "unavailable names no outstanding want"
            )
        del self._wants[re]
        for digest in asked:
            if self._want_of.get(digest) == re:
                del self._want_of[digest]
        if self._unavailable_violation:
            raise ProtocolViolation(
                "object_unavailable",
                f"the host cannot serve objects it referenced: {sorted(digests)[0]}",
            )
        for digest in digests:
            incoming = self._incoming.pop(digest, None)
            if incoming is not None:
                if incoming.writer is not None:
                    incoming.writer.abort()
                incoming.future.set_exception(ObjectUnavailable(digests))
        if not self._incoming:
            self._cancel_timer()

    # Progress ----------------------------------------------------------------------

    def _touch(self) -> None:
        if self.progress_seconds is None or self._closed:
            return
        loop = asyncio.get_running_loop()
        self._deadline = loop.time() + self.progress_seconds
        if self._timer is None:
            self._timer = loop.call_at(self._deadline, self._check_stall)

    def _cancel_timer(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def _check_stall(self) -> None:
        self._timer = None
        if self._closed or not self._incoming:
            return
        loop = asyncio.get_running_loop()
        if loop.time() < self._deadline:
            self._timer = loop.call_at(self._deadline, self._check_stall)
            return
        self._stall(frozenset(self._incoming))

    def _stall(self, digests: frozenset[str]) -> None:
        seconds = self.progress_seconds
        assert seconds is not None
        self.fail(TransferStalled(digests, seconds))
        if self._on_stalled is not None:
            outcome = self._on_stalled(digests, seconds)
            if asyncio.iscoroutine(outcome):
                asyncio.get_running_loop().create_task(outcome)

    # End ---------------------------------------------------------------------------

    def fail(self, error: BaseException) -> None:
        """Fail every outstanding transfer; the connection is over."""
        self._closed = True
        self._cancel_timer()
        for incoming in self._incoming.values():
            if incoming.writer is not None and not incoming.done:
                incoming.writer.abort()
            if not incoming.future.done():
                incoming.future.set_exception(error)
        self._incoming.clear()
        self._offers.clear()
        self._wants.clear()
        self._want_of.clear()
        self.referenced.close()
        self.peer_references.close()
        if self._server is not None and self._server is not asyncio.current_task():
            self._server.cancel()

    @property
    def outstanding(self) -> frozenset[str]:
        return frozenset(self._incoming)
