"""The mediator's upstream client (spec S9 9.6.8 steps 10 to 12): one exchange on a
socket the broker connected, in the process that owns the route.

The request is built from validated fields with framing of its own (`http.request_bytes`)
and sent over TLS with full verification for an `https` route, with SNI from the
canonical authority and ALPN `http/1.1`; only an `http` route stays plain. The response
is read whole by the parser, each byte once (`http.Progress`), bounded by the route's
`max_body` and its `timeout`, and its bytes by the source's budget (`charge`). The
TLS context is made before confinement: it loads the machine's trust store from its
default paths, common bundles and hashed directories, and an explicit trust the
framework resolved for this process, and no file is opened afterwards.

**The measured interval** (S4 4.5.7 item 1) runs from the first byte written to the
upstream socket to the last byte read from it: `timing` gets both instants. Resolution,
connecting and everything before and after lie outside it. A fresh `https` connection
writes its first byte with the TLS handshake, so the process that originates TLS keeps
each finished connection in a `Pool` and the next request of the same source, route
and authority reuses it: the address the broker pinned for that route and authority
stays the one used, and the pool holds no byte of any request or response.
"""

from __future__ import annotations

import os
import re
import select
import socket
import ssl
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field

from awere.base.canonical import canonical_bytes
from awere.base.digest import sha256_text
from awere.base.trust import SYSTEM_BUNDLES, SYSTEM_CAPATHS
from awere.network.http import (
    Incomplete,
    Progress,
    Refused,
    Response,
    connection_options,
    parse_response,
)
from awere.network.policy import Denied
from awere.network.segments import Streamer

_CHUNK = 1 << 16

type Verify = tuple[str | None, str | None]
"""An explicit upstream trust the framework resolved from its own `SSL_CERT_FILE` and
`SSL_CERT_DIR` (a file and a `capath`) and passes to a process that runs with a cleared
environment, so the process can still find the machine's roots (S9 9.6.8)."""

_HASHED = re.compile(r"[0-9a-fA-F]{8}\.[0-9]+$")


def _load_file(context: ssl.SSLContext, path: str) -> int:
    """Load the certificates of the bundle `path` into `context`; the count it added,
    0 if it is missing or unreadable."""
    if not os.path.isfile(path):
        return 0
    before = len(context.get_ca_certs())
    try:
        context.load_verify_locations(cafile=path)
    except (OSError, ssl.SSLError):
        return 0
    return len(context.get_ca_certs()) - before


def _load_directory(context: ssl.SSLContext, path: str) -> int:
    """Load hashed certificates eagerly, so confinement needs no later file access
    and the recorded roots describe the certificates actually loaded."""
    try:
        names = sorted(os.listdir(path))
    except OSError:
        return 0
    return sum(
        _load_file(context, os.path.join(path, name))
        for name in names
        if _HASHED.fullmatch(name)
    )


def load_trust(
    context: ssl.SSLContext, *, verify: Verify | None = None, trust: str | None = None
) -> int:
    """Load every upstream trust root that resolves into `context` and return how many
    resolved: the machine's default paths, the common bundle files and hashed
    directories (`SYSTEM_BUNDLES`, `SYSTEM_CAPATHS`), an explicit `verify` the framework
    passed (its `SSL_CERT_FILE` and `SSL_CERT_DIR`), and the test `trust` (`cadata`).
    Verification stays strict; only the roots a machine already holds are widened."""
    count = 0
    paths = ssl.get_default_verify_paths()
    for cafile in (paths.cafile, paths.openssl_cafile):
        if cafile:
            count += _load_file(context, cafile)
    for cafile in SYSTEM_BUNDLES:
        count += _load_file(context, cafile)
    capaths = [paths.capath, paths.openssl_capath, *SYSTEM_CAPATHS]
    verify_file, verify_dir = verify or (None, None)
    if verify_file:
        count += _load_file(context, verify_file)
    if verify_dir:
        capaths.append(verify_dir)
    for capath in capaths:
        if capath:
            count += _load_directory(context, capath)
    if trust:
        before = len(context.get_ca_certs())
        context.load_verify_locations(cadata=trust)
        count += len(context.get_ca_certs()) - before
    return count


def verify_of(document: object) -> Verify | None:
    """The explicit upstream trust a process's configuration document carries (a pair
    of a bundle file and a hashed directory), None when it has none."""
    if isinstance(document, Mapping):
        value = document.get("verify")
        if isinstance(value, (list, tuple)) and len(value) == 2:
            file, directory = value
            return (
                file if isinstance(file, str) else None,
                directory if isinstance(directory, str) else None,
            )
    return None


