"""Test the mediator's three confined processes (Architecture §7, Mediator processes and record release), including the pipeline
to a loopback destination, the fence,
the start, end and loss of each process, and what each can do when taken over.

The destinations here are servers of the standard library that answer what they
received: plain HTTP, and HTTPS with a certificate of a test CA that the mediator is
given to trust.
"""

from __future__ import annotations

import ctypes
import http.client
import json
import os
import re
import secrets
import signal
import socket
import ssl
import struct
import subprocess
import sys
import textwrap
import threading
import time
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

import pytest

from awere.base.launch import child
from awere.network import dns
from awere.network import mediator as mediator_module
from awere.network.channel import Channel
from awere.network.confine import MEMORY, MINIMUM_ABI, Role, landlock_abi
from awere.network.mediator import Mediator, MediatorLost, check_listener, used_of
from awere.network.table import PROXY_PORT, Grant, Identity, Route, RouteTable
from awere.network.wire import Kind, Message
from tests.support.network_servers import Authority, Destination, echo

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        sys.platform != "linux" or landlock_abi() < MINIMUM_ABI,
        reason=f"the mediator needs Landlock ABI {MINIMUM_ABI}",
    ),
]

PLAIN, KEYED = 18100, 18101
WITNESS = "x-awere-probe-credential"
"""The reply header in which the stand-in expects the scrubbed credential."""
SECRET = "AWERE-SECRET-" + secrets.token_hex(8)


def answer(seen: dict[str, object]) -> tuple[int, list[tuple[str, str]], bytes]:
    if seen["path"] == "/slow":
        time.sleep(3)
    return echo(seen)


@pytest.fixture
def ca(tmp_path: Path) -> Authority:
    pytest.importorskip("cryptography")
    return Authority(tmp_path)


