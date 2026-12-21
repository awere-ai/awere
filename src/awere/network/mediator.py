"""The mediator of one attempt, as `awere` holds it (spec S9 9.6.3, S7 7.7.1).

`Mediator.start` starts the three processes from the route table: the broker, the
credential process when a route is credentialed, and the parsing process, which makes the
attempt's certificate authority when a route terminates TLS (`ca` is its certificate). Each starts by
`exec` of this interpreter with a cleared environment, in `/`, with only its own
descriptors: its configuration in an anonymous file, the credential process's values on a pipe of
their own, its socket pairs. `start` returns once each has confined itself; a process
that cannot (`mediator_unconfined`) or ends fails the start.

The framework then speaks on two control channels, one with the parsing and one with the
credential process: `listen` hands over a sandbox's listener after `check_listener`,
`begin` opens an execution in both, and `end` closes it, first in the parsing process
and then in the credential process (S7 7.7.1 item 3), each answering once its exchanges
have drained, and gives the exchanges both settled in it. Calls are blocking and
serialised; the attempt makes them from a thread.

**Records.** Each of the two processes sends its records on a channel of its own, read
by a thread here: every `record` goes to `sink`, which returns once the record is
journaled (the attempt's, `awere.network.attempt`), and only then does `recorded`
answer, so that the process sends nothing upstream before its intent and releases
nothing before its settlement (S7 7.7.1 items 1 and 2). Without a sink a record is
answered at once. A sink that raises, a malformed record or a record channel that
fails loses the mediator.

**A lost mediator.** Any process that ends while the mediator runs, a channel that fails
or an answer that does not come within `answer_seconds` loses the whole mediator: the
other processes are killed, and every call from then on raises `MediatorLost`, which the
attempt turns into the hold `mediator_lost` (S10 10.3). The framework's end closes the
control channels, and the processes end with them.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import IO, cast

from awere.base.canonical import parse_json_bytes
from awere.base.launch import child
from awere.network import dns
from awere.network.channel import Channel
from awere.network.confine import Role
from awere.network.table import MODEL_SECONDS, RouteTable
from awere.network.upstream import tls_context, trust_snapshot
from awere.network.wire import (
    CONTROL,
    NO_ROUTE,
    POOLS,
    RECORDS,
    Kind,
    Malformed,
    Message,
    Settled,
)
from awere.network.wire import answer as wire_answer

START_SECONDS = 30.0
ANSWER_SECONDS = 330.0
"""An answer's bound: longer than an exchange's default bound."""
EXCHANGE_SECONDS = 300
"""The bound of an exchange whose route states no `timeout`, as the processes hold it."""
type Sink = Callable[[Role, Message], Message | None]
"""What journals one record of a process; it returns once the record is journaled,
with the `answer` to a `lookup` (None answers `live`)."""
_MODULES = {
    Role.BROKER: "awere.network.broker",
    Role.CREDENTIAL: "awere.network.credential",
    Role.PARSING: "awere.network.parsing",
}


def machine_resolvers(path: str = "/etc/resolv.conf") -> list[tuple[str, int]]:
    """The machine's resolvers, read by `awere` before the mediator starts."""
    try:
        with open(path, encoding="utf-8", errors="replace") as source:
            return [(address, 53) for address in dns.resolvers(source.read())]
    except OSError:
        return []


class MediatorLost(Exception):
    """A mediator process ended, or a channel failed (`mediator_lost`)."""


def check_listener(sock: socket.socket, port: int | None) -> str | None:
    """Why a handed socket is not a sandbox's listener on `port` of `127.0.0.1` (any
    port when `port` is None), or None (S9 9.6.4 item 3)."""
    try:
        if sock.family != socket.AF_INET or sock.type != socket.SOCK_STREAM:
            return "it is not a TCP socket of IPv4"
        if not sock.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN):
            return "it is not listening"
        address, bound = sock.getsockname()
    except OSError as error:
        return f"it cannot be read: {error}"
    if address != "127.0.0.1" or (port is not None and bound != port):
        return f"it is bound to {address}:{bound}"
    return None


