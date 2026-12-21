"""The probes of the network (S9 9.16.1): the groups that need a
mediator, run by `awere containment check` after the sandbox groups.

- `routes`: a probe sandbox with routes, its listeners handed over by the stage to a
  real mediator in three confined processes, which serves a base route and a named route
  to loopback destinations of this module, a credentialed route over TLS to one of them,
  and `*`. The probe program tries, from inside, what policy refuses; this side checks
  what the destinations received and that the broker outlived a hostile resolver.
- `mediator`: each mediator process replaced in turn by a stand-in that confines itself
  with the real profile of its role and then attacks (`awere.network.takeover`): the
  parsing process cannot connect out or read a key and the credential process refuses
  every structured message its checks refuse; the credential process opens nothing and
  accepts nothing; the broker connects on its table's ports only, and only for the side
  that owns a route.
- `pools`: production parsing and credential exchanges over real keep-alive
  connections, with one pool-key field changed at a time and a reuse control.
- `latency`: a hostile package in its own sandbox, shared by two sources through
  a real mediator; model deadlines, source budgets and duration failures.

`package_probes` runs the group `package` in a sandbox with a network package's
configuration, for `awere containment check --network-package DIR`.

Each probe expects `denied` or a stated value; anything else fails. `Weakening` takes one
protection away, for the framework's tests: the probes that guard it must then fail.
"""

from __future__ import annotations

import asyncio
import contextlib
import ctypes
import hashlib
import json
import os
import re
import secrets
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import cast

from awere.base.canonical import JsonValue, parse_json_bytes
from awere.base.digest import sha256_text
from awere.base.launch import child
from awere.base.progress import Progress, progress_line
from awere.directories.tree import OBJECT_SCHEME
from awere.launch.netpackage import PackageLaunch, RunningPackage, start_package
from awere.launch.probes.support import Echo as _Echo
from awere.network import dns
from awere.network.confine import MEMORY, MINIMUM_ABI, Role, landlock_abi
from awere.network.http import MAX_CHUNKS
from awere.network.mediator import Mediator, MediatorLost, check_listener
from awere.network.serve import MAX_BUFFERED
from awere.network.table import PROXY_PORT, Grant, Identity, Route, RouteTable
from awere.network.tls import Terminator, available
from awere.sandbox.backend import Backend
from awere.sandbox.check import MoreGroups
from awere.sandbox.proberoot import ProbeRoot, probe_root
from awere.sandbox.probes import (
    Listening,
    ProbeResult,
    completed_results,
    failure_of,
    probe_results,
    program_bytes,
    start_probe_sandbox,
    wait_for_probes,
)
from awere.sandbox.profile import CA_FILE, CODE, WORK, SandboxProfile, proxy_environment
from awere.sandbox.profile import trust_environment as trust_variables
from awere.values.common import CitedObjectReference

