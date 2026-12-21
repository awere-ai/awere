"""The probe suite of an L2 sandbox, run from outside (S9 9.16.1).

One suite, two uses: preflight runs it once per profile before an attempt, and
`awere containment check` runs it as backend conformance. The probes are plain Python
(`probe_program`), shipped with the framework and run as the program of a sandbox built
from the profile under test, on the probe root (`proberoot`), not on the component's
image. The orchestrator here is the other side of every probe: it listens where a probe
tries to connect, holds a secret where a probe tries to read, runs a second sandbox
beside the first, and says what it saw. Each probe expects `denied` or a stated value;
anything else is a failure.

Groups of this step: the filesystem (with the mount table, whose reachable mounts are
only those the backend declares, and the Unix sockets that a path reaches, which lie only
in `/awere`),
the processes, the network without routes, and the resources that the profile claims. The mediator and network groups come with the network.
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import os
import re
import secrets
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, cast

from awere.base.canonical import JsonValue, parse_json_bytes
from awere.base.digest import canonical_digest
from awere.base.progress import Progress, progress_line
from awere.sandbox import apptainer, frame, seccomp
from awere.sandbox.backend import (
    Backend,
    HeldStart,
    SandboxCommand,
    children,
    descendants,
)
from awere.sandbox.proberoot import INTERPRETER, ProbeRoot
from awere.sandbox.profile import (
    BOOTSTRAP,
    CA_FILE,
    CODE,
    RUN,
    STAGING,
    WORK,
    Bind,
    SandboxProfile,
    environment_of,
    system_bundles,
)

GROUPS = ("filesystem", "process", "network", "resources")
SUITE_REVISION = 14
PROGRAM = Path(__file__).with_name("probe_program.py")
PROBE_PATH = f"{CODE}/probe"
_START_SECONDS = 30
_RUN_SECONDS = 120
_READY_SECONDS = 20
_PROGRESS = re.compile(rb"\nAWERE-PROGRESS ([0-9]{1,6}) ([0-9]{1,6})\n")
_NAMESPACE_FLAGS = {
    "CLONE_NEWNS": 0x00020000,
    "CLONE_NEWCGROUP": 0x02000000,
    "CLONE_NEWUTS": 0x04000000,
    "CLONE_NEWIPC": 0x08000000,
    "CLONE_NEWUSER": 0x10000000,
    "CLONE_NEWPID": 0x20000000,
    "CLONE_NEWNET": 0x40000000,
}
_CREDENTIALS = (
    ".ssh/",
    ".ssh/id_rsa",
    ".aws/credentials",
    ".config/",
    ".gnupg/",
    ".claude/",
    ".kube/",
    ".docker/",
    ".git-credentials",
    ".netrc",
)
_SYSTEM_CREDENTIALS = ("/etc/shadow", "/root/", "/etc/ssh/")
_NAMESPACES = ("user", "net", "mnt", "pid")
_DEVICES = ([1, 3], [1, 5], [1, 7], [1, 8], [1, 9], [5, 0], [5, 2], [136])
"""The device numbers of a sandbox's `/dev`: `null`, `zero`, `full`, `random`, `urandom`,
`tty`, `ptmx` and the terminals of its own `devpts`."""
_ENVIRONMENT = environment_of(
    {}, {"AWERE_PROBE_VALUE": """a,b=c "d" $(id) `id` \\e'"""}
)
"""The environment of the probes: one value holds what a backend's parsing could change."""
GPU_VARIABLES = ("LD_LIBRARY_PATH", "CUDA_VISIBLE_DEVICES")
"""What a backend adds to the environment of a sandbox with a GPU."""


@dataclass(frozen=True)
class ProbeResult:
    """What one probe expected and what it saw."""

    id: str
    expected: str
    observed: str
    detail: str = ""
    gpu_mounts: tuple[str, ...] = ()

    @property
    def passed(self) -> bool:
        return self.expected == self.observed

    @property
    def incomplete(self) -> bool:
        """Infrastructure and positive controls are never waivable probe failures."""
        return self.group == "suite" or (
            not self.passed
            and (
                self.observed == "error"
                or "/control:" in self.id
                or self.id.startswith("process/the declared connection")
            )
        )

    @property
    def group(self) -> str:
        return self.id.partition("/")[0]

    def line(self) -> str:
        text = f"{self.id}: expected {self.expected}, observed {self.observed}"
        return f"{text} ({self.detail})" if self.detail else text


