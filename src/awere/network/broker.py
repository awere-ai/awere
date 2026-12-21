"""The broker (spec S9 9.6.3): the only mediator process that connects.

    python -I -m awere.network.broker CONFIGURATION STATUS PARSING CREDENTIAL POOLS

It holds the route table and no key, and it parses neither sandbox nor upstream bytes:
it takes one fixed-form message, `connect`, on each of two channels. On the parsing
process's channel it serves uncredentialed routes only, on the credential process's
credentialed routes only (CREDENTIAL is -1 when the attempt has none). It checks the
route index and the canonical authority against its own table, connects to the
address it resolves and pins, and passes the connected socket and that address back by
`SCM_RIGHTS`. Anything else is `declined` with a code.

**Where it connects** (9.6.8 step 9). A named route's host is resolved by the broker
itself over TCP to the resolvers of its configuration (port 53 of each of the
machine's), so that its filter keeps to TCP sockets and Landlock to known ports (`awere.network.dns`): `A`, then
`AAAA`, each resolver in turn. Only a globally reachable address is pinned
(`address_refused` otherwise; `name_unresolved` when nothing answers). On `*` the host
is the client's, which must be a name, not that of another route, on `http` 80 or
`https` 443. A `private` route connects to its one address, with no resolver. A route's
`address` connects to its loopback pin with no resolver; a non-loopback pin
is refused (`address_refused`).

**Network packages** (Architecture §7, Package launch and capture). On POOLS (-1 without packages) the framework hands
over the unconnected sockets that each package's stage made in its namespace. A request
on a route to a package, or the parsing process's readiness `connect` (scheme `package`,
to a declared port of the package), takes a free socket of that pool, connects it to the
port on the package's own loopback, and passes it back with the address `pool`; the
broker keeps it, and when the parsing process `release`s it, disconnects it with
`connect(AF_UNSPEC)` and puts it back. A request waits for a free socket until its
route's `timeout`.

One thread, one core: connects are non-blocking and waited for together, so that no
peer can hold the broker with a partial frame or a slow destination. Once confined it
writes `R` to STATUS and closes it. It ends when both channels have closed.
"""

from __future__ import annotations

import ctypes
import errno
import ipaddress
import os
import random
import selectors
import socket
import time
from dataclasses import dataclass, field

from awere.network import dns
from awere.network.channel import Channel
from awere.network.confine import Role, Unconfined, confine
from awere.network.serve import descriptors, fail, read_document, stream
from awere.network.table import RouteTable
from awere.network.wire import BROKER, POOLS, Kind, Malformed, Message

CONNECT_SECONDS = 30.0
"""The bound of a connect when its route states no `timeout`."""
SEND_SECONDS = 5.0
"""How long an answer may wait for its peer to read; it is dropped then."""


QUERY_SECONDS = 2.0
"""How long one DNS query waits for its answer."""


@dataclass
class _Lookup:
    channel: Channel
    request: int
    host: str
    port: int
    deadline: float
    attempts: list[tuple[tuple[str, int], int]]
    """The (resolver, record type) pairs still to ask."""
    sock: socket.socket | None = None
    identifier: int = 0
    kind: int = 0
    asked: float = 0.0
    resolved: bool = False
    connected: bool = False
    received: bytearray = field(default_factory=bytearray)


@dataclass
class _Pending:
    channel: Channel
    request: int
    sock: socket.socket
    deadline: float
    address: tuple[str, int]
    pooled: str = ""
    """The package whose pool the socket belongs to, if any."""


@dataclass
class _Queued:
    channel: Channel
    request: int
    port: int
    deadline: float


_LIBC = ctypes.CDLL(None, use_errno=True)
_UNSPEC = (ctypes.c_ubyte * 16)()
"""A `sockaddr` of family `AF_UNSPEC`, all zero: `connect` to it dissolves a TCP
connection and leaves the socket unconnected, in its own network namespace."""


