"""The Apptainer backend (S9 9.4.4), for machines where bubblewrap cannot
make its namespaces. It takes the same unpacked root and gives the same layout.

The options are those measured on an Apptainer host (Apptainer 1.5.5, without setuid):
`--userns --containall --no-privs --net --network none`. Four things differ from
bubblewrap, and each is settled here so that the command stays one fixed form:

- Apptainer takes no filter and holds no first process, so the stage (`frame`) runs first
  inside the sandbox: it sets the limits and loads the filter, and the only slot of the
  command is `Slot.SECCOMP`, the stage's first argument. `SandboxCommand.held` is False.
- Its session layer can only be trusted with a place that exists, so the frame is bound at
  `/awere` and holds every mount point; it also hides what an image holds there.
- It mounts the host's `/sys`, so an empty directory is bound over it. A site that sets
  `config resolv_conf = yes` has it mount the directory that holds the host's resolver
  file (`/run/systemd/resolve` on a host with systemd-resolved), and that directory holds
  the resolver's Varlink socket: a way for a sandbox with no network to ask the host to
  resolve names, which is a way to send data out. The directories that a host's
  `/etc/resolv.conf` comes from are masked in the same way (`masked_places`).
- It runs what a root holds in `/.singularity.d` before the stage, without the filter and
  the limits, and an image is hostile input: such a root is refused (`CommandRefused`).

The stage sets the environment, all of it and exactly: Apptainer reads an `--env` value as
CSV when it holds a second `=`, trims its quotes, gives it to a shell, keeps `HOME` and
`PATH` for itself, and its shell adds `PS1` and `PROMPT_COMMAND`. So no variable goes by
`--env`; each is an argument of the stage, which nothing reads but the stage, and the stage
starts from an empty environment. Values reach `argv` as arguments of `--bind` or the
stage, so no value can be read as an option. A `--bind` is split at `:` and `,`, so a path
that holds one is refused.

`check_command` reads every command back with an allow-list, as bubblewrap's does: the
backend rule in S9 9.4.4 does not rest on how the command was put together.
"""

from __future__ import annotations

import os
import pwd
import re
import shutil
import subprocess
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path

from awere.sandbox import frame, seccomp
from awere.sandbox.backend import (
    RLIMITS,
    Availability,
    Capabilities,
    CommandRefused,
    SandboxCommand,
    Slot,
    below_own,
    check_source,
    security_modules,
)
from awere.sandbox.bubblewrap import image_place
from awere.sandbox.profile import (
    DEFAULT_PATH,
    ROOT,
    SandboxProfile,
    listen_arguments,
)

_ISOLATION = ("--userns", "--containall", "--no-privs", "--net", "--network", "none")
_FLAGS = frozenset({"--userns", "--containall", "--no-privs", "--net"})
"""The options without an argument that are required."""
_GPU_FLAG = "--nv"
_ARGUMENTS = frozenset({"--network", "--bind"})
"""The options with one argument that a command may hold. There is no `--add-caps`, no
`--keep-privs`, no `--writable`, no `--fakeroot`, no `--security`, no `--network-args`,
no `--home`, no `--mount`, no `--overlay`, no `--env` and no `--env-file`, among others."""
_TRIAL_TIMEOUT = 60
_VERSION_LINE = re.compile(r"version\s+(\S+)")
_LIMIT_TEXT = re.compile(r"\d+:\d+(,\d+:\d+)*")
_PORTS = re.compile(
    r"[1-9][0-9]{0,4}(,[1-9][0-9]{0,4})*(\+[1-9][0-9]{0,4})?|\+[1-9][0-9]{0,4}"
)
_DESCRIPTOR_NAME = re.compile(r"nvidia(\d+)")

