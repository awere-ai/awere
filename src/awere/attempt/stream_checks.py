"""Reconcile released network segments with the settlement (S7B 7B.9.1)."""

from __future__ import annotations

import hashlib
from collections.abc import Iterable, Mapping
from itertools import pairwise
from typing import Any

from awere.attempt.netrecovery import cited_object_from_ref
from awere.attempt.records import RecordError
from awere.base.canonical import canonical_bytes
from awere.base.digest import is_digest
from awere.network.replay import BODY_DIGEST
from awere.values.errors import StorageError
from awere.values.storage import ObjectStore


def check_stream(
    stream: ReplyStream | None,
    p: Mapping[str, Any],
    objects: ObjectStore | None,
    *,
    full: bool,
) -> None:
    if stream is not None:
        stream.settle(p, objects, full=full)
    elif p["outcome"] == "mediator_lost" and p["bytes"]["response"] != 0:
        raise RecordError("lost reply has bytes without preceding segments")
    elif isinstance(response := p.get("response"), Mapping) and "segments" in response:
        if p.get("source_mode") == "live":
            raise RecordError("live streamed response has no preceding segments")
        if p.get("source_mode") in ("recorded", "cached"):
            _check_recorded(response, p["bytes"]["response"], p["outcome"], full)


def _check_recorded(
    response: Mapping[str, Any], count: int, outcome: str, full: bool
) -> None:
    body = response.get("body")
    if not isinstance(body, Mapping):
        raise RecordError("missing recorded stream body")
    if (
        not full
        and body.keys() == {BODY_DIGEST}
        and isinstance(body[BODY_DIGEST], str)
        and is_digest(body[BODY_DIGEST])
    ):
        size = count
    else:
        size = body.get("size")
        if type(size) is not int or (outcome == "ok" and size != count):
            raise RecordError("recorded stream length differs from stored body")
    offsets = response["segments"]
    if (
        not isinstance(offsets, (list, tuple))
        or not offsets
        or any(type(value) is not int for value in offsets)
        or offsets[0] != 0
        or offsets[-1] >= size
        or any(a >= b for a, b in pairwise(offsets))
    ):
        raise RecordError("invalid recorded stream offsets")


class ReplyStream:
    """Only the head and range commitments of an unfinished reply."""

    def __init__(self, first: Mapping[str, Any]) -> None:
        self.identity = self._identity(first)
        self.head = first.get("response")
        self.parts: list[tuple[int, int, str]] = []
        self.size = 0

    @staticmethod
    def _identity(p: Mapping[str, Any]) -> tuple[object, ...]:
        return p["source"], p["execution"], p["route"]

    def add(self, p: Mapping[str, Any]) -> None:
        if self.identity != self._identity(p):
            raise RecordError("network stream changed identity")
        if p["offset"] != self.size or p["size"] <= 0:
            raise RecordError("non-contiguous network segment")
        if not isinstance(self.head, Mapping) or self.parts and "response" in p:
            raise RecordError("only the first segment must carry the response head")
        self.parts.append((self.size, p["size"], p["digest"]))
        self.size += p["size"]

    def settle(
        self, p: Mapping[str, Any], objects: ObjectStore | None, *, full: bool
    ) -> None:
        if self.identity != self._identity(p):
            raise RecordError("network stream changed identity")
        response = p.get("response")
        if not isinstance(response, Mapping):
            raise RecordError("missing streamed response")
        head = {key: response.get(key) for key in ("status", "headers")}
        offsets = [offset for offset, _, _ in self.parts]
        count = p["bytes"]["response"]
        if count < self.size:
            raise RecordError("settled response length differs from segments")
        if count > self.size:
            if p["outcome"] == "ok":
                offsets.append(self.size)  # Final bytes released after settlement.
            elif p["outcome"] != "not_delivered":
                raise RecordError("unexpected bytes after the last segment")
        body = response.get("body")
        if (
            canonical_bytes(head) != canonical_bytes(self.head)
            or canonical_bytes(response.get("segments")) != canonical_bytes(offsets)
            or not isinstance(body, Mapping)
        ):
            raise RecordError("settled response differs from segments")
        if not full and body.keys() == {BODY_DIGEST}:
            digest = body[BODY_DIGEST]
            if (
                not isinstance(digest, str)
                or not is_digest(digest)
                or (
                    len(self.parts) == 1
                    and count == self.size
                    and self.parts[0][2] != digest
                )
            ):
                raise RecordError("invalid streamed response digest")
            return
        if objects is None or body.get("size") != count:
            raise RecordError("settled response differs from stored body")
        try:
            with objects.open(cited_object_from_ref(body)) as reader:
                self._verify_ranges(reader.chunks(), count)
        except (StorageError, KeyError, TypeError, ValueError) as error:
            raise RecordError(f"invalid streamed response body: {error}") from error

    def _verify_ranges(self, chunks: Iterable[bytes], count: int) -> None:
        index = total = 0
        digest = hashlib.sha256()
        for chunk in chunks:
            data = memoryview(chunk)
            while data and index < len(self.parts):
                start, size, expected = self.parts[index]
                take = min(len(data), start + size - total)
                digest.update(data[:take])
                total += take
                data = data[take:]
                if total == start + size:
                    if f"sha256:{digest.hexdigest()}" != expected:
                        raise RecordError(f"segment digest differs at offset {start}")
                    index += 1
                    digest = hashlib.sha256()
            total += len(data)
        if total != count:
            raise RecordError("stored response length differs")