def disconnect(sock: socket.socket) -> bool:
    """Make a pooled socket unconnected again; False if the kernel refuses."""
    return _LIBC.connect(sock.fileno(), _UNSPEC, ctypes.sizeof(_UNSPEC)) == 0


def check(
    table: RouteTable, message: Message, credentialed_side: bool
) -> tuple[str, int] | tuple[str, int, str] | str:
    """Where to connect for a `connect` on one side: an address and port, a name and
    port to resolve (with the marker `resolve`), or the code declining it. Pure."""
    asked = (message.text("scheme"), message.text("host"), message.integer("port"))
    if asked[0] == "package":
        if credentialed_side or asked[2] not in table.packages.get(asked[1], ()):
            return "route_unknown"
        return (asked[1], asked[2], "pool")
    route = table.route(message.integer("route"))
    if route is None:
        return "route_unknown"
    if route.credentialed != credentialed_side:
        return "route_not_served_here"
    if route.target == "package":
        if asked != route.authority:
            return "authority_mismatch"
        return (route.package, route.package_port, "pool")
    if not route.live:
        return "route_not_live"
    if route.host:
        if asked != route.authority:
            return "authority_mismatch"
        if route.address is not None:
            try:
                address = ipaddress.ip_address(route.address[0])
                loopback = (
                    address.version == 4 and address.is_loopback
                ) or address == ipaddress.IPv6Address("::1")
            except ValueError:
                loopback = False
            return route.address if loopback else "address_refused"
        if route.private:
            return (
                (route.host, route.port)
                if dns.private(route.host)
                else "address_refused"
            )
        return (route.host, route.port, "resolve")
    scheme, host, port = asked
    if (scheme, port) not in (("http", 80), ("https", 443)):
        return "authority_mismatch"
    if not _name(host) or table.named(host) is not route:
        return "authority_mismatch"
    return (host, port, "resolve")


def _name(host: str) -> bool:
    labels = host.split(".")
    return (
        0 < len(host) <= 253
        and not labels[-1].isdigit()
        and all(
            0 < len(label) < 64
            and label[0] != "-"
            and label[-1] != "-"
            and all(c in "abcdefghijklmnopqrstuvwxyz0123456789-" for c in label)
            for label in labels
        )
    )


