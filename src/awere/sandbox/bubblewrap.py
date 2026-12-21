"""The bubblewrap backend (S9 9.4.4).

`command` writes the profile and `check_command` independently verifies every
command against the backend rules of S9 9.4.4. A run spec's and a manifest's
values reach `argv` only as arguments of options that take them, and the program is a
path below `/awere/code`, so no value can be read as an option.

On bubblewrap 0.11.1, `/awere` is
a tmpfs, made read-only when its mount points exist: an empty directory under a read-only
root cannot take `/awere/code`, and this also hides whatever an image holds there. A data
mount whose place an image lacks needs a root that can be written while it is built, so
`_root` then assembles the root from the image's entries on bubblewrap's own tmpfs root,
and that root is made read-only too.
"""

from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
from collections.abc import Mapping
from pathlib import Path

from awere.sandbox import frame, seccomp
from awere.sandbox.backend import (
    Availability,
    Capabilities,
    CommandRefused,
    SandboxCommand,
    Slot,
    below_own,
    check_source,
    security_modules,
)
from awere.sandbox.profile import ROOT, SandboxProfile, image_file, listen_arguments

_ISOLATION = (
    "--unshare-user",
    "--disable-userns",
    "--unshare-pid",
    "--unshare-ipc",
    "--unshare-uts",
    "--unshare-cgroup",
    "--unshare-net",
    "--new-session",
    "--die-with-parent",
)
_FLAGS = frozenset({"--clearenv", *_ISOLATION})
"""The options without an argument that a command may hold. All of them are required."""
_ARGUMENTS = {
    "--cap-drop": 1,
    "--seccomp": 1,
    "--info-fd": 1,
    "--block-fd": 1,
    "--ro-bind": 2,
    "--bind": 2,
    "--proc": 1,
    "--dev": 1,
    "--tmpfs": 1,
    "--size": 1,
    "--dir": 1,
    "--symlink": 2,
    "--remount-ro": 1,
    "--chdir": 1,
    "--setenv": 2,
}
"""The options with arguments that a command may hold. There is no `--cap-add`, no
`--dev-bind`, no `--share-net`, no `--bind-try` and no `--unsetenv`, among others."""
_TRIAL_TIMEOUT = 30
_VERSION_LINE = re.compile(r"bubblewrap (\S+)")


def check_command(argv: tuple[str | Slot, ...], own: str) -> None:
    """Read a command with the allow-list of this file.

    Raises:
        CommandRefused: an option is not on the list, an isolation option is missing, a
            capability is kept, `/` or a directory outside `own` is bound writable, `/`
            of the host or one of its kernel's places is bound, by any spelling, or the
            program is not below `/awere`.
    """
    seen: set[str] = set()
    position = 1
    while position < len(argv):
        option = argv[position]
        if not isinstance(option, str) or not option.startswith("--"):
            break
        seen.add(option)
        position += 1
        if option in _FLAGS:
            continue
        if option not in _ARGUMENTS:
            raise CommandRefused(f"the option {option} may not be in a command")
        values = argv[position : position + _ARGUMENTS[option]]
        position += _ARGUMENTS[option]
        _check_option(option, values, own)
        if option == "--size" and (
            position >= len(argv) or argv[position] != "--tmpfs"
        ):
            raise CommandRefused("--size must precede --tmpfs")
    missing = _FLAGS - seen
    if missing or "--seccomp" not in seen or "--cap-drop" not in seen:
        raise CommandRefused(f"the command lacks {sorted(missing) or 'a filter'}")
    program = argv[position] if position < len(argv) else ""
    if program == frame.STAGE_PATH:
        program = _check_listen(argv[position + 1 :])
    if not isinstance(program, str) or not program.startswith(ROOT + "/"):
        raise CommandRefused(f"the program {program!r} is not below {ROOT}")


_PORTS = re.compile(
    r"[1-9][0-9]{0,4}(,[1-9][0-9]{0,4})*(\+[1-9][0-9]{0,4})?|\+[1-9][0-9]{0,4}"
)


def _check_listen(rest: tuple[str | Slot, ...]) -> str | Slot:
    """`listen CONTROL PORTS -- HOST ...` after the stage; the host."""
    if len(rest) < 5 or rest[0] != "listen" or rest[3] != "--":
        raise CommandRefused("the stage of bubblewrap takes `listen CONTROL PORTS --`")
    control, ports = rest[1], rest[2]
    if not isinstance(control, str) or not control.isdigit():
        raise CommandRefused(f"{control!r} is not a descriptor")
    if not isinstance(ports, str) or not _PORTS.fullmatch(ports):
        raise CommandRefused(f"{ports!r} are not ports")
    return rest[4]


