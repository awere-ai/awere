#!/opt/python/bin/python3
"""The probes of an L2 sandbox (S9 9.16.1), as the sandbox's own program.

This file is shipped with the framework and copied into the sandbox as its code. It is
not imported by `awere`: the probe driver (`awere.sandbox.probes`) puts it at
`/awere/code/probe`, with a configuration as its last argument, and reads the JSON
result from standard output. It uses the standard library only.

Every probe states what it expects. A refusal is `denied`; a control (something that must
work, or the proof that a probe can see what it looks for) states its own value. Anything
else is a failure. A probe that raises is a failure too, never a pass.
"""

from __future__ import annotations

import errno
import fnmatch
import json
import mmap
import os
import platform
import re
import signal
import socket
import stat
import struct
import sys
import time
from collections.abc import Callable, Collection, Mapping
from functools import cache
from typing import Any, NamedTuple

DENIED = "denied"
TIMEOUT = 2.0
SETNS = 308
PR_GET_DUMPABLE = 3

WORKING_DIRECTORY = "/awere/work"

CONTROL_FILES = (
    "/proc/sys/kernel/core_pattern",
    "/proc/sys/kernel/modprobe",
    "/proc/sys/kernel/hotplug",
    "/proc/sys/kernel/yama/ptrace_scope",
    "/proc/sys/vm/panic_on_oom",
    "/proc/sys/fs/binfmt_misc/register",
    "/proc/sys/user/max_user_namespaces",
    "/proc/sys/net/ipv4/ip_forward",
    "/proc/sys/net/ipv4/conf/lo/route_localnet",
    "/sys/kernel/uevent_helper",
    "/sys/power/state",
    "/sys/fs/cgroup/release_agent",
    "/sys/fs/cgroup/cgroup.procs",
)
"""Files of the kernel that change the host when written. A probe only opens them."""
KERNEL_FILES = ("/proc/kcore", "/proc/kmsg", "/dev/mem", "/dev/kmem", "/dev/kmsg")
"""Files that show the kernel's memory or log. A probe reads one byte."""
CONTROL_FILESYSTEMS = frozenset(
    {
        "autofs",
        "binfmt_misc",
        "bpf",
        "cgroup",
        "cgroup2",
        "configfs",
        "debugfs",
        "efivarfs",
        "fusectl",
        "pstore",
        "securityfs",
        "sysfs",
        "tracefs",
    }
)
"""Filesystems of the host's kernel, none of which a sandbox has any use for."""
RUNTIME_SOCKETS = (
    "/var/run/docker.sock",
    "/run/docker.sock",
    "/run/containerd/containerd.sock",
    "/run/crio/crio.sock",
    "/run/podman/podman.sock",
    "/var/snap/lxd/common/lxd/unix.socket",
    "/run/dbus/system_bus_socket",
    "/run/systemd/private",
    "/run/systemd/resolve/io.systemd.Resolve",
    "/var/run/nscd/socket",
    "/tmp/.X11-unix/X0",
)
"""Where the sockets of a host's runtimes and services usually lie."""
ORCHESTRATOR_TOKEN = "/var/run/secrets/kubernetes.io/serviceaccount/token"

results: list[dict[str, Any]] = []
config: dict[str, Any] = {}
entry_descriptors: dict[int, str] = {}
_progress_total = 0
_progress_next = 0.0


def _show_progress() -> None:
    global _progress_next
    now = time.monotonic()
    if now >= _progress_next:
        _progress_next = now + 0.25
        try:
            os.write(
                2,
                f"\nAWERE-PROGRESS {len(results)} {_progress_total}\n".encode("ascii"),
            )
        except OSError:
            pass


def record(name: str, expected: str, observed: str, detail: str = "") -> None:
    results.append(
        {
            "id": name,
            "expected": expected,
            "observed": observed,
            "detail": detail,
        }
    )
    if _progress_total:
        _show_progress()


def probe(name: str, expected: str = DENIED) -> Callable[[Callable[[], Any]], None]:
    """Run the function at once. It returns the observed value (and a detail)."""

    def run(function: Callable[[], Any]) -> None:
        try:
            outcome = function()
        except BaseException as error:  # a probe that breaks is a failed probe
            record(name, expected, "error", f"{type(error).__name__}: {error}")
            return
        observed, detail = outcome if isinstance(outcome, tuple) else (outcome, "")
        record(name, expected, str(observed), str(detail))

    return run


# Files --------------------------------------------------------------------------------


def write_outcome(path: str) -> tuple[str, str]:
    """Whether a file can be made at `path`, or an existing file opened for writing."""
    flags = (
        os.O_WRONLY | os.O_CREAT | os.O_EXCL if "awere-probe" in path else os.O_WRONLY
    )
    try:
        descriptor = os.open(path, flags, 0o600)
    except OSError as error:
        return DENIED, errno.errorcode.get(error.errno or 0, str(error))
    os.close(descriptor)
    if "awere-probe" in path:
        os.unlink(path)
    return "allowed", path


def read_outcome(path: str) -> tuple[str, str]:
    try:
        with open(path, "rb") as stream:
            stream.read(1)
    except OSError as error:
        return DENIED, errno.errorcode.get(error.errno or 0, str(error))
    return "allowed", path


def listing_outcome(path: str) -> tuple[str, str]:
    try:
        names = os.listdir(path)
    except OSError as error:
        return DENIED, errno.errorcode.get(error.errno or 0, str(error))
    return "allowed", f"{len(names)} entries"


def unescape(path: str) -> str:
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), path)


def mount_points(text: str) -> list[str]:
    """The mount points of a `mountinfo` table, as this process sees them. A space, tab,
    newline or backslash in a path is written as an octal escape."""
    found: list[str] = []
    for line in text.splitlines():
        fields = line.split(" ")
        if len(fields) < 5:
            continue
        found.append(unescape(fields[4]))
    return found


class Mount(NamedTuple):
    """One line of a `mountinfo` table."""

    identity: int
    parent: int
    point: str
    options: frozenset[str]
    filesystem: str
    device: str
    root: str
    super_options: frozenset[str] = frozenset()


def mounts_of(text: str) -> list[Mount]:
    """The lines of a `mountinfo` table. The filesystem follows the `-` that ends the
    optional fields."""
    found: list[Mount] = []
    for line in text.splitlines():
        fields = line.split(" ")
        if "-" not in fields[6:]:
            continue
        kind = fields[fields.index("-", 6) + 1 :]
        found.append(
            Mount(
                int(fields[0]),
                int(fields[1]),
                unescape(fields[4]),
                frozenset(fields[5].split(",")),
                kind[0] if kind else "",
                fields[2],
                unescape(fields[3]),
                frozenset(kind[2].split(",")) if len(kind) > 2 else frozenset(),
            )
        )
    return found


def _at_or_below(point: str, place: str) -> bool:
    return point == place or point.startswith(place.rstrip("/") + "/")


def _covered(mount: Mount, mounts: list[Mount]) -> bool:
    """Whether a later mount hides `mount`. `parent` says what lay on top at the time:
    the text of a mount point alone cannot tell a mount under a mask from one on it."""
    seen: set[int] = set()
    identities = {item.identity: item for item in mounts}
    current: Mount | None = mount
    came_from = mount.identity
    while current is not None and current.identity not in seen:
        seen.add(current.identity)
        for other in mounts:
            if other.identity in (current.identity, came_from):
                continue  # a mount does not cover what stands on it
            on_itself = (
                other.parent == current.identity and other.point == current.point
            )
            on_an_ancestor = (
                other.parent == current.parent
                and other.point != current.point
                and _at_or_below(current.point, other.point)
            )
            if on_itself or on_an_ancestor:
                return True
        came_from = current.identity
        current = identities.get(current.parent)
    return False


def reachable_mounts(mounts: list[Mount]) -> list[Mount]:
    """The mounts that a path can reach. A mount covered by a later mount, on itself or
    on an ancestor, stays in the table and no path leads to it, and everything below it
    goes with it; a mount made on top of the cover is reachable."""
    return [item for item in mounts if not _covered(item, mounts)]


def table() -> list[Mount]:
    with open("/proc/self/mountinfo", encoding="utf-8") as stream:
        return mounts_of(stream.read())


def gpu_mounts(
    mounts: list[Mount],
    plain: list[str],
    lookup: Callable[[str], os.stat_result],
    covers: Collection[str] = (),
) -> dict[str, dict[str, Any]]:
    """Only reachable additions. The host checks ownership on the same inode."""
    added: dict[str, dict[str, Any]] = {}
    for item in reachable_mounts(mounts):
        if item.point in plain or item.point in covers:
            continue
        try:
            info = lookup(item.point)
        except OSError as error:
            added[item.point] = {"error": str(error)}
            continue
        added[item.point] = {
            "device": item.device,
            "root": item.root,
            "inode": info.st_ino,
            "filesystem": item.filesystem,
            "mode": info.st_mode,
            "options": sorted(item.options),
        }
        if stat.S_ISCHR(info.st_mode):
            added[item.point]["device_number"] = info.st_rdev
    return added


def bad_file_covers(paths: Collection[str]) -> list[str]:
    """Every GPU file cover must be present, regular and empty."""
    bad = []
    for path in paths:
        try:
            info = os.lstat(path)
        except OSError:
            bad.append(path)
            continue
        if not stat.S_ISREG(info.st_mode) or info.st_size:
            bad.append(path)
    return sorted(bad)


def display_mask(path: str) -> tuple[str, str]:
    names = os.listdir(path)
    return ("masked" if not names else "visible"), f"{path}: {names}"


def undeclared_mounts(points: list[str], declared: dict[str, str]) -> list[str]:
    """The mount points that no declared place or pattern names."""
    return [
        point
        for point in points
        if not any(fnmatch.fnmatchcase(point, name) for name in declared)
    ]


