"""The local-process launcher (spec S5 5.2): one host per child process.

For each attempt it
1. makes a private attempt directory with an empty scratch directory, the host's
   working directory, and puts a fresh, writable copy of each data part of the
   component at its mount below it (S2 2.3; an absolute mount needs a sandbox and is
   refused here), then the snapshot directories to restore, then the placeholder file of
   each network need that reads one (S9 9.8);
2. creates a socket pair and writes the bootstrap file (`fd` connection, mode 0600),
   whose `bundle` is the code directory of the launch spec: the bundle that the
   process pool unpacked, verified against the package digest, once for the run
   (`awere.localrun.hosts`);
3. starts the host program in its own session (so that a process group exists to
   terminate) with the bootstrap path as its last argument, and a scrubbed
   environment, with stdout and stderr going to private log files. The host program
   is the command that the launch spec carries (a program inside the bundle, with
   its fixed arguments); there is no default host (S5 5.2.1).

`terminate` signals the whole process group. `collect` returns the exit status and
the log tails with known credentials redacted, then wipes the attempt directory, so
scratch never outlives its attempt (S2 2.4 item 5, S5 5.13 item 5).

A launch with a `SandboxLaunch` (L2) is the same launch, wrapped: the host directories
are laid out for the fixed locations of S9 9.4.3 and 9.4.9, and the host command runs inside
the backend's `SandboxCommand`. Only the connection and the standard streams cross. The
sandbox waits before it runs the host, until its limits are set from outside: set
before it, `RLIMIT_NPROC` is compared with every process of the user, and refuses the
fork that makes the sandbox. `terminate` keeps its meaning: a host at L2 gets SIGTERM
too. The group holds only bubblewrap's outer process, whose end would kill everything
inside at once (`--die-with-parent`), so the signal goes to the processes inside, found
below the sandbox's first process, which the backend reports (`child-pid`); the group is
killed after the grace period as before. A backend that is not held (Apptainer) sets its
limits from inside and reports no first process: it is then the child of its outer
process, and the same signals go to what lies below that child.
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import json
import os
import platform
import shutil
import signal
import socket
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Protocol, cast

from awere.base.canonical import parse_json_bytes
from awere.base.launch.bootstrap import Bootstrap, Connection, write_bootstrap
from awere.base.launch.containment import PEER_LAUNCHER
from awere.base.protocol.redaction import Redactor
from awere.base.refusal import Refusal, RefusalClass
from awere.base.tar import CHUNK, BundleError, TreeFile, open_beneath, source_entries
from awere.directories.restore import restore_tree
from awere.directories.tree import DirectoryRefused, Place, place_of, read_hierarchy
from awere.launch.interface import (
    Collected,
    LaunchFailure,
    LaunchSpec,
    LaunchStatus,
    LocalLaunch,
    SandboxLaunch,
)
from awere.launch.process import (
    SANDBOX_START_SECONDS,
    discard,
    signal_group,
    start_sandboxed,
)
from awere.network.mediator import check_listener
from awere.sandbox.backend import (
    CommandRefused,
    check_profile,
    children,
    descendants,
)
from awere.sandbox.profile import (
    CODE,
    WORK,
    AttemptDirectories,
    SandboxProfile,
    component_environment,
    proxy_environment,
    sandbox_profile,
    trust_environment,
)
from awere.values.errors import ObjectIntegrityError, ObjectNotFoundError

HOST_PATH = "/usr/local/bin:/usr/bin:/bin"
"""The `PATH` of a host when the caller has none (S5 5.2.1 item 6)."""
LOG_TAIL_BYTES = 64 * 1024
"""How much of each log `collect` keeps (the tail)."""


class Peers(Protocol):
    """The launcher of in-process peers, which the conformance suite supplies."""

    async def start(self, spec: LaunchSpec, bootstrap: Bootstrap) -> LocalLaunch: ...


class LocalProcessLauncher:
    """Starts hosts as child processes of this process."""

    def __init__(
        self,
        base_directory: Path,
        *,
        command: tuple[str, ...] | None = None,
        grace_seconds: float = 5.0,
        peers: Peers | None = None,
    ) -> None:
        """`command` replaces the host program of every launch, whatever the launch
        spec says: a seam for the launcher's own tests. `peers` serves the launches
        that name `peer`; without it they are refused."""
        self.base_directory = base_directory
        self.command = command
        self.grace_seconds = grace_seconds
        self.peers = peers

    async def launch(self, spec: LaunchSpec, bootstrap: Bootstrap) -> LocalLaunch:
        """`start`, or `peers.start` for the internal launcher `peer`."""
        if spec.launcher == PEER_LAUNCHER and self.peers is not None:
            return await self.peers.start(spec, bootstrap)
        return await self.start(spec, bootstrap)

    async def start(self, spec: LaunchSpec, bootstrap: Bootstrap) -> LocalProcessHandle:
        """Start one host: its attempt directory (`_prepare`), then its process
        (`_spawn`). Each step maps its own errors to their refusals; a failure of either
        discards the attempt directory, here and only here."""
        if spec.launcher != "local":
            raise LaunchFailure(
                Refusal(
                    "launcher_unsupported",
                    f"launcher {spec.launcher!r}",
                    "the local launcher serves launcher kind 'local' only",
                    "name the launcher kind 'local' in the launch spec",
                    RefusalClass.ENGINEERING,
                )
            )
        bundle = spec.bundle_path
        if bundle is None:
            raise LaunchFailure(
                Refusal(
                    "package_missing",
                    "the launch of an instance",
                    "no code directory was given for the package of the lock",
                    "resolve the component to a package and unpack its bundle",
                    RefusalClass.ENGINEERING,
                )
            )
        sandbox = spec.sandbox
        command = _host_command(spec, bundle) if sandbox else None
        command = command or self.command or _host_command(spec, bundle)
        self.base_directory.mkdir(parents=True, exist_ok=True)
        attempt = Path(
            tempfile.mkdtemp(prefix=f"{bootstrap.instance}-", dir=self.base_directory)
        )
        os.chmod(attempt, 0o700)
        scratch = attempt / "scratch"
        scratch.mkdir(mode=0o700)
        try:
            spec, writable, trust_path = await _prepare(
                spec, bootstrap.instance, attempt, scratch
            )
            return await self._spawn(
                spec, bootstrap, bundle, command, attempt, writable, trust_path
            )
        except BaseException:
            discard(attempt)
            raise

    async def _spawn(
        self,
        spec: LaunchSpec,
        bootstrap: Bootstrap,
        bundle: Path,
        command: tuple[str, ...],
        attempt: Path,
        writable: Mapping[str, str],
        trust_path: str,
    ) -> LocalProcessHandle:
        """The connection, the bootstrap file and the host's process, in its sandbox at
        L2 (with the listeners its stage hands over) or as a child at `debug`."""
        sandbox = spec.sandbox
        scratch = attempt / "scratch"
        framework_end, host_end = socket.socketpair()
        host_end.set_inheritable(True)
        handover = inner = None
        listeners: dict[int, socket.socket] = {}
        if spec.listeners and sandbox is not None:
            handover, inner = socket.socketpair()
            inner.set_inheritable(True)
        try:
            descriptor = host_end.fileno()
            full = replace(
                bootstrap,
                connection=Connection("fd", fd=descriptor),
                bundle=CODE if sandbox else str(bundle.resolve()),
            )
            path = (attempt / "run" if sandbox else attempt) / "bootstrap.json"
            write_bootstrap(path, full)
            out_path, err_path = attempt / "stdout.log", attempt / "stderr.log"
            with _private(out_path) as out, _private(err_path) as err:
                if sandbox is not None:
                    process, first = await start_sandboxed(
                        sandbox.backend.command(
                            launch_profile(
                                spec,
                                sandbox,
                                attempt,
                                bundle,
                                command,
                                descriptor,
                                handover=-1 if inner is None else inner.fileno(),
                                trust=trust_path,
                            )
                        ),
                        attempt,
                        out,
                        err,
                    )
                    if inner is not None and handover is not None:
                        inner.close()
                        inner = None
                        listeners = await _handed_over(
                            handover, spec.listeners, process
                        )
                else:
                    first = None
                    listeners = {
                        port: _debug_listener(spec.listener_excluded_ports)
                        for port in spec.listeners
                    }
                    environment = _environment(spec, scratch)
                    if listeners:
                        proxy = listeners[spec.listeners[0]].getsockname()[1]
                        environment = {
                            **proxy_environment(proxy),
                            **(trust_environment(trust_path) if trust_path else {}),
                            **environment,
                        }
                    process = await asyncio.create_subprocess_exec(
                        *command,
                        str(path),
                        stdin=asyncio.subprocess.DEVNULL,
                        stdout=out,
                        stderr=err,
                        cwd=scratch,
                        env=environment,
                        pass_fds=(descriptor,),
                        start_new_session=True,
                    )
        except BaseException as error:
            framework_end.close()
            for listener in listeners.values():
                listener.close()
            if isinstance(error, CommandRefused):
                raise LaunchFailure(
                    Refusal(
                        "sandbox_not_started",
                        "the sandbox of a host",
                        str(error),
                        error.fix
                        or "see the reason; `--backend` names another backend",
                        RefusalClass.ENGINEERING,
                    ),
                    retryable=False,
                ) from None
            if isinstance(error, OSError):
                why, fix = _host_start_diagnosis(
                    error, bundle if sandbox is None else None, command[0]
                )
                raise LaunchFailure(
                    Refusal(
                        "host_not_started",
                        f"the host program {command[0]}",
                        why,
                        fix,
                        RefusalClass.ENGINEERING,
                    ),
                    retryable=False,
                ) from None
            raise
        finally:
            host_end.close()
            for item in (handover, inner):
                if item is not None:
                    item.close()
        return LocalProcessHandle(
            bootstrap.instance,
            process,
            framework_end,
            attempt,
            scratch,
            out_path,
            err_path,
            self.grace_seconds,
            WORK if sandbox else str(scratch),
            writable=writable,
            first_process=first,
            sandboxed=sandbox is not None,
            listeners=listeners,
        )


async def _prepare(
    spec: LaunchSpec, instance: str, attempt: Path, scratch: Path
) -> tuple[LaunchSpec, dict[str, str], str]:
    """Lay out the attempt directory before its host starts, in this order, which is
    load-bearing: the data parts (`_place_data`), then the snapshot directories, which a
    restore writes from a checkpoint and may hold links, then the placeholder files,
    written through no link, then the CA certificate, outside scratch. Returns the spec
    (at `debug`, its data mounts named), the absolute `rw` mounts by name and the path
    of the CA certificate (empty for none)."""
    spec = _place_data(spec, instance, attempt, scratch)
    sandbox = spec.sandbox
    writable = (
        {data.mount: data.name for data, _ in sandbox.writable} if sandbox else {}
    )
    try:
        await asyncio.to_thread(_restore_trees, spec, attempt, scratch, writable)
    except BaseException as error:
        raise _restore_failure(instance, error) from None
    try:
        for file, placeholder in spec.placeholder_files:
            write_placeholder(scratch, file, placeholder)
    except OSError as error:
        raise LaunchFailure(
            Refusal(
                "data_unavailable",
                f"the placeholder files of {instance}",
                f"a placeholder cannot be put at its file: {error}",
                "check the space and permissions of the run directory, and that"
                " no restored directory holds a link or a directory there",
                RefusalClass.ENGINEERING,
            ),
            retryable=False,
        ) from None
    trust_path = ""
    if spec.trust:
        try:
            trust_path = _write_trust(attempt, spec.trust)
        except OSError as error:
            raise LaunchFailure(
                Refusal(
                    "data_unavailable",
                    f"the CA certificate of {instance}",
                    f"it cannot be written to the attempt's directory: {error}",
                    "check the space and permissions of the run directory",
                    RefusalClass.ENGINEERING,
                ),
                retryable=False,
            ) from None
    return spec, writable, trust_path


def _place_data(
    spec: LaunchSpec, instance: str, attempt: Path, scratch: Path
) -> LaunchSpec:
    """A fresh copy of each data part at its mount below scratch; at `debug` also each
    default, below the attempt, named in `AWERE_DATA_MOUNTS` of the returned spec; at
    L2 the layout of `_lay_out`."""
    sandbox = spec.sandbox
    try:
        for mount, part in spec.data:
            _mount(scratch, mount, part)
        if sandbox is not None:
            _lay_out(attempt, scratch, sandbox)
            return spec
        mounts = cast(
            dict[str, str],
            parse_json_bytes(
                spec.environment.get("AWERE_DATA_MOUNTS", "{}").encode("utf-8")
            ),
        )
        for name, part in spec.data_defaults:
            _mount(attempt, f"data/{name}", part)
            mounts[name] = str((attempt / "data" / name).resolve())
        return replace(
            spec,
            environment={
                **spec.environment,
                "AWERE_DATA_MOUNTS": json.dumps(
                    mounts, sort_keys=True, separators=(",", ":")
                ),
            },
        )
    except (OSError, BundleError) as error:
        raise LaunchFailure(
            Refusal(
                "data_unavailable",
                f"the data mounts of {instance}",
                f"a data part cannot be put at its mount: {error}",
                "check the space and permissions of the run directory",
                RefusalClass.ENGINEERING,
            )
        ) from None


async def _handed_over(
    handover: socket.socket,
    ports: tuple[int, ...],
    process: asyncio.subprocess.Process,
) -> dict[int, socket.socket]:
    """The listeners the stage hands over, one per port in order, each checked (S9
    9.6.4 item 3). A stage that hands over less, or other sockets, fails the launch."""
    handover.settimeout(SANDBOX_START_SECONDS)
    received: dict[int, socket.socket] = {}
    try:
        for port in ports:
            data, numbers, _, _ = await asyncio.to_thread(
                socket.recv_fds, handover, 1, 1
            )
            if data != b"L" or len(numbers) != 1:
                for number in numbers:
                    os.close(number)
                raise OSError(f"the stage handed over no listener for port {port}")
            listener = socket.socket(fileno=numbers[0])
            received[port] = listener
            problem = check_listener(listener, port)
            if problem is not None:
                raise OSError(f"the listener of port {port}: {problem}")
    except (OSError, TimeoutError) as error:
        for listener in received.values():
            listener.close()
        signal_group(process.pid, signal.SIGKILL)
        await process.wait()
        raise LaunchFailure(
            Refusal(
                "sandbox_not_started",
                "the listeners of a sandbox with routes",
                f"the stage did not hand them over: {error}",
                "see the host's standard error; the stage names what failed",
                RefusalClass.ENGINEERING,
            )
        ) from None
    return received


def _debug_listener(excluded: tuple[int, ...]) -> socket.socket:
    """Keep excluded listeners bound while retrying so the OS chooses another port."""
    held: list[socket.socket] = []
    try:
        while True:
            listener = socket.create_server(("127.0.0.1", 0))
            if listener.getsockname()[1] not in excluded:
                return listener
            held.append(listener)
    finally:
        for listener in held:
            listener.close()


def _restore_trees(
    spec: LaunchSpec, attempt: Path, scratch: Path, writable: Mapping[str, str]
) -> None:
    for declared, tree in spec.trees:
        assert spec.objects is not None
        restore_tree(
            place_of(declared, scratch, attempt, writable),
            read_hierarchy(spec.objects, tree),
            spec.objects,
            sandboxed=spec.sandbox is not None,
        )


def write_placeholder(root: Path, file: str, placeholder: str) -> None:
    """Write `placeholder` at `file`, a relative path below `root`, through no symbolic
    link: a restored snapshot directory holds what a component wrote (S9 9.8, S5 5.7.4)."""
    *parents, leaf = file.split("/")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    directory = os.open(root, flags)
    try:
        for part in parents:
            with contextlib.suppress(FileExistsError):
                os.mkdir(part, 0o700, dir_fd=directory)
            inner = os.open(part, flags, dir_fd=directory)
            os.close(directory)
            directory = inner
        with contextlib.suppress(FileNotFoundError):
            os.unlink(leaf, dir_fd=directory)
        descriptor = os.open(
            leaf,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o600,
            dir_fd=directory,
        )
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(placeholder)
    finally:
        os.close(directory)


def _restore_failure(instance: str, error: BaseException) -> BaseException:
    """What a failed write-back is: it fails again, so it is not retried."""
    stopped = f"the snapshot directories of {instance}"
    if isinstance(error, DirectoryRefused):
        refusal = Refusal(
            error.code,
            stopped,
            f"a checkpoint's directory is refused: {error}",
            "restore from another checkpoint, or at a level that keeps it",
            RefusalClass.VALIDITY,
        )
    elif isinstance(error, (ObjectIntegrityError, ObjectNotFoundError)):
        refusal = Refusal(
            "snapshot_unavailable",
            stopped,
            f"the store cannot give a file of a directory: {error}",
            "restore from another checkpoint, or derive from a run export or"
            " checkpoint file that holds it",
            RefusalClass.ENGINEERING,
        )
    elif isinstance(error, OSError):
        refusal = Refusal(
            "data_unavailable",
            stopped,
            f"a directory cannot be written: {error}",
            "check the space and permissions of the run directory",
            RefusalClass.ENGINEERING,
        )
    else:
        return error
    return LaunchFailure(refusal, retryable=False)


def _lay_out(attempt: Path, scratch: Path, sandbox: SandboxLaunch) -> None:
    """The host directories of an attempt at L2 (S9 9.4.9): each writable one
    lies in `attempt`, and each mount point below the working directory exists."""
    (attempt / "run" / "staging").mkdir(parents=True, mode=0o700)
    (attempt / "staging").mkdir(mode=0o700)
    (scratch / ".tmp").mkdir(mode=0o700)
    for data, part in sandbox.writable:
        _mount(attempt, data.name, part)
    for item in sandbox.read_only:
        if not item.mount.startswith("/"):
            (scratch / item.mount).mkdir(parents=True, exist_ok=True)


def _write_trust(attempt: Path, pem: str) -> str:
    """The attempt's CA certificate as a file, which the sandbox binds read-only."""
    directory = attempt / "net"
    directory.mkdir(mode=0o700)
    path = directory / "ca.pem"
    path.write_text(pem, encoding="ascii")
    os.chmod(path, 0o644)
    return str(path)