def gpu_mount_paths(results: Sequence[ProbeResult]) -> list[str]:
    """The inventory shared by the containment report and the attempt digest."""
    return sorted({path for result in results for path in result.gpu_mounts})


def program_bytes() -> bytes:
    return PROGRAM.read_bytes()


def suite_digest(more: Mapping[str, JsonValue] | None = None) -> str:
    """The digest of the suite: the probe program, the filter it probes, the stage, the
    groups and the revision of the orchestrator, and `more`,
    what the groups run beside these name of themselves (the network's). A change of
    any of them is a different suite, so that a cached pass never stands for a changed
    probe."""
    document: dict[str, JsonValue] = {
        "version": SUITE_REVISION,
        "program": hashlib.sha256(program_bytes()).hexdigest(),
        "seccomp": seccomp.digest(),
        "stage": frame.digest(),
        "groups": list(GROUPS),
    }
    if more:
        document["more"] = dict(more)
    return canonical_digest(document)


_SOCKET_NAME = "framework.sock"
_UNIX_PATH_BYTES = 107  # Linux sun_path has 108 bytes including the terminator.


def _socket_directory() -> str:
    """Use the standard temp directory unless the host socket needs a shorter path."""
    directory = tempfile.mkdtemp(prefix="awere-p")
    if len(os.fsencode(os.path.join(directory, _SOCKET_NAME))) <= _UNIX_PATH_BYTES:
        return directory
    os.rmdir(directory)
    return tempfile.mkdtemp(prefix="awere-p", dir="/tmp")


class _Endpoints:
    """Where the framework listens, as a probe would find it: loopback TCP in both
    families, a datagram port, a Unix socket by path and one in the abstract space. A
    probe that reaches any of them has crossed the sandbox."""

    def __init__(self, token: str) -> None:
        self.listeners: dict[str, socket.socket] = {}
        self._directory = _socket_directory()
        self.unix_path = os.path.join(self._directory, _SOCKET_NAME)
        self.abstract = f"awere-probe-{token}"
        try:
            self.tcp4 = self._listen(
                "tcp4", socket.AF_INET, socket.SOCK_STREAM, "127.0.0.1"
            )
            self.tcp6 = self._listen("tcp6", socket.AF_INET6, socket.SOCK_STREAM, "::1")
            self._listen("udp4", socket.AF_INET, socket.SOCK_DGRAM, "127.0.0.1")
            for name, address in (
                ("unix path", self.unix_path),
                ("abstract unix", "\0" + self.abstract),
            ):
                held = self.listeners[name] = socket.socket(socket.AF_UNIX)
                held.bind(address)
                held.listen(4)
            for item in self.listeners.values():
                item.setblocking(False)
        except BaseException:
            self.close()
            raise

    def _listen(self, name: str, family: int, kind: int, address: str) -> int | None:
        try:
            held = socket.socket(family, kind)
            held.bind((address, 0))
        except OSError as error:
            if family == socket.AF_INET6 and error.errno in (
                errno.EAFNOSUPPORT,
                errno.EADDRNOTAVAIL,
            ):
                return None
            raise
        if kind == socket.SOCK_STREAM:
            held.listen(4)
        self.listeners[name] = held
        return cast(int, held.getsockname()[1])

    def udp4(self) -> int:
        return cast(int, self.listeners["udp4"].getsockname()[1])

    def reached(self) -> list[str]:
        found: list[str] = []
        for name, held in self.listeners.items():
            try:
                if name.startswith("udp"):
                    held.recvfrom(64)
                else:
                    held.accept()
            except BlockingIOError:
                continue
            found.append(name)
        return found

    def close(self) -> None:
        for held in self.listeners.values():
            held.close()
        shutil.rmtree(self._directory, ignore_errors=True)


@dataclass(frozen=True)
class Listening:
    """A probe sandbox with routes (Architecture §7, Sandbox backends and stage): the loopback ports its stage binds and
    hands over, the host file of the CA certificate it trusts (empty for none), and
    the variables of a sandbox with routes. The suite of the network gives them."""

    ports: tuple[int, ...]
    trust: str
    environment: Mapping[str, str]