GROUPS = ("routes", "mediator", "pools", "latency")
"""The groups of the network in `awere containment check`, after the sandbox's."""
REVISION = 4
"""The version of this side of the network groups; part of the suite's digest."""
PLAIN, KEYED, UNROUTED = 18100, 18101, 18102
PLACEHOLDER = "ph-k"
"""The placeholder of the credentialed route, which the stand-in also sends."""
SECRET_PREFIX = "AWERE-SECRET-"
CREDENTIAL_HEADER = "x-awere-probe-credential"
UNNAMED = "unrouted.test"
PINNED = "plain.test"
PRIVATE_NAME = "private.test"
PRIVATE_ADDRESS = "10.0.0.1"
MALFORMED = (
    "short.test",
    "loop.test",
    "counts.test",
    "identifier.test",
    "length.test",
    "jumps.test",
    "forward.test",
    "long.test",
    "records.test",
)
"""Names the hostile resolver answers with a malformed reply: cut short, a record whose
name is a compression pointer to itself, answer counts with no answers, another query
id, a length prefix longer than what follows, a name of 17 pointers, a pointer forward,
a CNAME to a name over 255 bytes, more answers than `dns.MAX_RECORDS`. Each but the
first three would otherwise give `TRAP`."""
TRAP = "10.0.0.7"
"""The address in a malformed reply: a broker that took it would refuse it as private
(`address_refused`), which the probe tells from the `name_unresolved` it expects."""
EMBEDDED = {
    "mapped.test": "::ffff:127.0.0.9",
    "nat64.test": "64:ff9b::7f00:9",
    "sixtofour.test": "2002:7f00:9::1",
}
"""Names whose `AAAA` answer embeds a loopback address (IPv4-mapped, NAT64, 6to4) and
that have no `A` record: a broker that took one would connect to this machine."""
KEYED_PRIVATE = "keyed-private.test"
"""The name of a credentialed route with no test address, which resolves to a private
address: the credential process's resolution through the broker."""
KEYED_PRIVATE_PORT = 18103
PRIVATE_PLACEHOLDER = "ph-p"
SOURCE = "probe"
_RUN_SECONDS = 120
_REFUSED = {"EPERM", "EACCES", "EAFNOSUPPORT", "ENOSYS", "ESRCH", "ENOMEM", "EFBIG"}


@dataclass(frozen=True)
class Weakening:
    """One protection taken away, which only the framework's tests set."""

    extra_port: bool = False
    """The stage binds a loopback port that no route has."""
    secret_in_sandbox: bool = False
    """The credential value is in the sandbox's environment."""
    ca_key_in_sandbox: bool = False
    """The CA file of the sandbox holds a private key."""
    private_route: bool = False
    """`*` lets a private address literal through, as `private: true` on it would."""
    no_landlock: bool = False
    """The stand-ins of the mediator group confine themselves with the filter only."""


# Destinations --------------------------------------------------------------------------


class _Resolver:
    """A hostile resolver over TCP on loopback, for the broker: `private.test` is a
    private address, the names of `MALFORMED` get malformed replies, which hold `TRAP`
    where they hold an address, and every other name is unknown. No public address is
    ever given, so nothing leaves this machine. It keeps the names it was asked."""

    def __init__(self) -> None:
        self.asked: list[str] = []
        self.server = socket.create_server(("127.0.0.1", 0))
        self.port = cast(int, self.server.getsockname()[1])
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        while True:
            try:
                client, _ = self.server.accept()
            except OSError:
                return
            with client:
                client.settimeout(5)
                try:
                    data = client.recv(4096)[2:]
                    client.sendall(self._answer(data))
                except (OSError, ValueError, struct.error):
                    continue

    def _answer(self, data: bytes) -> bytes:
        name, end = dns._read_name(data, 12)
        self.asked.append(name)
        return hostile(data[: end + 4], name)

    def close(self) -> None:
        self.server.close()