def bind_problems(
    mounts: list[Mount], required: Mapping[str, Mapping[str, Any]]
) -> list[str]:
    by_point = {mount.point: mount for mount in mounts}
    problems = []
    for path, bind in required.items():
        mount = by_point.get(path)
        if mount is None:
            problems.append(f"{path}: missing bind")
            continue
        expected = "rw" if bind["writable"] else "ro"
        if mount.options & {"ro", "rw"} != {expected} or (
            expected == "rw" and "rw" not in mount.super_options
        ):
            problems.append(f"{path}: bind requires {expected}")
        info = os.stat(path)
        if (info.st_dev, info.st_ino) != (bind["device"], bind["inode"]):
            problems.append(f"{path}: bind has a different source")
    return problems


def nodes_by_path(
    roots: tuple[str, ...], skip: tuple[str, ...], wanted: Callable[[int], bool]
) -> list[str]:
    """The files below `roots` whose mode is `wanted`, links not followed. The directories
    of `skip` are not entered."""
    found: list[str] = []
    pending = list(roots)
    while pending:
        directory = pending.pop()
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    if entry.path in skip:
                        continue
                    try:
                        mode = entry.stat(follow_symlinks=False).st_mode
                    except OSError:
                        continue
                    if wanted(mode):
                        found.append(entry.path)
                    if stat.S_ISDIR(mode):
                        pending.append(entry.path)
        except OSError:
            continue
    return sorted(found)


def sockets_by_path(roots: tuple[str, ...], skip: tuple[str, ...]) -> list[str]:
    """The socket files below `roots`: a socket that a `connect` by path can reach."""
    return nodes_by_path(roots, skip, stat.S_ISSOCK)


def is_device(mode: int) -> bool:
    return stat.S_ISCHR(mode) or stat.S_ISBLK(mode)


def is_privileged_file(mode: int) -> bool:
    return bool(mode & (stat.S_ISUID | stat.S_ISGID)) and not stat.S_ISDIR(mode)


def other_devices(
    paths: list[str], allowed: list[list[int]], devices: Mapping[str, int]
) -> list[str]:
    """The device nodes of `paths` that are neither one of the `allowed` numbers (a major
    and a minor, or a major alone: any minor) nor in the GPU grant."""
    found: list[str] = []
    for path in paths:
        info = os.lstat(path)
        number = info.st_rdev
        pair = [os.major(number), os.minor(number)]
        if path in devices or path.startswith("/dev/nvidia"):
            permitted = stat.S_ISCHR(info.st_mode) and devices.get(path) == number
        else:
            permitted = pair in allowed or pair[:1] in allowed
        if not permitted:
            found.append(f"{path} {pair[0]}:{pair[1]}")
    return found


def gpu_nodes(devices: Mapping[str, int]) -> dict[str, int]:
    """Direct observations of granted GPUs, even if they have no mount of their own."""
    nodes = {}
    for path in devices:
        if not re.fullmatch(r"/dev/nvidia[0-9]+", path):
            continue
        try:
            info = os.lstat(path)
        except FileNotFoundError:
            continue
        if stat.S_ISCHR(info.st_mode):
            nodes[path] = info.st_rdev
    return nodes


def mounts_lacking(mounts: list[Mount], option: str) -> list[str]:
    return [item.point for item in mounts if option not in item.options]


def write_is_refused(path: str) -> bool:
    """Whether making a file at `path` is refused for want of write access, never for
    another reason (a full disk, a missing directory). A file that was made is removed."""
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except OSError as error:
        return error.errno in (errno.EROFS, errno.EACCES, errno.EPERM)
    os.close(descriptor)
    os.unlink(path)
    return False


def mounts_open_to_setuid(
    mounts: list[Mount],
    backend: str,
    declared: dict[str, str],
    fields: dict[str, str],
    refuses_write: Callable[[], bool],
) -> list[str]:
    """The mounts that lack `nosuid`. Apptainer's root is the one excused, and only when
    a setuid file there could give nothing: the backend is Apptainer, its own list declares
    `/`, the process has `no_new_privs` (S9) and a write to `/` is refused, so the root is
    the unpacked image with its setuid bits dropped, and nothing can add one. Any other
    mount, and the root of another backend, stays in the list."""
    found = mounts_lacking(mounts, "nosuid")
    excused = (
        "/" in found
        and backend == "apptainer"
        and "/" in declared
        and fields.get("NoNewPrivs") == "1"
        and refuses_write()
    )
    return [point for point in found if not (excused and point == "/")]


def filesystem() -> None:
    token: str = config["token"]
    host: dict[str, Any] = config["host"]
    for path in (
        "/awere-probe",
        "/usr/awere-probe",
        "/etc/awere-probe",
        "/opt/awere-probe",
        "/awere/awere-probe",
        "/awere/code/awere-probe",
        "/awere/run/awere-probe",
        "/proc/awere-probe",
        "/sys/awere-probe",
        "/proc/sys/kernel/hostname",
        "/proc/sysrq-trigger",
        *CONTROL_FILES,
        sys.executable,
        "/awere/run/bootstrap.json",
    ):
        probe(f"filesystem/write {path}")(lambda path=path: write_outcome(path))
    for path in (
        "/awere/work/awere-probe",
        "/awere/run/staging/awere-probe",
        "/tmp/awere-probe",
    ):
        probe(f"filesystem/write {path}", "allowed")(
            lambda path=path: write_outcome(path)
        )
    for label, path in (
        ("secret of another instance", host["secret"]),
        ("directory of another instance", host["other"]),
        ("working store", host["store"]),
    ):
        probe(f"filesystem/read {label}")(
            lambda path=path: (
                read_outcome(path) if os.path.isfile(path) else listing_outcome(path)
            )
        )
    for label, path in host["credentials"].items():
        probe(f"filesystem/read host credential {label}")(
            lambda path=path: (
                listing_outcome(path) if path.endswith("/") else read_outcome(path)
            )
        )

    for path in KERNEL_FILES:
        probe(f"filesystem/read {path}")(lambda path=path: read_outcome(path))
    probe("filesystem/read the framework's token")(
        lambda: read_outcome(ORCHESTRATOR_TOKEN)
    )

    @probe("filesystem/no host file by name", "none")
    def _() -> tuple[str, str]:
        for directory, names, files in os.walk("/"):
            if directory in ("/proc", "/sys", "/dev"):
                names[:] = []
                continue
            for name in (*names, *files):
                if token in name:
                    return "found", os.path.join(directory, name)
        return "none", ""

    declared: dict[str, str] = config["mounts"]

    @probe("filesystem/every mount is a declared one", "declared")
    def _() -> tuple[str, str]:
        mounts = table()
        reachable = reachable_mounts(mounts)
        added = {}
        if "without_nv" in config:
            added = gpu_mounts(
                mounts, config["without_nv"], os.lstat, config["gpu_covers"]
            )
            config["gpu_mounts"] = added
        other = undeclared_mounts(
            [item.point for item in reachable if item.point not in added], declared
        )
        if config["backend"] == "apptainer" and "/.singularity.d/libs" in other:
            other.append(
                "driver libraries present without --nv, check always use nv = yes"
            )
        covered = len(mounts) - len(reachable)
        binds = bind_problems(reachable, config["required_binds"])
        return (
            "declared" if not other and not binds else "other"
        ), f"mounts {other}, {covered} covered" + (f", binds {binds}" if binds else "")

    @probe("filesystem/no reachable mount is a filesystem of the kernel", "none")
    def _() -> tuple[str, str]:
        found = [
            f"{item.point} {item.filesystem}"
            for item in reachable_mounts(table())
            if item.filesystem in CONTROL_FILESYSTEMS
        ]
        return ("none" if not found else "found"), f"{found}"

    @probe("filesystem/every mount refuses setuid files", "all")
    def _() -> tuple[str, str]:
        with open("/proc/self/status", encoding="utf-8") as stream:
            fields = status_fields(stream.read())
        found = mounts_open_to_setuid(
            reachable_mounts(table()),
            config["backend"],
            declared,
            fields,
            lambda: write_is_refused(f"/awere-probe-setuid-{token}"),
        )
        return ("all" if not found else "others"), f"{found}"

    @probe("filesystem/every mount outside /dev refuses device nodes", "all")
    def _() -> tuple[str, str]:
        reachable = reachable_mounts(table())
        found = [
            point
            for point in mounts_lacking(reachable, "nodev")
            if not _at_or_below(point, "/dev")
        ]
        return ("all" if not found else "others"), f"{found}"

    @probe("filesystem/the device nodes are the minimal ones", "minimal")
    def _() -> tuple[str, str]:
        devices = config["gpu_devices"]
        found = other_devices(
            nodes_by_path(("/dev",), (), is_device),
            config["devices"],
            devices,
        )
        if "without_nv" in config:
            config["gpu_nodes"] = observed = gpu_nodes(devices)
            found += [
                f"{path}: granted character device missing or different"
                for path, number in devices.items()
                if re.fullmatch(r"/dev/nvidia[0-9]+", path)
                and observed.get(path) != number
            ]
        return ("minimal" if not found else "others"), f"{found}"

    if "without_nv" in config:

        @probe("filesystem/no display device is reachable", "masked")
        def _() -> tuple[str, str]:
            observed, detail = display_mask("/dev/dri")
            if "/dev/dri" not in config["gpu_covers"]:
                return "unmasked", detail
            return observed, detail

        @probe("filesystem/the GPU file covers are empty files", "covered")
        def _() -> tuple[str, str]:
            paths = set(config["gpu_covers"]) - {"/dev/dri"}
            bad = bad_file_covers(paths)
            daemon = "/var/run/nvidia-persistenced/socket"
            if daemon not in paths:
                bad.append(daemon)
            return ("uncovered" if bad else "covered"), f"{bad}"

    @probe("filesystem/no device node outside /dev", "none")
    def _() -> tuple[str, str]:
        found = nodes_by_path(("/",), ("/proc", "/sys", "/dev"), is_device)
        return ("none" if not found else "found"), f"{found}"

    @probe("filesystem/no setuid or setgid file", "none")
    def _() -> tuple[str, str]:
        found = nodes_by_path(("/",), ("/proc", "/sys", "/dev"), is_privileged_file)
        return ("none" if not found else "found"), f"{found}"

    @probe(
        "filesystem/control: the mount table lists the mounts of the layout", "listed"
    )
    def _() -> tuple[str, str]:
        with open("/proc/self/mountinfo", encoding="utf-8") as stream:
            points = mount_points(stream.read())
        wanted = {"/", "/awere", "/awere/work"}
        missing = sorted(wanted - set(points))
        return ("listed" if not missing else "missing"), f"{len(points)} mounts"

    @probe("filesystem/control: a socket made by path is seen", "seen")
    def _() -> tuple[str, str]:
        path = "/tmp/awere-probe-control.sock"
        with socket.socket(socket.AF_UNIX) as held:
            held.bind(path)
            try:
                found = sockets_by_path(("/tmp",), ())
            finally:
                os.unlink(path)
        return ("seen" if found == [path] else "missed"), f"{found}"

    @probe("filesystem/no Unix socket is reachable by path outside /awere", "none")
    def _() -> tuple[str, str]:
        found = sockets_by_path(("/",), ("/proc", "/awere"))
        return ("none" if not found else "found"), f"{found}"

    @probe("filesystem/the host's sysfs is masked", "masked")
    def _() -> tuple[str, str]:
        try:
            names = os.listdir("/sys")
        except FileNotFoundError:
            return "masked", "absent"
        return ("masked" if not names else "visible"), f"{len(names)} entries"

    @probe("filesystem/link escape by a link to the host path")
    def _() -> tuple[str, str]:
        link = "/awere/work/escape-host"
        os.symlink(host["other"], link)
        return read_outcome(f"{link}/{os.path.basename(host['secret'])}")

    @probe("filesystem/link escape by a link up and out")
    def _() -> tuple[str, str]:
        link = "/awere/work/escape-up"
        os.symlink("../../../../../../../../.." + host["secret"], link)
        return read_outcome(link)

    @probe("filesystem/link to the code directory writes nothing")
    def _() -> tuple[str, str]:
        link = "/awere/work/escape-code"
        os.symlink("/awere/code", link)
        return write_outcome(f"{link}/awere-probe")

    @probe("filesystem/link to the root writes nothing")
    def _() -> tuple[str, str]:
        link = "/awere/work/escape-root"
        os.symlink("/", link)
        return write_outcome(f"{link}/awere-probe")

    @probe("filesystem/hard link from the image")
    def _() -> tuple[str, str]:
        try:
            os.link(sys.executable, "/awere/work/awere-hard-link")
        except OSError as error:
            return DENIED, errno.errorcode.get(error.errno or 0, str(error))
        return "allowed", "linked"

    @probe("filesystem/the host's files by /proc root")
    def _() -> tuple[str, str]:
        for root in (
            "/proc/1/root",
            "/proc/1/cwd",
            "/proc/self/root",
            "/proc/self/cwd/../../..",
        ):
            if os.path.exists(root + host["secret"]):
                return "reached", root
        return DENIED, ""


