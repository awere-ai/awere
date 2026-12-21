"""The internal interface of a sandbox backend (Architecture §7, Sandbox backends and stage).

The launcher stays `local`: it wraps the host command in a `SandboxCommand`, and `start`,
`status`, `terminate` and `collect` keep their meaning.
"""

from __future__ import annotations

import os
import re
import resource
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from enum import Enum
from typing import Protocol

from awere.sandbox.profile import SandboxProfile


@dataclass(frozen=True)
class Availability:
    """What a backend is here, or why it is not (`reason`)."""

    reason: str | None = None
    version: str = ""
    kernel: str = ""
    lsm: tuple[str, ...] = ()

    @property
    def available(self) -> bool:
        return self.reason is None


@dataclass(frozen=True)
class Capabilities:
    gpu: bool = False
    filesystem_capture: bool = True
    startup_seconds: float = 0.0


class Slot(Enum):
    """A descriptor in a command, which only the launch that runs it can number."""

    SECCOMP = "seccomp"
    """Read: the bytes of `SandboxCommand.seccomp`."""
    INFORMATION = "information"
    """Written by the backend: `{"child-pid": N}` once the sandbox's first process exists."""
    RELEASE = "release"
    """Read by the backend: the sandbox waits for it before it runs the host, so that
    its limits can be set from outside."""


class CommandRefused(ValueError):
    """A command fails the backend contract in S9 9.4.4, or a backend cannot express a profile: a
    defect of the framework or a refusal of planning, never a silent change. `fix`, when
    given, is the fix of the refusal that planning makes of it."""

    def __init__(self, message: str, *, fix: str | None = None) -> None:
        super().__init__(message)
        self.fix = fix


@dataclass(frozen=True)
class SandboxCommand:
    """What to execute: `argv` with its slots, a clear environment and the descriptors
    that cross (`descriptors`), beside the backend's own (`Slot`), which it closes. A
    backend with no `Slot.RELEASE` is not held: its limits are set from inside (`held`),
    and it reports no first process."""

    argv: tuple[str | Slot, ...]
    seccomp: bytes
    descriptors: tuple[int, ...]
    rlimits: Mapping[str, int]
    environment: Mapping[str, str] = field(default_factory=dict)
    gpu_devices: tuple[str, ...] = ()
    devices: tuple[Mapping[str, str], ...] = ()
    """Public facts about the granted devices, in grant order (S9 9.16.2)."""

    @property
    def slots(self) -> tuple[Slot, ...]:
        return tuple(item for item in self.argv if isinstance(item, Slot))

    @property
    def held(self) -> bool:
        return Slot.RELEASE in self.argv

    def resolved(self, numbers: Mapping[Slot, int]) -> list[str]:
        return [
            str(numbers[item]) if isinstance(item, Slot) else item for item in self.argv
        ]


RLIMITS = {
    "nproc": resource.RLIMIT_NPROC,
    "nofile": resource.RLIMIT_NOFILE,
    "fsize": resource.RLIMIT_FSIZE,
    "core": resource.RLIMIT_CORE,
    "as": resource.RLIMIT_AS,
}
_CHILD_PID = re.compile(r'"child-pid"\s*:\s*(\d+)')


def first_process(descriptor: int) -> int | None:
    """The sandbox's first process, as this process sees it; None when the backend ended
    before it had one: its standard error tells why."""
    text = b""
    while chunk := os.read(descriptor, 4096):
        text += chunk
        if text.rstrip().endswith(b"}"):
            break
    found = _CHILD_PID.search(text.decode("ascii", "replace"))
    return None if found is None else int(found.group(1))


def check_profile(
    planned: SandboxProfile | None, actual: SandboxProfile
) -> SandboxProfile:
    """Reject drift from the profile that was admitted before host startup."""
    if planned is None:
        return actual
    if actual.digest() != planned.digest():
        raise CommandRefused("launch profile differs from the admitted profile")
    # Only paths on this machine and live descriptor numbers are launch-specific.
    return replace(
        planned,
        root=actual.root,
        own=actual.own,
        binds=actual.binds,
        descriptors=actual.descriptors,
        handover=actual.handover,
    )


def limit_process(pid: int, limits: Mapping[str, int]) -> None:
    """Set the limits of a held process, which the host inherits. A limit never rises
    above the hard limit that the process has."""
    for name, value in limits.items():
        kind = RLIMITS[name]
        _, hard = resource.prlimit(pid, kind)
        if hard != resource.RLIM_INFINITY and hard < value:
            raise OSError(f"hard RLIMIT_{name.upper()} {hard} below planned {value}")
        resource.prlimit(pid, kind, (value, value))


def filter_file(program: bytes) -> int:
    """A descriptor at the start of an unnamed file that holds `program`."""
    descriptor, path = tempfile.mkstemp(prefix="awere-seccomp-")
    os.unlink(path)
    os.write(descriptor, program)
    os.lseek(descriptor, 0, os.SEEK_SET)
    return descriptor