def trust_roots(verify: Verify | None = None, trust: str | None = None) -> int:
    """How many upstream trust roots resolve, for a planning check (`load_trust` on a
    throwaway context): 0 means every TLS-terminated upstream route would fail."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    return load_trust(context, verify=verify, trust=trust)


def tls_context(
    trust: str | None = None, verify: Verify | None = None, *, roots: str | None = None
) -> ssl.SSLContext:
    """A client context that verifies certificates and names against the machine's
    trust store (its default paths, bundles and hashed directories), an explicit
    `verify` the framework resolved for a process with a cleared environment, and
    `trust` too when the framework's tests give one. With `roots`, load exactly that
    snapshot instead, without consulting any paths; an empty snapshot loads none."""
    "loaded.before.confinement".encode("idna")  # the codec a server name needs
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    if roots is None:
        load_trust(context, verify=verify, trust=trust)
    elif roots:
        context.load_verify_locations(cadata=roots)
    context.set_alpn_protocols(["http/1.1"])
    return context


def trust_snapshot(context: ssl.SSLContext) -> tuple[str, str]:
    """The S1 digest of sorted distinct DER certificate digests, and the PEM snapshot
    both upstream processes load. Only the digest belongs in the attempt record."""
    certificates = {
        sha256_text(der): der for der in context.get_ca_certs(binary_form=True)
    }
    ordered = sorted(certificates)
    return sha256_text(canonical_bytes(ordered)), "".join(
        ssl.DER_cert_to_PEM_cert(certificates[digest]) for digest in ordered
    )


def reserved(progress: Progress) -> int:
    """The bytes a message being read will hold once whole, as far as its head says:
    up to the end of a body of a known length, else none beyond what is read."""
    if progress.head is None or progress.length is None or progress.length < 0:
        return 0
    return progress.offset + progress.length


POOL_PER_KEY = 8
"""Idle connections kept for one source, route and authority."""
POOL_TOTAL = 128
"""Idle connections kept by one process."""
POOL_IDLE_SECONDS = 4.0
"""How long an idle connection is kept: below common servers' keep-alive (5 s), so that
a close still in flight is rare; a connection they closed is never used
(`Pool.take`)."""

type PoolKey = tuple[str, int, str, str, int, str]
"""Source, route index, scheme, host, port and credential identity (empty on a route
without one): a connection authenticated as one identity never carries another's
request."""


@dataclass
class Pool:
    """Idle upstream connections of one process, by `PoolKey`."""

    idle: dict[PoolKey, list[tuple[socket.socket, str, float]]] = field(
        default_factory=dict
    )
    lock: threading.Lock = field(default_factory=threading.Lock)

    def take(self, key: PoolKey) -> tuple[socket.socket, str] | None:
        """An idle connection for `key` and its address; one the server closed, or
        that holds unread bytes, or that idled too long, is closed and skipped."""
        while True:
            with self.lock:
                kept = self.idle.get(key)
                if not kept:
                    return None
                channel, address, since = kept.pop()
                if not kept:
                    del self.idle[key]
            if time.monotonic() - since <= POOL_IDLE_SECONDS and _quiet(channel):
                return channel, address
            _close(channel)

    def give(self, key: PoolKey, channel: socket.socket, address: str) -> None:
        with self.lock:
            kept = self.idle.setdefault(key, [])
            total = sum(len(items) for items in self.idle.values())
            if len(kept) < POOL_PER_KEY and total < POOL_TOTAL:
                kept.append((channel, address, time.monotonic()))
                return
        _close(channel)

    def close(self) -> None:
        with self.lock:
            kept = [item[0] for items in self.idle.values() for item in items]
            self.idle.clear()
        for channel in kept:
            _close(channel)


def _quiet(channel: socket.socket) -> bool:
    """Whether an idle connection is open with nothing to read."""
    try:
        if isinstance(channel, ssl.SSLSocket) and channel.pending():
            return False
        poller = select.poll()
        poller.register(channel.fileno(), select.POLLIN | select.POLLRDHUP)
        return not poller.poll(0)
    except (OSError, ValueError):
        return False


def _close(channel: socket.socket) -> None:
    try:
        channel.close()
    except OSError:
        pass


def _reusable(response: Response, closed: bool, left: int) -> bool:
    """Whether the connection may carry another request: the response ended by its
    length, nothing followed it, and neither side asked to close."""
    if closed or left:
        return False
    return "close" not in connection_options(response.headers)


type Stream = Callable[[Response], Streamer | None]
"""Given the head of a response whose body has no length, the `Streamer` that
releases it in segments, or None to read it whole (S9 9.6.8)."""


def _streams(progress: Progress, method: str) -> Response | None:
    """The head of a final response being read whose body has no length: chunked, or
    ended by the close of its connection."""
    if progress.head is None or progress.start is None or method == "HEAD":
        return None
    status = int(progress.start[1])
    if status in (204, 304) or progress.length not in (None, -1):
        return None
    return Response(status, progress.start[2].decode("latin-1"), progress.head, b"")


def exchange(
    sock: socket.socket,
    *,
    scheme: str,
    host: str,
    request: bytes,
    method: str,
    max_body: int,
    deadline: float,
    context: ssl.SSLContext | None,
    sent: list[bool] | None = None,
    charge: Callable[[int], bool] | None = None,
    timing: list[int] | None = None,
    keep: Callable[[socket.socket], None] | None = None,
    stream: Stream | None = None,
) -> Response | Denied:
    """Send `request` and read the final response; a failure is `failed` (502) and the
    route's bound `timeout` (504). The socket is closed. `sent` gets True once the
    request may have left, so that a failure after it is uncertain (S9 9.10.7).
    `charge` takes the bytes read from the source's budget, the whole of a body of a
    known length once its head is read, and a charge it refuses fails the exchange
    (`source_buffer`). `timing` gets the first byte written and the last byte read
    (monotonic nanoseconds), the first as soon as it is written, the last when the
    last read returned, before its bytes are parsed, also when the exchange fails
    after it. A connection that may carry another request goes to
    `keep` instead of being closed; `sock` may be one `keep` had, TLS included.
    `stream` is asked once whether a body without a length is released in segments,
    and its `Streamer` is fed the body as it arrives; the caller finishes it."""
    channel: socket.socket = sock
    kept = False
    streamer: Streamer | None = None
    asked = stream is None
    read_at = 0
    """The final socket read ends the measured interval (S4 4.5.7)."""

    def last() -> None:
        if timing is not None and len(timing) == 1:
            timing.append(read_at or time.monotonic_ns())

    try:
        left = deadline - time.monotonic()
        if left <= 0:
            return Denied("timeout", 504)
        sock.settimeout(left)
        if timing is not None:
            timing.append(time.monotonic_ns())
        if scheme == "https" and not isinstance(sock, ssl.SSLSocket):
            if context is None:
                return Denied("tls_unavailable", 502)
            channel = context.wrap_socket(sock, server_hostname=host)
            left = deadline - time.monotonic()
            if left <= 0:
                return Denied("timeout", 504)
            channel.settimeout(left)
        if sent is not None:
            sent.append(True)
        channel.sendall(request)
        buffer = bytearray()
        closed = False
        progress: Progress | None = None
        covered = 0
        while True:
            try:
                parsed = parse_response(
                    buffer, max_body, method=method, closed=closed, progress=progress
                )
            except Refused as refused:
                return Denied(f"upstream_{refused.code}", 502)
            if not isinstance(parsed, Incomplete):
                last()
                response, taken = parsed
                if keep is not None and _reusable(
                    response, closed, len(buffer) - taken
                ):
                    keep(channel)
                    kept = True
                return response
            progress = parsed.progress
            if not asked and progress is not None:
                head = _streams(progress, method)
                if head is not None:
                    asked = True
                    assert stream is not None
                    streamer = stream(head)
            if streamer is not None and progress is not None:
                if progress.length == -1:  # the data of the chunks read
                    streamer.feed(progress.body)
                else:  # the bytes after the head
                    streamer.feed(buffer, progress.offset)
            if charge is not None and progress is not None:
                whole = reserved(progress)
                if whole > covered:
                    if not charge(whole - covered):
                        return Denied("source_buffer", 502)
                    covered = whole
            left = deadline - time.monotonic()
            if left <= 0:
                return Denied("timeout", 504)
            channel.settimeout(left)
            chunk = channel.recv(_CHUNK)
            read_at = time.monotonic_ns()
            if not chunk:
                closed = True
            buffer += chunk
            if charge is not None and len(buffer) > covered:
                if not charge(len(buffer) - covered):
                    return Denied("source_buffer", 502)
                covered = len(buffer)
    except TimeoutError:
        return Denied("timeout", 504)
    except ssl.SSLCertVerificationError:
        return Denied("upstream_certificate", 502)
    except (OSError, ssl.SSLError):
        return Denied("upstream_failed", 502)
    finally:
        last()
        if not kept:
            _close(channel)