@pytest.fixture(params=[False, True], ids=["normal-trust", "large-trust"])
def snapshot_size(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    if request.param:
        original = mediator_module.trust_snapshot

        def large(context: ssl.SSLContext) -> tuple[str, str]:
            digest, roots = original(context)
            assert roots
            # Repeating roots keeps the trust identity but exceeds any pipe capacity.
            return digest, roots * ((4 << 20) // len(roots) + 1)

        monkeypatch.setattr(mediator_module, "trust_snapshot", large)


@pytest.fixture
def destination(ca: Authority) -> Iterator[tuple[int, int]]:
    """Two servers on loopback that answer what they received: plain HTTP, and HTTPS
    with a certificate for `key.test` from the test CA."""
    plain = Destination(answer)
    keyed = Destination(answer, tls=ca, names=("key.test",))
    yield plain.port, keyed.port
    plain.close()
    keyed.close()


def table(ports: tuple[int, int], *, keyed: bool = True) -> RouteTable:
    routes = [
        Route(
            0,
            "plain.test",
            "http",
            "plain.test",
            80,
            base=PLAIN,
            address=("127.0.0.1", ports[0]),
        )
    ]
    if not keyed:
        return RouteTable(tuple(routes), {"a": (0,)})
    routes.append(
        Route(
            1,
            "key.test",
            "https",
            "key.test",
            443,
            credentialed=True,
            base=KEYED,
            address=("127.0.0.1", ports[1]),
            methods=("POST",),
            paths=("/v1",),
            query=(),
            request_headers=("content-type",),
            response_headers=("content-type",),
            identities=("k",),
        )
    )
    return RouteTable(
        tuple(routes),
        {"a": (0, 1)},
        {"k": Identity("k", "ph-k", "key.test", "/v1")},
        {"a": {1: Grant(("header", "authorization", "Bearer "), ("k",))}},
    )


def listeners(
    source_ports: tuple[int, ...],
) -> tuple[dict[int, socket.socket], dict[int, int]]:
    """Listeners as the debug level makes them: ephemeral ports of loopback, each under
    the port it has in a sandbox."""
    made = {port: socket.create_server(("127.0.0.1", 0)) for port in source_ports}
    return made, {port: sock.getsockname()[1] for port, sock in made.items()}


def call(
    port: int,
    method: str,
    target: str,
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
) -> tuple[int, str, bytes]:
    """One request with the standard library's client: status, the mediator's code
    and the body."""
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
    try:
        connection.request(
            method, target, body=body, headers={"awere-mark": "1", **(headers or {})}
        )
        response = connection.getresponse()
        return (
            response.status,
            response.getheader("x-awere-network") or "",
            response.read(),
        )
    finally:
        connection.close()


def seen(data: bytes) -> dict[str, Any]:
    return json.loads(data)


@pytest.fixture
def mediator(
    destination: tuple[int, int], ca: Authority
) -> Iterator[tuple[Mediator, dict[int, int]]]:
    running = Mediator(table(destination), {"k": SECRET}, trust=ca.pem)
    running.start()
    made, ports = listeners((PROXY_PORT, PLAIN, KEYED))
    running.listen("a", made)
    yield running, ports
    running.shutdown()


def test_a_request_passes_through_each_process_and_settles_in_its_execution(
    mediator: tuple[Mediator, dict[int, int]],
) -> None:
    running, ports = mediator
    assert call(ports[PLAIN], "GET", "/early")[:2] == (403, "outside_execution")
    running.begin("a", "e1")
    status, _, body = call(ports[PLAIN], "GET", "/x?a=%7e1", {"Host": "anything"})
    assert status == 200 and seen(body)["path"] == "/x?a=~1"
    headers = dict(seen(body)["headers"])
    assert headers["host"] == "plain.test" and headers["accept-encoding"] == "identity"
    status, _, body = call(ports[PROXY_PORT], "GET", "http://plain.test/y")
    assert status == 200 and seen(body)["path"] == "/y"
    status, _, body = call(
        ports[KEYED],
        "POST",
        "/v1/chat",
        {
            "Authorization": "Bearer ph-k",
            "Content-Type": "application/json",
            "X-Drop": "1",
        },
        b'{"q": 1}',
    )
    assert status == 200
    echoed = dict(seen(body)["headers"])
    assert echoed["authorization"] == "Bearer ph-k" and "x-drop" not in echoed
    assert echoed["host"] == "key.test" and SECRET.encode() not in body
    assert call(ports[KEYED], "POST", "/v1/chat", {"Authorization": "Bearer sk-mine"})[
        :2
    ] == (403, "credential_placeholder_required")
    assert (
        call(ports[PROXY_PORT], "CONNECT", "plain.test:443")[1] == "authority_mismatch"
    )
    assert call(ports[PROXY_PORT], "GET", "http://other.test/")[:2] == (403, "no_route")
    settled = running.end("e1", "advanced")
    assert sorted((item.route, item.outcome) for item in settled) == [
        (0, "ok"),
        (0, "ok"),
        (1, "denied"),
        (1, "ok"),
    ]
    assert all(item.start <= item.end <= time.monotonic_ns() for item in settled)
    assert call(ports[PLAIN], "GET", "/late")[:2] == (403, "outside_execution")
    running.begin("a", "e2")
    assert running.end("e2", "advanced") == ()
    assert running.lost is None


def test_one_connection_carries_requests_one_at_a_time(
    mediator: tuple[Mediator, dict[int, int]],
) -> None:
    running, ports = mediator
    running.begin("a", "e1")
    connection = http.client.HTTPConnection("127.0.0.1", ports[PLAIN], timeout=20)
    for index in range(5):
        connection.request("POST", f"/n{index}", body=b"x" * index)
        response = connection.getresponse()
        assert response.status == 200 and seen(response.read())["body"] == "x" * index
    connection.close()
    with socket.create_connection(("127.0.0.1", ports[PLAIN]), timeout=10) as raw:
        raw.sendall(
            b"GET / HTTP/1.1\r\nHost: a\r\nContent-Length: 1\r\nTransfer-Encoding: chunked\r\n\r\n"
        )
        assert raw.recv(4096) == b""
        assert raw.recv(10) == b""
    assert [item.outcome for item in running.end("e1", "advanced")] == ["ok"] * 5


def test_end_closes_what_is_open_and_its_exchange_is_not_delivered(
    mediator: tuple[Mediator, dict[int, int]],
) -> None:
    running, ports = mediator
    running.begin("a", "e1")
    client = socket.create_connection(("127.0.0.1", ports[PLAIN]))
    client.sendall(b"GET /slow HTTP/1.1\r\nHost: a\r\n\r\n")
    time.sleep(0.5)
    settled = running.end("e1", "advanced")
    assert [item.outcome for item in settled] == ["not_delivered"]
    assert client.recv(10) == b""
    client.close()


def dns_server(addresses: dict[str, list[str]]) -> tuple[socket.socket, int]:
    """A resolver over TCP on loopback: each name's `A` records, NXDOMAIN otherwise."""
    server = socket.create_server(("127.0.0.1", 0))

    def serve() -> None:
        while True:
            try:
                client, _ = server.accept()
            except OSError:
                return
            with client:
                data = client.recv(4096)[2:]
                (identifier,) = struct.unpack(">H", data[:2])
                name, end = dns._read_name(data, 12)
                (kind,) = struct.unpack(">H", data[end : end + 2])
                found = addresses.get(name, []) if kind == dns.A else []
                flags = 0x8180 if name in addresses else 0x8183
                out = struct.pack(">HHHHHH", identifier, flags, 1, len(found), 0, 0)
                out += data[12 : end + 4]
                for item in found:
                    out += b"\xc0\x0c" + struct.pack(">HHIH", 1, 1, 60, 4)
                    out += socket.inet_aton(item)
                client.sendall(len(out).to_bytes(2, "big") + out)

    threading.Thread(target=serve, daemon=True).start()
    return server, server.getsockname()[1]


def test_names_are_resolved_by_the_broker_and_only_public_addresses_pinned() -> None:
    server, port = dns_server({"loop.test": ["127.0.0.1"], "lan.test": ["10.1.2.3"]})
    routes = RouteTable(
        (
            Route(0, "*", "http", "", 80, timeout=10),
            Route(1, "named.test", "http", "named.test", 80, base=PLAIN, timeout=10),
        ),
        {"a": (0, 1)},
    )
    running = Mediator(routes, resolvers=[("127.0.0.1", port)])
    running.start()
    try:
        made, ports = listeners((PROXY_PORT, PLAIN))
        running.listen("a", made)
        running.begin("a", "e1")
        for host, code in [
            ("loop.test", "address_refused"),
            ("lan.test", "address_refused"),
            ("missing.test", "name_unresolved"),
        ]:
            assert call(ports[PROXY_PORT], "GET", f"http://{host}/")[:2] == (502, code)
        assert call(ports[PLAIN], "GET", "/")[:2] == (502, "name_unresolved")
        assert call(ports[PROXY_PORT], "GET", "http://127.0.0.1/")[:2] == (
            403,
            "address_literal",
        )
        outcomes = [item.outcome for item in running.end("e1", "advanced")]
        assert outcomes == ["failed"] * 4
    finally:
        running.shutdown()
        server.close()


def test_limits_and_the_body_bound_of_a_route(destination: tuple[int, int]) -> None:
    plain = Route(
        0,
        "plain.test",
        "http",
        "plain.test",
        80,
        base=PLAIN,
        address=("127.0.0.1", destination[0]),
        requests=2,
        max_body=1000,
    )
    running = Mediator(RouteTable((plain,), {"a": (0,)}))
    running.start()
    try:
        made, ports = listeners((PROXY_PORT, PLAIN))
        running.listen("a", made)
        running.begin("a", "e1")
        assert call(ports[PLAIN], "POST", "/", body=b"x" * 1001)[:2] == (
            403,
            "body_too_large",
        )
        assert call(ports[PLAIN], "GET", "/1")[0] == 200
        assert call(ports[PLAIN], "GET", "/2")[0] == 200
        assert call(ports[PLAIN], "GET", "/3")[:2] == (403, "route_limit")
        running.end("e1", "advanced")
    finally:
        running.shutdown()


def test_limits_count_per_source_and_from_earlier_attempts(
    destination: tuple[int, int],
) -> None:
    """One source's use leaves another's allowance whole, and a new attempt starts
    from the use its run recorded."""
    plain = Route(
        0,
        "plain.test",
        "http",
        "plain.test",
        80,
        base=PLAIN,
        address=("127.0.0.1", destination[0]),
        requests=1,
    )
    table = RouteTable((plain,), {"a": (0,), "b": (0,), "c": (0,)})
    running = Mediator(table, used=[("c", "plain.test", 1, 10)])
    running.start()
    try:
        ports = {}
        for source in ("a", "b", "c"):
            made, ports[source] = listeners((PROXY_PORT, PLAIN))
            running.listen(source, made)
            running.begin(source, f"e-{source}")
        assert call(ports["a"][PLAIN], "GET", "/1")[0] == 200
        assert call(ports["a"][PLAIN], "GET", "/2")[:2] == (403, "route_limit")
        assert call(ports["b"][PLAIN], "GET", "/1")[0] == 200
        assert call(ports["c"][PLAIN], "GET", "/1")[:2] == (403, "route_limit")
    finally:
        running.shutdown()


def test_the_use_of_a_route_is_rebuilt_from_its_records() -> None:
    def settled(source: str, route: str, mode: str, outcome: str) -> dict[str, Any]:
        return {
            "phase": "settled",
            "source": source,
            "route": route,
            "source_mode": mode,
            "outcome": outcome,
            "bytes": {"request": 3, "response": 4},
        }

    found = used_of(
        [
            settled("a", "r", "live", "ok"),
            settled("a", "r", "live", "failed"),
            settled("a", "r", "live", "denied"),  # never admitted
            settled("a", "r", "recorded", "ok"),  # served from a list
            settled("b", "r", "live", "timeout"),
            {"phase": "intent", "source": "a", "route": "r", "source_mode": "live"},
        ]
    )
    assert found == [("a", "r", 2, 14), ("b", "r", 1, 7)]


def test_a_source_holds_its_budget_over_whole_exchanges(
    destination: tuple[int, int],
) -> None:
    """A response counts in the source's budget with its request, until the client
    has it."""
    plain = Route(
        0,
        "plain.test",
        "http",
        "plain.test",
        80,
        base=PLAIN,
        address=("127.0.0.1", destination[0]),
    )
    running = Mediator(RouteTable((plain,), {"a": (0,)}), budget=1 << 20)
    running.start()
    try:
        made, ports = listeners((PROXY_PORT, PLAIN))
        running.listen("a", made)
        running.begin("a", "e1")
        # the destination echoes the body: 400 KB out and some 400 KB back fit
        assert call(ports[PLAIN], "POST", "/", body=b"x" * 400_000)[0] == 200
        # 600 KB out fits, and its echo does not
        assert call(ports[PLAIN], "POST", "/", body=b"x" * 600_000)[:2] == (
            502,
            "source_buffer",
        )
        assert call(ports[PLAIN], "POST", "/", body=b"x" * (1 << 20))[:2] == (
            403,
            "source_buffer",
        )
        assert call(ports[PLAIN], "GET", "/after")[0] == 200  # all given back
    finally:
        running.shutdown()


def test_a_package_keeps_a_reply_unread_until_it_closes(
    destination: tuple[int, int],
) -> None:
    """A connection the parsing process ends after a `connection: close` reply keeps
    its request held as perhaps unread while the package has not closed it."""
    plain = Route(
        0,
        "plain.test",
        "http",
        "plain.test",
        80,
        base=PLAIN,
        address=("127.0.0.1", destination[0]),
    )
    running = Mediator(RouteTable((plain,), {"p": (0,)}, packages={"p": (8080,)}))
    running.start()
    try:
        made, ports = listeners((PROXY_PORT, PLAIN))
        running.listen("p", made)
        running.open_package("p")
        client = socket.create_connection(("127.0.0.1", ports[PLAIN]), timeout=10)
        client.sendall(b"GET /x HTTP/1.1\r\nhost: x\r\nconnection: close\r\n\r\n")
        deadline = time.monotonic() + 10
        held: list[dict[str, object]] = []
        while time.monotonic() < deadline and not held:
            held = running.package_requests().get("p", {}).get("unconsumed", [])
            time.sleep(0.05)
        time.sleep(0.3)  # the parsing process has ended its side by now
        held = running.package_requests().get("p", {}).get("unconsumed", [])
        assert [item["route"] for item in held] == ["plain.test"]
        client.close()
        while time.monotonic() < deadline and held:
            held = running.package_requests().get("p", {}).get("unconsumed", [])
            time.sleep(0.05)
        assert held == []
    finally:
        running.shutdown()


def test_a_listener_is_checked_before_it_is_handed_over(
    destination: tuple[int, int],
) -> None:
    assert check_listener(socket.socket(), None) == "it is not listening"
    datagram = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    assert check_listener(datagram, None) == "it is not a TCP socket of IPv4"
    wide = socket.create_server(("0.0.0.0", 0))
    assert "it is bound to 0.0.0.0" in str(check_listener(wide, None))
    right = socket.create_server(("127.0.0.1", 0))
    assert check_listener(right, right.getsockname()[1]) is None
    assert check_listener(right, 1) is not None
    for sock in (datagram, wide, right):
        sock.close()


def test_no_credential_process_starts_without_a_credentialed_route(
    destination: tuple[int, int],
) -> None:
    running = Mediator(table(destination, keyed=False))
    running.start()
    try:
        assert set(running.pids) == {Role.BROKER, Role.PARSING}
        made, ports = listeners((PROXY_PORT, PLAIN))
        running.listen("a", made)
        running.begin("a", "e1")
        assert call(ports[PLAIN], "GET", "/x")[0] == 200
        assert [item.outcome for item in running.end("e1", "advanced")] == ["ok"]
    finally:
        running.shutdown()


@pytest.mark.parametrize("role", list(Role))
def test_any_process_that_ends_loses_the_mediator(
    destination: tuple[int, int], role: Role
) -> None:
    running = Mediator(table(destination))
    running.start()
    try:
        running.begin("a", "e1")
        os.kill(running.pids[role], signal.SIGKILL)
        deadline = time.monotonic() + 10
        while running.lost is None and time.monotonic() < deadline:
            time.sleep(0.02)
        assert running.lost is not None and role.value in running.lost
        with pytest.raises(MediatorLost):
            running.end("e1", "advanced")
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and any(
            process.poll() is None for process in running.processes.values()
        ):
            time.sleep(0.02)
        assert all(process.poll() is not None for process in running.processes.values())
    finally:
        running.shutdown()


@pytest.mark.parametrize("role", list(Role))
def test_a_process_that_cannot_start_fails_the_start(
    destination: tuple[int, int], role: Role, snapshot_size: None
) -> None:
    failing = [sys.executable, "-I", "-B", "-c", "import sys; sys.exit(3)"]
    running = Mediator(table(destination), programs={role: failing})
    try:
        with pytest.raises(MediatorLost, match=role.value):
            running.start()
    finally:
        running.shutdown()


@pytest.mark.timeout(15)
def test_a_child_that_never_reads_configuration_does_not_block_start(
    destination: tuple[int, int], snapshot_size: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    unread = [sys.executable, "-I", "-B", "-c", "import signal; signal.pause()"]
    running = Mediator(table(destination), programs={Role.PARSING: unread})
    answer_ready = running._answer

    def answer(role: Role, channel: Channel, kind: Kind, seconds: float) -> Message:
        # The parser never sends READY. Check its channel immediately and give
        # the other processes their normal startup budget.
        return answer_ready(
            role, channel, kind, 0.0 if role is Role.PARSING else seconds
        )

    monkeypatch.setattr(running, "_answer", answer)
    try:
        with pytest.raises(MediatorLost, match="the parsing process did not answer"):
            running.start()
    finally:
        running.shutdown()
    assert all(process.poll() is not None for process in running.processes.values())


@pytest.mark.parametrize("credentialed", [False, True])
def test_a_large_trust_snapshot_reaches_the_upstream_processes(
    destination: tuple[int, int], ca: Authority, snapshot_size: None, credentialed: bool
) -> None:
    original = table(destination)
    routes = (
        original.routes[0],
        replace(original.routes[1], credentialed=credentialed),
    )
    running = Mediator(replace(original, routes=routes), {"k": SECRET}, trust=ca.pem)
    try:
        running.start()
        made, ports = listeners((PLAIN, KEYED))
        running.listen("a", made)
        running.begin("a", "e1")
        assert call(ports[PLAIN], "GET", "/")[0] == 200
        assert (
            call(ports[KEYED], "POST", "/v1", {"Authorization": "Bearer ph-k"})[0]
            == 200
        )
        assert [item.outcome for item in running.end("e1", "advanced")] == ["ok", "ok"]
        assert running.upstream_trust is not None
    finally:
        running.shutdown()


def test_the_processes_end_when_the_framework_dies(
    destination: tuple[int, int], tmp_path: Path
) -> None:
    script = tmp_path / "framework.py"
    script.write_text(
        textwrap.dedent(
            """
            import json, os, sys
            from awere.network.mediator import Mediator
            from awere.network.table import RouteTable
            running = Mediator(RouteTable.from_document(json.loads(sys.argv[1])))
            running.start()
            print(json.dumps(sorted(running.pids.values())), flush=True)
            os.kill(os.getpid(), 9)
            """
        )
    )
    shown = subprocess.run(
        [sys.executable, str(script), json.dumps(table(destination).document())],
        capture_output=True,
        text=True,
        timeout=60,
    )
    pids = json.loads(shown.stdout)
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and any(_alive(pid) for pid in pids):
        time.sleep(0.05)
    assert not any(_alive(pid) for pid in pids)


def _alive(pid: int) -> bool:
    try:
        state = Path(f"/proc/{pid}/stat").read_text().split(")")[-1].split()[0]
    except FileNotFoundError:
        return False
    return state not in ("Z", "X")


@pytest.mark.parametrize("role", list(Role))
def test_a_foreign_call_number_kills_a_confined_process(role: Role) -> None:
    """The x32 bit and a 32-bit call by `int 0x80` end in `SIGSYS`."""
    code = textwrap.dedent(
        f"""
        import ctypes
        from awere.network.confine import Role, confine
        libc = ctypes.CDLL(None, use_errno=True)
        confine(Role.{role.name})
        libc.syscall(0x40000000 | 39)
        """
    )
    result = subprocess.run(
        [sys.executable, "-I", "-B", "-c", code], timeout=60, env={}
    )
    assert result.returncode == -signal.SIGSYS


# Takeover -----------------------------------------------------------------------------


def _ptracer_any() -> None:
    """Take Yama out of the measurement for this process, the framework's stand-in, as
    the design's measurement did: the confinement alone must refuse."""
    ctypes.CDLL(None).prctl(0x59616D61, ctypes.c_ulong(-1 & (2**64 - 1)), 0, 0, 0)


def _stand_in(role: Role) -> dict[Role, list[str]]:
    return {role: child.command(sys.executable, "awere.network.takeover", role.value)}


def _results(running: Mediator, role: Role) -> dict[str, object]:
    log = running.logs[role]
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        log.seek(0)
        for line in log.read().decode().splitlines():
            if line.startswith("{"):
                return json.loads(line)
        time.sleep(0.05)
    raise AssertionError("the stand-in reported nothing")


def _inherited(environment: object) -> dict[str, str]:
    """The variables a process has from `awere`: none. Python's locale coercion (PEP
    538) sets `LC_CTYPE` in an empty environment by itself."""
    assert isinstance(environment, dict)
    return {k: v for k, v in environment.items() if k != "LC_CTYPE"}


REFUSED = {"EPERM", "EACCES", "EAFNOSUPPORT", "ENOSYS", "ENOMEM", "EFBIG"}


def _all_refused(results: dict[str, object], keys: list[str]) -> None:
    succeeded = {key: results[key] for key in keys if results[key] not in REFUSED}
    assert succeeded == {}


def _attack(
    running: Mediator, tmp_path: Path, others: list[Role], role: Role
) -> subprocess.Popen[bytes]:
    """Start the stand-in's attacks; the victim that a signal it made the kernel send
    through a descriptor's owner would end."""
    private = tmp_path / "private"
    private.write_text("the framework's own")
    victim = subprocess.Popen(["sleep", "60"])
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
    return victim


def _alive_after(victim: subprocess.Popen[bytes]) -> bool:
    time.sleep(0.2)
    alive = victim.poll() is None
    victim.kill()
    victim.wait()
    return alive


def test_a_taken_over_parsing_process_reaches_no_key_connection_or_process(
    destination: tuple[int, int], tmp_path: Path, ca: Authority
) -> None:
    _ptracer_any()
    secret = "AWERE-SECRET-" + secrets.token_hex(8)

    def witness(seen: dict[str, object]) -> tuple[int, list[tuple[str, str]], bytes]:
        """Answer with the received credential in a header too, as the probe's does."""
        status, headers, body = echo(seen)
        sent = dict(cast(list[list[str]], seen["headers"]))["authorization"]
        return status, [*headers, (WITNESS, sent.removeprefix("Bearer "))], body

    keyed = Destination(witness, tls=ca, names=("key.test",))
    routes = table((destination[0], keyed.port))
    retained = replace(routes.routes[1], response_headers=("content-type", WITNESS))
    running = Mediator(
        replace(routes, routes=(routes.routes[0], retained)),
        {"k": secret},
        programs=_stand_in(Role.PARSING),
        trust=ca.pem,
    )
    running.start()
    try:
        victim = _attack(
            running, tmp_path, [Role.BROKER, Role.CREDENTIAL], Role.PARSING
        )
        results = _results(running, Role.PARSING)
    finally:
        running.shutdown()
        keyed.close()
    assert _alive_after(victim)
    assert _inherited(results.pop("environment")) == {}
    assert results.pop("keys in memory") == {"control": True, "present": False}
    assert results.pop("write scratch", "SUCCEEDED") == "SUCCEEDED"
    remaining = {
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
    }
    assert {key: results.pop(key) for key in remaining} == remaining
    assert results.pop("exchange valid") == {
        "observed": "answered",
        "detail": "200, credential header scrubbed",
    }
    _all_refused(results, sorted(results))
    assert len(results) >= 40


def test_a_taken_over_credential_process_holds_keys_and_reaches_nothing_else(
    destination: tuple[int, int], tmp_path: Path
) -> None:
    _ptracer_any()
    running = Mediator(
        table(destination),
        {"k": "AWERE-SECRET-" + secrets.token_hex(8)},
        programs=_stand_in(Role.CREDENTIAL),
    )
    running.start()
    try:
        victim = _attack(
            running, tmp_path, [Role.BROKER, Role.PARSING], Role.CREDENTIAL
        )
        results = _results(running, Role.CREDENTIAL)
    finally:
        running.shutdown()
    assert _alive_after(victim)
    assert _inherited(results.pop("environment")) == {}
    assert results.pop("keys held") == ["k"]
    remaining = {
        "broker credentialed route": "connected",
        "broker uncredentialed route": "route_not_served_here",
        "broker wrong authority": "authority_mismatch",
        "broker unknown route": "route_unknown",
        "broker malformed": "message_malformed",
    }
    assert {key: results.pop(key) for key in remaining} == remaining
    _all_refused(results, sorted(results))
    assert len(results) >= 40


def test_a_taken_over_broker_connects_on_its_ports_only(
    destination: tuple[int, int],
) -> None:
    _ptracer_any()
    running = Mediator(table(destination), programs=_stand_in(Role.BROKER))
    running.start()
    try:
        results = _results(running, Role.BROKER)
    finally:
        running.shutdown()
    assert _inherited(results.pop("environment")) == {}
    assert results.pop("connect on the table") == "SUCCEEDED"
    assert results.pop("thread") == "RuntimeError"
    _all_refused(results, sorted(results))


# The processes run the code of the framework -------------------------------------------


def _foreign_interpreter(base: Path) -> str:
    """A venv-less copy of the interpreter layout is not portable, so a venv created
    without system packages stands for an interpreter whose site-packages hold no
    `awere`."""
    venv = base / "venv"
    subprocess.run(
        [sys.executable, "-m", "venv", "--without-pip", str(venv)],
        check=True,
        timeout=120,
    )
    return str(venv / "bin" / "python")


def test_the_processes_run_awere_from_the_parents_directory_not_the_installed_one(
    destination: tuple[int, int], tmp_path: Path
) -> None:
    """The parent loaded `awere` through `PYTHONPATH`; the children's interpreter has
    none in its site-packages and `-I` drops `PYTHONPATH`."""
    python = _foreign_interpreter(tmp_path)
    check = subprocess.run(
        [python, "-I", "-c", "import awere"], capture_output=True, timeout=60
    )
    assert check.returncode != 0
    source = os.path.dirname(child.package_directory())
    script = textwrap.dedent(
        f"""
        import socket, sys
        from awere.network.mediator import Mediator
        from awere.network.table import RouteTable
        import awere
        assert awere.__file__.startswith({source!r}), awere.__file__
        running = Mediator(RouteTable([]), python={python!r})
        running.start()
        print("started", all(p.poll() is None for p in running.processes.values()))
        running.shutdown()
        """
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        env={"PYTHONPATH": source, "PYTHONDONTWRITEBYTECODE": "1"},
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    assert "started True" in result.stdout


def test_a_child_that_would_run_other_awere_code_fails_clearly(tmp_path: Path) -> None:
    log = subprocess.run(
        child.command(
            sys.executable,
            "awere.network.broker",
            package=str(tmp_path / "elsewhere" / "awere"),
        ),
        capture_output=True,
        text=True,
        timeout=60,
        env={},
    )
    assert log.returncode == child.MISMATCH_STATUS
    assert "the parent runs awere from" in log.stderr
    assert "awere child" in log.stderr


def test_a_mediator_whose_child_runs_other_code_is_lost_with_the_reason(
    destination: tuple[int, int], tmp_path: Path, snapshot_size: None
) -> None:
    programs = {
        role: child.command(
            sys.executable, module, package=str(tmp_path / "elsewhere" / "awere")
        )
        for role, module in {
            Role.BROKER: "awere.network.broker",
            Role.PARSING: "awere.network.parsing",
        }.items()
    }
    running = Mediator(table(destination), programs=programs)
    try:
        with pytest.raises(MediatorLost) as lost:
            running.start()
        # A watcher, the records reader or the startup handshake can report the
        # loss first. The reason is entirely framework text, with no child output.
        reason = str(lost.value)
        assert reason == running.lost
        assert re.fullmatch(
            r"the broker did not start|the (broker|credential|parsing) process"
            r"( ended with status -?\d+|'s records ended"
            r"|'s records failed: [A-Za-z]+| did not answer: [A-Za-z]+| gave no READY)",
            reason,
        ), reason
    finally:
        running.shutdown()