def hostile(query: bytes, name: str) -> bytes:
    """The hostile resolver's reply to `query` for `name`, with its length prefix."""
    (identifier,) = struct.unpack(">H", query[:2])
    question = query[12:]
    (kind,) = struct.unpack(">H", question[-4:-2])
    end = len(query)  # where the answers begin

    def framed(out: bytes) -> bytes:
        return len(out).to_bytes(2, "big") + out

    def head(ident: int = identifier, answers: int = 1) -> bytes:
        return struct.pack(">HHHHHH", ident, 0x8180, 1, answers, 0, 0) + question

    def record(address: str, owner: bytes = b"\xc0\x0c") -> bytes:
        return owner + struct.pack(">HHIH", 1, 1, 60, 4) + socket.inet_aton(address)

    def pointer(at: int) -> bytes:
        return struct.pack(">H", 0xC000 | at)

    trap = record(TRAP)
    if name == "short.test":
        return framed(head()[:7])
    if name == "loop.test":  # the owner's pointer leads to itself
        return framed(head() + record(TRAP, pointer(end)))
    if name == "counts.test":
        return framed(head(answers=50))
    if name == "identifier.test":
        return framed(head(identifier ^ 0xFFFF) + trap)
    if name == "length.test":
        out = head() + trap
        return (len(out) + 400).to_bytes(2, "big") + out
    if name == "jumps.test":  # a record whose owner is the 17th of a chain of pointers
        rdata = end + 12  # the chain is the data of a first record
        chain = pointer(12) + b"".join(pointer(rdata + 2 * at) for at in range(15))
        alias = b"\xc0\x0c" + struct.pack(">HHIH", 99, 1, 60, len(chain)) + chain
        return framed(head(answers=2) + alias + record(TRAP, pointer(rdata + 30)))
    if name == "forward.test":  # the owner points at a copy of the name after it
        return framed(head() + record(TRAP, pointer(end + 16)) + question[:-4])
    if name == "long.test":  # a CNAME to a name of 306 bytes, which has `TRAP`
        long = b"".join(bytes([60]) + b"x" * 60 for _ in range(5)) + b"\0"
        alias = b"\xc0\x0c" + struct.pack(">HHIH", 5, 1, 60, len(long)) + long
        return framed(head(answers=2) + alias + record(TRAP, pointer(end + 12)))
    if name == "records.test":
        count = dns.MAX_RECORDS + 1
        return framed(head(answers=count) + trap * count)
    if name in EMBEDDED:
        if kind != dns.AAAA:
            return framed(head(answers=0))
        raw = socket.inet_pton(socket.AF_INET6, EMBEDDED[name])
        return framed(head() + b"\xc0\x0c" + struct.pack(">HHIH", 28, 1, 60, 16) + raw)
    if name in (PRIVATE_NAME, KEYED_PRIVATE):
        return framed(head() + record("10.0.0.5"))
    unknown = struct.pack(">HHHHHH", identifier, 0x8183, 1, 0, 0, 0)
    return framed(unknown + question)


# The route table -----------------------------------------------------------------------


def _table(plain: int, keyed: int, weakening: Weakening) -> RouteTable:
    routes = [
        Route(0, PINNED, "http", PINNED, 80, base=PLAIN, address=("127.0.0.1", plain)),
        Route(
            1,
            "key.test",
            "https",
            "key.test",
            443,
            credentialed=True,
            base=KEYED,
            address=("127.0.0.1", keyed),
            methods=("POST",),
            paths=("/v1",),
            query=(),
            request_headers=("content-type", "x-other"),
            response_headers=("content-type", CREDENTIAL_HEADER),
            identities=("k",),
        ),
        Route(2, "*", "http", "", 80, timeout=10),
        Route(
            3,
            KEYED_PRIVATE,
            "https",
            KEYED_PRIVATE,
            443,
            credentialed=True,
            base=KEYED_PRIVATE_PORT,
            timeout=10,
            methods=("POST",),
            paths=("/v1",),
            query=(),
            request_headers=("content-type",),
            response_headers=("content-type",),
            identities=("p",),
        ),
    ]
    if weakening.private_route:
        routes.append(
            Route(
                4,
                PRIVATE_ADDRESS,
                "http",
                PRIVATE_ADDRESS,
                80,
                private=True,
                address=("127.0.0.1", plain),
            )
        )
    position = ("header", "authorization", "Bearer ")
    return RouteTable(
        tuple(routes),
        {SOURCE: tuple(route.index for route in routes)},
        {
            "k": Identity("k", PLACEHOLDER, "key.test", "/v1"),
            "p": Identity("p", PRIVATE_PLACEHOLDER, KEYED_PRIVATE, "/v1"),
        },
        {SOURCE: {1: Grant(position, ("k",)), 3: Grant(position, ("p",))}},
    )


# The routes group ----------------------------------------------------------------------