SYSTEM_RESOLVER = "/run/systemd/resolve"
"""Where systemd-resolved keeps its sockets and the resolver file that `/etc/resolv.conf`
points to; a site's `resolv_conf` mount puts it into a sandbox."""
HOST_RESOLV_CONF = "/etc/resolv.conf"
MASKED = ("/sys", SYSTEM_RESOLVER)
"""The places every command masks; `masked_places` may add more."""
MASKED_SOURCE = "empty"
"""The name of the frame's empty directory, which every masked place is bound from."""

GPU_VARIABLE = "CUDA_VISIBLE_DEVICES"
GPU_ORDER_VARIABLE = "CUDA_DEVICE_ORDER"
GPU_INFORMATION = "/proc/driver/nvidia/gpus"
"""The driver's description of each GPU, `<bus>/information`: model, UUID, bus, minor."""
DRIVER_VERSION_PATH = Path("/sys/module/nvidia/version")
NVRM_VERSION_PATH = Path("/proc/driver/nvidia/version")
PCI_DEVICES = Path("/sys/bus/pci/devices")
GPU_LIBRARIES = "/.singularity.d/libs"
"""Where `--nv` binds the driver's libraries. A bare root has no script that says so."""
DISPLAY = "/dev/dri"
GPU_CONTROLS = (
    "/dev/nvidiactl",
    "/dev/nvidia-uvm",
    "/dev/nvidia-uvm-tools",
    "/dev/nvidia-modeset",
)
GPU_DEVICE = "/dev/nvidia{}"
PERSISTENCED_SOCKET = "/var/run/nvidia-persistenced/socket"
"""Where `--nv` binds the socket of the host's nvidia-persistenced, a daemon of the host
that CUDA does not need: the frame's empty file is bound over it."""
OWN_DIRECTORY = "/.singularity.d"


@dataclass(frozen=True)
class Gpu:
    """One GPU as the driver describes it. `minor` is the N of `/dev/nvidiaN`, which
    need not follow the bus order that CUDA's and nvidia-smi's indices use."""

    uuid: str
    minor: int
    bus: str
    model: str = ""