def launch_profile(
    spec: LaunchSpec,
    sandbox: SandboxLaunch,
    attempt: Path,
    bundle: Path,
    command: tuple[str, ...],
    descriptor: int,
    *,
    handover: int = -1,
    trust: str = "",
) -> SandboxProfile:
    """The profile of a launch: `command` is `_host_command`'s, inside the bundle. A
    launch with listeners has the stage hand them over on `handover`; one with a CA
    certificate (`trust`, a file of the attempt) binds it and names it in the
    environment."""
    program, *arguments = command
    inside = os.path.relpath(program, os.path.realpath(bundle))
    profile = sandbox_profile(
        root=sandbox.root,
        image=sandbox.image,
        directories=AttemptDirectories(
            str(attempt),
            str(bundle.resolve()),
            str(attempt / "scratch"),
            str(attempt / "run"),
            str(attempt / "staging"),
        ),
        command=(f"{CODE}/{inside}", *arguments),
        environment=component_environment(
            sandbox.image_environment, spec.environment, spec.listeners, trust
        ),
        descriptors=(descriptor,),
        memory_mib=spec.memory_mib,
        gpu=spec.gpu,
        read_only=sandbox.read_only,
        writable=tuple(data for data, _ in sandbox.writable),
        ports=spec.listeners,
        handover=handover,
        trust=trust,
    )
    return check_profile(sandbox.profile, profile)