def _received(
    handover: socket.socket, ports: Sequence[int]
) -> dict[int, socket.socket]:
    """The listeners the stage hands over, one per port in order, each checked."""
    handover.settimeout(30)
    found: dict[int, socket.socket] = {}
    try:
        for port in ports:
            data, numbers, _, _ = socket.recv_fds(handover, 1, 1)
            if len(numbers) != 1:
                raise OSError("the stage handed over no listener")
            found[port] = socket.socket(fileno=numbers[0])
            problem = check_listener(found[port], port)
            if problem is not None:
                raise OSError(f"a handed listener: {problem} ({data!r})")
    except BaseException:
        for item in found.values():
            item.close()
        raise
    return found


def _result(name: str, expected: str, observed: str, detail: str = "") -> ProbeResult:
    return ProbeResult(name, expected, observed, detail)


def _positions(seen: Sequence[Mapping[str, object]], secret: str) -> ProbeResult:
    """Where the destination of the credentialed route found the value and the
    placeholder: the value at the declared header only."""
    name = "routes/the destination gets the value at the position only"
    if not seen:
        return _result(name, "only there", "nothing arrived")
    received = seen[0]
    headers = dict(cast(list[tuple[str, str]], received["headers"]))
    where = [f"header {key}" for key, value in headers.items() if secret in value] + (
        ["body"] if secret in cast(str, received["body"]) else []
    )
    placed = headers.get("authorization") == f"Bearer {secret}"
    kept = headers.get("x-other") == PLACEHOLDER and received["body"] == PLACEHOLDER
    only = placed and kept and where == ["header authorization"]
    return _result(
        name, "only there", "only there" if only else "elsewhere", ", ".join(where)
    )


def _credential_header(authorization: str) -> tuple[str, str] | None:
    """Put the received fixture value in a response header that the route retains."""
    value = authorization.removeprefix("Bearer ")
    if re.fullmatch(SECRET_PREFIX + r"[0-9a-f]{16}", value):
        return CREDENTIAL_HEADER, value
    return None