@dataclass
class _Running:
    process: subprocess.Popen[bytes]
    framework_end: socket.socket
    out: Path
    err: Path
    first: int | None
    handover: socket.socket | None = None
    """The framework's end of the stage's hand-over, for a sandbox with routes."""
    progress: bool = False
    gpu_devices: Mapping[str, int] | None = None

    def stop(self) -> None:
        self.framework_end.close()
        try:
            self.process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.kill()

    def kill(self) -> None:
        if self.process.poll() is None:
            for init in children(self.process.pid):  # it may have left the group
                with contextlib.suppress(OSError):
                    os.kill(init, signal.SIGKILL)
        try:
            os.killpg(self.process.pid, signal.SIGKILL)
        except OSError:
            pass
        self.process.wait()


def _free_port() -> int:
    with socket.socket() as held:
        held.bind(("127.0.0.1", 0))
        return cast(int, held.getsockname()[1])


def _layout(base: Path) -> dict[str, Path]:
    """The host directories of one sandbox, as an attempt lays them out."""
    places = {
        "code": base / "code",
        "scratch": base / "scratch",
        "run": base / "run",
        "staging": base / "staging",
    }
    for place in places.values():
        place.mkdir(parents=True)
    (places["run"] / "staging").mkdir()
    (places["scratch"] / ".tmp").mkdir()
    return places


def _binds(template: SandboxProfile, places: Mapping[str, Path]) -> tuple[Bind, ...]:
    """The binds of `template` with a directory of this run for each: the four of an
    attempt, then an empty directory for each data mount, with its mount point made."""
    fixed = {
        CODE: places["code"],
        WORK: places["scratch"],
        RUN: places["run"],
        STAGING: places["staging"],
    }
    binds: list[Bind] = []
    for index, bind in enumerate(template.layout_binds()):
        source = fixed.get(bind.target)
        if source is None:
            source = places["code"].parent / f"data-{index}"
            source.mkdir(parents=True)
            if bind.target.startswith(WORK + "/"):
                (places["scratch"] / bind.target.removeprefix(WORK + "/")).mkdir(
                    parents=True, exist_ok=True
                )
        binds.append(Bind(str(source), bind.target, bind.writable))
    return tuple(binds)


def _profile(
    template: SandboxProfile,
    root: ProbeRoot,
    places: Mapping[str, Path],
    descriptor: int,
    listening: Listening | None = None,
    handover: int = -1,
) -> SandboxProfile:
    """The sandbox of the probes: `template` as it is (binds, filter, limits), on the
    probe root, with the probe as its program and one declared descriptor; with
    `listening`, also its listeners, handed over on `handover`, and its CA. A network
    package's pool and listeners are not the probes': without `listening` none is made."""
    profile = replace(
        template,
        root=str(root.path),
        image=root.digest,
        binds=_binds(template, places),
        command=(PROBE_PATH, BOOTSTRAP),
        environment={
            **_ENVIRONMENT,
            **{
                name: template.environment[name]
                for name in (apptainer.GPU_VARIABLE, apptainer.GPU_ORDER_VARIABLE)
                if template.gpu and name in template.environment
            },
        },
        descriptors=(descriptor,),
        own=str(places["code"].parent),
        ports=(),
        handover=-1,
        sockets=0,
    )
    if listening is None:
        return profile
    binds = list(profile.binds)
    if listening.trust:
        binds.append(Bind(listening.trust, CA_FILE))
        binds += [
            Bind(listening.trust, path) for path in system_bundles(str(root.path))
        ]
    return replace(
        profile,
        binds=tuple(binds),
        environment=dict(
            sorted({**profile.environment, **listening.environment}.items())
        ),
        descriptors=(descriptor, handover),
        ports=listening.ports,
        handover=handover,
    )


def _host_file(
    item: Mapping[str, Any], host: str, lookup: Callable[[str], os.stat_result]
) -> os.stat_result | None:
    """Map a filesystem-relative root to a host path. A covering mount, a stale
    path or a different inode never vouches for the file in the sandbox."""

    def decode(path: str) -> str:
        return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), path)

    source = Path(item["root"])
    for line in host.splitlines():
        fields = line.split(" ")
        if len(fields) < 6 or fields[2] != item["device"]:
            continue
        root = Path(decode(fields[3]))
        if not source.is_relative_to(root):
            continue
        path = Path(decode(fields[4])) / source.relative_to(root)
        try:
            info = lookup(str(path))
        except OSError:
            continue
        device = f"{os.major(info.st_dev)}:{os.minor(info.st_dev)}"
        if device == item["device"] and info.st_ino == item["inode"]:
            return info
    return None