def _host_command(spec: LaunchSpec, bundle: Path) -> tuple[str, ...]:
    """The command of a launch: the spec's host, with its program resolved inside
    the bundle root (S5 5.2.1 item 7).

    The program is a path relative to the bundle root. It is resolved through every
    symbolic link and must then lie inside the bundle (itself resolved), and be a
    regular file that the launcher may execute. A bundle holds no links; the check here
    also holds for a code directory reached through a link, and for a spec that does
    not come from a manifest.
    """
    if not spec.host:
        raise LaunchFailure(
            Refusal(
                "host_program_missing",
                f"the host program of the bundle {bundle}",
                "the launch spec names no host program, and the framework has no "
                "default host",
                "declare `host` in the component's manifest and plan the run again",
                RefusalClass.ENGINEERING,
            ),
            retryable=False,
        )
    program, *arguments = spec.host
    root = os.path.realpath(bundle)
    real = os.path.realpath(os.path.join(root, program))
    where = f"the host program {program!r} of the bundle {bundle}"
    if os.path.commonpath([root, real]) != root or real == root:
        raise LaunchFailure(
            Refusal(
                "host_program_outside",
                where,
                f"it resolves to {real}, which is outside the bundle",
                "name a program that lies inside the bundle, reached without"
                " leaving it through a symbolic link or '..'",
                RefusalClass.VALIDITY,
            )
        )
    if not os.path.isfile(real):
        raise LaunchFailure(
            Refusal(
                "host_program_missing",
                where,
                f"there is no regular file at {real}",
                "ship the program in the bundle, at the path that the manifest"
                " 'host' names, and pack and plan the run again",
                RefusalClass.ENGINEERING,
            ),
            retryable=False,
        )
    if not os.access(real, os.X_OK):
        raise LaunchFailure(
            Refusal(
                "host_program_not_executable",
                where,
                f"{real} is not executable by this user",
                "make the program executable (chmod +x), pack it again and plan the"
                " run again",
                RefusalClass.ENGINEERING,
            ),
            retryable=False,
        )
    return (real, *arguments)


