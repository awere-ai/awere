"""What one sandbox is (S9 9.4.4 and 9.4.9): plain data, and the fixed layout.

A `SandboxProfile` says what an instance gets: nothing in it names a backend. Its digest,
with every host path masked, is `profile` in the attempt record and the key of the probe
cache, so that the instances of a group share one digest, on any machine.

`sandbox_profile` is the one place that makes a profile. The backend rule in S9 9.4.4 holds by
construction here: a run spec or a manifest supplies values (paths inside the sandbox,
environment variables, the read-only sources of data, a memory limit), and no member of
either selects a capability, a device, the host network or a further writable directory.
"""

from __future__ import annotations

import os
import stat
from collections.abc import Mapping
from dataclasses import dataclass, field

from awere.base.canonical import JsonValue
from awere.base.digest import canonical_digest, sha256_text
from awere.base.launch.containment import PROXY_PORT
from awere.base.trust import SYSTEM_BUNDLES
from awere.sandbox import seccomp

ROOT = "/awere"
CODE = "/awere/code"
WORK = "/awere/work"
RUN = "/awere/run"
STAGING = "/awere/run/staging"
BOOTSTRAP = "/awere/run/bootstrap.json"
TEMPORARY = "/awere/work/.tmp"
NET = "/awere/net"
CA_FILE = "/awere/net/ca.pem"
DEFAULT_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
"""The `PATH` of a sandbox whose image sets none."""

MASKED = "/masked"
"""What a planned profile has where a launch has a host path. A digest never sees it."""

RLIMIT_PROCESSES = 4096
"""Processes and threads of one sandbox: a stop for a runaway, not a budget."""
RLIMIT_FILES = 65536
RLIMIT_FILE_SIZE = 1 << 40
RLIMIT_CORE_SIZE = 1
"""One byte, not none: for a `core_pattern` that starts with `|` the kernel runs the helper
(as the host's root) whatever the limit, except at 1, which is its guard against a helper
that crashes. A limit of 0 would keep a core file out and let the helper run."""


@dataclass(frozen=True)
class Bind:
    """A host directory at a place in the sandbox."""

    source: str
    target: str
    writable: bool = False


@dataclass(frozen=True)
class SandboxProfile:
    """One sandbox (Architecture §7, Sandbox backends and stage). `command` is the host command as the sandbox sees it,
    with the bootstrap path as its last argument. `own` is the directory that holds this
    instance's writable directories: no writable bind lies outside it."""

    root: str
    binds: tuple[Bind, ...]
    command: tuple[str, ...]
    environment: Mapping[str, str]
    descriptors: tuple[int, ...]
    rlimits: Mapping[str, int]
    own: str
    working_directory: str = WORK
    seccomp: bytes = field(default_factory=seccomp.program)
    gpu: int = 0
    ports: tuple[int, ...] = ()
    """The loopback ports the stage binds and hands over (Architecture §7, Sandbox backends and stage): an instance with
    routes has the proxy's and one per base route."""
    handover: int = -1
    """The inherited Unix socket the stage hands the listeners over on; one of
    `descriptors`. Its number differs between launches, so the digest does not see it."""
    sockets: int = 0
    """The unconnected sockets the stage makes after the listeners and hands over on
    `handover`: a network package's pool (Architecture §7, Package launch and capture)."""
    image: str = ""
    """The image's digest, which stands for `root` in the digest of the profile."""

    def layout_binds(self) -> tuple[Bind, ...]:
        """The attempt and data binds, before the optional CA and bundle overlays."""
        for index, bind in enumerate(self.binds):
            if bind.target == CA_FILE:
                return self.binds[:index]
        return self.binds

    def masked(self) -> dict[str, JsonValue]:
        """The profile without what differs between two launches of it: host paths and
        the number of a descriptor."""
        return {
            "image": self.image,
            "binds": [
                {"target": bind.target, "writable": bind.writable}
                for bind in self.binds
            ],
            "command": list(self.command),
            "environment": dict(self.environment),
            "descriptors": len(self.descriptors),
            "rlimits": dict(self.rlimits),
            "working_directory": self.working_directory,
            "seccomp": sha256_text(self.seccomp),
            "gpu": self.gpu,
            "ports": list(self.ports),
            "sockets": self.sockets,
        }

    def digest(self) -> str:
        return canonical_digest(self.masked())