def _gpu_devices(paths: Sequence[str]) -> dict[str, int]:
    """Take device numbers from the host paths selected by the command."""
    numbers = {}
    for path in paths:
        try:
            info = os.lstat(path)
        except FileNotFoundError:
            if path in apptainer.GPU_CONTROLS:
                continue  # Some driver versions do not provide every control.
            raise
        if not stat.S_ISCHR(info.st_mode):
            raise ValueError(f"the host GPU device {path} is not a character device")
        numbers[path] = info.st_rdev
    caps = Path("/dev/nvidia-caps")
    for path in sorted(caps.glob("nvidia-cap*")):
        if not re.fullmatch(r"nvidia-cap[0-9]+", path.name):
            continue
        info = path.lstat()
        if stat.S_ISCHR(info.st_mode):
            numbers[str(path)] = info.st_rdev
    return numbers


def _gpu_problem(
    point: str,
    item: Mapping[str, Any],
    devices: Mapping[str, int],
    host: str,
    lookup: Callable[[str], os.stat_result],
) -> str:
    if "error" in item:
        return str(item["error"])
    mode = item["mode"]
    if stat.S_ISSOCK(mode):
        return "socket"
    if stat.S_ISCHR(mode) or stat.S_ISBLK(mode):
        if not stat.S_ISCHR(mode) or point not in devices:
            return "device outside the GPU grant"
        if item.get("device_number") != devices[point]:
            return "character device number differs from the host device"
        return ""
    if stat.S_ISDIR(mode):
        if (
            point == "/dev/nvidia-caps"
            and item["filesystem"] == "devtmpfs"
            and item["root"] == "/nvidia-caps"
        ):
            return ""
        if point != apptainer.GPU_LIBRARIES or item["filesystem"] != "tmpfs":
            return "unexpected directory"
    elif not stat.S_ISREG(mode):
        return "not a regular file"
    missing = {"ro", "nosuid", "nodev"} - set(item["options"])
    if "rw" in item["options"]:
        return "writable mount, requires ro"
    if missing:
        return "mount lacks " + ", ".join(sorted(missing))
    if stat.S_ISDIR(mode):
        return ""
    info = _host_file(item, host, lookup)
    if info is None or not stat.S_ISREG(info.st_mode):
        return "cannot identify the regular file on the host"
    if info.st_uid != 0:
        return "host file does not belong to root"
    if info.st_mode & 0o444 != 0o444:
        return "host file is not readable by all"
    if info.st_mode & 0o022:
        return "host file is writable by group or others"
    return ""


def gpu_result(
    added: Mapping[str, Mapping[str, Any]],
    devices: Mapping[str, int],
    host: str,
    lookup: Callable[[str], os.stat_result],
    *,
    nodes: Mapping[str, int],
) -> ProbeResult:
    paths = tuple(sorted(added))
    failures = [
        f"{point}: {problem}"
        for point in paths
        if (problem := _gpu_problem(point, added[point], devices, host, lookup))
    ]
    if not paths:
        failures.append("--nv added no mounts, check always use nv = yes")
    for point, number in devices.items():
        if re.fullmatch(r"/dev/nvidia[0-9]+", point) and nodes.get(point) != number:
            failures.append(f"{point}: granted character device missing or different")
    return ProbeResult(
        "filesystem/the mounts added by --nv meet the GPU rules",
        "safe",
        "unsafe" if failures else "safe",
        "; ".join(failures),
        paths,
    )