_UUID = re.compile(r"GPU-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_BUS = re.compile(r"([0-9a-f]{4,8}):([0-9a-f]{2}):([0-9a-f]{2})\.([0-7])")


def _attribute(path: Path) -> str:
    """An optional driver attribute. Missing or unreadable facts stay out of exports."""
    try:
        return path.read_text(encoding="ascii").strip()
    except (OSError, UnicodeError):
        return ""


def _driver_version() -> str:
    version = _attribute(DRIVER_VERSION_PATH)
    if version and version.isprintable():
        return version
    # The proc file also names the compiler and the build. Keep only the module version.
    match = re.search(
        r"^NVRM version:[^\n]*?Kernel Module(?: for \S+)?[ \t]+([0-9]+(?:\.[0-9]+)+)(?=\s|$)",
        _attribute(NVRM_VERSION_PATH),
        re.MULTILINE,
    )
    return match[1] if match else ""


def _device_records(grant: tuple[Gpu, ...]) -> tuple[dict[str, str], ...]:
    """Describe only the GPUs selected for the command, without machine identifiers."""
    if not grant:
        return ()
    version = _driver_version()
    records = []
    for gpu in grant:
        entry = {"kind": "gpu", "driver": "nvidia"}
        if gpu.model:
            entry["model"] = gpu.model
        if version:
            entry["driver_version"] = version
        domain, _, rest = gpu.bus.partition(":")
        directory = PCI_DEVICES / f"{int(domain, 16):04x}:{rest}"
        vendor = _attribute(directory / "vendor").lower()
        device = _attribute(directory / "device").lower()
        if all(re.fullmatch("0x[0-9a-f]{4}", part) for part in (vendor, device)):
            entry["pci"] = f"{vendor[2:]}:{device[2:]}"
        records.append(entry)
    return tuple(records)


def _bus_order(gpu: Gpu) -> tuple[int, ...]:
    found = _BUS.fullmatch(gpu.bus)
    assert found is not None
    return tuple(int(part, 16) for part in found.groups())


def read_gpus(place: str = GPU_INFORMATION) -> tuple[Gpu, ...]:
    """The GPUs of the machine in PCI bus order; none when the driver has no `place`.

    Raises:
        CommandRefused: a description cannot be read, lacks a field or repeats a UUID or
            a minor number.
    """
    try:
        names = sorted(os.listdir(place))
    except FileNotFoundError:
        return ()
    except OSError as error:
        raise CommandRefused(f"{place} cannot be read: {error.strerror}") from None
    found: list[Gpu] = []
    for name in names:
        path = os.path.join(place, name, "information")
        try:
            with open(path, encoding="utf-8") as stream:
                text = stream.read(1 << 16)
        except (OSError, UnicodeError) as error:
            raise CommandRefused(f"{path} cannot be read: {error}") from None
        fields = {}
        for line in text.splitlines():
            key, colon, value = line.partition(":")
            if colon:
                fields[key.strip()] = value.strip()
        uuid, minor = fields.get("GPU UUID", ""), fields.get("Device Minor", "")
        bus = fields.get("Bus Location", "").lower()
        if (
            not _UUID.fullmatch(uuid)
            or not minor.isdecimal()
            or not _BUS.fullmatch(bus)
        ):
            raise CommandRefused(f"{path} names no UUID, minor number and bus")
        found.append(Gpu(uuid, int(minor), bus, fields.get("Model", "")))
    if len({gpu.uuid for gpu in found}) != len(found) or len(
        {gpu.minor for gpu in found}
    ) != len(found):
        raise CommandRefused(f"{place} repeats a GPU UUID or minor number")
    return tuple(sorted(found, key=_bus_order))


def granted_gpus(
    count: int,
    gpus: Sequence[Gpu],
    listed: str | None,
    order: str | None = None,
) -> tuple[Gpu, ...]:
    """The GPUs of a sandbox that asks for `count`: the first of `listed`, a value of
    `CUDA_VISIBLE_DEVICES`, or of `gpus` (in PCI bus order) when it is None.

    An entry of `listed` is a GPU's UUID, in full or by a prefix that names one GPU (as
    CUDA accepts it), or an index in PCI bus order, nvidia-smi's index. That is CUDA's
    order only with `CUDA_DEVICE_ORDER=PCI_BUS_ID` (`order`) or GPUs of one model, so an
    index is refused otherwise.

    Raises:
        CommandRefused: an entry names no GPU of this machine or one already named, an
            index is ambiguous, or there are too few. Every GPU that is not granted is
            out of reach, so a grant is exact.
    """
    byindex = sorted(gpus, key=_bus_order)
    if listed is None:
        allowed = byindex
    else:
        allowed = []
        for word in (word.strip() for word in listed.split(",")):
            if not word:
                continue
            if word.isdecimal():
                if order != "PCI_BUS_ID" and len({gpu.model for gpu in gpus}) > 1:
                    raise CommandRefused(
                        f"{GPU_VARIABLE}={listed}: the GPUs here are of several models, "
                        f"so the index {word} is not the same GPU for CUDA and nvidia-smi",
                        fix=f"give GPU UUIDs (nvidia-smi -L) in {GPU_VARIABLE}, or set "
                        f"{GPU_ORDER_VARIABLE}=PCI_BUS_ID",
                    )
                if int(word) >= len(byindex):
                    raise CommandRefused(
                        f"{GPU_VARIABLE}={listed} names a GPU that is absent"
                    )
                gpu = byindex[int(word)]
            else:
                named = [
                    gpu
                    for gpu in gpus
                    if len(word) > len("GPU-") and gpu.uuid.startswith(word)
                ]
                if len(named) != 1:
                    raise CommandRefused(
                        f"{GPU_VARIABLE}={listed}: {word} names "
                        f"{'several GPUs' if named else 'no GPU here'}",
                        fix=f"give GPU indices or UUIDs (nvidia-smi -L) in {GPU_VARIABLE}",
                    )
                gpu = named[0]
            if gpu in allowed:
                raise CommandRefused(f"{GPU_VARIABLE}={listed} names a GPU twice")
            allowed.append(gpu)
    if len(allowed) < count:
        raise CommandRefused(
            f"{count} GPUs are asked for, and {len(allowed)} can be granted here"
        )
    return tuple(allowed[:count])


def _present_gpus() -> tuple[int, ...]:
    """The minor numbers of the `/dev/nvidiaN` of this machine."""
    try:
        names = os.listdir("/dev")
    except OSError:
        return ()
    found = (_DESCRIPTOR_NAME.fullmatch(name) for name in names)
    return tuple(sorted(int(item.group(1)) for item in found if item))


def machine_gpus() -> tuple[Gpu, ...]:
    """The GPUs of this machine, each with its `/dev/nvidiaN`.

    Raises:
        CommandRefused: the driver's description and the device nodes disagree.
    """
    gpus = read_gpus()
    if {gpu.minor for gpu in gpus} != set(_present_gpus()):
        raise CommandRefused(
            f"the GPUs of {GPU_INFORMATION} are not those of /dev/nvidiaN, so a grant "
            "cannot be exact"
        )
    return gpus


def _bind(source: str, target: str, *, writable: bool = False) -> str:
    for path in (source, target):
        if ":" in path or "," in path:
            raise CommandRefused(f"Apptainer cannot bind the path {path}")
    return f"{source}:{target}" + ("" if writable else ":ro")


def _environment(profile: SandboxProfile, grant: tuple[Gpu, ...]) -> list[str]:
    """The variables of the profile, `NAME=VALUE`, as arguments of the stage. The granted
    GPUs are named by UUID: in the sandbox CUDA numbers them from 0."""
    variables = dict(profile.environment)
    if profile.gpu > 0:
        kept = variables.get("LD_LIBRARY_PATH")
        variables["LD_LIBRARY_PATH"] = (
            f"{GPU_LIBRARIES}:{kept}" if kept else GPU_LIBRARIES
        )
        variables[GPU_VARIABLE] = ",".join(gpu.uuid for gpu in grant)
    return [f"{name}={value}" for name, value in variables.items()]


def masked_places(resolv_conf: str = HOST_RESOLV_CONF) -> tuple[str, ...]:
    """The places of the host that a site's mounts would put in a sandbox, and that an
    empty directory is bound over: `/sys`, and the directories that the host's resolver
    file lives in. `/run/systemd/resolve` is masked on every host; a host whose
    `/etc/resolv.conf` is a link to a file elsewhere has that file's directory masked too
    (never `/` or `/etc`, which the sandbox needs)."""
    places = ["/sys", SYSTEM_RESOLVER]
    try:
        linked = os.path.islink(resolv_conf)
        target = os.path.realpath(resolv_conf) if linked else ""
    except OSError:
        return tuple(places)
    directory = os.path.dirname(target)
    if target and directory not in ("/", "/etc", *places):
        places.append(directory)  # a path `_bind` cannot carry refuses the command
    return tuple(places)


def _limits(limits: Mapping[str, int]) -> str:
    return ",".join(f"{int(RLIMITS[name])}:{value}" for name, value in limits.items())


def _check_root(root: str, masked: Collection[str] = MASKED) -> None:
    if os.path.lexists(root + OWN_DIRECTORY):
        raise CommandRefused(
            f"the image holds {OWN_DIRECTORY}, which Apptainer would run outside the"
            " filter and the limits"
        )
    image_place(root, ROOT)
    for place in masked:
        image_place(root, place)


def arguments(
    profile: SandboxProfile,
    place: frame.Frame,
    gpus: Sequence[Gpu],
    listed: str | None,
    masked: Collection[str] = ("/sys", SYSTEM_RESOLVER),
    *,
    order: str | None = None,
) -> tuple[str | Slot, ...]:
    """Everything after the program name of Apptainer. `listed` and `order` are the
    launch's `CUDA_VISIBLE_DEVICES` and `CUDA_DEVICE_ORDER`."""
    grant = granted_gpus(profile.gpu, gpus, listed, order) if profile.gpu > 0 else ()
    return _arguments(profile, place, gpus, grant, masked)


def _arguments(
    profile: SandboxProfile,
    place: frame.Frame,
    gpus: Sequence[Gpu],
    grant: tuple[Gpu, ...],
    masked: Collection[str],
) -> tuple[str | Slot, ...]:
    result: list[str | Slot] = ["exec", *_ISOLATION]
    if profile.gpu > 0:
        result.append(_GPU_FLAG)
    result += ["--bind", _bind(place.awere, ROOT)]
    for bind in profile.binds:
        result += [
            "--bind",
            _bind(bind.source, bind.target, writable=bind.writable),
        ]
    for target in masked:
        result += ["--bind", _bind(place.empty, target)]
    if profile.gpu > 0:
        result += ["--bind", _bind(place.empty, DISPLAY)]
        result += ["--bind", _bind(place.nofile, PERSISTENCED_SOCKET)]
        for number in sorted(
            {gpu.minor for gpu in gpus} - {gpu.minor for gpu in grant}
        ):
            result += ["--bind", _bind(place.nofile, GPU_DEVICE.format(number))]
    staged = _environment(profile, grant)
    result += [
        profile.root,
        frame.STAGE_PATH,
        *listen_arguments(profile),
        Slot.SECCOMP,
        _limits(profile.rlimits),
        profile.working_directory,
        *staged,
        "--",
        *profile.command,
    ]
    return tuple(result)


def _check_bind(value: str, own: str) -> str:
    """The target of a `--bind` value that the allow-list accepts."""
    source, target, *mode = value.split(":")
    if len(mode) > 1 or mode not in ([], ["ro"]) or "," in value:
        raise CommandRefused(f"--bind {value} is not a plain bind")
    if target in (*MASKED, DISPLAY) and (
        mode != ["ro"] or os.path.basename(source) != MASKED_SOURCE
    ):
        raise CommandRefused(f"{target} is not masked by an empty directory")
    real = check_source(source, target)
    if target == "/":
        raise CommandRefused(f"{source} would be the root")
    if not mode and not below_own(real, own):
        raise CommandRefused(f"{source} is writable and outside {own}")
    return target


def check_command(argv: tuple[str | Slot, ...], own: str, *, gpu: bool = False) -> None:
    """Read a command with the allow-list of this file.

    Raises:
        CommandRefused: an option is not on the list, an isolation option is missing, the
            network is not `none`, `/sys` or `/run/systemd/resolve` is not masked by the
            frame's empty directory, `/` of the host is bound, a
            directory outside `own` is bound writable, `--nv` is there without a GPU, a
            value is not plain, or the program is not the stage with a host below `/awere`.
    """
    if argv[1:2] != ("exec",):
        raise CommandRefused(f"{argv[1:2]} is not `exec`")
    seen: set[str] = set()
    targets: list[str] = []
    position = 2
    while position < len(argv):
        option = argv[position]
        if not isinstance(option, str) or not option.startswith("-"):
            break
        seen.add(option)
        position += 1
        if option in _FLAGS or option == _GPU_FLAG:
            continue
        if option not in _ARGUMENTS:
            raise CommandRefused(f"the option {option} may not be in a command")
        value = argv[position] if position < len(argv) else None
        position += 1
        if not isinstance(value, str):
            raise CommandRefused(f"{option} takes text")
        if option == "--network" and value != "none":
            raise CommandRefused(f"--network {value}: the network is `none`")
        if option == "--bind":
            targets.append(_check_bind(value, own))
    missing = _FLAGS - seen
    if missing or "--network" not in seen:
        raise CommandRefused(f"the command lacks {sorted(missing) or '--network'}")
    if (_GPU_FLAG in seen) != gpu:
        raise CommandRefused("--nv and the profile's GPU disagree")
    if gpu and DISPLAY not in targets:
        raise CommandRefused(f"{DISPLAY} is not masked")
    if ROOT not in targets or not set(MASKED) <= set(targets):
        raise CommandRefused(
            f"{ROOT} or a place to mask ({', '.join(MASKED)}) is not bound"
        )
    _check_stage(argv[position:])


def _check_stage(rest: tuple[str | Slot, ...]) -> None:
    """`ROOT STAGE [listen CONTROL PORTS] FILTER LIMITS DIRECTORY [NAME=VALUE ...] --
    HOST ...`."""
    if len(rest) > 2 and rest[2] == "listen":
        control, ports = rest[3:5] if len(rest) > 5 else ("", "")
        if not isinstance(control, str) or not control.isdigit():
            raise CommandRefused(f"{control!r} is not a descriptor")
        if not isinstance(ports, str) or not _PORTS.fullmatch(ports):
            raise CommandRefused(f"{ports!r} are not ports")
        rest = (*rest[:2], *rest[5:])
    if len(rest) < 7:
        raise CommandRefused("the command has no stage and host")
    root, stage, descriptor, limits, directory, *others = rest
    if root in ("/", ""):
        raise CommandRefused(f"{root!r} would be the root")
    if stage != frame.STAGE_PATH or descriptor is not Slot.SECCOMP:
        raise CommandRefused(f"the program {stage!r} is not the stage with a filter")
    if not isinstance(limits, str) or not _LIMIT_TEXT.fullmatch(limits):
        raise CommandRefused(f"the limits {limits!r} are not limits")
    if not isinstance(directory, str) or not directory.startswith(ROOT + "/"):
        raise CommandRefused(f"the working directory {directory!r} is not below {ROOT}")
    if "--" not in others:
        raise CommandRefused("the stage has no end of its options")
    separator = others.index("--")
    host = others[separator + 1] if len(others) > separator + 1 else ""
    if not all("=" in str(item) for item in others[:separator]):
        raise CommandRefused("an argument of the stage is not a variable")
    if not isinstance(host, str) or not host.startswith(ROOT + "/"):
        raise CommandRefused(f"the program {host!r} is not below {ROOT}")


APPTAINER_MOUNTS = {
    "/": "the root: the image, with the places of its binds made; an overlay that the "
    "site mounts without `nosuid`, which the probe accepts for this root alone because "
    "the image has no setuid file, the root is read-only and the process has "
    "`no_new_privs`",
    "/proc": "site `mount proc = yes`: the sandbox's own procfs",
    "/dev": "site `mount dev = yes`: with `--containall`, a minimal /dev",
    "/dev/*": "the devices, terminal and shared memory of that /dev; with `--nv`, the "
    "granted GPUs' devices",
    "/tmp": "site `mount tmp = yes`: with `--containall`, a tmpfs",
    "/var/tmp": "site `mount tmp = yes`: a tmpfs, only when the image has the place",
    "/etc/passwd": "site `config passwd = yes`: a file Apptainer makes for the user",
    "/etc/group": "site `config group = yes`: a file Apptainer makes for the user",
    "/etc/resolv.conf": "site `config resolv_conf = yes`: the host's resolver file, "
    "which names servers and reaches none (the network is `none`)",
    "/etc/localtime": "site `bind path`: the host's time zone file, read-only",
    "/etc/hosts": "site `bind path`: the host's hosts file, read-only",
}
"""What Apptainer puts in a sandbox by itself, one place at a time, with the reason. The
site's own `bind path` entries are here too: they are not the framework's, they are listed,
and a site that adds another has its sandbox refused until the list says why that is safe.
The home that `--containall` makes is the user's own path (`expected_mounts`)."""


def _binds(command: SandboxCommand) -> dict[int, str]:
    """Bind arguments by option position. Stop at the root before the stage arguments."""
    binds = {}
    position = 2
    while position < len(command.argv):
        option = command.argv[position]
        if not isinstance(option, str) or not option.startswith("-"):
            break
        if option == "--bind":
            binds[position] = str(command.argv[position + 1])
        position += 2 if option in _ARGUMENTS else 1
    return binds


def gpu_covers(command: SandboxCommand) -> dict[int, str]:
    """The frame binds over GPU destinations, by position in this command."""
    binds = _binds(command)
    for value in binds.values():
        source, target, *_ = value.split(":")
        if target == ROOT:
            place = frame.Frame(Path(source).parent)
            break
    else:
        return {}

    covers = {}
    for position, value in binds.items():
        source, target, *mode = value.split(":")
        if mode != ["ro"]:
            continue
        if source == place.empty and target == DISPLAY:
            covers[position] = target
        elif source == place.nofile and (
            target == PERSISTENCED_SOCKET or re.fullmatch(r"/dev/nvidia[0-9]+", target)
        ):
            covers[position] = target
    return covers


def without_nv(command: SandboxCommand) -> SandboxCommand:
    """Remove the option and only the covers whose destinations it supplies."""
    argv = list(command.argv)
    for position in reversed(gpu_covers(command)):
        del argv[position : position + 2]
    argv.remove(_GPU_FLAG)
    return replace(command, argv=tuple(argv))


def check_gpu_config(executable: str) -> None:
    """Refuse a GPU grant on a site whose settings change what `--nv` does. The site's
    active configuration is found through Apptainer itself, so a nonstandard
    installation is read too. A configuration that cannot be read refuses the grant."""
    shown = subprocess.run(
        [executable, "buildcfg"],
        env={"PATH": DEFAULT_PATH},
        capture_output=True,
        text=True,
        timeout=_TRIAL_TIMEOUT,
        check=True,
    )
    paths = {}
    for line in shown.stdout.splitlines():
        key, _, value = line.partition("=")
        paths[key.strip()] = value.strip().strip('"')
    if "APPTAINER_CONF_FILE" in paths:
        path = Path(paths["APPTAINER_CONF_FILE"])
    elif "APPTAINER_CONFDIR" in paths:
        path = Path(paths["APPTAINER_CONFDIR"]) / "apptainer.conf"
    elif "SYSCONFDIR" in paths:
        path = Path(paths["SYSCONFDIR"]) / "apptainer/apptainer.conf"
    else:
        raise CommandRefused("cannot locate apptainer.conf to check the GPU settings")
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as error:
        raise CommandRefused(
            f"cannot read {path} to check the GPU settings: {error}"
        ) from None
    for line in text.splitlines():
        key, _, value = line.partition("#")[0].partition("=")
        setting = " ".join(key.lower().split())
        if (
            setting in ("always use nv", "use nvidia-container-cli")
            and value.strip().lower() != "no"
        ):
            raise CommandRefused(
                f"{path} sets {setting} = {value.strip()}: a GPU grant needs it to be no"
            )


class Apptainer:
    """Rootless Apptainer. `executable` is found on `PATH` when it is not given, and
    `gpus` in `/proc/driver/nvidia/gpus` and `/dev` when a command asks for a GPU."""

    name = "apptainer"
    levels = frozenset({"L2"})
    own_namespaces = frozenset({"user", "mnt", "pid", "net", "ipc"})
    """What the fixed options make. `--uts` is not among them, and `--containall` does not
    make a cgroup namespace."""

    def __init__(
        self,
        executable: str | None = None,
        gpus: tuple[Gpu, ...] | None = None,
    ) -> None:
        self.executable = executable or shutil.which("apptainer")
        self.gpus = gpus
        self._availability: Availability | None = None
        self._checked_site = False

    def check_site(self) -> None:
        """The site settings that a GPU grant depends on, read once."""
        if self.executable and not self._checked_site:
            try:
                check_gpu_config(self.executable)
            except (OSError, subprocess.SubprocessError) as error:
                raise CommandRefused(
                    f"cannot ask apptainer for its configuration: {error}"
                ) from None
            self._checked_site = True

    def availability(self) -> Availability:
        if self._availability is None:
            self._availability = self._probe()
        return self._availability

    def _probe(self) -> Availability:
        kernel, lsm = os.uname().release, security_modules()
        if self.executable is None:
            return Availability("apptainer is not on PATH", kernel=kernel, lsm=lsm)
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
            place = frame.frame()
            # The stage in a root with nothing else: its status proves the namespaces,
            # the binds and that a bound program runs.
            trial = subprocess.run(
                [
                    self.executable,
                    "exec",
                    *_ISOLATION,
                    "--bind",
                    _bind(place.awere, ROOT),
                    "--bind",
                    _bind(place.empty, "/sys"),
                    place.trial,
                    frame.STAGE_PATH,
                ],
                capture_output=True,
                text=True,
                timeout=_TRIAL_TIMEOUT,
                env={"PATH": DEFAULT_PATH},
            )
        except (OSError, CommandRefused, subprocess.SubprocessError) as error:
            return Availability(
                f"apptainer cannot be run: {error}", kernel=kernel, lsm=lsm
            )
        found = _VERSION_LINE.search(shown)
        version = found.group(1) if found else ""
        if trial.returncode != frame.STAGE_TRIAL:
            reason = trial.stderr.strip()[-300:] or f"status {trial.returncode}"
            return Availability(
                f"apptainer {version}: {reason}",
                version=version,
                kernel=kernel,
                lsm=lsm,
            )
        return Availability(version=version, kernel=kernel, lsm=lsm)

    def capabilities(self) -> Capabilities:
        return Capabilities(
            gpu=bool(_present_gpus() if self.gpus is None else self.gpus),
            filesystem_capture=True,
            startup_seconds=0.5,
        )

    def expected_mounts(
        self, command: SandboxCommand, profile: SandboxProfile
    ) -> Mapping[str, str]:
        mounts = dict(APPTAINER_MOUNTS)
        # Apptainer takes the home from the passwd entry, not from $HOME, which a
        # caller may have changed (for example under `env -i`).
        mounts[pwd.getpwuid(os.getuid()).pw_dir] = (
            "`--containall`: a tmpfs for the user's home"
        )
        for value in _binds(command).values():
            mounts[value.split(":")[1]] = "a bind of the command"
        return mounts

    def command(self, profile: SandboxProfile) -> SandboxCommand:
        if self.executable is None:
            raise CommandRefused("apptainer is not on PATH")
        masked = masked_places()
        _check_root(profile.root, (*masked, DISPLAY) if profile.gpu else masked)

        def launch(name: str) -> str | None:
            return profile.environment.get(name, os.environ.get(name))

        gpus = self.gpus
        if gpus is None:
            gpus = machine_gpus() if profile.gpu > 0 else ()
        listed, order = launch(GPU_VARIABLE), launch(GPU_ORDER_VARIABLE)
        grant = ()
        devices: tuple[str, ...] = ()
        if profile.gpu:
            grant = granted_gpus(profile.gpu, gpus, listed, order)
            self.check_site()
            devices = (*GPU_CONTROLS, *(GPU_DEVICE.format(g.minor) for g in grant))
        argv = (
            self.executable,
            *_arguments(profile, frame.frame(), gpus, grant, masked),
        )
        check_command(argv, profile.own, gpu=profile.gpu > 0)
        return SandboxCommand(
            argv,
            profile.seccomp,
            profile.descriptors,
            profile.rlimits,
            {"PATH": DEFAULT_PATH},
            gpu_devices=devices,
            devices=_device_records(grant),
        )