_ELF_MACHINES = {
    3: "32-bit x86",
    40: "ARM",
    62: "x86-64",
    183: "AArch64",
    243: "RISC-V",
}


def _host_start_diagnosis(
    error: OSError, bundle: Path | None, program: str
) -> tuple[str, str]:
    why = f"the system refused to start it: {error}"
    fix = "correct the reported system error and try again"
    # At L2 the launcher starts the backend. It does not get the host's exec errno.
    if bundle is None:
        return why, fix
    if error.errno == errno.EACCES:
        return why, "make the program executable (chmod +x)"
    if error.errno not in (errno.ENOEXEC, errno.ENOENT):
        return why, fix

    try:
        root = bundle.resolve(strict=True)
        relative = Path(program).relative_to(root)
        if not relative.parts or ".." in relative.parts:
            return why, fix
        with open_beneath(root, relative.as_posix()) as stream:
            header = stream.read(256)
    except (OSError, BundleError, ValueError, RuntimeError):
        return why, fix

    if error.errno == errno.ENOEXEC:
        if header.startswith(b"\x7fELF"):
            if len(header) < 20 or header[5] not in (1, 2):
                return why, fix
            byte_order = "little" if header[5] == 1 else "big"
            machine = int.from_bytes(header[18:20], byte_order)
            architecture = _ELF_MACHINES.get(machine, f"ELF machine {machine}")
            target = platform.machine()
            return (
                f"{why}. The ELF program was built for {architecture}. "
                f"This machine runs {target}.",
                f"put a program for {target} in the bundle and pack again",
            )
        if not header.startswith(b"#!"):
            return (
                f"{why}. The program has no shebang line.",
                "make the program executable, with a shebang line if it is a script",
            )
    elif header.startswith(b"#!"):
        line = header[2:].partition(b"\n")[0].lstrip(b" \t")
        interpreter = line.replace(b"\t", b" ").partition(b" ")[0]
        if interpreter:
            return (
                f"{why}. The interpreter {os.fsdecode(interpreter)!r} named on the "
                "first line was not found.",
                "install the interpreter at the path on the first line, or update "
                "the shebang to use an installed interpreter",
            )
    return why, fix