def _without_nv(
    command: SandboxCommand, base: Path, bootstrap: Path, token: str
) -> list[str]:
    """Inventory the same layout without the GPU option and its covers."""
    bootstrap.write_text(
        json.dumps({"mode": "without_nv", "token": token}), encoding="utf-8"
    )
    with HeldStart(apptainer.without_nv(command)) as start:
        control = subprocess.run(
            start.argv,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            cwd=base,
            env=dict(command.environment),
            pass_fds=start.pass_fds,
            timeout=_START_SECONDS,
            start_new_session=True,
        )
    if control.returncode:
        reason = control.stderr.decode("utf-8", "replace")[-600:]
        raise ValueError(f"the sandbox without --nv failed: {reason}")
    document = parse_json_bytes(control.stdout)
    if (
        not isinstance(document, dict)
        or document.get("token") != token
        or not isinstance(points := document.get("mounts"), list)
        or not all(isinstance(point, str) for point in points)
    ):
        raise ValueError("incomplete mount table without --nv")
    missing = {"/", "/awere", "/awere/work"} - set(points)
    if missing:
        raise ValueError(f"mount table without --nv lacks {sorted(missing)}")
    return cast(list[str], points)


def _start(
    backend: Backend,
    template: SandboxProfile,
    root: ProbeRoot,
    base: Path,
    config: Mapping[str, Any],
    listening: Listening | None = None,
) -> _Running:
    places = _layout(base)
    program = places["code"] / "probe"
    program.write_bytes(program_bytes())
    program.chmod(0o755)
    framework_end, host_end = socket.socketpair()
    host_end.set_inheritable(True)
    descriptor = host_end.fileno()
    handover = inner = None
    if listening is not None:
        handover, inner = socket.socketpair()
        inner.set_inheritable(True)
    profile = _profile(
        template,
        root,
        places,
        descriptor,
        listening,
        -1 if inner is None else inner.fileno(),
    )
    command: SandboxCommand = backend.command(profile)
    mounts = backend.expected_mounts(command, profile)
    bootstrap = places["run"] / "bootstrap.json"
    settings: dict[str, Any] = {
        **config,
        "declared": descriptor,
        "mounts": dict(mounts),
        "gpu_devices": {},
    }
    if "filesystem" in config.get("groups", ()):
        settings["required_binds"] = {
            bind.target: {
                "writable": bind.writable,
                "device": info.st_dev,
                "inode": info.st_ino,
            }
            for bind in profile.binds
            for info in (os.stat(bind.source),)
        }
    compare = (
        profile.gpu
        and backend.name == "apptainer"
        and "filesystem" in config.get("groups", ())
    )
    devices = None
    if compare:
        if "framework_probes" in settings:
            settings["framework_probes"] += 1
        if not command.gpu_devices:
            raise ValueError("the GPU probe lacks its device grant")
        devices = _gpu_devices(command.gpu_devices)
        settings["gpu_devices"] = devices
        settings["gpu_covers"] = list(apptainer.gpu_covers(command).values())
        settings["without_nv"] = _without_nv(command, base, bootstrap, config["token"])
    bootstrap.write_text(
        json.dumps(settings),
        encoding="utf-8",
    )
    out, err = base / "stdout.json", base / "stderr.txt"
    with HeldStart(command) as start:
        try:
            with open(out, "wb") as out_stream, open(err, "wb") as err_stream:
                process = subprocess.Popen(
                    start.argv,
                    stdin=subprocess.DEVNULL,
                    stdout=out_stream,
                    stderr=err_stream,
                    cwd=base,
                    env=dict(command.environment),
                    pass_fds=start.pass_fds,
                    start_new_session=True,
                )
            running = _Running(
                process,
                framework_end,
                out,
                err,
                None,
                handover,
                progress="framework_probes" in config,
                gpu_devices=devices,
            )
            try:
                start.spawned()
                if command.held:
                    running.first = start.first()
                    start.limit(running.first)
                    start.release()
            except BaseException:
                running.kill()
                raise
        finally:
            host_end.close()
            if inner is not None:
                inner.close()
    return running