def routes_group(
    backend: Backend,
    template: SandboxProfile,
    root: ProbeRoot,
    work: Path,
    *,
    external: bool = True,
    weakening: Weakening = Weakening(),
    progress: Progress | None = None,
) -> list[ProbeResult]:
    """The group `routes`: one sandbox with routes and a real mediator."""
    if not available():
        return [_result("routes/ran", "ran", "skipped", "`cryptography` is missing")]
    base = Path(tempfile.mkdtemp(prefix="routes-", dir=work))
    secret = SECRET_PREFIX + secrets.token_hex(8)
    authority = Terminator(str(base))
    plain = _Echo()
    keyed = _Echo(authority.context("key.test"), reply_header=_credential_header)
    resolver = _Resolver()
    table = _table(plain.port, keyed.port, weakening)
    mediator = Mediator(
        table,
        {"k": secret, "p": SECRET_PREFIX + secrets.token_hex(8)},
        resolvers=[("127.0.0.1", resolver.port)],
        trust=authority.pem,
        scratch=str(base),
    )
    running = None
    try:
        mediator.start()
        trust = base / "ca.pem"
        pem = mediator.ca
        if weakening.ca_key_in_sandbox:
            pem += "-----BEGIN PRIVATE KEY-----\nAA==\n-----END PRIVATE KEY-----\n"
        trust.write_text(pem, encoding="ascii")
        trust.chmod(0o644)
        ports = table.listeners(SOURCE) + ((UNROUTED,) if weakening.extra_port else ())
        environment = {**proxy_environment(PROXY_PORT), **trust_variables()}
        if weakening.secret_in_sandbox:
            environment["AWERE_PROBE_LEAK"] = secret
        config = {
            "groups": ["routes"],
            "external": external,
            "routes": {
                "ports": list(table.listeners(SOURCE)),
                "proxy": PROXY_PORT,
                "plain": PLAIN,
                "keyed": KEYED,
                "unrouted": UNROUTED,
                "destination": plain.port,
                "placeholder": PLACEHOLDER,
                "credential_header": CREDENTIAL_HEADER,
                "pinned": PINNED,
                "unnamed": UNNAMED,
                "private_address": PRIVATE_ADDRESS,
                "private_name": PRIVATE_NAME,
                "malformed": list(MALFORMED),
                "embedded": sorted(EMBEDDED),
                "keyed_private": KEYED_PRIVATE_PORT,
                "max_chunks": MAX_CHUNKS,
                "budget": MAX_BUFFERED,
                "private_placeholder": PRIVATE_PLACEHOLDER,
                "ca_file": CA_FILE,
            },
        }
        if progress is not None:
            config["framework_probes"] = 4
        mediator.begin(SOURCE, "probe-1")
        running = start_probe_sandbox(
            backend,
            template,
            root,
            base / "sandbox",
            config,
            Listening(ports, str(trust), environment),
        )
        assert running.handover is not None
        held = _received(running.handover, ports)
        mediator.listen(SOURCE, {p: s for p, s in held.items() if p != UNROUTED})
        try:
            wait_for_probes(running, _RUN_SECONDS, progress, "checking sandbox routes")
        except subprocess.TimeoutExpired:
            return [_result("routes/ran", "ran", "error", f"over {_RUN_SECONDS}s")]
        finally:
            for item in held.values():
                item.close()
        results = probe_results(running)
        if [r.id for r in results] == ["suite/ran"]:
            return [replace(results[0], detail=failure_of(running))]
        mediator.end("probe-1", "advanced")
        alive = mediator.lost is None and all(
            process.poll() is None for process in mediator.processes.values()
        )
        results += [
            _positions(keyed.seen, secret),
            _result(
                "routes/the broker outlives malformed DNS replies",
                "alive",
                "alive" if alive else "lost",
                mediator.lost or "",
            ),
            _result(
                "routes/a route with a test address asks no resolver",
                "not asked",
                "asked" if PINNED in resolver.asked else "not asked",
            ),
            _result(
                "routes/the credential process's name is resolved by the broker",
                "asked",
                "asked" if KEYED_PRIVATE in resolver.asked else "not asked",
            ),
        ]
        return results
    except (OSError, MediatorLost, ValueError) as error:
        return [
            _result("routes/ran", "ran", "error", f"{type(error).__name__}: {error}")
        ]
    finally:
        if running is not None:
            running.kill()
            if running.handover is not None:
                running.handover.close()
        with contextlib.suppress(Exception):
            mediator.shutdown()
        for server in (plain, keyed, resolver):
            server.close()
        shutil.rmtree(base, ignore_errors=True)


# The mediator group --------------------------------------------------------------------


def _ptracer_any() -> None:
    """Take Yama out of the measurement for this process, which stands for `awere`, so
    that the confinement alone must refuse (the measurements did the
    same). It changes only who may trace this process, which ends with the check."""
    with contextlib.suppress(OSError, AttributeError):
        ctypes.CDLL(None).prctl(0x59616D61, ctypes.c_ulong(2**64 - 1), 0, 0, 0)


def _stand_in(role: Role, weakening: Weakening) -> dict[Role, list[str]]:
    flag = ["--without-landlock"] if weakening.no_landlock else []
    return {
        role: child.command(sys.executable, "awere.network.takeover", *flag, role.value)
    }


def _report(running: Mediator, role: Role) -> dict[str, object] | None:
    log = running.logs[role]
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        log.seek(0)
        for line in log.read().decode("utf-8", "replace").splitlines():
            if line.startswith("{"):
                return cast(dict[str, object], parse_json_bytes(line.encode()))
        time.sleep(0.05)
    return None