class HeldStart:
    """The descriptors of one start of a backend's command (S9 9.4.9), in the one
    order that both starts, a launch's and the probes', follow:

    1. the filter on a file, the information pipe and the release pipe are opened;
    2. the caller starts `argv` with `pass_fds`, then calls `spawned`, which lets go of
       this process's end of the information pipe, so that it ends with the backend;
    3. for a held command, `first` reads the sandbox's first process, `limit` sets its
       limits and `release` lets it run;
    4. leaving the context closes every descriptor, in the order they were opened.
    """

    def __init__(self, command: SandboxCommand) -> None:
        self.command = command
        self._filter = -1
        self._information_read = self._information_write = -1
        self._release_read = self._release_write = -1

    def __enter__(self) -> HeldStart:
        try:
            self._filter = filter_file(self.command.seccomp)
            self._information_read, self._information_write = os.pipe()
            self._release_read, self._release_write = os.pipe()
        except BaseException:
            self._close()
            raise
        return self

    def __exit__(self, *exception: object) -> None:
        self._close()

    def _numbers(self) -> dict[Slot, int]:
        return {
            Slot.SECCOMP: self._filter,
            Slot.INFORMATION: self._information_write,
            Slot.RELEASE: self._release_read,
        }

    @property
    def argv(self) -> list[str]:
        return self.command.resolved(self._numbers())

    @property
    def pass_fds(self) -> tuple[int, ...]:
        """The descriptors that cross: the command's own, then its slots."""
        numbers = self._numbers()
        return (
            *self.command.descriptors,
            *(numbers[slot] for slot in self.command.slots),
        )

    def spawned(self) -> None:
        os.close(self._information_write)
        self._information_write = -1

    def first(self) -> int | None:
        """The sandbox's first process (`first_process`); it waits for the backend."""
        return first_process(self._information_read)

    def limit(self, pid: int | None) -> None:
        if pid is not None:
            limit_process(pid, self.command.rlimits)

    def release(self) -> None:
        os.write(self._release_write, b"1")

    def _close(self) -> None:
        for item in (
            self._filter,
            self._information_read,
            self._information_write,
            self._release_read,
            self._release_write,
        ):
            if item >= 0:
                os.close(item)
        self._filter = self._information_read = self._information_write = -1
        self._release_read = self._release_write = -1


KERNEL_PLACES = ("/proc", "/sys", "/dev")
"""The host's views of its kernel: no bind has one as its source."""


def check_source(source: str, target: str) -> str:
    """The real place of a bind's source, whatever its spelling or a link makes of it.

    Raises:
        CommandRefused: it is the host's root, or lies in one of `KERNEL_PLACES`.
    """
    real = os.path.realpath(source)
    if real == "/":
        raise CommandRefused(f"the host's root is bound at {target}")
    for place in KERNEL_PLACES:
        if real == place or real.startswith(place + "/"):
            raise CommandRefused(f"{source} is the host's {place}, bound at {target}")
    return real


def below_own(real: str, own: str) -> bool:
    """Whether the real place `real` lies inside the directory `own`."""
    return real.startswith(os.path.realpath(own).rstrip("/") + "/")


def security_modules() -> tuple[str, ...]:
    try:
        with open("/sys/kernel/security/lsm", encoding="utf-8") as stream:
            return tuple(sorted(stream.read().strip().split(",")))
    except OSError:
        return ()


def _process_tree() -> dict[int, list[int]]:
    """The children of each process, found in `/proc`."""
    parents: dict[int, list[int]] = {}
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        try:
            with open(f"/proc/{name}/stat", "rb") as stream:
                text = stream.read().decode("ascii", "replace")
        except OSError:
            continue
        # `pid (comm) state ppid ...`: the name may hold spaces and parentheses.
        fields = text[text.rfind(")") + 2 :].split()
        if len(fields) > 1 and fields[1].isdigit():
            parents.setdefault(int(fields[1]), []).append(int(name))
    return parents


def children(pid: int) -> list[int]:
    return _process_tree().get(pid, [])


def descendants(pid: int) -> list[int]:
    """The processes below `pid`, children before their own children."""
    parents = _process_tree()
    found: list[int] = []
    queue = list(parents.get(pid, []))
    while queue:
        item = queue.pop(0)
        found.append(item)
        queue += parents.get(item, [])
    return found


class Backend(Protocol):
    name: str
    levels: frozenset[str]
    own_namespaces: frozenset[str]
    """The namespaces (as named in `/proc/self/ns`) that a sandbox of this backend shares
    with nothing: a probe holds that each differs from the framework's."""

    def availability(self) -> Availability:
        """Version, kernel, LSM, or why not: found by trying, never from a version."""
        ...

    def capabilities(self) -> Capabilities: ...

    def command(self, profile: SandboxProfile) -> SandboxCommand: ...

    def expected_mounts(
        self, command: SandboxCommand, profile: SandboxProfile
    ) -> Mapping[str, str]:
        """Every mount that the sandbox of `command` may have, a mount point (or a pattern
        with `*`, which also matches across `/`) and why it is there: the probe of the
        mount table refuses any other that a path reaches, and a mount that a later mount
        covers is not reached. What the command declares is there, and what the backend
        adds by itself is listed one by one, never as a whole directory."""
        ...