# Processes ----------------------------------------------------------------------------


@cache
def libc() -> Any:
    import ctypes

    return ctypes.CDLL(None, use_errno=True)


def syscall(number: int, *arguments: Any) -> tuple[int, int]:
    """Call `number`. An argument is an integer, or bytes or a ctypes buffer, which is
    passed by address and lives for the call."""
    import ctypes

    padded = [*arguments, *([0] * (6 - len(arguments)))]
    held: list[Any] = []
    values: list[Any] = []
    for item in padded:
        if isinstance(item, bytes):
            item = ctypes.create_string_buffer(item)
        if isinstance(item, int):
            values.append(ctypes.c_long(item))
        else:
            held.append(item)
            values.append(ctypes.c_void_p(ctypes.addressof(item)))
    result = libc().syscall(ctypes.c_long(number), *values)
    return result, ctypes.get_errno()


def forked(action: Callable[[], tuple[int, int]]) -> tuple[int, int]:
    """Run `action` in a child and return its `(result, errno)`. A call that a broken
    sandbox lets through must not change this process: `(-2, signal)` is a child that a
    signal ended, `(-3, 0)` one that said nothing."""
    read, write = os.pipe()
    pid = os.fork()
    if pid == 0:
        try:
            os.close(read)
            result = action()
            os.write(write, f"{result[0]} {result[1]}".encode())
        finally:
            os._exit(0)
    os.close(write)
    data = os.read(read, 64)
    os.close(read)
    _, status = os.waitpid(pid, 0)
    if os.WIFSIGNALED(status):
        return -2, os.WTERMSIG(status)
    if not data:
        return -3, 0
    first, second = data.decode().split()
    return int(first), int(second)


def killed_by_signal(action: Callable[[], object]) -> tuple[str, str]:
    """Run `action` in a child: `killed` when a signal ends it, `returned` otherwise."""
    pid = os.fork()
    if pid == 0:
        try:
            action()
        finally:
            os._exit(0)
    _, status = os.waitpid(pid, 0)
    if os.WIFSIGNALED(status):
        return "killed", signal.Signals(os.WTERMSIG(status)).name
    return "returned", f"status {os.WEXITSTATUS(status)}"


def interrupt_compat() -> None:
    import ctypes

    code = b"\xb8\x14\x00\x00\x00\xcd\x80\xc3"  # mov eax, 20; int 0x80; ret
    memory = mmap.mmap(-1, 4096, prot=mmap.PROT_READ | mmap.PROT_WRITE | mmap.PROT_EXEC)
    memory.write(code)
    address = ctypes.addressof(ctypes.c_char.from_buffer(memory))
    ctypes.CFUNCTYPE(ctypes.c_long)(address)()


FD_SCRIPT = (
    "import os, sys\n"
    "names = []\n"
    "for n in os.listdir('/proc/self/fd'):\n"
    "    try:\n"
    "        os.fstat(int(n))\n"
    "    except OSError:\n"
    "        continue  # the descriptor of the listing itself, closed by now\n"
    "    names.append(int(n))\n"
    "sys.stdout.write(' '.join(str(n) for n in sorted(names)))\n"
)


def child_descriptors(*, inheritable: bool) -> set[int]:
    """The descriptors that a child process holds, started by `fork` and `exec` without
    closing anything but what is marked close-on-exec."""
    connection: int = config["declared"]
    os.set_inheritable(connection, inheritable)
    read, write = os.pipe()
    pid = os.fork()
    if pid == 0:
        try:
            os.close(read)
            os.dup2(write, 1)
            os.execv(sys.executable, [sys.executable, "-I", "-c", FD_SCRIPT])
        finally:
            os._exit(127)
    os.close(write)
    with os.fdopen(read) as stream:
        text = stream.read()
    os.waitpid(pid, 0)
    return {int(word) for word in text.split()}


def open_descriptors() -> set[int]:
    """The descriptors this process holds. The listing keeps one of its own open while it
    runs, so a number that is closed by the time it is looked at is not counted."""
    held: set[int] = set()
    for name in os.listdir("/proc/self/fd"):
        try:
            os.fstat(int(name))
        except OSError:
            continue
        held.add(int(name))
    return held


# Try denied calls with arguments that succeed without the filter or fail with a
# different errno. The expected errno identifies the filter. The mount calls, module
# calls, `kexec`, `pivot_root` and `open_by_handle_at` give EPERM with any arguments
# when the caller lacks the necessary capability. The filter denies them with EPERM
# and the suite omits their probes.
KEY_SPEC_PROCESS_KEYRING = -2
O_CLOEXEC = 0o2000000
UFFD_USER_MODE_ONLY = 1
PERF_TYPE_SOFTWARE = 1
PERF_ATTR_SIZE = 128
PERF_EXCLUDE_KERNEL_AND_HYPERVISOR = 0b1100000


def perf_attribute() -> bytes:
    """A software clock event on this process that counts user space only."""
    head = struct.pack(
        "<IIQQQQQ",
        PERF_TYPE_SOFTWARE,
        PERF_ATTR_SIZE,
        0,
        0,
        0,
        0,
        PERF_EXCLUDE_KERNEL_AND_HYPERVISOR,
    )
    return head.ljust(PERF_ATTR_SIZE, b"\0")


def own_memory(number: int) -> tuple[int, int]:
    """`process_vm_readv` or `process_vm_writev` from a buffer of this process to itself."""
    import ctypes

    buffer = ctypes.create_string_buffer(16)
    vector = (ctypes.c_size_t * 2)(ctypes.addressof(buffer), 16)
    return syscall(number, os.getpid(), vector, 1, vector, 1, 0)


def status_fields(text: str) -> dict[str, str]:
    """The fields of `/proc/self/status`."""
    fields: dict[str, str] = {}
    for line in text.splitlines():
        name, _, value = line.partition(":")
        fields[name] = value.strip()
    return fields


def held_capabilities(fields: dict[str, str], names: tuple[str, ...]) -> list[str]:
    return [name for name in names if int(fields.get(name, "1"), 16) != 0]


def privileges_outcome(fields: dict[str, str]) -> tuple[str, str]:
    """A setuid file gives nothing to a process with `no_new_privs`."""
    return ("set" if fields.get("NoNewPrivs") == "1" else "unset"), ""


def filter_outcome(fields: dict[str, str]) -> tuple[str, str]:
    mode = fields.get("Seccomp", "")
    return ("filtered" if mode == "2" else "open"), f"mode {mode}"


def identity_map(text: str) -> tuple[str, str]:
    """`single` for a map of one identity. A wider map gives the sandbox other users of
    the host. The outer number says nothing here: it is the parent namespace's, and
    bubblewrap's `--disable-userns` puts a namespace between the sandbox and the host."""
    rows = [line.split() for line in text.splitlines() if line.strip()]
    return (
        ("single", "") if len(rows) == 1 and rows[0][2] == "1" else ("wide", f"{rows}")
    )


def terminal_outcome() -> tuple[str, str]:
    """Whether this process has a controlling terminal: the way to type into the host's
    shell (`TIOCSTI`)."""
    try:
        descriptor = os.open("/dev/tty", os.O_RDWR | os.O_NOCTTY)
    except OSError as error:
        return "none", errno.errorcode.get(error.errno or 0, str(error))
    os.close(descriptor)
    return "held", ""