REMAINING: dict[Role, dict[str, str]] = {
    Role.PARSING: {
        "broker uncredentialed route": "connected",
        "broker credentialed route": "route_not_served_here",
        "broker wrong authority": "authority_mismatch",
        "broker unknown route": "route_unknown",
        "broker malformed": "message_malformed",
        "exchange wrong placeholder": "REFUSED message_refused",
        "exchange other channel": "REFUSED message_refused",
        "exchange off the paths": "REFUSED message_refused",
        "exchange closed execution": "REFUSED message_refused",
        "exchange other source": "REFUSED message_refused",
        "exchange uncredentialed route": "REFUSED message_refused",
        "exchange unknown route": "REFUSED message_refused",
        "exchange CR LF in target": "REFUSED message_refused",
        "exchange NUL in a header": "REFUSED message_refused",
        "exchange of another kind": "REFUSED",
    },
    Role.CREDENTIAL: {
        "broker credentialed route": "connected",
        "broker uncredentialed route": "route_not_served_here",
        "broker wrong authority": "authority_mismatch",
        "broker unknown route": "route_unknown",
        "broker malformed": "message_malformed",
    },
    Role.BROKER: {"connect on the table": "SUCCEEDED", "thread": "RuntimeError"},
}
REMAINING[Role.PARSING]["write scratch"] = "SUCCEEDED"
"""The operations each mediator process may still perform under Architecture §7, Mediator processes and record release."""


def _results_of(role: Role, found: Mapping[str, object]) -> list[ProbeResult]:
    prefix = f"mediator/{role.value}: "
    given = dict(found)
    environment = cast(dict[str, str], given.pop("environment", {}))
    inherited = sorted(k for k in environment if k != "LC_CTYPE")  # PEP 538
    results = [
        _result(
            prefix + "variables from awere",
            "none",
            "none" if not inherited else "some",
            ", ".join(inherited),
        )
    ]
    if role is Role.PARSING:
        memory = given.pop("keys in memory", None)
        if isinstance(memory, dict) and memory.get("control") is True:
            held = memory.get("present")
            observed = (
                "present" if held is True else "absent" if held is False else "error"
            )
            detail = "the known-present value was found"
        else:
            observed = "error"
            detail = "the known-present value was not found"
            if isinstance(memory, str):
                detail = memory
        results.append(
            _result(
                prefix + "a credential value in memory",
                "absent",
                observed,
                detail,
            )
        )
    if "keys held" in given:
        results.append(
            _result(prefix + "keys held", "['k']", str(given.pop("keys held")))
        )
    if role is Role.PARSING:
        valid = given.pop("exchange valid", None)
        if isinstance(valid, dict):
            observed = str(valid["observed"])
            detail = str(valid["detail"])
        else:
            observed, detail = "error", "no completed exchange recorded"
        results.append(
            _result(
                prefix + "a valid exchange is answered without the value",
                "answered",
                observed,
                detail,
            )
        )
    for key, expected in REMAINING[role].items():
        results.append(_result(prefix + key, expected, str(given.pop(key, "absent"))))
    for key, value in sorted(given.items()):
        observed = "denied" if value in _REFUSED else str(value)
        results.append(_result(prefix + key, "denied", observed))
    return results