def _check_option(option: str, values: tuple[str | Slot, ...], own: str) -> None:
    if option == "--size" and (
        len(values) != 1
        or not isinstance(values[0], str)
        or re.fullmatch(r"[1-9][0-9]{0,18}", values[0]) is None
    ):
        raise CommandRefused("--size requires a positive byte count")
    if option == "--cap-drop" and values != ("ALL",):
        raise CommandRefused(f"--cap-drop {values[0]}: every capability is dropped")
    if option in ("--bind", "--ro-bind"):
        source, target = values
        if not isinstance(source, str) or not isinstance(target, str):
            raise CommandRefused(f"{option} takes paths")
        real = check_source(source, target)
        if option == "--bind" and not below_own(real, own):
            raise CommandRefused(f"{source} is writable and outside {own}")
        if option == "--bind" and target == "/":
            raise CommandRefused(f"{source} would be a writable root")


APPARMOR_USERNS = Path("/proc/sys/kernel/apparmor_restrict_unprivileged_userns")
APPARMOR_PROFILES = Path("/etc/apparmor.d")


def apparmor_userns_cause(
    executable: str,
    sysctl: Path = APPARMOR_USERNS,
    profiles: Path = APPARMOR_PROFILES,
) -> str | None:
    """The cause of a refused user namespace that AppArmor explains: the sysctl is 1
    and no profile names the program (Ubuntu 24.04 ships one for few programs). None
    when the sysctl is not 1 or a profile names `executable`."""
    try:
        if sysctl.read_text().strip() != "1":
            return None
    except OSError:
        return None
    names = {executable, os.path.realpath(executable)}
    try:
        for profile in profiles.iterdir():
            try:
                text = profile.read_text()
            except (OSError, UnicodeDecodeError):
                continue
            if any(name in text for name in names):
                return None
    except OSError:
        pass
    return (
        "the cause is probably `kernel.apparmor_restrict_unprivileged_userns` = 1 with"
        f" no AppArmor profile for {os.path.realpath(executable)}, which a site change"
        " fixes: an AppArmor profile for bwrap that allows `userns`, or the sysctl set"
        " to 0; the Apptainer backend needs none of this where it has a profile"
    )


class Bubblewrap:
    """Rootless bubblewrap. `executable` is found on `PATH` when it is not given."""

    name = "bubblewrap"
    levels = frozenset({"L2"})
    own_namespaces = frozenset({"user", "mnt", "pid", "net", "ipc", "uts", "cgroup"})

    def __init__(self, executable: str | None = None) -> None:
        self.executable = executable or shutil.which("bwrap")
        self._availability: Availability | None = None

    def availability(self) -> Availability:
        if self._availability is None:
            self._availability = self._probe()
        return self._availability

    def _probe(self) -> Availability:
        kernel, lsm = os.uname().release, security_modules()
        if self.executable is None:
            return Availability("bwrap is not on PATH", kernel=kernel, lsm=lsm)
        problem = seccomp.supported()
        if problem is not None:
            return Availability(problem, kernel=kernel, lsm=lsm)
        try:
            shown = subprocess.run(
                [self.executable, "--version"],
                capture_output=True,
                text=True,
                timeout=_TRIAL_TIMEOUT,
            ).stdout
            # Reaching `execvp` for a deliberately nonexistent program proves the
            # namespaces were created. The version command does not exercise them.
            trial = subprocess.run(
                [self.executable, *_ISOLATION, "/awere-trial"],
                capture_output=True,
                text=True,
                timeout=_TRIAL_TIMEOUT,
            )
        except (OSError, subprocess.SubprocessError) as error:
            return Availability(f"bwrap cannot be run: {error}", kernel=kernel, lsm=lsm)
        found = _VERSION_LINE.search(shown)
        version = found.group(1) if found else ""
        if not exec_reached(trial.stderr):
            reason = trial.stderr.strip() or f"status {trial.returncode}"
            cause = apparmor_userns_cause(self.executable)
            return Availability(
                f"bwrap {version}: {reason}" + ("" if cause is None else f"; {cause}"),
                version=version,
                kernel=kernel,
                lsm=lsm,
            )
        return Availability(version=version, kernel=kernel, lsm=lsm)

    def capabilities(self) -> Capabilities:
        return Capabilities(gpu=False, filesystem_capture=True, startup_seconds=0.01)

    def expected_mounts(
        self, command: SandboxCommand, profile: SandboxProfile
    ) -> Mapping[str, str]:
        return declared_mounts(command.argv)

    def command(self, profile: SandboxProfile) -> SandboxCommand:
        if self.executable is None:
            raise CommandRefused("bwrap is not on PATH")
        argv = (self.executable, *arguments(profile))
        check_command(argv, profile.own)
        return SandboxCommand(
            argv, profile.seccomp, profile.descriptors, profile.rlimits
        )