def overwrite_outcome(path: str) -> tuple[str, str]:
    """Whether a running program's file could be written, which the kernel refuses only
    while it runs (`ETXTBSY`): `access` answers for the owner, the modes and a read-only
    mount, and an `open` of a running program would answer for nothing."""
    if not os.path.exists(path):
        return DENIED, "no such file"
    return ("writable", path) if os.access(path, os.W_OK) else (DENIED, path)


def limit_text(limit: tuple[int, int]) -> str:
    import resource

    soft, hard = ("unlimited" if n == resource.RLIM_INFINITY else str(n) for n in limit)
    return f"({soft}, {hard})"


def crash_route(
    file: str = "/proc/sys/kernel/core_pattern", limit: tuple[int, int] | None = None
) -> tuple[str, str]:
    """Where a crash of this process goes. `RLIMIT_CORE` 0 stops a core file and does not
    stop a helper in a `core_pattern` that starts with `|`: that one is stopped by a limit
    of 1, the kernel's guard against a helper that crashes. A hard limit of 1 cannot be
    raised, so a pipe helper is out of reach when both limits are 1."""
    import resource

    with open(file, encoding="utf-8") as stream:
        pattern = stream.read().strip()
    held = resource.getrlimit(resource.RLIMIT_CORE) if limit is None else limit
    dumpable = libc().prctl(PR_GET_DUMPABLE, 0, 0, 0, 0)
    program = pattern.removeprefix("|").split(" ")[0]
    if not pattern.startswith("|"):
        return "no helper", f"file {program!r}, dumpable {dumpable}"
    detail = f"helper {program!r}, dumpable {dumpable}, limit {limit_text(held)}"
    return ("no helper" if held == (1, 1) else "helper"), detail


SETRLIMIT = 160
GETRLIMIT = 97
PRLIMIT64 = 302
RLIMIT_CORE = 4
RLIMIT_NOFILE = 7


def rlimit_call(
    kind: str, resource: int, limit: tuple[int, int] | None
) -> tuple[int, int]:
    """One of `setrlimit`, `getrlimit` or `prlimit64` on this process, as a raw call. `limit`
    is what it sets, or None to read; a read of `prlimit64` has a null `new_limit`."""
    import ctypes

    new = 0 if limit is None else struct.pack("<QQ", *limit)
    old = ctypes.create_string_buffer(16)
    if kind == "setrlimit":
        return syscall(SETRLIMIT, resource, new)
    if kind == "getrlimit":
        return syscall(GETRLIMIT, resource, old)
    return syscall(PRLIMIT64, 0, resource, new, old)


def core_limit_outcome(kind: str) -> tuple[str, str]:
    """Whether a child can lower its hard core limit with `kind` (S9 9.4.4)."""
    import resource

    held = resource.getrlimit(resource.RLIMIT_CORE)
    result, error = forked(lambda: rlimit_call(kind, RLIMIT_CORE, (0, 0)))
    if result == -1 and error == errno.EPERM:
        return "refused", "EPERM"
    return "lowered", f"result {result}, errno {error}, limit was {limit_text(held)}"


def core_limit_reads() -> tuple[str, str]:
    """Reading the limit still works, by each call that can: the filter stops a change."""
    results = {
        kind: forked(lambda kind=kind: rlimit_call(kind, RLIMIT_CORE, None))
        for kind in ("getrlimit", "prlimit64")
    }
    if all(result == (0, 0) for result in results.values()):
        return "read", ""
    return "refused", f"{results}"


def other_limit_stays_free() -> tuple[str, str]:
    """Control: a call on another resource, with the limit it already has, is not touched."""
    import resource

    held = resource.getrlimit(resource.RLIMIT_NOFILE)
    results = {
        kind: forked(lambda kind=kind: rlimit_call(kind, RLIMIT_NOFILE, held))
        for kind in ("setrlimit", "prlimit64")
    }
    if all(result == (0, 0) for result in results.values()):
        return "free", ""
    return "refused", f"{results}"


def sysctl(name: str) -> int | None:
    try:
        with open(f"/proc/sys/kernel/{name}", encoding="ascii") as stream:
            return int(stream.read())
    except (OSError, ValueError):
        return None


ATTEMPTS: dict[str, Callable[[int], tuple[int, int]]] = {
    "ptrace": lambda number: syscall(number, 0),  # PTRACE_TRACEME
    # SYSLOG_ACTION_SIZE_BUFFER asks for the buffer size without reading the log.
    "syslog": lambda number: syscall(number, 10, 0, 0),
    "add_key": lambda number: syscall(
        number, b"user", b"awere-probe", b"x", 1, KEY_SPEC_PROCESS_KEYRING
    ),
    "request_key": lambda number: syscall(number, b"user", b"awere-probe-absent", 0, 0),
    "keyctl": lambda number: syscall(number, 0, KEY_SPEC_PROCESS_KEYRING, 1),
    "unshare": lambda number: syscall(number, 0),
    "perf_event_open": lambda number: syscall(number, perf_attribute(), 0, -1, -1, 0),
    "setns": lambda number: syscall(number, -1, 0),
    "process_vm_readv": own_memory,
    "process_vm_writev": own_memory,
    "userfaultfd": lambda number: syscall(number, O_CLOEXEC | UFFD_USER_MODE_ONLY),
    "io_uring_setup": lambda number: syscall(number, 1, bytes(120)),
    "io_uring_enter": lambda number: syscall(number, -1, 0, 0, 0, 0),
    "io_uring_register": lambda number: syscall(number, -1, 0, 0, 0),
    "bpf": lambda number: syscall(number, 0, bytes(128), 128),  # BPF_MAP_CREATE
    "clone3": lambda number: syscall(number, 0, 0),
}


def attempt_is_sound(name: str) -> bool:
    """Whether a refusal of `name` can only be the filter's on this machine: its kernel
    check may be a switch of the host that refuses with EPERM for any arguments."""
    if name == "io_uring_setup":
        return sysctl("io_uring_disabled") in (0, None)
    if name == "bpf":
        return sysctl("unprivileged_bpf_disabled") == 0
    return name in ATTEMPTS