def used_of(
    payloads: Iterable[Mapping[str, object]],
) -> list[tuple[str, str, int, int]]:
    """The use of each route by each source in `run.network` records (S9 9.6.2).
    Each admitted live exchange that settles counts a
    request and its request and response bytes; a replayed or recorded exchange does
    not count. As (source, route key, requests, bytes), sorted."""
    found: dict[tuple[str, str], list[int]] = {}
    for payload in payloads:
        route = payload.get("route")
        if (
            payload.get("phase") != "settled"
            or payload.get("source_mode") != "live"
            or payload.get("outcome") == "denied"
            or not isinstance(route, str)
        ):
            continue
        sizes = payload.get("bytes")
        size = 0
        if isinstance(sizes, Mapping):
            size = sum(
                int(cast(int, sizes.get(k) or 0)) for k in ("request", "response")
            )
        counted = found.setdefault((str(payload.get("source")), route), [0, 0])
        counted[0] += 1
        counted[1] += size
    return [
        (source, route, n, size) for (source, route), (n, size) in sorted(found.items())
    ]


class Mediator:
    def __init__(
        self,
        table: RouteTable,
        credentials: Mapping[str, str] | None = None,
        *,
        python: str = sys.executable,
        answer_seconds: float = ANSWER_SECONDS,
        programs: Mapping[Role, Sequence[str]] | None = None,
        resolvers: Sequence[tuple[str, int]] | None = None,
        trust: str | None = None,
        verify: tuple[str | None, str | None] | None = None,
        scratch: str | None = None,
        used: Sequence[tuple[str, str, int, int]] = (),
        budget: int | None = None,
        without_landlock: bool = False,
    ) -> None:
        self.table = table
        self.used = list(used)
        """The live use of each route by each source that earlier attempts of the run
        recorded, as (source, route key, requests, bytes): where `limits` count from
        (`used_of`)."""
        self.without_landlock = without_landlock
        self.budget = budget
        """The bytes one source's exchanges may hold in a process, `serve.MAX_BUFFERED`
        when None; only the framework's tests set it."""
        self.scratch_root = scratch
        """Where the parsing process's certificate scratch directory is made: under
        the attempt's directory, so that a killed framework leaves nothing elsewhere;
        the system's temporary directory when None."""
        self.resolvers = (
            list(resolvers) if resolvers is not None else machine_resolvers()
        )
        """The resolvers the broker asks, from the machine's `resolv.conf` by default."""
        self.trust = trust
        self.verify = verify
        """The invoker's bundle and hashed directory, resolved before taking the
        certificate snapshot for the processes with cleared environments (S9 9.6.8)."""
        self.ca = ""
        """The attempt's CA certificate (PEM), read from the parsing process after `start`;
        empty where no route terminates TLS or `cryptography` is missing."""
        self.upstream_trust: str | None = None
        """Digest of the certificate snapshot both upstream processes load."""
        self._scratch: str | None = None
        """Certificates (PEM) that upstream TLS trusts besides the machine's store; only
        the framework's tests set them."""
        self.credentials = dict(credentials or {})
        self.python = python
        self.answer_seconds = answer_seconds
        self.programs = {
            role: child.command(python, module) for role, module in _MODULES.items()
        }
        """The command of each process, before its descriptors."""
        self.programs.update(
            {role: list(argv) for role, argv in (programs or {}).items()}
        )
        self._stand_ins = frozenset(programs or ())
        self.logs: dict[Role, IO[bytes]] = {}
        """Private reports from probe stand-ins, never part of a loss reason."""
        self.processes: dict[Role, subprocess.Popen[bytes]] = {}
        self.control: dict[Role, Channel] = {}
        self.lost: str | None = None
        self.sink: Sink | None = None
        """Journals each record; set by the attempt before `start`."""
        self.records: dict[Role, Channel] = {}
        self.pools: Channel | None = None
        """The framework's channel to the broker, for the pools of network packages."""
        self._settled: dict[str, list[Settled]] = {}
        self._closing = False
        self._lock = threading.Lock()
        self._calls = threading.Lock()
        timeouts = [route.timeout_seconds(EXCHANGE_SECONDS) for route in table.routes]
        models = any(
            route.computed is not None and route.computed.kind == "model"
            for route in table.routes
        )
        self.drain_seconds = min(
            threading.TIMEOUT_MAX - 1,
            max(timeouts, default=0.0) + 30.0 + (MODEL_SECONDS if models else 0.0),
        )
        """How long `end` waits for a process to drain its exchanges: a latency model
        asked at settlement must finish within the drain."""

    # Start -------------------------------------------------------------------------

    def start(self) -> None:
        """Start the processes and wait until each is confined.

        Raises:
            MediatorLost: a process could not start or be confined.
        """
        roots = ""
        if self.table.terminates():
            self.upstream_trust, roots = trust_snapshot(
                tls_context(self.trust, self.verify)
            )
            if self.scratch_root is not None:
                os.makedirs(self.scratch_root, mode=0o700, exist_ok=True)
            self._scratch = tempfile.mkdtemp(prefix="tls-", dir=self.scratch_root)
        document = json.dumps(
            {
                "table": self.table.document(),
                "resolvers": self.resolvers,
                "roots": roots,
                "scratch": self._scratch,
                "used": [list(item) for item in self.used],
                "budget": self.budget,
                "without_landlock": self.without_landlock,
            }
        ).encode()
        credentialed = self.table.credentialed
        to_parsing, at_broker_p = socket.socketpair()
        to_credential = at_broker_c = None
        if credentialed:
            to_credential, at_broker_c = socket.socketpair()
        status_read, status_write = os.pipe()
        pools = at_broker_pools = None
        if self.table.packages:
            pools, at_broker_pools = socket.socketpair()
            self.pools = Channel(pools, POOLS, descriptors=True)
        try:
            self._spawn(
                Role.BROKER,
                document,
                [
                    status_write,
                    at_broker_p.fileno(),
                    _number(at_broker_c),
                    _number(at_broker_pools),
                ],
            )
            os.close(status_write)
            status_write = -1
            structured_p = structured_c = None
            if credentialed:
                structured_p, structured_c = socket.socketpair()
                keys_read, keys_write = os.pipe()
                control, inside = socket.socketpair()
                records, recording = socket.socketpair()
                assert to_credential is not None
                self._spawn(
                    Role.CREDENTIAL,
                    document,
                    [
                        keys_read,
                        inside.fileno(),
                        recording.fileno(),
                        structured_c.fileno(),
                        to_credential.fileno(),
                    ],
                )
                os.close(keys_read)
                with os.fdopen(keys_write, "wb") as keys:
                    keys.write(json.dumps(self.credentials).encode())
                inside.close()
                recording.close()
                self.control[Role.CREDENTIAL] = Channel(control, CONTROL)
                self.records[Role.CREDENTIAL] = Channel(records, RECORDS)
            control, inside = socket.socketpair()
            records, recording = socket.socketpair()
            self._spawn(
                Role.PARSING,
                document,
                [
                    inside.fileno(),
                    recording.fileno(),
                    to_parsing.fileno(),
                    _number(structured_p),
                ],
            )
            inside.close()
            recording.close()
            self.control[Role.PARSING] = Channel(control, CONTROL)
            self.records[Role.PARSING] = Channel(records, RECORDS)
            for item in (structured_p, structured_c):
                if item is not None:
                    item.close()
        finally:
            for item in (
                to_parsing,
                at_broker_p,
                to_credential,
                at_broker_c,
                at_broker_pools,
            ):
                if item is not None:
                    item.close()
            if status_write >= 0:
                os.close(status_write)
        for role in self.processes:
            threading.Thread(target=self._watch, args=(role,), daemon=True).start()
        for role in self.records:
            threading.Thread(
                target=self._read_records, args=(role,), daemon=True
            ).start()
        try:
            ready = _read_status(status_read)
        finally:
            os.close(status_read)
        if not ready:
            self._lose("the broker did not start")
            raise MediatorLost(self._reason())
        for role, channel in self.control.items():
            self._answer(role, channel, Kind.READY, START_SECONDS)
        if self._scratch is not None:
            self.ca = self._ask(
                Role.PARSING, Message.of(Kind.TRUST), Kind.TRUSTED
            ).text("pem")

    def _spawn(self, role: Role, document: bytes, numbers: list[int]) -> None:
        log = None
        if role in self._stand_ins:
            log = self.logs[role] = tempfile.TemporaryFile()
        # Fill before exec: a child that never reads must not block the handover
        # of a trust snapshot larger than a pipe. Each child has its own offset.
        with tempfile.TemporaryFile() as configuration:
            configuration.write(document)
            configuration.seek(0)
            read = configuration.fileno()
            passed = [read, *(n for n in numbers if n >= 0)]
            self.processes[role] = subprocess.Popen(
                [*self.programs[role], str(read), *map(str, numbers)],
                env={},
                cwd="/",
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL if log is None else log,
                pass_fds=passed,
                close_fds=True,
            )

    def _watch(self, role: Role) -> None:
        status = self.processes[role].wait()
        if not self._closing:
            self._lose(f"the {role.value} process ended with status {status}")

    def _lose(self, reason: str) -> None:
        with self._lock:
            if self.lost is None:
                self.lost = reason
            for process in self.processes.values():
                if process.poll() is None:
                    process.kill()
        for channel in (*self.control.values(), *self.records.values()):
            try:
                channel.sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def _reason(self) -> str:
        return self.lost or "the mediator is lost"

    # Records -----------------------------------------------------------------------

    def _read_records(self, role: Role) -> None:
        channel = self.records[role]
        while True:
            try:
                received = channel.receive()
            except (OSError, Malformed) as error:
                if not self._closing:
                    self._lose(
                        f"the {role.value} process's records failed: {type(error).__name__}"
                    )
                return
            if received is None:
                if not self._closing:
                    self._lose(f"the {role.value} process's records ended")
                return
            message = received[0]
            if message.kind is not Kind.RECORD or self.lost is not None:
                if message.kind is not Kind.RECORD:
                    self._lose(f"the {role.value} process sent {message.kind.name}")
                return
            answer: Message | None = None
            try:
                if self.sink is not None:
                    answer = self.sink(role, message)
                if answer is None and message.text("phase") == "lookup":
                    answer = wire_answer(message.integer("network"), "live")
            except Exception as error:  # the record cannot be journaled
                self._lose(
                    f"a record of the {role.value} process could not be journaled: {type(error).__name__}"
                )
                return
            self._note(message)
            try:
                channel.send(
                    answer
                    or Message.of(
                        Kind.RECORDED,
                        network=message.integer("network"),
                        phase=message.text("phase"),
                    )
                )
            except OSError:
                return

    def _note(self, message: Message) -> None:
        """Keep a settlement on a route for the `end` of its execution."""
        execution = message.text("execution")
        route = message.integer("route")
        if message.text("phase") != "settled" or not execution or route == NO_ROUTE:
            return
        item = Settled(
            message.integer("network"),
            route - 1,
            message.integer("start"),
            max(message.integer("start"), message.integer("end")),
            message.text("outcome"),
        )
        with self._lock:
            self._settled.setdefault(execution, []).append(item)

    # Control -----------------------------------------------------------------------

    def _answer(
        self, role: Role, channel: Channel, kind: Kind, seconds: float
    ) -> Message:
        channel.sock.settimeout(seconds)
        try:
            received = channel.receive()
        except (OSError, Malformed) as error:
            self._lose(
                f"the {role.value} process did not answer: {type(error).__name__}"
            )
            raise MediatorLost(self._reason()) from None
        if received is None or received[0].kind is not kind:
            self._lose(f"the {role.value} process gave no {kind.name}")
            raise MediatorLost(self._reason())
        return received[0]

    def _ask(
        self,
        role: Role,
        message: Message,
        kind: Kind,
        descriptor: int | None = None,
        seconds: float | None = None,
    ) -> Message:
        if self.lost is not None:
            raise MediatorLost(self.lost)
        channel = self.control[role]
        try:
            channel.send(message, descriptor)
        except OSError as error:
            self._lose(f"the {role.value} process cannot be reached: {error}")
            raise MediatorLost(self._reason()) from None
        return self._answer(role, channel, kind, seconds or self.answer_seconds)

    def listen(self, source: str, listeners: Mapping[int, socket.socket]) -> None:
        """Hand the listeners of `source` to the parsing process, each by the port it
        has in the sandbox. The framework's copies are closed.

        Raises:
            ValueError: a listener is not what `check_listener` takes.
            MediatorLost: the mediator is lost.
        """
        with self._calls:
            for port, sock in sorted(listeners.items()):
                problem = check_listener(sock, None)
                if problem is not None:
                    raise ValueError(f"the listener of {source} on {port}: {problem}")
            for port, sock in sorted(listeners.items()):
                self._ask(
                    Role.PARSING,
                    Message.of(Kind.LISTEN, source=source, port=port),
                    Kind.READY,
                    sock.fileno(),
                )
                sock.close()

    def pool(self, package: str, sockets: Sequence[socket.socket]) -> None:
        """Hand the sockets of a package's pool to the broker (Architecture §7, Package launch and capture). The
        framework's copies are closed.

        Raises:
            MediatorLost: the mediator is lost.
        """
        with self._calls:
            if self.lost is not None or self.pools is None:
                raise MediatorLost(self._reason())
            try:
                for sock in sockets:
                    self.pools.send(
                        Message.of(Kind.POOL, package=package), sock.fileno()
                    )
            except OSError as error:
                self._lose(f"the broker cannot be reached: {error}")
                raise MediatorLost(self._reason()) from None
            finally:
                for sock in sockets:
                    sock.close()

    def open_package(self, source: str, lookup: bool = False) -> None:
        """Open a package's own requests in the parsing process: they belong to no
        execution, so the execution `""` is never ended."""
        message = Message.of(
            Kind.BEGIN, source=source, execution="", lookup=int(lookup)
        )
        with self._calls:
            self._ask(Role.PARSING, message, Kind.BEGUN)

    def package(
        self,
        package: str,
        state: str,
        *,
        port: int = 0,
        path: str = "",
        seconds: float = 0.0,
    ) -> str:
        """`wait`: poll the package's readiness, `ready` or `not_ready` (or `lost`);
        `lost`: fail its routes from now on."""
        message = Message.of(
            Kind.PACKAGE,
            package=package,
            state=state,
            port=port,
            path=path,
            timeout=int(seconds * 1000),
        )
        with self._calls:
            answer = self._ask(
                Role.PARSING,
                message,
                Kind.PACKAGE_STATE,
                seconds=seconds + START_SECONDS,
            )
        return answer.text("state")

    def package_requests(self) -> dict[str, dict[str, list[dict[str, object]]]]:
        """The package requests that may repeat at startup (S9 9.6.9 items 5–6), by
        package: `open` and `unconsumed`."""
        with self._calls:
            answer = self._ask(Role.PARSING, Message.of(Kind.REQUESTS), Kind.HELD)
        try:
            found = parse_json_bytes(answer.data("entries"))
        except ValueError:
            self._lose("the parsing process gave unreadable package requests")
            raise MediatorLost(self._reason()) from None
        if not isinstance(found, dict):
            self._lose("the parsing process gave unreadable package requests")
            raise MediatorLost(self._reason())
        return found

    def begin(self, source: str, execution: str, lookup: bool = False) -> None:
        """Open `execution` of `source` in both processes, before its `advance`. With
        `lookup` the parsing process asks the framework for each request's answer
        source (S9 9.6.8 step 7): a replay list or a recorded route may answer it."""
        message = Message.of(
            Kind.BEGIN, source=source, execution=execution, lookup=int(lookup)
        )
        with self._calls:
            for role in (Role.PARSING, Role.CREDENTIAL):
                if role in self.control:
                    self._ask(role, message, Kind.BEGUN)

    def end(self, execution: str, cause: str) -> tuple[Settled, ...]:
        """The fence (S7 7.7.1 item 3): close `execution` in the parsing process, then in
        the credential process, each once its exchanges have drained; the exchanges on
        a route that both settled in it, whose records the sink has journaled."""
        with self._calls:
            deadline = time.monotonic_ns() + int(self.drain_seconds * 10**9)
            message = Message.of(
                Kind.END, execution=execution, cause=cause, deadline=deadline
            )
            for role in (Role.PARSING, Role.CREDENTIAL):
                if role not in self.control:
                    continue
                remaining = (deadline - time.monotonic_ns()) / 10**9
                if remaining <= 0:
                    self._lose("the execution drain timed out")
                    raise MediatorLost(self._reason())
                reply = self._ask(role, message, Kind.ENDED, seconds=remaining)
                if (
                    reply.text("execution") != execution
                    or time.monotonic_ns() > deadline
                ):
                    self._lose("the execution drain did not complete in time")
                    raise MediatorLost(self._reason())
        with self._lock:
            settled = self._settled.pop(execution, [])
        return tuple(sorted(settled, key=lambda item: item.network))

    def shutdown(self) -> None:
        """End every process: `shutdown` on the control channels, then the broker,
        which ends with its channels; whatever remains is killed."""
        self._closing = True
        for channel in self.records.values():
            channel.close()
        if self.pools is not None:
            self.pools.close()
        for role, channel in list(self.control.items()):
            if self.lost is None:
                try:
                    channel.send(Message.of(Kind.SHUTDOWN))
                    channel.sock.settimeout(5.0)
                    channel.receive()
                except (OSError, Malformed):
                    pass
            channel.close()
        for process in self.processes.values():
            try:
                process.wait(5.0)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        for log in self.logs.values():
            log.close()
        if self._scratch is not None:
            shutil.rmtree(self._scratch, ignore_errors=True)

    @property
    def pids(self) -> dict[Role, int]:
        return {role: process.pid for role, process in self.processes.items()}


def _number(sock: socket.socket | None) -> int:
    return -1 if sock is None else sock.fileno()


def _read_status(descriptor: int) -> bool:
    data = b""
    while chunk := os.read(descriptor, 16):
        data += chunk
    return data == b"R"
