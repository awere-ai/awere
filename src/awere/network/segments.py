"""Streamed replies (spec S9 9.6.8 step 15 and S7 7.7.1): a reply whose
body has no length, chunked or ended by the close of its connection (server-sent events
in particular), is released to its client in segments while it arrives, instead of
buffered whole.

The process that reads the upstream response feeds the body to a `Streamer` as it
arrives (`upstream.exchange`). The streamer's own thread cuts it into segments by the
batch rule: a segment closes `BATCH_SECONDS` after its first byte arrived, or once it
holds `BATCH_BYTES`. Each segment goes through the scrub of step 14 when the route has
one (`policy.Scrubber`), is journaled as a `segment` record and only then released, so
what a client has received is always in the journal (`emit`). The reading thread is not
held up meanwhile, so that a `measured` interval still ends at the last byte read.

When the body is whole, the bytes not yet released stay for the settlement, which holds
the whole body, and they are released after it, as before. A body that ends within its
first batch is released whole, as before, with no segment. Once the client has gone or
the execution has ended, nothing more is recorded or released; the exchange still runs
to its settlement (S7 7.7.1 item 4).
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import replace

from awere.network.http import Buffer, Response
from awere.network.policy import Scrubber

BATCH_SECONDS = 0.1
"""A segment is released this long after its first byte arrived, at the latest."""
BATCH_BYTES = 64 << 10
"""A segment is released once it holds this many bytes."""
SEGMENTS_PER_SECOND = 20
"""The segments one source may journal per second over all its streams, in each
process that streams (S9 9.6.8 step 15). Past it, a stream's next segment waits and
gathers what arrives meanwhile, so that a slow drip on many streams cannot flood the
journal and its syncs."""


class SegmentBudget:
    """The segments each source may journal: a bucket of `rate` a second, as deep."""

    def __init__(self, rate: float = SEGMENTS_PER_SECOND) -> None:
        self.rate = rate
        self._state: dict[str, tuple[float, float]] = {}
        self._lock = threading.Lock()

    def wait(self, source: str) -> float:
        """0 when `source` may journal a segment now, which it then uses; else the
        seconds until it may."""
        with self._lock:
            now = time.monotonic()
            tokens, at = self._state.get(source, (self.rate, now))
            tokens = min(self.rate, tokens + (now - at) * self.rate)
            if tokens >= 1:
                self._state[source] = (tokens - 1, now)
                return 0.0
            self._state[source] = (tokens, now)
            return (1 - tokens) / self.rate


type Emit = Callable[[Response], tuple[bool, bool]]
"""Journal one segment, the reply's head with the segment as its body, then release
it; whether it was journaled, and whether the client got it."""


class Streamer:
    """One reply released in segments: `feed` from the reading thread, `finish` once
    the reading is done, then `body` for the settlement."""

    def __init__(
        self,
        head: Response,
        emit: Emit,
        scrubber: Scrubber | None,
        pace: Callable[[], float] | None = None,
    ) -> None:
        self.head = head
        """The sanitised head: status, reason and headers, no body."""
        self._emit = emit
        self._scrubber = scrubber
        self._pace = pace
        """The source's `SegmentBudget`: 0, or how long the next segment waits."""
        self._ready = threading.Condition()
        self._raw = bytearray()
        """Bytes fed and not yet cut into a segment."""
        self._since = 0.0
        """When the first byte of `_raw` arrived."""
        self._fed = 0
        self._stopping = False
        self._thread: threading.Thread | None = None
        self._clean = bytearray()
        """The body as released, and once the client went, as it would have been."""
        self.offsets: list[int] = []
        """The offset in the body of each segment journaled."""
        self.released = 0
        """The bytes of the body journaled as segments."""
        self.gone = False
        """The client gets nothing more."""

    def feed(self, data: Buffer, start: int = 0) -> None:
        """Take the body read so far, `data` from `start`, past the bytes fed before."""
        if len(data) - start <= self._fed:
            return
        with memoryview(data) as view:
            new = bytes(view[start + self._fed :])
        self._fed = len(data) - start
        with self._ready:
            if not self._raw:
                self._since = time.monotonic()
            self._raw += new
            self._ready.notify()
        if self._thread is None and not self.gone:
            thread = threading.Thread(target=self._run, name="segments", daemon=True)
            try:
                thread.start()
            except RuntimeError:  # no thread can start: released whole at the end
                self.gone = True
                return
            self._thread = thread

    def _batch(self) -> bytes | None:
        """The next segment's bytes by the batch rule; None once stopping."""
        with self._ready:
            while not self._stopping:
                if self._raw:
                    left = self._since + BATCH_SECONDS - time.monotonic()
                    if left <= 0 or len(self._raw) >= BATCH_BYTES:
                        wait = 0.0 if self._pace is None else self._pace()
                        if wait > 0:  # over the source's budget: gather more
                            self._ready.wait(wait)
                            continue
                        raw = bytes(self._raw)
                        self._raw.clear()
                        return raw
                    self._ready.wait(left)
                else:
                    self._ready.wait()
            return None

    def _run(self) -> None:
        while True:
            raw = self._batch()
            if raw is None:
                return
            segment = raw if self._scrubber is None else self._scrubber.push(raw)
            self._clean += segment
            if not segment or self.gone:
                continue
            recorded, delivered = self._emit(replace(self.head, body=segment))
            if recorded:
                self.offsets.append(self.released)
                self.released += len(segment)
            self.gone = not delivered

    def finish(self) -> None:
        """Stop releasing; return once the segment being released is."""
        with self._ready:
            self._stopping = True
            self._ready.notify()
        if self._thread is not None:
            self._thread.join()

    @property
    def streamed(self) -> bool:
        """Whether any segment was journaled before the settlement."""
        return bool(self.offsets)

    def body(self, whole: bytes) -> bytes:
        """The sanitised body, once `whole`, the body as read, is complete: the
        segments, and the rest scrubbed."""
        rest = bytes(self._raw) + whole[self._fed :]
        if self._scrubber is not None:
            rest = self._scrubber.push(rest) + self._scrubber.flush()
        return bytes(self._clean) + rest

    def released_body(self) -> bytes:
        """The body as far as it was journaled, for a reply that failed after it."""
        return bytes(self._clean[: self.released])

    def partial_response(self) -> Response | None:
        """The response head and any bytes journaled before a failure."""
        if not self.streamed:
            return None
        return replace(self.head, body=self.released_body())
