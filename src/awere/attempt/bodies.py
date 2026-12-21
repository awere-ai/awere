"""The network bodies of an attempt: stored, or retained until a restore list stores them
(S9 9.10.2 item 5, 9.10.3; S7 7.6.1 item 7, 7.12.5).

The mediator hands the controller each body of a `run.network` record (`body`) and,
under full recording, a streamed reply's body as it arrives (`spool`). Under full
recording every body is an object of the working store at once. Under digest recording
the record keeps only the body's digest, and `NetworkBodies` holds in memory the bytes
that a checkpoint's restore list may still need, each set with one owner:

- the bodies of the record being journaled, until the controller has journaled it
  (`journaled`);
- the bodies of each execution, from its records until the controller handles the
  call's outcome (`call_ended`);
- the bodies of the executions that ran exactly one task, per instance, from the commit
  (`task_ran`) until the instance's next capture, whose restore list stores the ones it
  names (`stored_exchange`) and so takes them over (`captured`).

The attempt's controller is the only caller; nothing here journals or reaches a host.
"""

from __future__ import annotations

from collections.abc import Mapping

from awere.attempt.netrecovery import cited_object_from_ref
from awere.base.digest import sha256_text
from awere.network.attempt import BODY_MEDIA_TYPE
from awere.network.replay import BODY_DIGEST
from awere.storage.objects.store import LocalObjectStore, ObjectWriter


class BodySpool:
    """A streamed reply's body as an object being written (`network.attempt.Spool`):
    each segment fsynced in the object's page before it is released, the object
    published at the settlement."""

    def __init__(self, writer: ObjectWriter) -> None:
        self._writer = writer

    def write(self, data: bytes) -> None:
        self._writer.write(data)

    def sync(self) -> None:
        self._writer.sync()

    def commit(self) -> Mapping[str, object]:
        stored = self._writer.commit()
        return {
            "digest": stored.digest,
            "media_type": BODY_MEDIA_TYPE,
            "size": stored.size,
        }

    def abort(self) -> None:
        self._writer.abort()


class NetworkBodies:
    """The bodies of an attempt's network records (see the module docstring).

    Args:
        objects: the run's object store, where bodies are stored and read.
        full: whether the attempt records bodies in full (else digests only).
    """

    def __init__(self, objects: LocalObjectStore, *, full: bool) -> None:
        self._objects = objects
        self._full = full
        self._unstored: dict[str, bytes] = {}
        """The bodies of the record being journaled, by digest."""
        self._by_execution: dict[str, dict[str, bytes]] = {}
        """The bodies of each execution until its outcome is handled."""
        self._by_instance: dict[str, dict[str, bytes]] = {}
        """The bodies of the one-task executions of each instance until its capture."""

    def body(self, data: bytes) -> Mapping[str, object]:
        """Store one body of a network record (S9 9.10.2 item 5); identical ones once.
        Under digest recording the record keeps its digest only (S7 7.6.1 item 7)."""
        if not self._full:
            digest = sha256_text(data)
            self._unstored[digest] = data
            return {BODY_DIGEST: digest}
        stored = self._objects.put(data, media_type=BODY_MEDIA_TYPE)
        return {
            "digest": stored.digest,
            "media_type": BODY_MEDIA_TYPE,
            "size": stored.size,
        }

    def spool(self) -> BodySpool:
        """A streamed reply's body object, written as its segments arrive, so that
        its bytes are stored once (S7 7.7.1)."""
        return BodySpool(self._objects.writer(media_type=BODY_MEDIA_TYPE))

    def journaled(self, payload: Mapping[str, object]) -> None:
        """The network record `payload` is journaled: the bodies held for it now
        belong to its execution."""
        if self._unstored:
            execution = payload.get("execution")
            if isinstance(execution, str):
                self._by_execution.setdefault(execution, {}).update(self._unstored)
            self._unstored.clear()

    def call_ended(self, execution: str) -> dict[str, bytes] | None:
        """Hand over the bodies of `execution`, whose outcome is being handled."""
        return self._by_execution.pop(execution, None)

    def task_ran(self, name: str, bodies: Mapping[str, bytes]) -> None:
        """`name` committed an execution that ran one task: its bodies may belong to
        that task's restore list at the next capture of `name`."""
        self._by_instance.setdefault(name, {}).update(bodies)

    def of_instance(self, name: str) -> Mapping[str, bytes]:
        """The bodies held for the next capture of `name`."""
        return self._by_instance.get(name, {})

    def captured(self, name: str) -> None:
        """`name` was captured: its restore lists hold what they need."""
        self._by_instance.pop(name, None)

    def stored(self, ref: Mapping[str, object]) -> bytes:
        """The bytes of a stored body."""
        return self._objects.get(cited_object_from_ref(ref))

    def stored_exchange(
        self, exchange: Mapping[str, object], held: Mapping[str, bytes]
    ) -> Mapping[str, object]:
        """`exchange` of a restore list with each body kept as its digest stored from
        the bytes the attempt holds."""
        found = dict(exchange)
        for member in ("request", "response"):
            value = exchange.get(member)
            ref = value.get("body") if isinstance(value, Mapping) else None
            if isinstance(value, Mapping) and isinstance(ref, Mapping):
                if BODY_DIGEST in ref:
                    stored = self._objects.put(
                        held[str(ref[BODY_DIGEST])], media_type=BODY_MEDIA_TYPE
                    )
                    found[member] = {
                        **value,
                        "body": {
                            "digest": stored.digest,
                            "media_type": BODY_MEDIA_TYPE,
                            "size": stored.size,
                        },
                    }
        return found
