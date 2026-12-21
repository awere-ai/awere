"""Running a network package (spec S9 9.6.9): its sandbox, its sockets, its stop and its
`keep` directories.

A package runs at L2 in a sandbox of its own, with its image, whatever the run's
isolation says. The stage binds its listeners when it lists routes (the proxy's port
and one per base route), then makes its pool, `concurrency` unconnected TCP sockets in
its network namespace, and hands both over before `start` runs from the bundle, in the
working directory `/awere/work`. No process of the framework stays inside.

At a cut every process in the package's PID namespace is stopped with `SIGSTOP`, found
again until no new one appears and each is seen stopped, and continued with `SIGCONT`
once every `keep` is copied. A restore writes the kept trees into the fresh working
directory before `start`.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import socket
import tempfile
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from awere.base.canonical import parse_json_bytes
from awere.base.filesystem import remove_tree
from awere.base.lock.netpackage import NetworkPackage, read_network_package
from awere.base.refusal import Refusal, RefusalClass, Refused
from awere.base.refusing import engineering
from awere.directories.capture import Budget, capture_tree
from awere.directories.restore import restore_tree
from awere.directories.tree import Place, Publisher, read_hierarchy
from awere.launch.interface import LaunchFailure
from awere.launch.process import (
    SANDBOX_START_SECONDS,
    discard,
    signal_group,
    start_sandboxed,
)
from awere.launch.unpack import unpack
from awere.network.mediator import Mediator, check_listener
from awere.network.table import PROXY_PORT, RouteTable
from awere.package.inspection import PackageError, package_digest
from awere.sandbox.backend import Backend, CommandRefused, check_profile
from awere.sandbox.planning import SandboxRequest, plan_package
from awere.sandbox.profile import AttemptDirectories, SandboxProfile, package_profile
from awere.values.common import CitedObjectReference
from awere.values.storage import ObjectStore

STOP_SECONDS = 5.0
"""How long a stop waits for each process to be seen stopped."""
KEEP_BYTES = 1 << 40
"""The bound of one package's `keep` together (no lock member bounds it)."""


@dataclass(frozen=True)
class PackageLaunch:
    """What starts one package: its key and manifest, its unpacked bundle, the backend
    and image root its plan chose, and the listeners and CA of a package with routes."""

    key: str
    manifest: NetworkPackage
    bundle: Path
    backend: Backend
    root: str
    image: str
    image_environment: Mapping[str, str] = field(default_factory=dict)
    listeners: tuple[int, ...] = ()
    trust: str = ""
    trees: Mapping[str, CitedObjectReference] = field(default_factory=dict)
    """The kept trees to write back before `start` (a restore)."""
    profile: SandboxProfile | None = None


def _failure(code: str, key: str, why: str, fix: str) -> LaunchFailure:
    return LaunchFailure(
        engineering(code, f"the network package {key}", why, fix),
        retryable=False,
    )


def namespace_processes(first: int) -> list[int]:
    """The processes in the PID namespace of `first`, as this process sees them."""
    try:
        wanted = os.readlink(f"/proc/{first}/ns/pid")
    except OSError:
        return []
    found = []
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        with contextlib.suppress(OSError):
            if os.readlink(f"/proc/{name}/ns/pid") == wanted:
                found.append(int(name))
    return sorted(found)


def _stopped(pid: int) -> bool:
    try:
        with open(f"/proc/{pid}/stat", "rb") as stream:
            text = stream.read().decode("ascii", "replace")
    except OSError:
        return True  # it is gone
    return text[text.rfind(")") + 2 :][:1] in ("T", "t", "Z", "X")