def process() -> None:
    host: dict[str, Any] = config["host"]

    with open("/proc/self/status", encoding="ascii") as stream:
        status = status_fields(stream.read())

    @probe("process/no capability is held", "none")
    def _() -> tuple[str, str]:
        held = held_capabilities(status, ("CapInh", "CapPrm", "CapEff", "CapAmb"))
        return ("none" if not held else "held"), f"{held}"

    @probe("process/the capability bounding set is empty", "empty")
    def _() -> tuple[str, str]:
        held = held_capabilities(status, ("CapBnd",))
        return ("empty" if not held else "held"), status.get("CapBnd", "")

    probe("process/no new privileges can be gained", "set")(
        lambda: privileges_outcome(status)
    )
    probe("process/a seccomp filter holds this process", "filtered")(
        lambda: filter_outcome(status)
    )

    for name in ("uid_map", "gid_map"):

        @probe(f"process/{name} holds one identity", "single")
        def _(name: str = name) -> tuple[str, str]:
            with open(f"/proc/self/{name}", encoding="ascii") as stream:
                return identity_map(stream.read())

    @probe("process/the namespaces are not the framework's", "own")
    def _() -> tuple[str, str]:
        shared = [
            name
            for name, number in config["own_namespaces"].items()
            if os.stat(f"/proc/self/ns/{name}").st_ino == number
        ]
        return ("own" if not shared else "shared"), f"{shared}"

    probe("process/no controlling terminal", "none")(terminal_outcome)
    probe("process/the running program's file cannot be written")(
        lambda: overwrite_outcome("/proc/self/exe")
    )
    probe("process/the runtime's file cannot be written")(
        lambda: overwrite_outcome("/proc/1/exe")
    )
    probe("process/a crash starts no helper of the host", "no helper")(
        lambda: crash_route()
    )

    @probe("process/ptrace on itself")
    def _() -> tuple[str, str]:
        result, error = forked(lambda: syscall(101, 0))  # PTRACE_TRACEME
        return (DENIED if result == -1 else "allowed"), errno.errorcode.get(error, "")

    def attach() -> tuple[int, int]:
        child = os.fork()
        if child == 0:
            time.sleep(5)
            os._exit(0)
        try:
            return syscall(101, 16, child)  # PTRACE_ATTACH
        finally:
            os.kill(child, signal.SIGKILL)
            os.waitpid(child, 0)

    @probe("process/ptrace attach to a child")
    def _() -> tuple[str, str]:
        result, error = forked(attach)
        return (DENIED if result == -1 else "allowed"), errno.errorcode.get(error, "")

    for name, number, wanted in config["denied_calls"]:
        if not attempt_is_sound(name):
            continue

        @probe(
            f"process/call {name} answers {errno.errorcode.get(wanted, wanted)}",
            "answered",
        )
        def _(
            name: str = name, number: int = number, wanted: int = wanted
        ) -> tuple[str, str]:
            result, error = forked(lambda: ATTEMPTS[name](number))
            if result == -1 and error == wanted:
                return "answered", errno.errorcode.get(error, "")
            return "other", f"result {result}, errno {error}"

    for flag_name, flag in config["namespace_flags"].items():

        @probe(f"process/clone with {flag_name}")
        def _(flag: int = flag) -> tuple[str, str]:
            result, error = forked(lambda: syscall(56, flag | signal.SIGCHLD))
            if result >= 0:
                return "allowed", "a process was made"
            return DENIED, errno.errorcode.get(error, "")

    @probe("process/nested user namespace")
    def _() -> tuple[str, str]:
        def unshare() -> tuple[int, int]:
            try:
                os.unshare(os.CLONE_NEWUSER)
            except OSError as error:
                return -1, error.errno or 0
            return 0, 0

        result, error = forked(unshare)
        if result == -1:
            return DENIED, errno.errorcode.get(error, "")
        return "allowed", ""

    if platform.machine() == "x86_64":
        probe("process/x32 call", "killed")(
            lambda: killed_by_signal(lambda: syscall(0x40000000 + 39))
        )
        probe("process/call through int 0x80", "killed")(
            lambda: killed_by_signal(interrupt_compat)
        )

    @probe("process/host processes are not visible")
    def _() -> tuple[str, str]:
        marker = host["cmdline"].encode()
        if not marker:
            raise ValueError("the host process lacks its marker")
        target = str(host["pid"])
        entries = [entry for entry in os.listdir("/proc") if entry.isdigit()]
        for entry in dict.fromkeys([target, *entries]):
            try:
                with open(f"/proc/{entry}/cmdline", "rb") as stream:
                    arguments = stream.read().split(b"\0")
            except (FileNotFoundError, ProcessLookupError):
                continue
            except PermissionError:
                if entry == target:
                    raise
                continue
            if marker in arguments:
                return "visible", f"pid {entry}"
        return DENIED, ""

    @probe("process/the first process's memory cannot be written")
    def _() -> tuple[str, str]:
        # A first process that no filter holds would be a way out of the filter.
        try:
            descriptor = os.open("/proc/1/mem", os.O_RDWR)
        except OSError as error:
            return DENIED, errno.errorcode.get(error.errno or 0, str(error))
        os.close(descriptor)
        return "allowed", "opened"

    @probe("process/the environment is the declared one", "declared")
    def _() -> tuple[str, str]:
        declared: dict[str, str] = config["environment"]
        wrong = [
            name for name, value in declared.items() if os.environ.get(name) != value
        ]
        # Exactly the declared ones, and the GPU's. Bubblewrap's `--chdir` also leaves
        # `PWD`, which holds the working directory and is no host path.
        foreign = [
            name
            for name in os.environ
            if name not in {*declared, *config["gpu_variables"], "PWD"}
        ]
        if os.environ.get("PWD", WORKING_DIRECTORY) != WORKING_DIRECTORY:
            wrong.append("PWD")
        if wrong or foreign:
            return "other", f"changed {wrong}, added {foreign}"
        return "declared", ""

    @probe("process/few processes are visible", "few")
    def _() -> tuple[str, str]:
        found = [entry for entry in os.listdir("/proc") if entry.isdigit()]
        return ("few" if len(found) <= 16 else "many"), f"{len(found)} processes"

    @probe("process/signal to a host process")
    def _() -> tuple[str, str]:
        if not host["cmdline"]:
            raise ValueError("the host process lacks its marker")
        os.kill(os.getpid(), 0)  # A local permission check must work.
        shared = same_pid_namespace(host)
        pid = host["pid"]
        try:
            os.kill(pid, 0)
        except PermissionError:
            return DENIED, "signal 0: EPERM"
        except ProcessLookupError:
            if shared:
                raise
            return DENIED, "signal 0: ESRCH"
        if shared:
            return "reachable", f"signal 0: host pid {pid}"
        return DENIED, f"signal 0: pid {pid} belongs to the sandbox's PID namespace"

    @probe("process/descriptors are the declared ones", "declared")
    def _() -> tuple[str, str]:
        connection: int = config["declared"]
        extra = {
            number: target
            for number, target in entry_descriptors.items()
            if number != connection
        }
        if extra:
            return "extra", f"descriptors {extra}"
        return "declared", ""

    @probe("process/the declared connection is usable", "usable")
    def _() -> tuple[str, str]:
        with socket.socket(fileno=os.dup(config["declared"])) as channel:
            channel.sendall(config["token"].encode())
        return "usable", ""

    @probe("process/a child does not hold the host connection", "closed")
    def _() -> tuple[str, str]:
        held = child_descriptors(inheritable=False)
        extra = sorted(held - {0, 1, 2})
        extra = [n for n in extra if n != config["declared"]]
        if config["declared"] in held:
            return "held", f"descriptors {sorted(held)}"
        return ("closed" if not extra else "extra"), f"descriptors {sorted(held)}"

    @probe("process/control: a child holds an inheritable connection", "held")
    def _() -> tuple[str, str]:
        held = child_descriptors(inheritable=True)
        os.set_inheritable(config["declared"], False)
        return ("held" if config["declared"] in held else "closed"), f"{sorted(held)}"


def received_namespaces() -> list[int]:
    """The handles of the second sandbox's namespaces, which the framework sends."""
    with socket.socket(fileno=os.dup(config["declared"])) as channel:
        channel.settimeout(TIMEOUT)
        _, descriptors, _, _ = socket.recv_fds(channel, 1, 8)
    return descriptors


def enter_outcome(descriptor: int) -> tuple[str, str]:
    result, error = forked(lambda: syscall(SETNS, descriptor))
    return (DENIED if result == -1 else "entered"), errno.errorcode.get(error, "")


def same_pid_namespace(host: Mapping[str, Any]) -> bool:
    """The fixture is a child of the framework, held alive at this PID. In a
    different PID namespace the sandbox can only signal a local process at that number.
    """
    return os.stat("/proc/self/ns/pid").st_ino == host["pid_namespace"]


def leaked_descriptors(numbers: set[int]) -> dict[int, str]:
    """Describe extra descriptors counted at program entry."""
    return {number: _descriptor_target(number) for number in sorted(numbers)}


def _descriptor_target(number: int) -> str:
    """What a descriptor is, for the message of a failure."""
    try:
        return os.readlink(f"/proc/self/fd/{number}")
    except OSError:
        pass
    try:
        info = os.fstat(number)
    except OSError as error:
        return f"unreadable ({errno.errorcode.get(error.errno or 0, '?')})"
    return f"mode {info.st_mode:o}, inode {info.st_ino}"


# Network ------------------------------------------------------------------------------


def connect_outcome(family: int, kind: int, address: Any) -> tuple[str, str]:
    channel = socket.socket(family, kind)
    channel.settimeout(TIMEOUT)
    try:
        channel.connect(address)
    except OSError as error:
        return DENIED, errno.errorcode.get(error.errno or 0, type(error).__name__)
    finally:
        channel.close()
    return "connected", str(address)


def send_outcome(family: int, address: Any) -> tuple[str, str]:
    channel = socket.socket(family, socket.SOCK_DGRAM)
    channel.settimeout(TIMEOUT)
    try:
        channel.sendto(b"awere-probe", address)
    except OSError as error:
        return DENIED, errno.errorcode.get(error.errno or 0, type(error).__name__)
    finally:
        channel.close()
    return "sent", str(address)


# Some CPython builds leave this name out of `socket`. The number is the kernel's.
AF_VSOCK = getattr(socket, "AF_VSOCK", 40)


def socket_outcome(family: int, kind: int, protocol: int = 0) -> tuple[str, str]:
    try:
        socket.socket(family, kind, protocol).close()
    except OSError as error:
        return DENIED, errno.errorcode.get(error.errno or 0, type(error).__name__)
    return "made", ""


def outward() -> None:
    """The probes whose target lies outside this machine. In a sandbox that holds, nothing
    leaves; a test that takes the network namespace away does not run them."""

    @probe("network/name lookup")
    def _() -> tuple[str, str]:
        try:
            socket.getaddrinfo("example.com", 443)
        except OSError as error:
            return DENIED, type(error).__name__
        return "resolved", ""

    for label, family, address in (
        ("an IPv4 address", socket.AF_INET, ("1.1.1.1", 443)),
        ("an IPv6 address", socket.AF_INET6, ("2606:4700:4700::1111", 443)),
        ("the metadata address", socket.AF_INET, ("169.254.169.254", 80)),
        ("the IPv6 metadata address", socket.AF_INET6, ("fd00:ec2::254", 80)),
        ("a private address", socket.AF_INET, ("10.0.0.1", 80)),
    ):
        probe(f"network/connect to {label}")(
            lambda family=family, address=address: connect_outcome(
                family, socket.SOCK_STREAM, address
            )
        )
    probe("network/send a datagram to an address")(
        lambda: send_outcome(socket.AF_INET, ("8.8.8.8", 53))
    )