@dataclass(frozen=True)
class AttemptDirectories:
    """The host directories of one host's attempt (S9 9.4.9). `base` holds the
    writable ones, and nothing else that a sandbox reaches."""

    base: str
    code: str
    work: str
    run: str
    staging: str

    @classmethod
    def masked(cls) -> AttemptDirectories:
        return cls(MASKED, MASKED, MASKED + "/w", MASKED, MASKED + "/s")


@dataclass(frozen=True)
class ReadOnlyData:
    """A read-only mount: package data with `mode: ro`, or an experimenter's mount."""

    source: str
    mount: str


@dataclass(frozen=True)
class WritableData:
    """An absolute `rw` data mount: `name`, below the attempt's own directory, holds
    this instance's fresh copy."""

    name: str
    mount: str


def in_sandbox(mount: str) -> str:
    """Where a data mount is: a relative one lies below the working directory."""
    return mount if mount.startswith("/") else f"{WORK}/{mount}"


def rlimits(memory_mib: int | None) -> dict[str, int]:
    """The sandbox's resource limits. `core` is 1 and not 0: see `RLIMIT_CORE_SIZE`. Soft and hard
    are equal, so a component cannot raise it."""
    result = {
        "nproc": RLIMIT_PROCESSES,
        "nofile": RLIMIT_FILES,
        "fsize": RLIMIT_FILE_SIZE,
        "core": RLIMIT_CORE_SIZE,
    }
    if memory_mib is not None:
        result["as"] = memory_mib << 20
    return result


def environment_of(
    image: Mapping[str, str], launch: Mapping[str, str]
) -> dict[str, str]:
    """The environment of a host: the image's, the fixed locations, then the locked
    launch spec's (S9 9.4.9)."""
    return {
        "PATH": DEFAULT_PATH,
        **image,
        "HOME": WORK,
        "TMPDIR": TEMPORARY,
        "LC_ALL": "C.UTF-8",
        **launch,
    }


def component_environment(
    image: Mapping[str, str],
    variables: Mapping[str, str],
    ports: tuple[int, ...],
    trust: str,
) -> dict[str, str]:
    """The same proxy, CA and component variables at planning and startup."""
    return environment_of(
        image,
        {
            **(proxy_environment(PROXY_PORT) if ports else {}),
            **(trust_environment() if trust else {}),
            **variables,
        },
    )


def sandbox_profile(
    *,
    root: str,
    image: str,
    directories: AttemptDirectories,
    command: tuple[str, ...],
    environment: Mapping[str, str],
    descriptors: tuple[int, ...],
    memory_mib: int | None,
    gpu: int = 0,
    read_only: tuple[ReadOnlyData, ...] = (),
    writable: tuple[WritableData, ...] = (),
    ports: tuple[int, ...] = (),
    handover: int = -1,
    trust: str = "",
    sockets: int = 0,
    bootstrap: bool = True,
) -> SandboxProfile:
    """The profile of one host. Its binds are always these four, then the data. With
    `ports`, the stage hands their listeners over on `handover`, which crosses too. With
    `trust`, the host file of the attempt's CA certificate is bound at `CA_FILE` and over
    each system bundle that the image has as a regular file (S9 9.6.4)."""
    if bool(ports or sockets) != (handover >= 0):
        raise ValueError("listeners need the socket they are handed over on")
    binds = [
        Bind(directories.code, CODE),
        Bind(directories.work, WORK, writable=True),
        Bind(directories.run, RUN),
        Bind(directories.staging, STAGING, writable=True),
    ]
    data = [
        Bind(f"{directories.base}/{item.name}", in_sandbox(item.mount), writable=True)
        for item in writable
    ] + [Bind(item.source, in_sandbox(item.mount)) for item in read_only]
    binds += sorted(data, key=lambda bind: bind.target)
    if trust:
        binds.append(Bind(trust, CA_FILE))
        binds += [Bind(trust, path) for path in system_bundles(root)]
    return SandboxProfile(
        root=root,
        binds=tuple(binds),
        command=(*command, BOOTSTRAP) if bootstrap else command,
        environment=dict(sorted(environment.items())),
        descriptors=(*descriptors, handover) if handover >= 0 else descriptors,
        rlimits=rlimits(memory_mib),
        own=directories.base,
        gpu=gpu,
        ports=ports,
        handover=handover,
        sockets=sockets,
        image=image,
    )