def _mount(scratch: Path, mount: str, part: Path) -> None:
    """Copy the unpacked data part `part` to `mount` below the working directory
    `scratch`: fresh, the instance's own, and writable (directories 0755, files 0644 or
    0755 as in the part).

    Raises:
        LaunchFailure: the mount is absolute (`data_mount_unsupported`): it needs a
            sandbox, which the local launcher does not have.
    """
    if mount.startswith("/"):
        raise LaunchFailure(
            Refusal(
                "data_mount_unsupported",
                f"the data mount {mount}",
                "an absolute mount needs a sandbox, and the local launcher has none",
                "run it at L2, declare a bound data entry, or use a relative packaged data mount",
                RefusalClass.ENGINEERING,
            ),
            retryable=False,
        )
    target = scratch.joinpath(*mount.split("/"))
    target.mkdir(parents=True, exist_ok=True)
    target.chmod(0o755)
    for entry in source_entries(part):
        assert isinstance(entry.source, TreeFile)
        copy = target.joinpath(*entry.path.split("/"))
        for directory in reversed(copy.relative_to(target).parents[:-1]):
            (target / directory).mkdir(exist_ok=True)
            (target / directory).chmod(0o755)
        with entry.source.open() as source, copy.open("xb") as written:
            shutil.copyfileobj(source, written, CHUNK)
        copy.chmod(0o755 if entry.executable else 0o644)