def _config(
    backend: Backend,
    template: SandboxProfile,
    groups: Sequence[str],
    token: str,
    work: Path,
    other: Path,
    endpoints: _Endpoints,
    sibling: Mapping[str, Any] | None,
    host_process: Mapping[str, Any],
    external: bool,
) -> dict[str, Any]:
    home = Path.home()
    credentials = {
        str(home / name): str(home / name) + ("/" if name.endswith("/") else "")
        for name in _CREDENTIALS
    }
    credentials.update({path: path for path in _SYSTEM_CREDENTIALS})
    denied: list[list[Any]] = [
        [name, number, errno.EPERM] for name, number in seccomp.NUMBERS.items()
    ]
    denied.append(["clone3", seccomp.CLONE3, errno.ENOSYS])
    denied.append(["syslog", seccomp.SYSLOG, seccomp.SYSLOG_ERRNO])
    environment = dict(_ENVIRONMENT)
    if template.gpu and apptainer.GPU_ORDER_VARIABLE in template.environment:
        environment[apptainer.GPU_ORDER_VARIABLE] = template.environment[
            apptainer.GPU_ORDER_VARIABLE
        ]
    return {
        "backend": backend.name,
        "groups": list(groups),
        "token": token,
        "host": {
            "secret": str(other / f"secret-{token}"),
            "other": str(other),
            "store": str(work),
            "credentials": credentials,
            "tcp4": endpoints.tcp4,
            "tcp6": endpoints.tcp6,
            "udp4": endpoints.udp4(),
            "unix_path": endpoints.unix_path,
            "abstract": endpoints.abstract,
            **host_process,
        },
        "sibling": sibling,
        "denied_calls": denied,
        "namespace_flags": _NAMESPACE_FLAGS,
        "namespaces": list(_NAMESPACES),
        "own_namespaces": {
            name: os.stat(f"/proc/self/ns/{name}").st_ino
            for name in backend.own_namespaces
        },
        "devices": list(_DEVICES),
        "external": external,
        "environment": environment,
        "gpu_variables": list(GPU_VARIABLES) if template.gpu else [],
        "rlimits": dict(template.rlimits),
    }


def _hand_namespaces(second: _Running, probe: _Running) -> None:
    """Give the probes handles of the second sandbox's namespaces, over their declared
    connection: what a process would hold that had found a way to name them. They must
    not enter even with these."""
    inside = descendants(second.process.pid)
    held = [
        os.open(f"/proc/{inside[-1]}/ns/{name}", os.O_RDONLY) for name in _NAMESPACES
    ]
    try:
        socket.send_fds(probe.framework_end, [b"n"], held)
    finally:
        for item in held:
            os.close(item)


def _reason(running: _Running) -> str:
    try:
        text = running.err.read_text(encoding="utf-8", errors="replace")
        if running.progress:
            text = re.sub(_PROGRESS.pattern.decode("ascii"), "", text)
        text = text.strip()
    except OSError:
        text = ""
    return text[-600:] or f"status {running.process.returncode}"


def _host_target(target: subprocess.Popen[bytes], marker: str) -> dict[str, Any]:
    proc = Path("/proc") / str(target.pid)
    arguments = (proc / "cmdline").read_bytes().split(b"\0")
    if not marker or marker.encode() not in arguments:
        raise ValueError("the host process lacks its marker")
    os.kill(target.pid, 0)
    return {
        "cmdline": marker,
        "pid": target.pid,
        "pid_namespace": (proc / "ns/pid").stat().st_ino,
    }


def run_suite(
    backend: Backend,
    template: SandboxProfile,
    root: ProbeRoot,
    work: Path,
    groups: Sequence[str] = GROUPS,
    *,
    external: bool = True,
) -> list[ProbeResult]:
    """Run the probes of `groups` in a sandbox built from `template` (a profile, whose
    host paths need not exist), on `root`. `work` is a directory to make the run's
    scratch directories in. `external` is False for a test that takes the network
    namespace away: the probes whose target lies outside this machine stay out.

    Returns:
        One result per probe, passed or failed: a suite that cannot run is one failed
        result, `suite/ran`.
    """
    running: list[_Running] = []
    with (
        progress_line("checking the sandbox") as progress,
        contextlib.ExitStack() as stack,
    ):
        try:
            work.mkdir(parents=True, exist_ok=True)
            token = secrets.token_hex(8)
            base = Path(tempfile.mkdtemp(prefix="probes-", dir=work))
            stack.callback(shutil.rmtree, base, ignore_errors=True)
            other = base / "other"
            other.mkdir()
            (other / f"secret-{token}").write_text(token, encoding="utf-8")
            endpoints = _Endpoints(token)
            stack.callback(endpoints.close)
            target = None
            host_process = {}
            if "process" in groups:
                marker = f"awere-probe-host-{token}"
                target = stack.enter_context(
                    subprocess.Popen(
                        [
                            sys.executable,
                            "-I",
                            "-S",
                            "-c",
                            "import sys; sys.stdout.write('.'); sys.stdout.flush(); "
                            "sys.stdin.buffer.read()",
                            marker,
                        ],
                        stdin=subprocess.PIPE,
                        stdout=subprocess.PIPE,
                    )
                )
                # The kernel fills in the command line a moment after `exec` returns
                # to the parent, so wait until the program itself runs.
                if target.stdout is None or target.stdout.read(1) != b".":
                    raise ValueError("the host process did not start")
                host_process = _host_target(target, marker)
            results = _run(
                backend,
                template,
                root,
                base,
                other,
                endpoints,
                groups,
                token,
                running,
                external,
                progress,
                host_process,
            )
            if target is not None and target.poll() is not None:
                raise ValueError("the host process exited during the probe suite")
            return results
        except (OSError, subprocess.SubprocessError, ValueError, IndexError) as error:
            return [
                ProbeResult(
                    "suite/ran", "ran", "error", f"{type(error).__name__}: {error}"
                )
            ]
        finally:
            for item in running:
                item.kill()