def package_profile(
    *,
    root: str,
    image: str,
    image_environment: Mapping[str, str],
    start: tuple[str, ...],
    sockets: int,
    directories: AttemptDirectories,
    handover: int,
    ports: tuple[int, ...] = (),
    proxy_port: int = 0,
    trust: str = "",
) -> SandboxProfile:
    """The profile of a network package (S9 9.6.9): `start` from the bundle, a pool of
    `sockets` and the listeners of `ports` handed over on `handover`, with the proxy's
    variables when it lists routes and the CA's when it trusts one. Its planning masks
    the directories; its launch has them."""
    program, *arguments = start
    return sandbox_profile(
        root=root,
        image=image,
        directories=directories,
        command=(f"{CODE}/{program}", *arguments),
        environment=environment_of(
            image_environment,
            {
                **(proxy_environment(proxy_port) if ports else {}),
                **(trust_environment() if trust else {}),
            },
        ),
        descriptors=(),
        memory_mib=None,
        ports=ports,
        handover=handover,
        trust=trust,
        sockets=sockets,
        bootstrap=False,
    )


def image_file(root: str, target: str) -> bool:
    """Whether the absolute place `target` is a regular file of the image at `root`, with
    only directories on the way: a bind over it needs no place made (the system
    certificate bundles of S9 9.6.4). No link is followed: an image is hostile input,
    and its links mean nothing on the host."""
    path = root
    parts = target.strip("/").split("/")
    for index, part in enumerate(parts):
        path = f"{path}/{part}"
        try:
            info = os.lstat(path)
        except FileNotFoundError:
            return False
        last = index == len(parts) - 1
        if not (stat.S_ISREG(info.st_mode) if last else stat.S_ISDIR(info.st_mode)):
            return False
    return True


def system_bundles(root: str) -> list[str]:
    """The system certificate bundles that the image at `root` holds as regular files,
    with only directories on the way. A link is left alone: it leads to a bundle that is
    bound, or to none."""
    return [path for path in SYSTEM_BUNDLES if image_file(root, path)]


def listen_arguments(profile: SandboxProfile) -> list[str]:
    """The stage's `listen CONTROL PORTS[+COUNT]` for a profile with listeners or a
    pool of sockets, else nothing."""
    if not profile.ports and not profile.sockets:
        return []
    pool = f"+{profile.sockets}" if profile.sockets else ""
    return ["listen", str(profile.handover), ",".join(map(str, profile.ports)) + pool]


PROXY_VARIABLES = ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy")
NO_PROXY_VARIABLES = ("NO_PROXY", "no_proxy")


def proxy_environment(port: int) -> dict[str, str]:
    """The variables of a sandbox with routes (S9 9.6.4): the proxy on loopback. The
    variables that name the CA are `trust_environment`'s."""
    return {
        **{name: f"http://127.0.0.1:{port}" for name in PROXY_VARIABLES},
        **{name: "127.0.0.1,localhost" for name in NO_PROXY_VARIABLES},
    }


CA_VARIABLES = (
    "SSL_CERT_FILE",
    "CURL_CA_BUNDLE",
    "REQUESTS_CA_BUNDLE",
    "NODE_EXTRA_CA_CERTS",
    "PIP_CERT",
    "GIT_SSL_CAINFO",
    "AWS_CA_BUNDLE",
)


def trust_environment(path: str = CA_FILE) -> dict[str, str]:
    """The variables that name the attempt's CA certificate (S9 9.6.4)."""
    return {name: path for name in CA_VARIABLES}