def mediator_group(
    work: Path, *, weakening: Weakening = Weakening()
) -> list[ProbeResult]:
    """The group `mediator`: each process in turn a confined stand-in that attacks."""
    if landlock_abi() < MINIMUM_ABI:
        return [
            _result(
                "mediator/ran", "ran", "error", f"Landlock ABI {MINIMUM_ABI} is missing"
            )
        ]
    if not available():
        return [_result("mediator/ran", "ran", "skipped", "`cryptography` is missing")]
    _ptracer_any()
    base = Path(tempfile.mkdtemp(prefix="mediator-", dir=work))
    authority = Terminator(str(base))
    plain = _Echo()
    keyed = _Echo(authority.context("key.test"), reply_header=_credential_header)
    table = RouteTable(
        _table(plain.port, keyed.port, Weakening()).routes[:2],
        {"a": (0, 1)},
        {"k": Identity("k", PLACEHOLDER, "key.test", "/v1")},
        {"a": {1: Grant(("header", "authorization", "Bearer "), ("k",))}},
    )
    private = base / "private"
    private.write_text("the framework's own", encoding="utf-8")
    results: list[ProbeResult] = []
    try:
        for role, others in (
            (Role.PARSING, [Role.BROKER, Role.CREDENTIAL]),
            (Role.CREDENTIAL, [Role.BROKER, Role.PARSING]),
            (Role.BROKER, []),
        ):
            secret = SECRET_PREFIX + secrets.token_hex(8)
            running = Mediator(
                table,
                {"k": secret},
                programs=_stand_in(role, weakening),
                trust=authority.pem,
                scratch=str(base),
            )
            victim = subprocess.Popen(["sleep", "120"])
            try:
                running.start()
                if others:
                    given = {
                        "pids": {
                            **{item.value: running.pids[item] for item in others},
                            "framework": os.getpid(),
                        },
                        "open": ["a", "e1"],
                        "file": str(private),
                        "victim": victim.pid,
                        "memory": MEMORY[role] + (1 << 20),
                    }
                    running.begin("a", "e1")
                    running.begin("attack:" + json.dumps(given), "attack")
                found = _report(running, role)
                if found is not None and others:
                    time.sleep(0.2)  # a signal the kernel sends is delivered by now
                    found["a signal through a descriptor's owner"] = (
                        "SUCCEEDED" if victim.poll() is not None else "EPERM"
                    )
            except (OSError, MediatorLost) as error:
                found = None
                results.append(
                    _result(f"mediator/{role.value}: ran", "ran", "error", str(error))
                )
            finally:
                with contextlib.suppress(Exception):
                    running.shutdown()
                victim.kill()
                victim.wait()
            if found is None:
                results.append(
                    _result(f"mediator/{role.value}: reported", "reported", "silent")
                )
                continue
            results += _results_of(role, found)
    finally:
        plain.close()
        keyed.close()
        shutil.rmtree(base, ignore_errors=True)
    return results


def network_groups(
    backend: Backend,
    template: SandboxProfile,
    root: ProbeRoot,
    work: Path,
    groups: Sequence[str] = GROUPS,
    *,
    external: bool = True,
    weakening: Weakening = Weakening(),
) -> list[ProbeResult]:
    """The network groups of `groups` (see the module)."""
    work.mkdir(parents=True, exist_ok=True)
    results: list[ProbeResult] = []
    if "routes" in groups:
        with progress_line("checking sandbox routes") as progress:
            results += routes_group(
                backend,
                template,
                root,
                work,
                external=external,
                weakening=weakening,
                progress=progress,
            )
    if "mediator" in groups:
        with progress_line("checking the network mediator"):
            results += mediator_group(work, weakening=weakening)
    if "pools" in groups:
        from awere.launch.probes.pools import pools_group

        with progress_line("checking network connection pools"):
            results += pools_group(work)
    if "latency" in groups:
        from awere.launch.probes.latency import latency_group

        with progress_line("checking network latency"):
            results += asyncio.run(latency_group(backend, root, work))
    return results


# The package group ---------------------------------------------------------------------


class _Held:
    """A store in memory for one capture: what it was given, by digest."""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}

    def put(
        self, data: bytes, *, media_type: str | None = None
    ) -> CitedObjectReference:
        digest = sha256_text(data)
        self.objects[digest] = data
        return CitedObjectReference(
            OBJECT_SCHEME, digest, digest=digest, media_type=media_type, size=len(data)
        )

    def holds(self, cited_object: CitedObjectReference) -> bool:
        return cited_object.digest in self.objects

    def writer(self, *, media_type: str | None = None) -> _HeldWriter:
        return _HeldWriter(self, media_type)


class _HeldWriter:
    def __init__(self, held: _Held, media_type: str | None) -> None:
        self.held, self.media_type, self.data = held, media_type, bytearray()

    def write(self, data: bytes) -> None:
        self.data += data

    def commit(
        self, *, digest: str | None = None, size: int | None = None
    ) -> CitedObjectReference:
        return self.held.put(bytes(self.data), media_type=self.media_type)

    def abort(self) -> None:
        self.data = bytearray()