@contextlib.contextmanager
def _private(path: Path):  # type: ignore[no-untyped-def]
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        yield descriptor
    finally:
        os.close(descriptor)


def _environment(spec: LaunchSpec, scratch: Path) -> dict[str, str]:
    """Pass the caller's `PATH`, scratch paths, locale and locked launch environment.

    The host program finds its runtime through its first line and `PATH`
    (S5 5.2.1 item 6). An explicit `PATH` in the launch environment takes precedence.
    """
    environment = {
        "PATH": os.environ.get("PATH") or HOST_PATH,
        "HOME": str(scratch),
        "TMPDIR": str(scratch),
        "LC_ALL": "C.UTF-8",
    }
    environment.update(spec.environment)
    return environment


@dataclass
class LocalProcessHandle:
    instance: str
    process: asyncio.subprocess.Process
    connection: socket.socket
    attempt: Path
    scratch: Path
    stdout_path: Path
    stderr_path: Path
    grace_seconds: float
    component_scratch: str = ""
    """The working directory as the component sees it."""
    writable: Mapping[str, str] = field(default_factory=dict)
    """The name below `attempt` of each absolute `rw` mount."""
    wiped: bool = False
    first_process: int | None = None
    """At L2, the sandbox's first process (its init) as the host's PID namespace sees it
    from outside: the host and what it starts are its descendants."""
    sandboxed: bool = False
    listeners: dict[int, socket.socket] = field(default_factory=dict)
    """The listeners of an instance with routes, by the port each has in the sandbox,
    for the mediator to take (`LaunchSpec.listeners`)."""

    def place(self, declared: str) -> Place:
        return place_of(declared, self.scratch, self.attempt, self.writable)

    def status(self) -> LaunchStatus:
        code = self.process.returncode
        if code is None:
            return LaunchStatus("running")
        return LaunchStatus("exited", code)

    async def wait_exit(self) -> int:
        return await self.process.wait()

    async def terminate(self) -> None:
        """Signal the process group: SIGTERM, then SIGKILL after the grace period.

        Members that outlive the leader are killed as well.
        """
        group = self.process.pid
        if self.process.returncode is None:
            first = self._first_processes()
            if not first:
                signal_group(group, signal.SIGTERM)
            else:
                # The group is the backend's outer process, whose end takes the sandbox
                # with it (`--die-with-parent`, Apptainer's master): the host must be
                # told, so the processes inside are.
                for pid in (item for init in first for item in descendants(init)):
                    with contextlib.suppress(ProcessLookupError, PermissionError):
                        os.kill(pid, signal.SIGTERM)
            try:
                await asyncio.wait_for(self.process.wait(), self.grace_seconds)
            except TimeoutError:
                pass
            if self.process.returncode is None:
                # An init may have left the group; its end ends its PID namespace.
                for pid in first:
                    with contextlib.suppress(ProcessLookupError, PermissionError):
                        os.kill(pid, signal.SIGKILL)
        signal_group(group, signal.SIGKILL)
        await self.process.wait()
        with contextlib.suppress(OSError):
            self.connection.close()

    def _first_processes(self) -> list[int]:
        """The init of the sandbox, as the host's PID namespace sees it."""
        if self.first_process is not None:
            return [self.first_process]
        return children(self.process.pid) if self.sandboxed else []

    async def collect(self, redactor: Redactor | None = None) -> Collected:
        if self.process.returncode is None:
            raise RuntimeError("collect after the host exited or was terminated")
        redactor = redactor or Redactor()
        try:
            stdout = _tail(self.stdout_path)
            stderr = _tail(self.stderr_path)
        finally:
            await self.wipe()
        return Collected(
            self.process.returncode, redactor.text(stdout), redactor.text(stderr)
        )

    async def wipe(self) -> None:
        """Remove the attempt directory with its scratch and logs. Idempotent."""
        if not self.wiped:
            self.wiped = True
            with contextlib.suppress(OSError):
                self.connection.close()
            await asyncio.to_thread(discard, self.attempt)


def _tail(path: Path) -> str:
    try:
        with path.open("rb") as stream:
            size = stream.seek(0, os.SEEK_END)
            stream.seek(max(0, size - LOG_TAIL_BYTES))
            return stream.read().decode("utf-8", "replace")
    except OSError:
        return ""