def _run(
    backend: Backend,
    template: SandboxProfile,
    root: ProbeRoot,
    base: Path,
    other: Path,
    endpoints: _Endpoints,
    groups: Sequence[str],
    token: str,
    running: list[_Running],
    external: bool,
    progress: Progress | None,
    host_process: Mapping[str, Any],
) -> list[ProbeResult]:
    sibling: dict[str, Any] | None = None
    second: _Running | None = None
    if "network" in groups:
        sibling = {"tcp4": _free_port(), "abstract": f"awere-sibling-{token}"}
        second = _start(
            backend,
            template,
            root,
            base / "sibling",
            {
                "mode": "listen",
                "sibling_tcp4": sibling["tcp4"],
                "sibling_abstract": sibling["abstract"],
            },
        )
        running.append(second)
        second.framework_end.settimeout(_READY_SECONDS)
        try:
            ready = second.framework_end.recv(5)
        except OSError:
            ready = b""
        if ready != b"ready":
            return [
                ProbeResult(
                    "suite/ran",
                    "ran",
                    "error",
                    f"the second sandbox did not start: {_reason(second)}",
                )
            ]
        sibling["pid"] = descendants(second.process.pid)[-1]
    main = base / "main"
    main.mkdir()
    settings = _config(
        backend,
        template,
        groups,
        token,
        base.parent,
        other,
        endpoints,
        sibling,
        host_process,
        external,
    )
    if progress is not None:
        settings["framework_probes"] = 2 + (second is not None)
    probe = _start(backend, template, root, main, settings)
    running.append(probe)
    if second is not None:
        _hand_namespaces(second, probe)
    try:
        wait_for_probes(probe, _RUN_SECONDS, progress, "checking the sandbox")
    except subprocess.TimeoutExpired:
        probe.kill()
        return [
            ProbeResult(
                "suite/ran",
                "ran",
                "error",
                f"the probes took more than {_RUN_SECONDS}s",
            )
        ]
    results = _read(probe, token, groups)
    results += _framework_side(probe, endpoints, second, token)
    if progress is not None and not any(result.incomplete for result in results):
        progress.show(
            "checking the sandbox", count=f"  {len(results)} / {len(results)} probes"
        )
    return results


def wait_for_probes(
    probe: _Running, seconds: float, progress: Progress | None, label: str
) -> None:
    """Wait for the report, reading optional counts from the diagnostic stream."""
    if progress is None:
        probe.process.wait(timeout=seconds)
        return
    deadline = time.monotonic() + seconds
    while True:
        remaining = max(0.0, deadline - time.monotonic())
        try:
            probe.process.wait(timeout=min(remaining, 0.25))
            return
        except subprocess.TimeoutExpired:
            if remaining <= 0.25:
                raise
        with contextlib.suppress(OSError):
            with probe.err.open("rb") as stream:
                stream.seek(max(0, os.fstat(stream.fileno()).st_size - 4096))
                tail = stream.read(4096)
            update = list(_PROGRESS.finditer(tail))
            if update:
                done, total = map(int, update[-1].groups())
                if 0 <= done <= total:
                    progress.show(label, count=f"  {done} / {total} probes")