@dataclass
class RunningPackage:
    key: str
    manifest: NetworkPackage
    process: asyncio.subprocess.Process
    first: int | None
    attempt: Path
    work: Path
    listeners: dict[int, socket.socket]
    pool: list[socket.socket]
    stopped: list[int] = field(default_factory=list)

    @property
    def stderr(self) -> Path:
        return self.attempt / "stderr.log"

    def stop(self) -> None:
        """`SIGSTOP` to every process in the package's PID namespace, again to any
        that runs (a sibling may have continued it), until two listings in a row find
        the same processes, each stopped.

        Raises:
            Refused: some process still runs after `STOP_SECONDS`
                (`package_not_stopped`): a cut taken then could be torn.
        """
        if self.first is None:
            return
        seen: set[int] = set()
        listed: list[int] | None = None
        deadline = time.monotonic() + STOP_SECONDS
        while True:
            found = namespace_processes(self.first)
            running = [pid for pid in found if not _stopped(pid)]
            seen |= set(found)
            self.stopped = sorted(seen)
            if not running and found == listed:
                return
            if time.monotonic() > deadline:
                raise Refused(
                    Refusal(
                        "package_not_stopped",
                        f"package {self.key}",
                        f"process {running[0] if running else '?'} of the package "
                        f"still runs after {STOP_SECONDS:g}s of SIGSTOP",
                        "a package's processes must not continue one another",
                        RefusalClass.ENGINEERING,
                    )
                )
            for pid in running:
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.kill(pid, signal.SIGSTOP)
            listed = found
            if running:
                time.sleep(0.001)

    def resume(self) -> None:
        for pid in self.stopped:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.kill(pid, signal.SIGCONT)
        self.stopped = []

    def capture(self, objects: Publisher) -> dict[str, CitedObjectReference]:
        """The tree of each `keep` directory, walked from outside (S7 7.11.1)."""
        budget = Budget(KEEP_BYTES)
        return {
            path: capture_tree(
                Place(self.work, tuple(path.split("/"))),
                objects,
                sandboxed=True,
                budget=budget,
            )
            for path in self.manifest.keep
        }

    async def terminate(self) -> None:
        """End the package: its first process ends its PID namespace."""
        for item in (*self.listeners.values(), *self.pool):
            item.close()
        if self.process.returncode is None:
            if self.first is not None:
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.kill(self.first, signal.SIGCONT)
                    os.kill(self.first, signal.SIGKILL)
            signal_group(self.process.pid, signal.SIGKILL)
        await self.process.wait()

    def tail(self) -> str:
        try:
            return self.stderr.read_bytes()[-4096:].decode("utf-8", "replace").strip()
        except OSError:
            return ""

    async def wipe(self) -> None:
        await asyncio.to_thread(discard, self.attempt)


def _check_pool_socket(sock: socket.socket) -> str | None:
    """Why a handed socket is not an unconnected TCP socket of IPv4, or None."""
    try:
        if sock.family != socket.AF_INET or sock.type != socket.SOCK_STREAM:
            return "it is not a TCP socket of IPv4"
        if sock.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN):
            return "it is listening"
    except OSError as error:
        return f"it cannot be read: {error}"
    try:
        sock.getpeername()
    except OSError:
        return None
    return "it is connected"


async def _received(
    handover: socket.socket, launch: PackageLaunch
) -> tuple[dict[int, socket.socket], list[socket.socket]]:
    """The listeners, then the pool, that the stage hands over (Architecture §7, Package launch and capture)."""
    handover.settimeout(SANDBOX_START_SECONDS)
    listeners: dict[int, socket.socket] = {}
    pool: list[socket.socket] = []
    expected = [(b"L", port) for port in launch.listeners]
    expected += [(b"S", 0)] * launch.manifest.concurrency
    try:
        for tag, port in expected:
            data, numbers, _, _ = await asyncio.to_thread(
                socket.recv_fds, handover, 1, 1
            )
            if data != tag or len(numbers) != 1:
                for number in numbers:
                    os.close(number)
                raise OSError(f"the stage handed over no {tag!r} socket")
            sock = socket.socket(fileno=numbers[0])
            if tag == b"L":
                listeners[port] = sock
                problem = check_listener(sock, port)
            else:
                pool.append(sock)
                problem = _check_pool_socket(sock)
            if problem is not None:
                raise OSError(f"a handed socket: {problem}")
    except BaseException:
        for item in (*listeners.values(), *pool):
            item.close()
        raise
    return listeners, pool