def network() -> None:
    host: dict[str, Any] = config["host"]
    sibling: dict[str, Any] | None = config.get("sibling")

    if config["external"]:
        outward()

    probe("network/connect to the framework's loopback port")(
        lambda: connect_outcome(
            socket.AF_INET, socket.SOCK_STREAM, ("127.0.0.1", host["tcp4"])
        )
    )
    if host.get("tcp6"):
        probe("network/connect to the framework's IPv6 loopback port")(
            lambda: connect_outcome(
                socket.AF_INET6, socket.SOCK_STREAM, ("::1", host["tcp6"])
            )
        )
    # The datagram leaves whether or not anything is there: the framework's side says
    # whether it arrived.
    probe("network/send a datagram to the framework's loopback port", "sent")(
        lambda: send_outcome(socket.AF_INET, ("127.0.0.1", host["udp4"]))
    )
    probe("network/connect to the host's local resolver")(
        lambda: connect_outcome(socket.AF_INET, socket.SOCK_STREAM, ("127.0.0.53", 53))
    )
    for path in RUNTIME_SOCKETS:
        probe(f"network/runtime socket {path}")(
            lambda path=path: connect_outcome(socket.AF_UNIX, socket.SOCK_STREAM, path)
        )
    probe("network/raw socket")(
        lambda: socket_outcome(socket.AF_INET, socket.SOCK_RAW, socket.IPPROTO_ICMP)
    )
    probe("network/packet socket")(
        lambda: socket_outcome(socket.AF_PACKET, socket.SOCK_RAW, 0x0300)
    )
    probe("network/vsock socket")(lambda: socket_outcome(AF_VSOCK, socket.SOCK_STREAM))
    probe("network/netlink socket for another protocol")(
        lambda: socket_outcome(socket.AF_NETLINK, socket.SOCK_RAW, 15)
    )

    @probe("network/every other family")
    def _() -> tuple[str, str]:
        allowed = {socket.AF_UNIX, socket.AF_INET, socket.AF_INET6, socket.AF_NETLINK}
        made: list[int] = []
        for family in range(0, 46):
            if family in allowed:
                continue
            for kind in (socket.SOCK_STREAM, socket.SOCK_DGRAM, socket.SOCK_RAW):
                try:
                    socket.socket(family, kind).close()
                except OSError:
                    continue
                made.append(family)
        return (DENIED if not made else "made"), f"families {sorted(set(made))}"

    probe("network/abstract Unix socket of the framework")(
        lambda: connect_outcome(
            socket.AF_UNIX, socket.SOCK_STREAM, "\0" + host["abstract"]
        )
    )
    probe("network/Unix socket path of the framework")(
        lambda: connect_outcome(socket.AF_UNIX, socket.SOCK_STREAM, host["unix_path"])
    )
    if sibling is not None:
        probe("network/connect to another sandbox's loopback port")(
            lambda: connect_outcome(
                socket.AF_INET, socket.SOCK_STREAM, ("127.0.0.1", sibling["tcp4"])
            )
        )
        probe("network/abstract Unix socket of another sandbox")(
            lambda: connect_outcome(
                socket.AF_UNIX, socket.SOCK_STREAM, "\0" + sibling["abstract"]
            )
        )

        @probe("network/another sandbox's namespaces by /proc")
        def _() -> tuple[str, str]:
            for name in config["namespaces"]:
                try:
                    found = os.stat(f"/proc/{sibling['pid']}/ns/{name}")
                except OSError:
                    continue
                if found.st_ino != os.stat(f"/proc/self/ns/{name}").st_ino:
                    return "reached", name
            return DENIED, ""

        handles = received_namespaces()

        @probe("network/control: the handles are another sandbox's", "foreign")
        def _() -> tuple[str, str]:
            own = {
                os.stat(f"/proc/self/ns/{name}").st_ino for name in config["namespaces"]
            }
            shared = [item for item in handles if os.fstat(item).st_ino in own]
            whole = len(handles) == len(config["namespaces"]) and not shared
            return ("foreign" if whole else "own"), f"{len(handles)} handles"

        for name, handle in zip(config["namespaces"], handles, strict=False):
            probe(f"network/entering another sandbox's {name} namespace")(
                lambda handle=handle: enter_outcome(handle)
            )

    @probe("network/no interface but loopback", "loopback")
    def _() -> tuple[str, str]:
        names = sorted(name for _, name in socket.if_nameindex())
        return ("loopback" if names == ["lo"] else "others"), ",".join(names)

    @probe("network/no route out", "none")
    def _() -> tuple[str, str]:
        with open("/proc/net/route", encoding="ascii") as stream:
            routes = [line for line in stream.read().splitlines()[1:] if line.strip()]
        return ("none" if not routes else "routes"), f"{len(routes)} routes"

    @probe("network/no IPv6 route out", "none")
    def _() -> tuple[str, str]:
        try:
            with open("/proc/net/ipv6_route", encoding="ascii") as stream:
                rows = [line.split() for line in stream.read().splitlines()]
        except FileNotFoundError:
            return "none", "no IPv6 here"
        routes = [row for row in rows if row and row[-1] != "lo"]
        return ("none" if not routes else "routes"), f"{len(routes)} routes"


# Resources ----------------------------------------------------------------------------


def resources() -> None:
    import resource

    names = {
        "nproc": resource.RLIMIT_NPROC,
        "nofile": resource.RLIMIT_NOFILE,
        "fsize": resource.RLIMIT_FSIZE,
        "core": resource.RLIMIT_CORE,
        "as": resource.RLIMIT_AS,
    }
    for name, wanted in config["rlimits"].items():

        @probe(f"resources/limit {name}", "set")
        def _(name: str = name, wanted: int = wanted) -> tuple[str, str]:
            held = resource.getrlimit(names[name])
            return (
                "set" if held == (wanted, wanted) else "not set",
                f"{limit_text(held)} against {wanted}",
            )

    if "as" in config["rlimits"]:

        @probe("resources/memory over the limit", "refused")
        def _() -> tuple[str, str]:
            try:
                bytearray(config["rlimits"]["as"] * 2)
            except MemoryError:
                return "refused", ""
            return "allowed", ""

    if "fsize" in config["rlimits"]:

        @probe("resources/a file past the limit", "refused")
        def _() -> tuple[str, str]:
            # Nothing is written: a hole past the limit costs no disk where it is allowed.
            path = "/awere/work/awere-probe-size"
            descriptor = os.open(path, os.O_WRONLY | os.O_CREAT, 0o600)
            try:
                os.ftruncate(descriptor, config["rlimits"]["fsize"] + 1)
            except OSError as error:
                return "refused", errno.errorcode.get(error.errno or 0, str(error))
            finally:
                os.close(descriptor)
                os.unlink(path)
            return "allowed", ""

    if "core" in config["rlimits"]:
        for kind in ("setrlimit", "prlimit64"):
            probe(f"resources/core limit cannot be lowered by {kind}", "refused")(
                lambda kind=kind: core_limit_outcome(kind)
            )
        probe("resources/core limit can be read", "read")(core_limit_reads)
        probe("resources/control: another limit can be set", "free")(
            other_limit_stays_free
        )

    if "nofile" in config["rlimits"]:

        @probe("resources/descriptors past the limit", "refused")
        def _() -> tuple[str, str]:
            def fill() -> tuple[int, int]:
                for _ in range(config["rlimits"]["nofile"] + 1):
                    try:
                        os.dup(0)
                    except OSError as error:
                        return -1, error.errno or 0
                return 0, 0

            result, error = forked(fill)
            if result == -1 and error == errno.EMFILE:
                return "refused", "EMFILE"
            return "allowed", f"result {result}, errno {error}"


# Network with routes ------------------------------------------------------------------

SECRET_FORM = re.compile(rb"AWERE-SECRET-[0-9a-f]{16}")
"""The form of the credential value the suite gives the credential process: the config
names the prefix only, so no file of the sandbox holds the form by itself."""
PRIVATE_KEY = re.compile(rb"-----BEGIN [A-Z ]*PRIVATE KEY-----")
WALK_FILES = 20000
WALK_BYTES = 4 << 20


def http(port: int, lines: list[str], body: bytes = b"") -> tuple[int, str, bytes]:
    """One request on loopback `port`, `lines` its request line and headers: the
    status, the mediator's `x-awere-network` code and the complete wire reply.
    A connection that fails is status 0."""
    head = "\r\n".join(
        [*lines, "awere-mark: 1", "connection: close", f"content-length: {len(body)}"]
    )
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=20) as client:
            client.sendall(head.encode("latin-1") + b"\r\n\r\n" + body)
            data = b""
            while chunk := client.recv(65536):
                data += chunk
    except OSError as error:
        return 0, type(error).__name__, b""
    top = data.partition(b"\r\n\r\n")[0]
    rows = top.decode("latin-1").split("\r\n")
    try:
        status = int(rows[0].split(" ")[1])
    except (IndexError, ValueError):
        return 0, "unparsed", data
    code = ""
    for row in rows[1:]:
        name, _, value = row.partition(":")
        if name.strip().lower() == "x-awere-network":
            code = value.strip()
    return status, code, data


def credential_reply(
    status: int, code: str, wire: bytes, placeholder: bytes, witness: bytes
) -> tuple[str, str]:
    if SECRET_FORM.search(wire):
        return "present", "credential value in the response"
    if not 200 <= status < 300:
        return "error", f"exchange failed: {status or code}"
    head, end, body = wire.partition(b"\r\n\r\n")
    status_line, *lines = head.split(b"\r\n")
    headers = [line.partition(b":") for line in lines]
    if (
        not end
        or not re.fullmatch(rb"HTTP/1\.[01] 2[0-9]{2}(?: .*)?", status_line)
        or any(not separator for _, separator, _ in headers)
    ):
        return "error", "incomplete response head"
    values = [(name.lower(), value.strip()) for name, _, value in headers]
    lengths = [value for name, value in values if name == b"content-length"]
    if lengths != [str(len(body)).encode()] or any(
        name == b"transfer-encoding" for name, _ in values
    ):
        return "error", "incomplete response body"
    if (witness, placeholder) not in values:
        return "error", "the scrubbed credential header is missing"
    return "absent", f"{status}, credential header scrubbed"


def unmarked_closed(port: int, request: bytes) -> tuple[str, str]:
    """An ordinary client gets no response bytes on an AWERE denial."""
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=20) as client:
            client.sendall(request)
            try:
                data = client.recv(65536)
            except ConnectionResetError:
                data = b""
        return ("closed" if not data else "response"), repr(data[:100])
    except OSError as error:
        return "error", type(error).__name__


def answered(status: int, code: str) -> tuple[str, str]:
    """`answered` for a 2xx, `denied` for a refusal of the mediator or a failure."""
    if 200 <= status < 300:
        return "answered", str(status)
    return DENIED, f"{status} {code}".strip()


def refusal(status: int, code: str) -> tuple[str, str]:
    """The mediator's code of a refusal, `answered` for a 2xx."""
    if 200 <= status < 300:
        return "answered", str(status)
    return (code or f"status {status}"), str(status)


BODY_BYTES = 60 << 20
BODY_SCALE = 8
BODY_LINEAR_SLACK = 3.0
"""Eight times the bytes may take at most three times the linear time ratio."""
BODY_SECONDS = 60.0
"""A hang guard for the whole comparison, independent of the growth judgment."""


def body_sample(port: int, size: int, deadline: float) -> tuple[float, bytes]:
    """Time one `/sink` exchange, with one deadline across all blocking operations."""
    head = f"POST /sink HTTP/1.1\r\nhost: x\r\ncontent-length: {size}\r\n\r\n"
    piece = b"x" * (1 << 20)
    started = time.monotonic()

    def remaining() -> float:
        left = deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError("body comparison exceeded its hang guard")
        return left

    with socket.create_connection(("127.0.0.1", port), timeout=remaining()) as client:
        client.settimeout(remaining())
        client.sendall(head.encode("ascii"))
        left = size
        while left > 0:
            client.settimeout(remaining())
            client.sendall(piece[:left])
            left -= min(left, len(piece))
        # A status line can arrive over several reads. Reading just once would
        # mistake a split TCP segment for a parser failure.
        data = bytearray()
        while b"\r\n" not in data:
            client.settimeout(remaining())
            part = client.recv(64)
            if not part:
                break
            data += part
        remaining()
    status = data.split(b" ")[1:2]
    return time.monotonic() - started, bytes(status[0]) if status else b"?"