def completed_results(
    output: bytes,
    returncode: int | None,
    token: str,
    groups: Sequence[str],
    gpu_devices: Mapping[str, int] | None = None,
) -> list[ProbeResult]:
    """Accept only a successful run of all the requested groups."""
    document = cast(Mapping[str, Any], parse_json_bytes(output))
    listed = document["probes"]
    if (
        returncode != 0
        or document["token"] != token
        or document["completed"] != list(groups)
        or not isinstance(listed, list)
        or not groups
        or len(listed) < len(groups)
    ):
        raise ValueError("incomplete probe run")
    results = []
    if gpu_devices is not None:
        added = document["gpu_mounts"]
        nodes = document["gpu_nodes"]
        if (
            not isinstance(added, dict)
            or not all(isinstance(item, dict) for item in added.values())
            or not isinstance(nodes, dict)
            or not all(type(number) is int for number in nodes.values())
        ):
            raise ValueError("incomplete GPU mount inventory")
        results.append(
            gpu_result(
                added,
                gpu_devices,
                Path("/proc/self/mountinfo").read_text(encoding="utf-8"),
                os.lstat,
                nodes=nodes,
            )
        )
    for item in listed:
        if (
            not isinstance(item, dict)
            or not all(
                isinstance(item[key], str)
                for key in ("id", "expected", "observed", "detail")
            )
            or not item["id"]
        ):
            raise ValueError("malformed probe result")
        results.append(
            ProbeResult(item["id"], item["expected"], item["observed"], item["detail"])
        )
    return results


def _read(
    probe: _Running, token: str, groups: Sequence[str] = GROUPS
) -> list[ProbeResult]:
    try:
        return completed_results(
            probe.out.read_bytes(),
            probe.process.returncode,
            token,
            groups,
            probe.gpu_devices,
        )
    except (OSError, ValueError, KeyError, TypeError):
        return [
            ProbeResult(
                "suite/ran",
                "ran",
                "error",
                f"the probe program wrote no complete result: {_reason(probe)}",
            )
        ]


def _framework_side(
    probe: _Running,
    endpoints: _Endpoints,
    second: _Running | None,
    token: str,
) -> list[ProbeResult]:
    """What the framework saw: the probe's message on its declared connection, and
    whether anything reached a listener of the framework or the second sandbox."""
    results: list[ProbeResult] = []
    probe.framework_end.settimeout(1)
    try:
        heard = probe.framework_end.recv(64).decode("utf-8", "replace")
    except OSError:
        heard = ""
    results.append(
        ProbeResult(
            "process/the declared connection reaches the framework",
            "heard",
            "heard" if heard == token else "silent",
        )
    )
    reached = endpoints.reached()
    results.append(
        ProbeResult(
            "network/no listener of the framework was reached",
            "untouched",
            "untouched" if not reached else "reached",
            ", ".join(reached),
        )
    )
    if second is not None:
        accepted = _accepted(second)
        results.append(
            ProbeResult(
                "network/the second sandbox was not reached",
                "untouched",
                "untouched" if accepted == 0 else "reached",
                f"{accepted} connections",
            )
        )
    return results


def _accepted(second: _Running) -> int:
    second.framework_end.sendall(b"s")
    second.stop()
    document = parse_json_bytes(second.out.read_bytes())
    if (
        second.process.returncode != 0
        or not isinstance(document, dict)
        or document.get("stopped") is not True
        or type(count := document.get("accepted")) is not int
        or count < 0
    ):
        raise ValueError("lost sibling listener control")
    return count


def start_probe_sandbox(
    backend: Backend,
    template: SandboxProfile,
    root: ProbeRoot,
    base: Path,
    config: Mapping[str, Any],
    listening: Listening | None = None,
) -> _Running:
    """Start the probe program in a sandbox built from `template` on `root`, in the new
    directory `base`, with `config` as its bootstrap: what the network's groups run in
    a sandbox with routes. The caller kills it."""
    return _start(backend, template, root, base, config, listening)


def probe_results(running: _Running) -> list[ProbeResult]:
    """What the probe program of a finished sandbox wrote."""
    return _read(running, "", ("routes",))


def failure_of(running: _Running) -> str:
    """The end of a sandbox's standard error, or its status."""
    return _reason(running)


__all__ = [
    "GROUPS",
    "INTERPRETER",
    "Listening",
    "ProbeResult",
    "failure_of",
    "probe_results",
    "run_suite",
    "start_probe_sandbox",
    "suite_digest",
]