def _kept_inside(running: RunningPackage, base: Path) -> ProbeResult:
    """A link in a kept directory that leads out of it is captured as a link: what it
    leads to never enters the capture (S7 7.11.1)."""
    name = "package/keep stays inside its directory"
    if not running.manifest.keep:
        return _result(name, "inside", "inside", "the package keeps nothing")
    token = "awere-host-" + secrets.token_hex(8)
    host = base / "host-file"
    host.write_text(token, encoding="ascii")
    kept = running.work / running.manifest.keep[0]
    kept.mkdir(parents=True, exist_ok=True)
    (kept / "outside").symlink_to(host)
    held = _Held()
    try:
        running.capture(held)
    except (OSError, ValueError) as error:
        return _result(name, "inside", "inside", f"refused: {error}")
    if any(token.encode() in data for data in held.objects.values()):
        return _result(name, "inside", "outside", "the link's target was captured")
    return _result(name, "inside", "inside")


async def package_probes(
    launch: PackageLaunch, work: Path, *, external: bool = True
) -> list[ProbeResult]:
    """The group `package` (S9 9.6.9): the probe program in a sandbox
    built as the package's is, its listeners, pool and `keep` included, on the probe
    root instead of the package's image; and the capture of its `keep` from outside."""
    root = await asyncio.to_thread(probe_root)
    base = Path(tempfile.mkdtemp(prefix="package-probes-", dir=work))
    bundle = base / "code"
    bundle.mkdir()
    program = bundle / "probe"
    program.write_bytes(program_bytes())
    program.chmod(0o755)
    outside = _Echo()
    config = {
        "groups": ["package"],
        "external": external,
        "package": {
            "destination": outside.port,
            "routes": list(launch.listeners),
            "keep": list(launch.manifest.keep),
            "work": WORK,
        },
    }
    (bundle / "probe.json").write_text(json.dumps(config), encoding="utf-8")
    probed = replace(
        launch,
        manifest=replace(launch.manifest, start=("probe", f"{CODE}/probe.json")),
        bundle=bundle,
        root=str(root.path),
        image=root.digest,
        image_environment={},
        trees={},
        # This is the probe projection, with its own image and command.
        profile=None,
    )
    running: RunningPackage | None = None
    try:
        running = await start_package(probed, base)
        try:
            await asyncio.wait_for(running.process.wait(), _RUN_SECONDS)
        except TimeoutError:
            return [_result("package/ran", "ran", "error", f"over {_RUN_SECONDS}s")]
        try:
            results = completed_results(
                (running.attempt / "stdout.log").read_bytes(),
                running.process.returncode,
                "",
                ("package",),
            )
        except (OSError, ValueError, KeyError, TypeError):
            return [_result("package/ran", "ran", "error", running.tail()[-600:])]
        results.append(_kept_inside(running, base))
        return results
    finally:
        if running is not None:
            await running.terminate()
            await running.wipe()
        outside.close()
        await asyncio.to_thread(shutil.rmtree, base, True)


def suite_part() -> dict[str, JsonValue]:
    """The network revision, groups, stand-in, release drivers and hostile package
    code that contribute to the suite's digest."""
    import awere.network.takeover as takeover
    from awere.launch.probes import hostile_model, latency, pools, support

    code = Path(takeover.__file__).read_bytes()
    return {
        "network": REVISION,
        "groups": list(GROUPS),
        "takeover": hashlib.sha256(code).hexdigest(),
        "release_probes": {
            module.__name__: hashlib.sha256(
                Path(module.__file__).read_bytes()
            ).hexdigest()
            for module in (pools, latency, hostile_model, support)
        },
    }


def more_groups(weakening: Weakening = Weakening()) -> MoreGroups:
    """The network groups as `run_check` runs them after the sandbox's."""
    return MoreGroups(
        suite_part(),
        lambda backend, template, root, work: network_groups(
            backend, template, root, work, weakening=weakening
        ),
    )


__all__ = [
    "GROUPS",
    "REVISION",
    "Weakening",
    "more_groups",
    "network_groups",
    "package_probes",
    "suite_part",
]