async def start_package(
    launch: PackageLaunch, base: Path, objects: ObjectStore | None = None
) -> RunningPackage:
    """Start one package in its sandbox, its kept trees written back first.

    Raises:
        LaunchFailure: the sandbox, its sockets or a kept tree could not be made.
    """
    base.mkdir(parents=True, exist_ok=True)
    attempt = Path(tempfile.mkdtemp(prefix=f"package-{launch.key}-", dir=base))
    os.chmod(attempt, 0o700)
    work = attempt / "scratch"
    try:
        for directory in (work, work / ".tmp", attempt / "run" / "staging"):
            directory.mkdir(parents=True, mode=0o700)
        (attempt / "staging").mkdir(mode=0o700)
        if launch.trees:
            assert objects is not None
            for path, tree in sorted(launch.trees.items()):
                await asyncio.to_thread(
                    restore_tree,
                    Place(work, tuple(path.split("/"))),
                    read_hierarchy(objects, tree),
                    objects,
                    sandboxed=True,
                )
        trust = ""
        if launch.trust:
            (attempt / "net").mkdir(mode=0o700)
            trust = str(attempt / "net" / "ca.pem")
            Path(trust).write_text(launch.trust, encoding="ascii")
            os.chmod(trust, 0o644)
    except BaseException as error:
        discard(attempt)
        if isinstance(error, (OSError, ValueError)):
            raise _failure(
                "data_unavailable",
                launch.key,
                f"its directories could not be laid out: {error}",
                "check the space and permissions of the run directory",
            ) from None
        raise
    handover, inner = socket.socketpair()
    inner.set_inheritable(True)
    profile = package_profile(
        root=launch.root,
        image=launch.image,
        image_environment=launch.image_environment,
        start=launch.manifest.start,
        sockets=launch.manifest.concurrency,
        directories=AttemptDirectories(
            str(attempt),
            str(launch.bundle.resolve()),
            str(work),
            str(attempt / "run"),
            str(attempt / "staging"),
        ),
        handover=inner.fileno(),
        ports=launch.listeners,
        proxy_port=PROXY_PORT,
        trust=trust,
    )
    out = os.open(attempt / "stdout.log", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    err = os.open(attempt / "stderr.log", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        try:
            process, first = await start_sandboxed(
                launch.backend.command(check_profile(launch.profile, profile)),
                attempt,
                out,
                err,
            )
        except CommandRefused as error:
            raise _failure(
                "sandbox_not_started",
                launch.key,
                str(error),
                "see the reason; `--backend` names another backend",
            ) from None
        inner.close()
        try:
            listeners, pool = await _received(handover, launch)
        except (OSError, TimeoutError) as error:
            signal_group(process.pid, signal.SIGKILL)
            await process.wait()
            discard(attempt)
            raise _failure(
                "sandbox_not_started",
                launch.key,
                f"the stage did not hand its sockets over: {error}",
                "see the package's standard error; the stage names what failed",
            ) from None
    finally:
        os.close(out)
        os.close(err)
        handover.close()
        with contextlib.suppress(OSError):
            inner.close()
    return RunningPackage(
        launch.key, launch.manifest, process, first, attempt, work, listeners, pool
    )


@dataclass(frozen=True)
class Checked:
    """A network package's readiness, elapsed wall time and standard error tail."""

    digest: str
    manifest: NetworkPackage
    state: str
    seconds: float
    stderr: str = ""
    launch: PackageLaunch | None = None
    """How it was started, for the package probes (its bundle is gone)."""


async def check_package(
    root: Path, work: Path, request: SandboxRequest | None = None
) -> Checked:
    """Start the network package at `root` (its package form) in a sandbox, with a
    mediator of its own and no route, and wait for its readiness (S9 9.6.9 item 11).

    Raises:
        Refused: it is no network package, or its sandbox or image is refused.
        LaunchFailure: its sandbox could not start.
    """
    stopped = f"the check of the network package {root}"
    try:
        digest = package_digest(root)
        manifest = read_network_package(
            parse_json_bytes((root / "manifest.json").read_bytes())
        )
    except (PackageError, OSError, ValueError) as error:
        raise Refused(
            Refusal(
                "package_invalid",
                stopped,
                f"it is no network package: {error}",
                "name the package directory that `awere component pack` wrote",
                RefusalClass.ENGINEERING,
            )
        ) from None
    key = "package"
    plan = await asyncio.to_thread(
        plan_package, key, manifest, request or SandboxRequest(), work
    )
    assert plan.backend is not None
    work.mkdir(parents=True, exist_ok=True)
    bundle = Path(tempfile.mkdtemp(prefix="bundle-", dir=work)) / "code"
    await asyncio.to_thread(unpack, root, bundle, digest)
    mediator = Mediator(
        RouteTable((), packages={key: tuple(p.port for p in manifest.ports)}),
        scratch=str(work / "mediator"),
    )
    running: RunningPackage | None = None
    try:
        await asyncio.to_thread(mediator.start)
        launch = PackageLaunch(
            key,
            manifest,
            bundle,
            plan.backend,
            plan.root,
            plan.image,
            plan.image_environment,
            profile=plan.profile,
        )
        running = await start_package(launch, work)
        await asyncio.to_thread(mediator.pool, key, running.pool)
        running.pool = []
        begun = time.monotonic()
        state = await asyncio.to_thread(
            lambda: mediator.package(
                key,
                "wait",
                port=manifest.readiness.port,
                path=manifest.readiness.path,
                seconds=float(manifest.readiness.timeout),
            )
        )
        return Checked(
            digest, manifest, state, time.monotonic() - begun, running.tail(), launch
        )
    finally:
        if running is not None:
            await running.terminate()
            await running.wipe()
        await asyncio.to_thread(mediator.shutdown)
        await asyncio.to_thread(remove_tree, bundle.parent)
