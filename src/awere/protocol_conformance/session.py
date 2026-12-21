"""A scripted framework: the calls of S5 5.7 against one host, with the duties of the
framework end (answer `want`, accept chunks, receipt evidence, confirm captures).

`Session` wraps a `Peer`. Its methods send one lifecycle call and read until its
answer, serving what the host asks on the way and checking what it sends: evidence
sequence and window, object transfers (5.10), the bounds of a snapshot (5.7.4) and
the `re` of every answer.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from awere.base.digest import sha256_text
from awere.base.pointer import split
from awere.base.protocol.constants import FEATURE_MINOR, MAJOR, SUPPORTED_MINOR_MAX
from awere.base.protocol.errors import ProtocolViolation
from awere.base.protocol.handshake import choose_from_ranges
from awere.base.protocol.snapshot import Baseline, check_snapshot
from awere.base.refusal import Refusal
from awere.protocol_conformance.peer import (
    EOF,
    TIMING,
    Fail,
    HostMisbehaved,
    HostSetup,
    Peer,
    Received,
    Value,
    build,
    stderr_suffix,
)

OFFERED_FEATURES = frozenset({"directed_delivery", "wake_on", "measured"})
"""Features the scripted framework offers; real components are not scripted here."""
DEFAULT_LIMITS: Value = {
    "chunk_size": 1 << 20,
    "evidence_window": 8,
    "frame_limit": 16 << 20,
    "max_digests": 64,
    "max_requests": 64,
    "max_timers": 1000,
}

type Hook = Callable[[Received], Awaitable[None]]


@dataclass
class Transfer:
    """An object that the host sends in chunks."""

    reference: Value
    data: bytearray = field(default_factory=bytearray)


@dataclass
class Answer:
    """The answer to a call, with what came before it."""

    message: Value
    evidence: list[Value] = field(default_factory=list)
    offers: list[Value] = field(default_factory=list)

    @property
    def kind(self) -> str:
        return self.message["kind"]

    @property
    def body(self) -> Value:
        return self.message["body"]

    @property
    def id(self) -> int:
        return self.message["id"]


class Session:
    """The framework end of one host connection, with the state it keeps."""

    def __init__(self, peer: Peer, hello: Value, welcome: Value) -> None:
        self.peer = peer
        self.hello = hello
        self.welcome = welcome
        self.limits: Value = welcome["body"]["limits"]
        self._deferred: list[Received] = []
        self.objects: dict[str, bytes] = {}
        """Objects held: received from the host, or made by the suite."""
        self.referenced: set[str] = set()
        """Objects that the framework referenced to the host (it serves only those)."""
        self.incoming: dict[str, Transfer] = {}
        self.wants: list[Value] = []
        """The `want` messages that the host has sent, in order."""
        self.baseline = Baseline()
        self.baseline_entries: dict[str, Value] = {}
        self.evidence_seen: dict[str, int] = {}
        self.unacknowledged = 0
        self.max_unacknowledged = 0
        self.on_evidence: Hook | None = None
        """Called for each evidence message instead of the immediate receipt."""

    # Opening -----------------------------------------------------------------------

    @classmethod
    async def open(
        cls,
        setup: HostSetup,
        *,
        instance: str = "probe-1",
        timebase: int = 10**9,
        limits: Mapping[str, int] | None = None,
        features: frozenset[str] | None = None,
        peer: Peer | None = None,
    ) -> Session:
        """Start the host, read `hello` and answer with `welcome`."""
        peer = peer or await Peer.start(setup, instance=instance, timebase=timebase)
        try:
            hello = await peer.expect("hello")
            check_hello(hello, instance)
            body = hello["body"]
            merged = {**DEFAULT_LIMITS, **(limits or {})}
            minor = _negotiated_minor(body["versions"])
            chosen = (
                frozenset(
                    feature
                    for feature in body["features"]
                    if feature in OFFERED_FEATURES
                    and FEATURE_MINOR.get(feature, 0) <= minor
                )
                if features is None
                else features
            )
            welcome_id = await peer.send(
                "welcome",
                {
                    "features": sorted(chosen),
                    "limits": merged,
                    "version": {"major": MAJOR, "minor": minor},
                },
                re=hello["id"],
            )
            peer.negotiated(minor, chosen, merged["frame_limit"])
            peer.chunk_size = merged["chunk_size"]
            welcome = {
                "id": welcome_id,
                "body": {"limits": merged, "features": sorted(chosen)},
            }
            return cls(peer, hello, welcome)
        except BaseException:
            await peer.close()
            raise

    @property
    def window(self) -> int:
        return int(self.limits["evidence_window"])

    @property
    def features(self) -> frozenset[str]:
        return frozenset(self.welcome["body"]["features"])

    async def close_peer(self) -> None:
        await self.peer.close()

    # Lifecycle calls ---------------------------------------------------------------

    async def credentials(self, needs: Mapping[str, str] | None = None) -> int:
        return await self.peer.send("credentials", {"needs": dict(needs or {})})

    async def start(
        self,
        *,
        config: object = None,
        credentials: Mapping[str, str] | None = None,
        t0: int = 0,
    ) -> Answer:
        """`credentials` then `initialize`; returns the answer to `initialize`."""
        await self.credentials(credentials)
        return await self.initialize(config=config, t0=t0)

    async def initialize(
        self,
        *,
        config: object = None,
        t0: int = 0,
        environment: Mapping[str, Any] | None = None,
    ) -> Answer:
        call = await self.peer.send(
            "initialize",
            {
                "config": config,
                "environment": dict(environment or {}),
                "t0": t0,
                "timebase": self.peer.timebase,
            },
        )
        return await self.converse(call)

    async def restore(
        self,
        snapshot: Mapping[str, Value],
        *,
        config: object = None,
        t: int = 0,
    ) -> Answer:
        for entry in snapshot.values():
            self._reference_entry(entry)
        call = await self.peer.send(
            "restore",
            {
                "config": config,
                "environment": {},
                "snapshot": {"entries": dict(snapshot)},
                "t": t,
                "timebase": self.peer.timebase,
            },
        )
        answer = await self.converse(call)
        if answer.kind == "restored":
            self.baseline = Baseline()
            self.baseline.adopt(
                {key: build("SnapshotEntry", entry) for key, entry in snapshot.items()}
            )
            self.baseline_entries = dict(snapshot)
        return answer

    async def advance(
        self,
        *,
        t: int = 0,
        bound: int | None = None,
        inputs: Sequence[Value] = (),
        timers: Sequence[Value] = (),
        execution: str = "e1",
    ) -> Answer:
        for item in inputs:
            for reference in _listed(item["value"], item.get("object_pointers", [])):
                self.referenced.add(reference["digest"])
        call = await self.send_advance(
            t=t, bound=bound, inputs=inputs, timers=timers, execution=execution
        )
        return await self.converse(call, execution=execution)

    async def send_advance(
        self,
        *,
        t: int = 0,
        bound: int | None = None,
        inputs: Sequence[Value] = (),
        timers: Sequence[Value] = (),
        execution: str = "e1",
    ) -> int:
        """Send `advance` without reading the answer (for window and overlap tests)."""
        return await self.peer.send(
            "advance",
            {
                "bound": {"kind": "none"}
                if bound is None
                else {"at": bound, "kind": "time"},
                "execution": execution,
                "inputs": list(inputs),
                "t": t,
                "timers_due": list(timers),
            },
        )

    async def capture(self, *, confirm: bool = True) -> tuple[Answer, Value]:
        """`capture`; returns the answer and the full snapshot (`unchanged` resolved).

        With `confirm` the framework sends `captured_ok`, which makes the snapshot the
        host's baseline (S5 5.7.1).
        """
        call = await self.peer.send("capture")
        answer = await self.converse(call)
        if answer.kind != "captured":
            return answer, {}
        entries = answer.body["snapshot"]["entries"]
        snapshot = build("Snapshot", {"entries": entries})
        try:
            check_snapshot(snapshot, allow_unchanged=True)
            resolved = self.baseline.resolve(snapshot)
        except ProtocolViolation as violation:
            raise HostMisbehaved(
                f"captured: {violation.code}: {violation.message}"
            ) from None
        full: Value = {}
        for key, entry in entries.items():
            if entry["kind"] == "unchanged":
                full[key] = self.baseline_entries[key]
            else:
                full[key] = entry
        for entry in full.values():
            await self._complete_entry(entry)
        if confirm:
            await self.peer.send("captured_ok", re=answer.id)
            self.baseline = Baseline()
            self.baseline.adopt(dict(resolved))
            self.baseline_entries = dict(full)
        return answer, full

    async def close(self, reason: str = "conformance") -> Answer:
        call = await self.peer.send("close", {"reason": reason})
        return await self.converse(call)

    # Reading -----------------------------------------------------------------------

    async def converse(
        self, call: int, *, execution: str | None = None, timeout: float | None = None
    ) -> Answer:
        """Read until the answer to `call`, serving what the host asks on the way."""
        evidence: list[Value] = []
        offers: list[Value] = []
        expected_seq = 1
        timeout = TIMING.call if timeout is None else timeout
        while True:
            received = (
                self._deferred.pop(0)
                if self._deferred
                else await self.peer.receive(timeout)
            )
            if received.kind == "eof":
                raise Fail(
                    "the host closed the connection during a call"
                    f" (messages: {self.peer.recent()})" + stderr_suffix(self.peer)
                )
            if received.kind == "chunk":
                self._on_chunk(received)
                continue
            assert received.message is not None
            message = received.message
            kind = received.kind
            if kind == "evidence":
                if execution is None:
                    raise HostMisbehaved(
                        "evidence outside an advance (S5 5.7.3 item 1)"
                    )
                body = message["body"]
                if body["execution"] != execution:
                    raise HostMisbehaved(
                        f"evidence of execution {body['execution']!r}, "
                        f"the call is {execution!r}"
                    )
                if body["sequence"] != expected_seq:
                    raise HostMisbehaved(
                        f"evidence sequence {body['sequence']}, expected {expected_seq}"
                    )
                expected_seq += 1
                self.unacknowledged += 1
                self.max_unacknowledged = max(
                    self.max_unacknowledged, self.unacknowledged
                )
                if self.unacknowledged > self.window:
                    raise HostMisbehaved(
                        f"{self.unacknowledged} evidence messages unacknowledged, "
                        f"the window is {self.window} (S5 5.7.3 item 2)"
                    )
                for ref in _listed(body["record"], body["object_pointers"]):
                    await self.have(ref)
                evidence.append(message)
                if self.on_evidence is not None:
                    await self.on_evidence(received)
                else:
                    await self.acknowledge(message)
                continue
            if kind == "offer":
                offers.append(message)
                await self._on_offer(message)
                continue
            if kind == "want":
                await self._on_want(message)
                continue
            if kind == "unavailable":
                raise HostMisbehaved(
                    "unavailable from the host, though nothing was wanted"
                )
            if message.get("re") == call:
                answer = Answer(message, evidence, offers)
                if kind != "failure":
                    await self._complete_answer(answer)
                return answer
            raise HostMisbehaved(
                f"{kind} (re {message.get('re')}) while waiting for the answer to {call}"
            )

    async def acknowledge(self, evidence: Value) -> None:
        """The receipt of an evidence message (S5 5.7.3)."""
        await self.peer.send(
            "evidence_receipt",
            {"sequence": evidence["body"]["sequence"]},
            re=evidence["id"],
        )
        self.unacknowledged -= 1

    # Objects (S5 5.10) --------------------------------------------------------------

    async def _on_offer(self, message: Value) -> None:
        refs = message["body"]["objects"]
        if len(refs) > int(self.limits["max_digests"]):
            raise HostMisbehaved("an offer above max_digests")
        missing = []
        for ref in refs:
            if ref["size"] > (1 << 31):
                raise HostMisbehaved("offered object of absurd size")
            if ref["digest"] not in self.objects and ref["digest"] not in self.incoming:
                missing.append(ref)
        for ref in missing:
            if ref["size"] > 0:
                self.incoming[ref["digest"]] = Transfer(ref)
            else:
                self.objects[ref["digest"]] = b""
        wanted = sorted({r["digest"] for r in missing if r["size"] > 0})
        await self.peer.send("want", {"digests": wanted}, re=message["id"])

    async def _on_want(self, message: Value) -> None:
        self.wants.append(message)
        digests = message["body"]["digests"]
        if message.get("re") is not None:
            raise HostMisbehaved(
                "a want from the host answers an offer of the framework"
            )
        unavailable = [d for d in digests if d not in self.referenced]
        if unavailable:
            await self.peer.send(
                "unavailable", {"digests": unavailable}, re=message["id"]
            )
        for digest in digests:
            if digest in self.referenced and digest in self.objects:
                await self.peer.serve_object(self.objects[digest], digest)

    def _on_chunk(self, chunk: Received) -> None:
        digest = chunk.digest
        assert digest is not None
        transfer = self.incoming.get(digest)
        if transfer is None:
            raise HostMisbehaved(f"a chunk for {digest[:15]}, which nobody wanted")
        size = transfer.reference["size"]
        if chunk.offset != len(transfer.data):
            raise HostMisbehaved(
                f"chunk at offset {chunk.offset}, expected {len(transfer.data)}"
            )
        if not chunk.data or len(chunk.data) > int(self.limits["chunk_size"]):
            raise HostMisbehaved(f"chunk of {len(chunk.data)} bytes")
        if chunk.offset + len(chunk.data) > size:
            raise HostMisbehaved("chunk beyond the object's declared size")
        started = [d for d, t in self.incoming.items() if d != digest and t.data]
        if started:
            raise HostMisbehaved("chunks of different objects are interleaved")
        transfer.data += chunk.data
        if len(transfer.data) == size:
            data = bytes(transfer.data)
            if sha256_text(data) != digest:
                raise HostMisbehaved(f"object {digest[:15]} does not match its digest")
            self.objects[digest] = data
            del self.incoming[digest]

    async def _complete_answer(self, answer: Answer) -> None:
        """A message that references objects is complete when the objects are held
        (S5 5.10.2 item 7); ask for those the host did not offer."""
        for ref in _references(answer.body):
            await self.have(ref)

    async def _complete_entry(self, entry: Value) -> None:
        for ref in _entry_references(entry):
            await self.have(ref)

    async def have(self, ref: Value) -> None:
        digest = ref["digest"]
        if digest in self.objects:
            return
        if ref["size"] == 0:
            self.objects[digest] = b""
            return
        if digest not in self.incoming:
            self.incoming[digest] = Transfer(ref)
            await self.peer.send("want", {"digests": [digest]})
        while digest in self.incoming:
            received = await self.peer.receive(TIMING.call)
            if received.kind == "chunk":
                self._on_chunk(received)
            elif received.kind == "eof":
                raise Fail("the host closed the connection during an object transfer")
            elif received.kind == "unavailable":
                raise HostMisbehaved(
                    "the host cannot serve an object that its own message references"
                )
            elif received.kind == "offer":
                assert received.message is not None
                await self._on_offer(received.message)
            elif received.kind == "want":
                assert received.message is not None
                await self._on_want(received.message)
            else:
                self._deferred.append(received)

    def _reference_entry(self, entry: Value) -> None:
        for ref in _entry_references(entry):
            self.referenced.add(ref["digest"])

    def hold(self, data: bytes) -> Value:
        """Make an object the framework can reference; returns its ref."""
        digest = sha256_text(data)
        self.objects[digest] = data
        self.referenced.add(digest)
        return {
            "digest": digest,
            "media_type": "application/octet-stream",
            "size": len(data),
        }


# Helpers ----------------------------------------------------------------------------


def _negotiated_minor(versions: Value) -> int:
    """Choose the highest common minor using the framework’s negotiation rules."""
    choice = choose_from_ranges(
        {key: (span["minor_min"], span["minor_max"]) for key, span in versions.items()},
        {MAJOR: (0, SUPPORTED_MINOR_MAX)},
    )
    if isinstance(choice, Refusal):
        raise HostMisbehaved(
            f"hello offers no usable range of protocol {MAJOR} ({choice.why}): {choice.fix}"
        )
    return choice.minor


def check_hello(hello: Value, instance: str) -> None:
    """The rules for `hello` that the schema does not carry (S5 5.4, 5.6)."""
    if hello["id"] != 1:
        raise HostMisbehaved(f"the first message has id {hello['id']}, not 1")
    body = hello["body"]
    if body["instance"] != instance:
        raise HostMisbehaved(
            f"hello names instance {body['instance']!r}, the bootstrap file {instance!r}"
        )
    _negotiated_minor(body["versions"])
    for name in ("frame_limit", "chunk_size", "evidence_window"):
        if body["limits"][name] < 1:
            raise HostMisbehaved(f"hello limit {name} is below 1")


def _references(body: Value) -> list[Value]:
    """The object references of an answer body: outputs and snapshot entries."""
    found: list[Value] = []
    for output in body.get("outputs", []):
        found.extend(_listed(output["value"], output.get("object_pointers", [])))
    snapshot = body.get("snapshot")
    if snapshot is not None:
        for entry in snapshot["entries"].values():
            found.extend(_entry_references(entry))
    seen: dict[str, Value] = {}
    for ref in found:
        seen.setdefault(ref["digest"], ref)
    return list(seen.values())


def _entry_references(entry: Value) -> list[Value]:
    if entry["kind"] == "binary":
        return [entry["object"]]
    return []


def _listed(value: object, pointers: Sequence[str]) -> list[Value]:
    """The references at the listed JSON pointers of a value (S5 5.7.2)."""
    found: list[Value] = []
    for pointer in pointers:
        member: Any = value
        for token in split(pointer):
            member = member[int(token)] if isinstance(member, list) else member[token]
        found.append(member)
    return found


__all__ = [
    "EOF",
    "Answer",
    "Session",
    "Value",
    "check_hello",
]
