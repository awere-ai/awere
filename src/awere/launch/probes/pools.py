"""Upstream pool probes, using the production parsing and credential exchange paths (S9
9.16.1).

The connector is controlled, so exactly one key field can change at a time (even
the authority of a credentialed route, which is fixed in an attempt's table).
Requests and replies travel over real keep-alive TCP/TLS connections. Neither the
pool nor the exchange implementation is replaced.
"""

from __future__ import annotations

import socket
import tempfile
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

from awere.launch.probes.support import Echo as _Echo
from awere.network.credential import Credential
from awere.network.parsing import Parsing, _Execution, _RequestState
from awere.network.policy import Effective, Placed
from awere.network.serve import Budget, Holding
from awere.network.table import Identity, Route, RouteTable
from awere.network.tls import Terminator, available
from awere.network.upstream import tls_context
from awere.network.wire import Kind, Message
from awere.sandbox.probes import ProbeResult


class _Records:
    def __init__(self) -> None:
        self.records: list[Message] = []

    def record(self, message: Message) -> None:
        self.records.append(message)

    def send(self, message: Message) -> None:
        self.records.append(message)


class _Connector:
    def __init__(self, port: int) -> None:
        self.port = port
        self.calls = 0

    def connect(self, *_: Any, **__: Any) -> socket.socket:
        self.calls += 1
        return socket.create_connection(("127.0.0.1", self.port), timeout=5)


def _case(work: Path, role: str, field: str) -> ProbeResult:
    with tempfile.TemporaryDirectory(prefix="pool-", dir=work) as directory:
        authority = Terminator(directory)
        context = authority.context("pool.test") if role == "credential" else None
        if context is not None:
            other_context = authority.context("other.test")

            def sni(channel: Any, name: str | None, _: Any) -> None:
                if name == "other.test":
                    channel.context = other_context

            context.sni_callback = sni
        server, trap = _Echo(context), _Echo(context)
        plain = _Echo()
        connector, records = _Connector(server.port), _Records()
        route = Route(
            0, "pool.test", "https" if context else "http", "pool.test", 443,
            credentialed=bool(context), identities=("k", "other"), timeout=5,
        )  # fmt: skip
        table = RouteTable(
            (route,),
            identities={
                key: Identity(key, "ph-" + key, "pool.test", "/")
                for key in ("k", "other")
            },
        )
        parsing = Parsing(table, cast(Any, connector), None, cast(Any, records))
        credential = Credential(
            table, {}, cast(Any, records), cast(Any, connector), cast(Any, records),
            tls_context(authority.pem),
        )  # fmt: skip
        owner = parsing if role == "parsing" else credential
        client, peer = socket.socketpair()

        def ask(source: str, chosen: Route, identity: str = "k") -> tuple[object, str]:
            records.records.clear()
            destinations = (server, trap, plain)
            before = [len(destination.seen) for destination in destinations]
            holding = Holding(Budget(), source)
            try:
                if role == "parsing":
                    effective = Effective(
                        chosen, *chosen.authority, "GET", "/", (), (), b""
                    )
                    answer = parsing._live(
                        client,
                        _RequestState(),
                        _Execution(source, source + ":1"),
                        effective,
                        1,
                        holding,
                    )

                    if answer is None or b" 200 " not in answer:
                        raise ValueError(f"no successful parsing reply: {answer!r}")
                else:
                    # Changing only the authority isolates it from the route index.
                    credential.table = replace(
                        table,
                        routes=(chosen,) if chosen.index == 0 else (route, chosen),
                    )
                    message = Message.of(
                        Kind.EXCHANGE, network=1, source=source, execution=source + ":1",
                        route=chosen.index, method="GET", target="/", headers=(), body=b"", task="", sent=0, marked=0,
                    )  # fmt: skip
                    credential._exchange(
                        message,
                        Placed(
                            identity,
                            "/",
                            (("authorization", "Bearer " + identity),),
                            b"",
                        ),
                        holding,
                    )
                    replies = [r for r in records.records if r.kind is Kind.REPLY]
                    if not replies or replies[-1].integer("status") != 200:
                        raise ValueError("no successful credential reply")
                settled = [
                    r
                    for r in records.records
                    if r.kind is Kind.RECORD and r.text("phase") == "settled"
                ]
                if not settled or settled[-1].text("outcome") != "ok":
                    raise ValueError("no successful settlement")
                # The server's peer port identifies the TCP connection, including TLS.
                received = [
                    destination
                    for destination, count in zip(destinations, before, strict=True)
                    if len(destination.seen) == count + 1
                ]
                if len(received) != 1:
                    raise ValueError("exactly one request must reach a destination")
                destination = received[0]
                return destination.seen[-1]["connection"], settled[-1].text("address")
            finally:
                holding.release()

        name = f"pools/{role}: "
        identifier = name + (
            "reuse keeps the pinned address" if field == "pinned address" else field
        )
        try:
            first, address = ask("a", route)
            if field == "pinned address":
                # A new broker connection now reaches a different destination. Reuse
                # must bypass it and journal the address of the original connection.
                connector.port = trap.port
                again, kept_address = ask("a", route)
                ok = first == again and address == kept_address and bool(address)
                ok = ok and connector.calls == 1 and not trap.seen
                return ProbeResult(
                    identifier,
                    "kept",
                    "kept" if ok else "changed",
                )
            # Positive control: a pool that never reuses cannot pass isolation probes.
            again, _ = ask("a", route)
            if first != again or connector.calls != 1:
                return ProbeResult(identifier, "isolated", "reuse control failed")
            chosen, source, identity = route, "a", "k"
            if field == "source":
                source = "b"
            elif field == "route":
                chosen = replace(route, index=1)
                # RouteTable.route indexes its tuple, not the Route.index field.
                table = replace(table, routes=(route, chosen))
            elif field == "authority host":
                chosen = replace(route, host="other.test")
            elif field == "authority scheme":
                chosen = replace(route, scheme="http" if context else "https")
                if context:
                    connector.port = plain.port
                else:
                    # The TLS destination is needed for the parsing path too.
                    trap.close()
                    trap = _Echo(authority.context("pool.test"))
                    connector.port = trap.port
                    parsing.context = tls_context(authority.pem)
            elif field == "authority port":
                chosen = replace(route, port=8443)
            elif field == "identity":
                identity = "other"
            if role == "credential" and chosen.index == 1:
                credential.table = table
            different, _ = ask(source, chosen, identity)
            ok = different != first and connector.calls == 2
            return ProbeResult(identifier, "isolated", "isolated" if ok else "reused")
        except (OSError, ValueError, IndexError, KeyError) as error:
            return ProbeResult(identifier, "isolated", "error", str(error))
        finally:
            owner.pool.close()
            client.close()
            peer.close()
            server.close()
            trap.close()
            plain.close()


def pools_group(work: Path) -> list[ProbeResult]:
    """A key field alone separates connections; exact reuse keeps its pinned peer."""
    if not available():
        return [ProbeResult("pools/ran", "ran", "skipped", "`cryptography` is missing")]
    return [
        _case(work, role, field)
        for role in ("parsing", "credential")
        for field in (
            "source",
            "route",
            "authority scheme",
            "authority host",
            "authority port",
            *(("identity",) if role == "credential" else ()),
            "pinned address",
        )
    ]
