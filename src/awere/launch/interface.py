"""The launcher interface (Architecture §7, Local host launcher): framework-internal, not wire.

A launcher starts, observes and terminates hosts on one kind of target. It provides
`start(spec, bootstrap)`, which returns a handle; the handle gives `status`
(`queued`, `running` or `exited(status)`), `terminate` and `collect` (exit status and
the captured stdout and stderr). The code it starts is the bundle that the run
unpacked and verified against the package digest of the lock (item 3); a mismatch
there is a `launch_failure` and a validity failure, and no host is started.

The launch watchdog (5.2.3) starts when the handle reports `running`: the host must
complete the handshake within the `launch` limit of the lock. Time `queued` has its
own limit, unbounded by default.
"""

from __future__ import annotations

import asyncio
import socket
from collections.abc import Awaitable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from awere.base.protocol.errors import ConnectionFailed, ConnectionLost
from awere.base.protocol.redaction import Redactor
from awere.base.refusal import Refusal, RefusalClass
from awere.directories.tree import Place
from awere.sandbox.backend import Backend
from awere.sandbox.profile import ReadOnlyData, SandboxProfile, WritableData
from awere.values.common import CitedObjectReference
from awere.values.storage import ObjectStore


@dataclass(frozen=True)
class SandboxLaunch:
    """What a launch at L2 adds (S9 9.4.4 and 9.4.9): the planned backend and image, and
    the data that is bound. Relative `rw` data stays in `LaunchSpec.data`, copied into the
    working directory at every level."""

    backend: Backend
    root: str
    image: str
    image_environment: Mapping[str, str]
    read_only: tuple[ReadOnlyData, ...] = ()
    writable: tuple[tuple[WritableData, Path], ...] = ()
    """Each absolute `rw` mount, with the data part that this host gets a copy of."""
    profile: SandboxProfile | None = None


@dataclass(frozen=True)
class LaunchSpec:
    """What the lock says about one launch (S5 5.2.1 item 2), plus where its code is."""

    launcher: str
    package_digest: str
    bundle_path: Path | None
    """The code directory: the package's bundle, unpacked and verified for the run.
    The lock only holds the package digest."""
    host: tuple[str, ...]
    """The host command of the lock (S5 5.2.1): a program relative to the bundle root
    and its fixed arguments. There is no default host."""
    data: tuple[tuple[str, Path], ...] = ()
    """The data mounts of the instance: `(mount, unpacked part)`, each mount a path
    relative to the instance's working directory (S2 2.3); the launcher puts a fresh,
    writable copy of the part there before the host starts."""
    cpu: int = 1
    gpu: int = 0
    memory_mib: int | None = None
    environment: Mapping[str, str] = field(default_factory=dict)
    data_defaults: tuple[tuple[str, Path], ...] = ()
    """Unbound optional entries copied beside scratch at debug, by entry name."""
    placement: str | None = None
    launch_limit: float | None = None
    """Seconds from `running` to the end of the handshake; None is unbounded."""
    queue_limit: float | None = None
    sandbox: SandboxLaunch | None = None
    """None runs the host as a plain child process (`debug`)."""
    listeners: tuple[int, ...] = ()
    """The loopback ports of an instance with routes, the proxy's first (S9 9.6.4): at
    L2 the stage binds them inside the sandbox and hands them over; in `debug` the
    launcher binds an ephemeral port of the machine's loopback for each."""
    listener_excluded_ports: tuple[int, ...] = ()
    """At debug, never hand over an ephemeral listener on one of these pin ports."""
    trust: str = ""
    """The attempt's CA certificate (PEM) of an instance with routes that terminate TLS
    (S9 9.7.6), or empty: the launcher puts it at `/awere/net/ca.pem` (at `debug`, a file
    of the attempt), binds it over the image's system bundles and sets the CA variables."""
    trees: tuple[tuple[str, CitedObjectReference], ...] = ()
    """Each snapshot directory to restore, with its `awere.directory-tree`: written after
    the fresh working directory and data, and before the host starts."""
    objects: ObjectStore | None = None
    """Where the trees of `trees` and their files are."""
    placeholder_files: tuple[tuple[str, str], ...] = ()
    """Each placeholder that a need reads from a file (S9 9.8): its path below the
    working directory and the placeholder, written after `trees` and before the host
    starts. A placeholder in a variable is in `environment`."""