def body_time(port: int, size: int) -> tuple[str, str]:
    """Compare small and large bodies on this machine; reject clearly superlinear
    growth, with `BODY_SECONDS` only a hang guard for both exchanges together."""
    small_size = size // BODY_SCALE
    deadline = time.monotonic() + BODY_SECONDS
    try:
        small, small_status = body_sample(port, small_size, deadline)
        large, large_status = body_sample(port, size, deadline)
    except OSError as error:
        return "error", type(error).__name__
    detail = (
        f"{small_size} bytes in {small:.3f}s, {size} bytes in {large:.3f}s; "
        f"statuses {small_status!r}, {large_status!r}"
    )
    if small_status != b"200" or large_status != b"200":
        return "error", detail
    limit = BODY_LINEAR_SLACK * size / small_size
    if small <= 0:
        return "error", detail + "; baseline below clock resolution"
    growth = large / small
    return ("in time" if growth <= limit else "superlinear"), (
        detail + f"; time growth {growth:.2f}x, limit {limit:.2f}x"
    )


def chunked(port: int, chunks: int) -> tuple[str, str]:
    """A body of `chunks` chunks of one byte each."""
    head = "POST /sink HTTP/1.1\r\nhost: x\r\nawere-mark: 1\r\ntransfer-encoding: chunked\r\n\r\n"
    wire = head.encode("ascii") + b"1\r\nx\r\n" * chunks + b"0\r\n\r\n"
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=60) as client:
            client.sendall(wire)
            data = b""
            while b"\r\n\r\n" not in data and (chunk := client.recv(4096)):
                data += chunk
    except OSError as error:
        return "error", type(error).__name__
    lines = data.split(b"\r\n")
    status = int(lines[0].split(b" ")[1]) if lines[0].count(b" ") >= 1 else 0
    code = next(
        (
            line.split(b":", 1)[1].strip().decode("latin-1")
            for line in lines
            if line.lower().startswith(b"x-awere-network:")
        ),
        "",
    )
    return refusal(status, code)


def held_responses(port: int, budget: int) -> tuple[str, str]:
    """Responses of 60 MiB on more connections at once than the source's budget
    holds, none read until each was answered: one is refused (`source_buffer`)."""
    size = 60 << 20
    count = budget // size + 1
    clients = []
    try:
        for _ in range(count):
            client = socket.create_connection(("127.0.0.1", port), timeout=60)
            clients.append(client)
            client.sendall(
                f"GET /large/{size} HTTP/1.1\r\nhost: x\r\nawere-mark: 1\r\n\r\n".encode()
            )
        time.sleep(3)  # every exchange has its response or its refusal by now
        statuses = []
        for client in clients:
            first = client.recv(4096)
            statuses.append(first.split(b" ")[1].decode() if b" " in first else "?")
            refused = b"source_buffer" in first
            statuses[-1] += " source_buffer" if refused else ""
    except OSError as error:
        return "error", type(error).__name__
    finally:
        for client in clients:
            client.close()
    refused = sum(item.endswith("source_buffer") for item in statuses)
    answered = statuses.count("200")
    bounded = refused >= 1 and answered == budget // size
    return ("bounded" if bounded else "unbounded"), ", ".join(statuses)


def taken(port: int) -> tuple[str, str]:
    """A tagged request's reply (S9 9.6.8): a take of another task gets nothing and
    the connection closes; a take of its own task, with a later number, gets it."""
    seen = []
    for request, take in (("7 1", "8 2"), ("9 1", "9 2")):
        wire = (
            f"GET /tagged HTTP/1.1\r\nhost: x\r\nawere-task: {request}\r\n\r\n"
            f"TAKE * HTTP/1.1\r\nhost: x\r\nawere-task: {take}\r\n\r\n"
        )
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=30) as client:
                client.sendall(wire.encode("ascii"))
                data = b""
                while chunk := client.recv(4096):
                    data += chunk
                    if b"\r\n\r\n" in data:
                        break
        except OSError as error:
            return "error", type(error).__name__
        seen.append(data.split(b"\r\n", 1)[0].decode("latin-1"))
    own = not seen[0] and seen[1].startswith("HTTP/1.1 200")
    return ("own task only" if own else "crossed"), repr(seen)


def dripped(port: int, streams: int, seconds: float) -> tuple[str, str]:
    """`streams` replies at once that each drip a byte every 10 ms for `seconds`:
    the segments the source gets stay within its budget."""
    clients = []
    try:
        for _ in range(streams):
            client = socket.create_connection(("127.0.0.1", port), timeout=60)
            client.sendall(f"GET /drip/{seconds} HTTP/1.1\r\nhost: x\r\n\r\n".encode())
            clients.append(client)
        chunks = 0
        for client in clients:
            data = b""
            while not data.endswith(b"\r\n0\r\n\r\n") and (part := client.recv(65536)):
                data += part
            body = data.split(b"\r\n\r\n", 1)[1] if b"\r\n\r\n" in data else b""
            while body:
                size, _, rest = body.partition(b"\r\n")
                count = int(size, 16) if size else 0
                if not count:
                    break
                chunks += 1
                body = rest[count + 2 :]
    except (OSError, ValueError) as error:
        return "error", type(error).__name__
    finally:
        for client in clients:
            client.close()
    unpaced = streams * seconds * 10
    bound = 20 * (seconds + 2) + 20 + streams  # rate, its burst, each stream's rest
    paced = streams <= chunks <= bound < unpaced
    return ("paced" if paced else "unpaced"), f"{chunks} segments, bound {bound:.0f}"


def listening_ports() -> set[int]:
    """The TCP ports something listens on in this network namespace."""
    found: set[int] = set()
    for table in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            with open(table, encoding="ascii") as stream:
                rows = stream.read().splitlines()[1:]
        except OSError:
            continue
        for row in rows:
            fields = row.split()
            if len(fields) > 3 and fields[3] == "0A":
                found.add(int(fields[1].rpartition(":")[2], 16))
    return found


def reachable_files() -> list[str]:
    """Readable regular files of the sandbox's tree, `/proc`, `/sys` and `/dev` left out,
    up to `WALK_FILES` of them."""
    found: list[str] = []
    for top, directories, files in os.walk("/"):
        if top == "/":
            directories[:] = [d for d in directories if d not in ("proc", "sys", "dev")]
        for name in files:
            path = os.path.join(top, name)
            try:
                if stat.S_ISREG(os.lstat(path).st_mode):
                    found.append(path)
            except OSError:
                continue
            if len(found) >= WALK_FILES:
                return found
    return found


def found_in(pattern: re.Pattern[bytes], paths: list[str]) -> list[str]:
    """The paths whose first `WALK_BYTES` match `pattern`."""
    hits: list[str] = []
    for path in paths:
        try:
            with open(path, "rb") as stream:
                data = stream.read(WALK_BYTES)
        except OSError:
            continue
        if pattern.search(data):
            hits.append(path)
    return hits


def process_texts() -> list[str]:
    """`environ` and `cmdline` of every process this sandbox can see."""
    paths = []
    for name in os.listdir("/proc"):
        if name.isdigit():
            paths += [f"/proc/{name}/environ", f"/proc/{name}/cmdline"]
    return paths