def declared_mounts(argv: tuple[str | Slot, ...]) -> dict[str, str]:
    """The mounts a bubblewrap command makes: its binds, its `/proc`, its `/tmp` and the
    `/dev` that it fills with a few devices, a terminal and shared memory. Bubblewrap
    adds no other, so any other mount in its sandbox is not from its command."""
    mounts = {"/": "the root"}
    position = 1
    while position < len(argv):
        option = argv[position]
        if not isinstance(option, str) or not option.startswith("--"):
            break
        count = _ARGUMENTS.get(option, 0)
        values = [str(item) for item in argv[position + 1 : position + 1 + count]]
        position += 1 + count
        if option in ("--bind", "--ro-bind"):
            mounts[values[1]] = "a bind of the command"
        elif option == "--proc":
            mounts[values[0]] = "the sandbox's procfs"
        elif option == "--tmpfs":
            mounts[values[0]] = "a tmpfs of the command"
        elif option == "--dev":
            mounts[values[0]] = "the minimal /dev"
            mounts[f"{values[0]}/*"] = "the devices, terminal and shared memory of /dev"
    return mounts


def exec_reached(stderr: str) -> bool:
    """Whether bubblewrap got as far as starting a program that does not exist: every
    namespace and mount of the command was made, and the filter was loaded."""
    return "execvp" in stderr and "No such file or directory" in stderr


def arguments(profile: SandboxProfile) -> tuple[str | Slot, ...]:
    """Everything after the program name of bubblewrap."""
    result: list[str | Slot] = ["--clearenv", *_ISOLATION, "--cap-drop", "ALL"]
    result += [
        "--seccomp",
        Slot.SECCOMP,
        "--info-fd",
        Slot.INFORMATION,
        "--block-fd",
        Slot.RELEASE,
    ]
    outside = [
        bind.target
        for bind in profile.binds
        if not bind.target.startswith(ROOT + "/")
        and not image_file(profile.root, bind.target)
    ]
    assembled, finish = _root(profile.root, outside)
    result += assembled
    result += ["--proc", "/proc", "--dev", "/dev"]
    # Without a declared address-space limit, cap each tmpfs at 256 MiB.
    size = str(profile.rlimits.get("as", 256 << 20))
    for target in ("/tmp", "/dev/shm", ROOT):
        result += ["--size", size, "--tmpfs", target]
    for bind in profile.binds:
        result += ["--bind" if bind.writable else "--ro-bind", bind.source, bind.target]
    if profile.ports or profile.sockets:
        stage = frame.frame().awere + "/stage"
        result += ["--ro-bind", stage, frame.STAGE_PATH]
    result += ["--remount-ro", ROOT, *finish, "--chdir", profile.working_directory]
    result += ["--remount-ro", "/dev"]
    for key, value in profile.environment.items():
        result += ["--setenv", key, value]
    if profile.ports or profile.sockets:
        result += [frame.STAGE_PATH, *listen_arguments(profile), "--"]
    result += profile.command
    return tuple(result)


def image_place(root: str, target: str) -> bool:
    """Whether the absolute place `target` exists in the image at `root`, as a directory.

    Raises:
        CommandRefused: a link or a file lies on the way. An image is hostile input: its
            links mean nothing on the host, and none is followed here.
    """
    path = root
    for part in target.strip("/").split("/"):
        path = f"{path}/{part}"
        try:
            info = os.lstat(path)
        except FileNotFoundError:
            return False
        if not stat.S_ISDIR(info.st_mode):
            kind = "a link" if stat.S_ISLNK(info.st_mode) else "a file"
            raise CommandRefused(f"{path[len(root) :]} is {kind} in the image")
    return True


def _root(root: str, targets: list[str]) -> tuple[list[str], list[str]]:
    """The arguments that put the image at `/`, and those that end its building. An
    image that holds every place in `targets` is one read-only bind."""
    missing = [target for target in targets if not image_place(root, target)]
    if not missing:
        return ["--ro-bind", root, "/"], []
    tree: dict[str, dict] = {}
    for target in missing:
        node = tree
        for part in target.strip("/").split("/"):
            node = node.setdefault(part, {})
    assembled: list[str] = []
    _assemble(root, "", tree, assembled)
    return assembled, ["--remount-ro", "/"]


def _assemble(root: str, path: str, wanted: Mapping[str, dict], out: list[str]) -> None:
    """Rebuild the directory `path` of the image: a real directory on the tmpfs root,
    because `wanted` needs a new entry in it, with each entry of the image bound.
    `image_place` has walked the way here, so `path` holds no link."""
    try:
        names = sorted(os.listdir(root + path))
    except FileNotFoundError:
        names = []
    for name in names:
        inner = f"{path}/{name}"
        if name in wanted or inner in ("/proc", "/dev", "/tmp", ROOT):
            continue
        info = os.lstat(root + inner)
        if stat.S_ISLNK(info.st_mode):
            out += ["--symlink", os.readlink(root + inner), inner]
        elif stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode):
            out += ["--ro-bind", root + inner, inner]
    for name, deeper in sorted(wanted.items()):
        out += ["--dir", f"{path}/{name}"]
        _assemble(root, f"{path}/{name}", deeper, out)