@dataclass(frozen=True)
class LaunchStatus:
    state: str
    """`queued`, `running` or `exited`."""
    exit_status: int | None = None
    """For `exited`: the return code, or the negative signal number."""


@dataclass(frozen=True)
class Collected:
    """What `collect` returns (5.2.1 item 5): private diagnostic logs, not evidence."""

    exit_status: int | None
    stdout: str
    stderr: str


class LaunchFailure(Exception):
    """A `launch_failure` (S5 5.12). `refusal.refusal_class` says whether it is a
    validity failure (a digest mismatch: never retried) or an engineering one."""

    def __init__(
        self, refusal: Refusal, *, retryable: bool | None = None, stderr: str = ""
    ) -> None:
        super().__init__(str(refusal))
        self.refusal = refusal
        self._retryable = retryable
        self.stderr = stderr

    @property
    def validity(self) -> bool:
        return self.refusal.refusal_class is RefusalClass.VALIDITY

    @property
    def retryable(self) -> bool:
        """Whether a retry can help: not after a validity failure, and not when the
        launcher says that the same launch would fail again."""
        if self._retryable is not None:
            return self._retryable
        return not self.validity


class LaunchHandle(Protocol):
    """One started host."""

    instance: str

    def status(self) -> LaunchStatus: ...

    async def wait_exit(self) -> int: ...

    async def terminate(self) -> None:
        """End the host and everything it started (the process group, the
        container, the job). Idempotent."""
        ...

    async def collect(self, redactor: Redactor | None = None) -> Collected:
        """The exit status and the captured logs, credentials redacted. The host must
        have exited. The attempt's scratch directory is wiped after this."""
        ...


class LocalLaunch(LaunchHandle, Protocol):
    """A handle that carries the framework's end of the connection."""

    connection: socket.socket
    scratch: Path

    @property
    def component_scratch(self) -> str:
        """The working directory as the component sees it."""
        ...

    def place(self, declared: str) -> Place:
        """Where a declared snapshot directory is on the host."""
        ...


def _host_exited(handle: LaunchHandle, status: int) -> LaunchFailure:
    return LaunchFailure(
        Refusal(
            "host_exited",
            f"host {handle.instance} exited with status {status} before the handshake",
            "the host program ended before it said hello",
            "see the captured standard error of the host for the cause",
            RefusalClass.ENGINEERING,
        )
    )


async def within_launch_limit[T](
    handle: LaunchHandle, work: Awaitable[T], limit: float | None
) -> T:
    """Run the handshake `work` under the launch watchdog (5.2.3).

    The watchdog starts now, when the handle is `running`. It fails with a
    `LaunchFailure` when the limit passes (the host is terminated) or when the host
    exits first. Other errors of `work` propagate.
    """
    task: asyncio.Future[T] | None = asyncio.ensure_future(work)
    exited = asyncio.ensure_future(handle.wait_exit())
    try:
        done, _ = await asyncio.wait(
            {task, exited}, timeout=limit, return_when=asyncio.FIRST_COMPLETED
        )
        if task is not None and task in done:
            try:
                return task.result()
            except (ConnectionFailed, ConnectionLost) as error:
                # The host closed the connection: it is ending, or ended, before hello.
                try:
                    status = await asyncio.wait_for(exited, limit)
                except TimeoutError:
                    status = None
                if status is not None:
                    raise _host_exited(handle, status) from error
                task = None  # fall through to the launch limit
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        if exited in done:
            raise _host_exited(handle, exited.result())
        await handle.terminate()
        raise LaunchFailure(
            Refusal(
                "launch_timeout",
                f"host {handle.instance} did not finish the handshake within {limit:g} s",
                "the launch limit of the lock passed after the host was running",
                "raise the `launch` watchdog of the instance, or find why the host is slow to start",
                RefusalClass.ENGINEERING,
            )
        )
    finally:
        exited.cancel()
        await asyncio.gather(exited, return_exceptions=True)