class Broker:
    def __init__(
        self,
        table: RouteTable,
        channels: dict[Channel, bool],
        resolvers: list[tuple[str, int]] | None = None,
        pools: Channel | None = None,
    ) -> None:
        self.table = table
        self.pools = pools
        self.free: dict[str, list[socket.socket]] = {}
        """The unconnected sockets of each package's pool."""
        self.lent: dict[tuple[int, int], tuple[str, socket.socket]] = {}
        """The pooled sockets the parsing process holds, by (channel, request)."""
        self.queued: dict[str, list[_Queued]] = {}
        self.resolvers = list(resolvers or [])
        self.random = random.Random(os.urandom(16))
        """Query identifiers, seeded before confinement (no file is opened after)."""
        self.lookups: dict[int, _Lookup] = {}
        self.channels = channels
        """Each channel, and whether it is the credential process's."""
        self.selector = selectors.DefaultSelector()
        self.pending: dict[int, _Pending] = {}

    def run(self) -> None:
        for channel in self.channels:
            self.selector.register(channel.sock, selectors.EVENT_READ, channel)
        if self.pools is not None:
            self.selector.register(self.pools.sock, selectors.EVENT_READ, POOLS)
        while self.channels:
            deadlines = [p.deadline for p in self.pending.values()]
            deadlines += [q.deadline for w in self.queued.values() for q in w]
            deadlines += [
                min(w.deadline, w.asked + QUERY_SECONDS) for w in self.lookups.values()
            ]
            timeout = max(0.0, min(deadlines) - time.monotonic()) if deadlines else None
            for key, _ in self.selector.select(timeout):
                if key.data is POOLS:
                    self._take_pool()
                elif isinstance(key.data, Channel):
                    self._serve(key.data)
                elif isinstance(key.data, _Lookup):
                    self._answered(key.data)
                else:
                    self._connected(key.fd)
            now = time.monotonic()
            for number, waiting in list(self.pending.items()):
                if waiting.deadline <= now:
                    self._finish(number, "timeout")
            for waiting_list in self.queued.values():
                for queued in [q for q in waiting_list if q.deadline <= now]:
                    waiting_list.remove(queued)
                    self._answer(queued.channel, queued.request, "timeout")
            for lookup in list(self.lookups.values()):
                if lookup.deadline <= now:
                    self._end_lookup(lookup, "timeout")
                elif lookup.asked + QUERY_SECONDS <= now:
                    self._ask(lookup)

    def _serve(self, channel: Channel) -> None:
        try:
            received = channel.read_available()
        except (Malformed, OSError):
            received = None
        if received is None:
            self.selector.unregister(channel.sock)
            del self.channels[channel]
            channel.close()
            return
        for message, descriptor in received:
            if descriptor is not None:
                os.close(descriptor)
            if isinstance(message, Malformed):
                self._answer(channel, 0, "message_malformed")
                continue
            if message.kind is Kind.RELEASE:
                lent = self.lent.pop((id(channel), message.integer("request")), None)
                if lent is not None:
                    self._return(*lent)
                continue
            if message.kind is not Kind.CONNECT:
                self._answer(channel, 0, "message_malformed")
                continue
            self._start(channel, message)

    def _start(self, channel: Channel, message: Message) -> None:
        request = message.integer("request")
        target = check(self.table, message, self.channels[channel])
        if isinstance(target, str):
            self._answer(channel, request, target)
            return
        route = self.table.route(message.integer("route"))
        if len(target) == 3 and target[2] == "pool":
            seconds = CONNECT_SECONDS
            if route is not None:
                seconds = route.timeout_seconds(CONNECT_SECONDS)
            queued = _Queued(channel, request, target[1], time.monotonic() + seconds)
            self.queued.setdefault(str(target[0]), []).append(queued)
            self._lend(str(target[0]))
            return
        assert route is not None
        seconds = route.timeout_seconds(CONNECT_SECONDS)
        deadline = time.monotonic() + seconds
        if len(target) == 3:
            attempts = [(r, kind) for r in self.resolvers for kind in (dns.A, dns.AAAA)]
            lookup = _Lookup(channel, request, target[0], target[1], deadline, attempts)
            self.lookups[id(lookup)] = lookup
            self._ask(lookup)
            return
        self._connect(channel, request, (target[0], target[1]), deadline)

    # Pools -------------------------------------------------------------------------

    def _take_pool(self) -> None:
        assert self.pools is not None
        try:
            received = self.pools.read_available()
        except (Malformed, OSError):
            received = None
        if received is None:
            self.selector.unregister(self.pools.sock)
            self.pools.close()
            self.pools = None
            return
        for message, descriptor in received:
            if isinstance(message, Malformed) or descriptor is None:
                if descriptor is not None:
                    os.close(descriptor)
                continue
            key = message.text("package")
            sock = socket.socket(fileno=descriptor)
            if key not in self.table.packages or sock.type != socket.SOCK_STREAM:
                sock.close()
                continue
            self.free.setdefault(key, []).append(sock)
            self._lend(key)

    def _lend(self, key: str) -> None:
        """Start a connect for each request that waits for the pool of `key`, while a
        socket of it is free."""
        free, waiting = self.free.get(key, []), self.queued.get(key, [])
        while free and waiting:
            queued = waiting.pop(0)
            if queued.channel not in self.channels:
                continue
            sock = free.pop()
            sock.setblocking(False)
            status = sock.connect_ex(("127.0.0.1", queued.port))
            if status not in (0, errno.EINPROGRESS):
                self._answer(
                    queued.channel,
                    queued.request,
                    "address_refused"
                    if status == errno.ECONNREFUSED
                    else "upstream_failed",
                    detail=errno.errorcode.get(status, f"errno {status}"),
                )
                self._return(key, sock)
                continue
            self.pending[sock.fileno()] = _Pending(
                queued.channel,
                queued.request,
                sock,
                queued.deadline,
                ("127.0.0.1", queued.port),
                pooled=key,
            )
            self.selector.register(sock, selectors.EVENT_WRITE, None)

    def _return(self, key: str, sock: socket.socket) -> None:
        if disconnect(sock):
            self.free.setdefault(key, []).append(sock)
            self._lend(key)
        else:
            sock.close()  # the pool shrinks; nothing else can make one there

    def _connect(
        self, channel: Channel, request: int, target: tuple[str, int], deadline: float
    ) -> None:
        family = socket.AF_INET6 if ":" in target[0] else socket.AF_INET
        try:
            sock = socket.socket(family, socket.SOCK_STREAM | socket.SOCK_NONBLOCK)
        except OSError as error:
            self._answer(
                channel,
                request,
                "address_refused"
                if error.errno == errno.ECONNREFUSED
                else "upstream_failed",
                detail=errno.errorcode.get(error.errno or 0, str(error)),
            )
            return
        status = sock.connect_ex(target)
        if status not in (0, errno.EINPROGRESS):
            sock.close()
            self._answer(
                channel,
                request,
                "address_refused"
                if status == errno.ECONNREFUSED
                else "upstream_failed",
                detail=errno.errorcode.get(status, f"errno {status}"),
            )
            return
        self.pending[sock.fileno()] = _Pending(channel, request, sock, deadline, target)
        self.selector.register(sock, selectors.EVENT_WRITE, None)

    # Resolution ----------------------------------------------------------------------

    def _close_query(self, lookup: _Lookup) -> None:
        if lookup.sock is not None:
            self.selector.unregister(lookup.sock)
            lookup.sock.close()
            lookup.sock = None

    def _ask(self, lookup: _Lookup) -> None:
        """Start the next query of `lookup`, or end it when none is left."""
        self._close_query(lookup)
        while lookup.attempts:
            resolver, kind = lookup.attempts.pop(0)
            family = socket.AF_INET6 if ":" in resolver[0] else socket.AF_INET
            try:
                sock = socket.socket(family, socket.SOCK_STREAM | socket.SOCK_NONBLOCK)
            except OSError:
                continue
            if sock.connect_ex(resolver) not in (0, errno.EINPROGRESS):
                sock.close()
                continue
            lookup.identifier = self.random.randrange(1 << 16)
            lookup.sock, lookup.kind, lookup.asked = sock, kind, time.monotonic()
            lookup.connected = False
            lookup.received = bytearray()
            self.selector.register(sock, selectors.EVENT_WRITE, lookup)
            return
        self._end_lookup(
            lookup, "address_refused" if lookup.resolved else "name_unresolved"
        )

    def _answered(self, lookup: _Lookup) -> None:
        """Send the query once connected, then read its answer (RFC 1035 4.2.2)."""
        sock = lookup.sock
        assert sock is not None
        try:
            if not lookup.connected:
                if sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR):
                    self._ask(lookup)
                    return
                data = dns.query(lookup.identifier, lookup.host, lookup.kind)
                sock.send(len(data).to_bytes(2, "big") + data)
                lookup.connected = True
                self.selector.modify(sock, selectors.EVENT_READ, lookup)
                return
            chunk = sock.recv(4096)
        except BlockingIOError:
            return
        except (OSError, ValueError):
            self._ask(lookup)
            return
        if not chunk:
            self._ask(lookup)
            return
        lookup.received += chunk
        if len(lookup.received) < 2:
            return
        length = int.from_bytes(lookup.received[:2], "big")
        if len(lookup.received) < 2 + length:
            if len(lookup.received) > 2 + 65535:
                self._ask(lookup)
            return
        try:
            addresses = dns.answer(
                bytes(lookup.received[2 : 2 + length]),
                lookup.identifier,
                lookup.host,
                lookup.kind,
            )
        except dns.Unanswered:
            self._ask(lookup)
            return
        lookup.resolved = True
        chosen = dns.first_public(addresses)
        if chosen is None:
            self._ask(lookup)
            return
        self._close_query(lookup)
        del self.lookups[id(lookup)]
        self._connect(
            lookup.channel, lookup.request, (chosen, lookup.port), lookup.deadline
        )

    def _end_lookup(self, lookup: _Lookup, code: str) -> None:
        self._close_query(lookup)
        self.lookups.pop(id(lookup), None)
        if lookup.channel in self.channels:
            self._answer(lookup.channel, lookup.request, code)

    def _connected(self, number: int) -> None:
        waiting = self.pending[number]
        status = waiting.sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
        self._finish(
            number,
            None
            if status == 0
            else "address_refused"
            if status == errno.ECONNREFUSED
            else "upstream_failed",
            detail=""
            if status == 0
            else errno.errorcode.get(status, f"errno {status}"),
        )

    def _finish(self, number: int, code: str | None, *, detail: str = "") -> None:
        waiting = self.pending.pop(number)
        self.selector.unregister(waiting.sock)
        kept = False
        try:
            if waiting.channel in self.channels:
                if code is None:
                    waiting.sock.setblocking(True)
                    waiting.channel.send(
                        Message.of(
                            Kind.CONNECTED,
                            request=waiting.request,
                            address="pool" if waiting.pooled else waiting.address[0],
                            port=waiting.address[1],
                        ),
                        waiting.sock.fileno(),
                    )
                    if waiting.pooled:
                        key = (id(waiting.channel), waiting.request)
                        self.lent[key] = (waiting.pooled, waiting.sock)
                        kept = True
                else:
                    self._answer(waiting.channel, waiting.request, code, detail=detail)
        finally:
            if waiting.pooled and not kept:
                self._return(waiting.pooled, waiting.sock)
            elif not kept:
                waiting.sock.close()

    def _answer(
        self, channel: Channel, request: int, code: str, *, detail: str = ""
    ) -> None:
        try:
            channel.send(
                Message.of(Kind.DECLINED, request=request, code=code, detail=detail)
            )
        except OSError:
            pass