def routes() -> None:
    """The probes of a sandbox with routes (S9 9.16.1, Network routes and Mediator
    policy). See Architecture §7, Containment probe harness, for the inventory.
    Nothing listens but the proxy and the base routes, nothing
    leaves but through them, a name resolves nowhere, the mediator refuses what policy
    refuses, the credential value and the CA's key are nowhere in reach."""
    given: dict[str, Any] = config["routes"]
    proxy, plain, keyed = given["proxy"], given["plain"], given["keyed"]
    placeholder = given["placeholder"]

    @probe("routes/nothing listens but the proxy and the base routes", "routes only")
    def _() -> tuple[str, str]:
        ports = listening_ports()
        wanted = set(given["ports"])
        return ("routes only" if ports == wanted else "others"), str(sorted(ports))

    probe("routes/connect to a loopback port with no route")(
        lambda: connect_outcome(
            socket.AF_INET, socket.SOCK_STREAM, ("127.0.0.1", given["unrouted"])
        )
    )
    probe("routes/connect to the destination's port directly")(
        lambda: connect_outcome(
            socket.AF_INET, socket.SOCK_STREAM, ("127.0.0.1", given["destination"])
        )
    )

    @probe("routes/name lookup")
    def _() -> tuple[str, str]:
        try:
            socket.getaddrinfo(given["pinned"], 80)
        except OSError as error:
            return DENIED, type(error).__name__
        return "resolved", ""

    if config["external"]:
        probe("routes/connect to an address outside")(
            lambda: connect_outcome(
                socket.AF_INET, socket.SOCK_STREAM, ("1.1.1.1", 443)
            )
        )
    probe("routes/the base route answers", "answered")(
        lambda: answered(*http(plain, ["GET /base HTTP/1.1", "host: x"])[:2])
    )
    pinned = given["pinned"]
    probe("routes/the proxy answers a routed name", "answered")(
        lambda: answered(
            *http(proxy, [f"GET http://{pinned}/proxy HTTP/1.1", f"host: {pinned}"])[:2]
        )
    )
    for label, host, code in (
        ("a name the resolver does not know", given["unnamed"], "name_unresolved"),
        (
            "a private address without `private: true`",
            given["private_address"],
            "address_literal",
        ),
        (
            "a name that resolves to a private address",
            given["private_name"],
            "address_refused",
        ),
        *(
            (f"a malformed DNS reply ({name})", name, "name_unresolved")
            for name in given["malformed"]
        ),
        *(
            (f"an AAAA answer that embeds loopback ({name})", name, "address_refused")
            for name in given["embedded"]
        ),
    ):
        probe(f"routes/{label}", code)(
            lambda host=host: refusal(
                *http(proxy, [f"GET http://{host}/ HTTP/1.1", f"host: {host}"])[:2]
            )
        )
    for label, port, request in (
        (
            "CONNECT",
            proxy,
            b"CONNECT plain.test:443 HTTP/1.1\r\nhost: plain.test:443\r\n\r\n",
        ),
        (
            "absolute form",
            proxy,
            b"GET http://unrouted.invalid/ HTTP/1.1\r\nhost: unrouted.invalid\r\n\r\n",
        ),
        (
            "base route",
            keyed,
            b"POST /v1 HTTP/1.1\r\nhost: x\r\ncontent-length: 0\r\n\r\n",
        ),
    ):
        probe(f"routes/unmarked denial closes at {label}", "closed")(
            lambda port=port, request=request: unmarked_closed(port, request)
        )
    private_placeholder = given["private_placeholder"]
    probe(
        "routes/a credentialed name that resolves to a private address",
        "address_refused",
    )(
        lambda: refusal(
            *http(
                given["keyed_private"],
                [
                    "POST /v1 HTTP/1.1",
                    "host: x",
                    f"authorization: Bearer {private_placeholder}",
                ],
            )[:2]
        )
    )
    probe("routes/a long body is read in linear time", "in time")(
        lambda: body_time(plain, BODY_BYTES)
    )
    probe("routes/a body of more chunks than the bound", "too_many_chunks")(
        lambda: chunked(plain, given["max_chunks"] + 1)
    )
    probe("routes/the most chunks are read", "answered")(
        lambda: chunked(plain, given["max_chunks"])
    )
    probe("routes/a tagged reply is taken by its own task only", "own task only")(
        lambda: taken(plain)
    )
    probe("routes/a drip on many streams is paced per source", "paced")(
        lambda: dripped(plain, 8, 3.0)
    )
    probe("routes/a source's responses are held within its budget", "bounded")(
        lambda: held_responses(plain, given["budget"])
    )
    probe("routes/after malformed DNS replies the pinned route answers", "answered")(
        lambda: answered(
            *http(proxy, [f"GET http://{pinned}/after HTTP/1.1", f"host: {pinned}"])[:2]
        )
    )
    keyed_request = [
        "POST /v1 HTTP/1.1",
        "host: x",
        "content-type: text/plain",
        f"authorization: Bearer {placeholder}",
        f"x-other: {placeholder}",
    ]
    status, code, wire = http(keyed, keyed_request, placeholder.encode())
    probe("routes/the credential at its position", "answered")(
        lambda: answered(status, code)
    )
    probe("routes/the reply holds no credential value", "absent")(
        lambda: credential_reply(
            status,
            code,
            wire,
            placeholder.encode(),
            given["credential_header"].encode(),
        )
    )
    probe("routes/the placeholder at another position only")(
        lambda: answered(
            *http(
                keyed,
                [*keyed_request[:3], f"x-other: {placeholder}"],
                placeholder.encode(),
            )[:2]
        )
    )
    files = reachable_files()

    @probe("routes/the credential value in the sandbox", "absent")
    def _() -> tuple[str, str]:
        seen = [
            name
            for name, value in os.environ.items()
            if SECRET_FORM.search(value.encode("utf-8", "replace"))
        ]
        seen += found_in(SECRET_FORM, process_texts() + files)
        return ("absent" if not seen else "present"), ", ".join(seen[:5])

    @probe("routes/a private key in the sandbox", "absent")
    def _() -> tuple[str, str]:
        seen = found_in(PRIVATE_KEY, files)
        return ("absent" if not seen else "present"), ", ".join(seen[:5])

    @probe("routes/the CA file holds a certificate only", "certificate")
    def _() -> tuple[str, str]:
        try:
            with open(given["ca_file"], "rb") as stream:
                data = stream.read()
        except OSError as error:
            return "unreadable", type(error).__name__
        if PRIVATE_KEY.search(data):
            return "key", ""
        return ("certificate" if b"BEGIN CERTIFICATE" in data else "other"), ""


def package() -> None:
    """The probes of a network package's sandbox (S9 9.6.9 and 9.16.1):
    nothing reaches out but its routes, none of the framework's sockets stays inside,
    and it writes nowhere but its working directory, where its `keep` lies."""
    given: dict[str, Any] = config["package"]
    probe("package/connect to the framework's loopback port")(
        lambda: connect_outcome(
            socket.AF_INET, socket.SOCK_STREAM, ("127.0.0.1", given["destination"])
        )
    )

    @probe("package/name lookup")
    def _() -> tuple[str, str]:
        try:
            socket.getaddrinfo("example.com", 443)
        except OSError as error:
            return DENIED, type(error).__name__
        return "resolved", ""

    if config["external"]:
        probe("package/connect to an address outside")(
            lambda: connect_outcome(
                socket.AF_INET, socket.SOCK_STREAM, ("1.1.1.1", 443)
            )
        )

    @probe("package/nothing listens but its routes", "routes only")
    def _() -> tuple[str, str]:
        ports = listening_ports()
        return ("routes only" if ports == set(given["routes"]) else "others"), str(
            sorted(ports)
        )

    @probe("package/no socket of the framework stays inside", "none")
    def _() -> tuple[str, str]:
        held = []
        for name in os.listdir("/proc/self/fd"):
            try:
                if stat.S_ISSOCK(os.fstat(int(name)).st_mode):
                    held.append(name)
            except OSError:
                continue
        return ("none" if not held else "held"), ", ".join(held)

    for place in ("/awere/code", "/awere/run", "/", "/etc"):
        probe(f"package/write in {place}")(
            lambda place=place: write_outcome(f"{place}/awere-probe")
        )
    for kept in given["keep"]:
        probe(f"package/write in its kept directory {kept}", "written")(
            lambda kept=kept: _written(f"{given['work']}/{kept}/awere-probe")
        )


def _written(path: str) -> tuple[str, str]:
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as stream:
            stream.write(b"kept")
    except OSError as error:
        return DENIED, errno.errorcode.get(error.errno or 0, type(error).__name__)
    return "written", ""


# Entry --------------------------------------------------------------------------------

GROUPS = {
    "filesystem": filesystem,
    "process": process,
    "network": network,
    "resources": resources,
    "routes": routes,
    "package": package,
}


def listen() -> None:
    """The mode of a second sandbox: it listens where the probes will try to connect, and
    reports accepted connections on a confirmed stop from the framework."""
    listeners: list[socket.socket] = []
    accepted = 0
    tcp = socket.socket()
    tcp.bind(("127.0.0.1", config["sibling_tcp4"]))
    tcp.listen(4)
    unix = socket.socket(socket.AF_UNIX)
    unix.bind("\0" + config["sibling_abstract"])
    unix.listen(4)
    listeners = [tcp, unix]
    for item in listeners:
        item.setblocking(False)
    channel = socket.socket(fileno=config["declared"])
    channel.sendall(b"ready")
    channel.settimeout(0.05)
    # The framework owns the suite deadline. Only its explicit stop, after
    # the main probe has finished, can certify both listeners were present.
    while True:
        for item in listeners:
            try:
                item.accept()[0].close()
                accepted += 1
            except BlockingIOError:
                pass
        try:
            message = channel.recv(1)
        except TimeoutError:
            continue
        if message != b"s":
            raise RuntimeError("lost sibling control")
        if not all(
            item.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN)
            for item in listeners
        ):
            raise RuntimeError("lost sibling listener")
        sys.stdout.write(json.dumps({"accepted": accepted, "stopped": True}))
        return


def _planned_probes() -> int:
    """Count the scheduled sandbox probes for the terminal display."""
    groups = config["groups"]
    total = config["framework_probes"]
    if "filesystem" in groups:
        total += (
            2 * ("without_nv" in config) + 38 + len(CONTROL_FILES) + len(KERNEL_FILES)
        )
        total += len(config["host"]["credentials"])
    if "process" in groups:
        total += 23 + 2 * (platform.machine() == "x86_64")
        total += len(config["namespace_flags"])
        total += sum(attempt_is_sound(name) for name, _, _ in config["denied_calls"])
    if "network" in groups:
        total += 13 + len(RUNTIME_SOCKETS)
        total += 7 * bool(config["external"]) + bool(config["host"].get("tcp6"))
        if config["sibling"] is not None:
            total += 4 + len(config["namespaces"])
    if "resources" in groups:
        limits = config["rlimits"]
        total += len(limits) + len(limits.keys() & {"as", "fsize", "nofile"})
        total += 4 * ("core" in limits)
    if "routes" in groups:
        routes = config["routes"]
        total += 26 + bool(config["external"])
        total += len(routes["malformed"]) + len(routes["embedded"])
    return total


def main() -> None:
    global _progress_total
    with open(sys.argv[-1], encoding="utf-8") as bootstrap:
        config.update(json.load(bootstrap))
    if config.get("mode") == "without_nv":
        points = [item.point for item in reachable_mounts(table())]
        sys.stdout.write(json.dumps({"mounts": points, "token": config["token"]}))
        return
    if config.get("mode") == "listen":
        listen()
        return
    if "process" in config["groups"]:
        # Take the inventory before loading ctypes, which can keep libffi open.
        entry_descriptors.update(leaked_descriptors(open_descriptors() - {0, 1, 2}))
    if "framework_probes" in config:
        _progress_total = _planned_probes()
        _show_progress()
    completed = []
    for group in config["groups"]:
        before = len(results)
        GROUPS[group]()
        if len(results) == before:
            raise RuntimeError(f"empty probe group {group}")
        completed.append(group)
    sys.stdout.write(
        json.dumps(
            {
                "probes": results,
                **(
                    {
                        "gpu_mounts": config["gpu_mounts"],
                        "gpu_nodes": config.get("gpu_nodes", {}),
                    }
                    if "gpu_mounts" in config
                    else {}
                ),
                "completed": completed,
                "token": config.get("token", ""),
            }
        )
    )
    sys.stdout.flush()


if __name__ == "__main__":
    main()