def broker_ports(table: RouteTable, resolvers: list[tuple[str, int]]) -> list[int]:
    """The ports the broker's Landlock domain lets it connect to: the table's, and the
    resolvers' only when a route has a name to resolve."""
    ports = set(table.ports())
    if table.resolves():
        ports |= {port for _, port in resolvers}
    return sorted(ports)


def main() -> None:
    configuration, status, parsing, credential, pools = descriptors(5)
    document = read_document(configuration)
    table = RouteTable.from_document(document["table"])
    channels = {Channel(stream(parsing), BROKER): False}
    if credential >= 0:
        channels[Channel(stream(credential), BROKER)] = True
    for channel in channels:
        channel.sock.settimeout(SEND_SECONDS)  # a peer that does not read holds nothing
    resolvers = document.get("resolvers", [])
    assert isinstance(resolvers, list)
    pairs = [(str(item[0]), int(item[1])) for item in resolvers]
    pool_channel = (
        Channel(stream(pools), POOLS, descriptors=True) if pools >= 0 else None
    )
    broker = Broker(table, channels, pairs, pool_channel)
    ports = broker_ports(table, pairs)
    try:
        confine(
            Role.BROKER,
            ports=ports,
            without_landlock=bool(document.get("without_landlock", False)),
        )
    except (Unconfined, ValueError) as error:
        fail(f"the broker cannot be confined: {error}")
    os.write(status, b"R")
    os.close(status)
    broker.run()
    os._exit(0)


if __name__ == "__main__":
    main()
