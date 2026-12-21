"""The command of the Apptainer backend, which needs no Apptainer (S9 9.4.4).

`read_command` is this test's own reader of `apptainer exec`, with its options as `apptainer
exec --help` of 1.5 lists them, so that it does not share a mistake with `check_command`.
Availability is found with a script in the place of the program.
"""

from __future__ import annotations

import stat
import sys
import tempfile
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import pytest

from awere.base.refusal import Refused
from awere.image.store import Store
from awere.sandbox import apptainer, planning
from awere.sandbox.apptainer import (
    Apptainer,
    CommandRefused,
    Gpu,
    arguments,
    check_command,
    granted_gpus,
    machine_gpus,
    masked_places,
    read_gpus,
)
from awere.sandbox.backend import RLIMITS, SandboxCommand, Slot
from awere.sandbox.bubblewrap import Bubblewrap
from awere.sandbox.frame import STAGE_PATH, Frame
from awere.sandbox.profile import (
    AttemptDirectories,
    ReadOnlyData,
    SandboxProfile,
    WritableData,
    environment_of,
    sandbox_profile,
)
from tests.support import apptainer_stand_in

PROGRAM = "/usr/bin/apptainer"
ATTEMPT = "/run/a/attempts/x-1"
FRAME = Frame(Path("/cache/frame"))
TAKES_A_VALUE = {
    "--add-caps", "--app", "--apply-cgroups", "--bind", "--blkio-weight", "--cpu-shares",
    "--cpus", "--cpuset-cpus", "--cwd", "--dns", "--drop-caps", "--env", "--env-file",
    "--fusemount", "--home", "--hostname", "--memory", "--mount", "--network",
    "--network-args", "--no-mount", "--nvccli", "--overlay", "--pids-limit", "--pwd",
    "--scratch", "--security", "--workdir",
}  # fmt: skip
ALLOWED_ALONE = {"--userns", "--containall", "--no-privs", "--net", "--nv"}
DANGEROUS_ALONE = (
    "--keep-privs", "--allow-setuid", "--writable", "--writable-tmpfs", "--fakeroot",
    "--no-umask", "--contain", "--no-init", "--sharens", "--compat",
)  # fmt: skip


@dataclass
class Read:
    """A command as `apptainer exec` reads it."""

    flags: set[str] = field(default_factory=set)
    binds: list[tuple[str, str, str]] = field(default_factory=list)
    variables: dict[str, str] = field(default_factory=dict)
    root: str = ""
    program: tuple[str | Slot, ...] = ()


def read_command(argv: tuple[str | Slot, ...]) -> Read:
    assert argv[:2] == (PROGRAM, "exec")
    read = Read()
    position = 2
    while isinstance(argv[position], str) and str(argv[position]).startswith("-"):
        option = str(argv[position])
        assert option not in DANGEROUS_ALONE
        position += 1
        if option not in TAKES_A_VALUE:
            assert option in ALLOWED_ALONE
            read.flags.add(option)
            continue
        value = str(argv[position])
        position += 1
        if option == "--bind":
            source, target, *mode = value.split(":")
            read.binds.append((source, target, mode[0] if mode else "rw"))
        elif option == "--env":
            name, _, text = value.partition("=")
            read.variables[name] = text
        else:
            assert (option, value) == ("--network", "none")
            read.flags.add(option)
    read.root = str(argv[position])
    read.program = argv[position + 1 :]
    return read


def profile_of(**more: Any) -> SandboxProfile:
    options: dict[str, Any] = {
        "root": "/image/root",
        "image": "sha256:" + "0" * 64,
        "directories": AttemptDirectories(
            ATTEMPT,
            "/run/a/code",
            f"{ATTEMPT}/scratch",
            f"{ATTEMPT}/run",
            f"{ATTEMPT}/staging",
        ),
        "command": ("/awere/code/host", "--flag"),
        "environment": environment_of({}, {}),
        "descriptors": (9,),
        "memory_mib": 1024,
        **more,
    }
    return sandbox_profile(**options)


def build(
    profile: SandboxProfile,
    gpus: tuple[Gpu, ...] = (),
    listed: str | None = None,
    order: str | None = None,
) -> tuple[str | Slot, ...]:
    argv = (PROGRAM, *arguments(profile, FRAME, gpus, listed, order=order))
    check_command(argv, profile.own, gpu=profile.gpu > 0)
    return argv


def stage_variables(read: Read) -> dict[str, str]:
    """`NAME=VALUE` arguments of the stage."""
    items = read.program[4 : read.program.index("--")]
    return dict(str(item).split("=", 1) for item in items)


# The command --------------------------------------------------------------------------


def test_the_command_has_the_measured_flags_and_one_form() -> None:
    argv = build(profile_of())
    assert argv[2:8] == (
        "--userns", "--containall", "--no-privs", "--net", "--network", "none",
    )  # fmt: skip
    read = read_command(argv)
    assert read.root == "/image/root"
    assert read.flags == {*ALLOWED_ALONE - {"--nv"}, "--network"}
    assert "--nv" not in argv


def test_the_binds_are_the_layout_and_the_frame_lies_under_them() -> None:
    read = read_command(build(profile_of()))
    assert read.binds == [
        ("/cache/frame/awere", "/awere", "ro"),
        ("/run/a/code", "/awere/code", "ro"),
        (f"{ATTEMPT}/scratch", "/awere/work", "rw"),
        (f"{ATTEMPT}/run", "/awere/run", "ro"),
        (f"{ATTEMPT}/staging", "/awere/run/staging", "rw"),
        ("/cache/frame/empty", "/sys", "ro"),
        ("/cache/frame/empty", "/run/systemd/resolve", "ro"),
    ]


def test_data_mounts_are_bound_with_their_modes() -> None:
    profile = profile_of(
        read_only=(ReadOnlyData("/pool/one", "/data/one"),),
        writable=(WritableData("data-two", "/data/two"),),
    )
    read = read_command(build(profile))
    assert ("/pool/one", "/data/one", "ro") in read.binds
    assert (f"{ATTEMPT}/data-two", "/data/two", "rw") in read.binds


def test_the_stage_comes_first_with_the_filter_limits_and_directory() -> None:
    read = read_command(build(profile_of(memory_mib=2)))
    assert read.program[:2] == (STAGE_PATH, Slot.SECCOMP)
    limits = dict(item.split(":") for item in str(read.program[2]).split(","))
    assert limits == {
        str(int(RLIMITS["nproc"])): "4096",
        str(int(RLIMITS["nofile"])): "65536",
        str(int(RLIMITS["fsize"])): str(1 << 40),
        str(int(RLIMITS["core"])): "1",
        str(int(RLIMITS["as"])): str(2 << 20),
    }
    assert read.program[3] == "/awere/work"
    end = read.program.index("--")
    assert read.program[end + 1 :] == (
        "/awere/code/host", "--flag", "/awere/run/bootstrap.json",
    )  # fmt: skip


def test_the_command_is_not_held_and_only_the_filter_is_a_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AWERE_IMAGE_STORE", str(tmp_path / "images"))
    command = Apptainer(PROGRAM).command(profile_of(root=str(tmp_path)))
    assert command.slots == (Slot.SECCOMP,)
    assert command.held is False
    assert command.descriptors == (9,)
    assert set(command.environment) == {"PATH"}


def test_every_variable_goes_to_the_stage_and_none_by_env() -> None:
    environment = {
        "PATH": "/usr/bin",
        "HOME": "/awere/work",
        "LC_ALL": "C.UTF-8",
        "PLAIN": "/a/b:c",
        "COMMA": "a,b",
        "EQUALS": "a=b",
        "QUOTE": 'a"',
        "SHELL_WORD": "$(id)",
        "EMPTY": "",
        "NEWLINE": "a\nb",
    }
    argv = build(profile_of(environment=environment))
    assert "--env" not in argv, "the stage sets the exact environment"
    read = read_command(argv)
    assert read.variables == {}
    assert stage_variables(read) == environment


HOSTILE = (
    "--bind=/:/host",
    "--add-caps=ALL",
    "/etc/shadow:/etc/shadow",
    "a,/:/host",
    "-- --writable",
    "$(id)",
)


@pytest.mark.parametrize("value", HOSTILE)
def test_a_hostile_value_stays_a_value(value: str) -> None:
    profile = profile_of(
        command=(f"/awere/code/{value}", value),
        environment={value.replace("=", "_"): value, "X": value},
    )
    read = read_command(build(profile))
    assert not any("/host" in target for _, target, _ in read.binds)
    assert read.program[-2] == value


@pytest.mark.parametrize("path", ["/data/a:b", "/data/a,/etc:/x", "/a:/b:rw"])
def test_a_path_that_a_bind_would_split_is_refused(path: str) -> None:
    with pytest.raises(CommandRefused, match="cannot bind"):
        build(profile_of(read_only=(ReadOnlyData("/pool/one", path),)))
    with pytest.raises(CommandRefused, match="cannot bind"):
        build(profile_of(read_only=(ReadOnlyData(path, "/data/one"),)))


def base_argv() -> list[str | Slot]:
    return list(build(profile_of()))


def with_option(*option: str) -> list[str | Slot]:
    argv = base_argv()
    return [*argv[:2], *option, *argv[2:]]


def replaced(old: str | Slot, new: str | Slot) -> list[str | Slot]:
    return [new if item == old else item for item in base_argv()]


def without_value(value: str) -> list[str | Slot]:
    argv = base_argv()
    position = argv.index(value)
    return argv[: position - 1] + argv[position + 1 :]


@pytest.mark.parametrize(
    "value",
    [
        "//:/x:ro",
        "/etc/..:/x:ro",
        "/proc:/x:ro",
        "/sys/fs/cgroup:/x:ro",
        "/dev:/x:ro",
        f"{ATTEMPT}/../../../etc:/x",
    ],
)
def test_check_command_reads_a_source_by_the_place_it_names(value: str) -> None:
    argv = base_argv()
    at = argv.index("--bind")
    argv[at:at] = ["--bind", value]
    with pytest.raises(CommandRefused):
        check_command(tuple(argv), ATTEMPT)


@pytest.mark.parametrize(
    "argv",
    [
        *(with_option(option) for option in DANGEROUS_ALONE),
        with_option("--add-caps", "ALL"),
        with_option("--security", "seccomp:unconfined"),
        with_option("--network-args", "portmap=80:80/tcp"),
        with_option("--mount", "type=bind,src=/,dst=/host"),
        with_option("--home", "/home/me"),
        with_option("--env-file", "/tmp/file"),
        with_option("--overlay", "/tmp/o"),
        with_option("--nv"),
        with_option("--bind", "/:/host:ro"),
        with_option("--bind", "/home/me:/awere/home"),
        with_option("--bind", "/tmp/a:/"),
        with_option("--bind", f"{ATTEMPT}/x:/x:rw"),
        with_option("--bind", "/a:/b:ro,/c:/d"),
        with_option("--env", "A=b,c=d"),
        replaced("none", "bridge"),
        replaced(f"{ATTEMPT}/scratch:/awere/work", "/home/me:/awere/work"),
        replaced(STAGE_PATH, "/bin/sh"),
        replaced(Slot.SECCOMP, "3"),
        replaced("/image/root", "/"),
        replaced("/awere/work", "/home"),
        replaced("/awere/code/host", "/bin/sh"),
        replaced("--", "A=1"),
        [PROGRAM, "run", *base_argv()[2:]],
        *(replaced(flag, "--unused") for flag in sorted(ALLOWED_ALONE - {"--nv"})),
        without_value("/cache/frame/empty:/sys:ro"),
        without_value("/cache/frame/empty:/run/systemd/resolve:ro"),
        replaced(
            "/cache/frame/empty:/run/systemd/resolve:ro",
            "/run/systemd/resolve:/run/systemd/resolve:ro",
        ),
        replaced("/cache/frame/empty:/sys:ro", "/sys:/sys:ro"),
        replaced(
            "/cache/frame/empty:/run/systemd/resolve:ro",
            "/cache/frame/empty:/run/systemd/resolve",
        ),
        without_value("/cache/frame/awere:/awere:ro"),
    ],
)
def test_check_command_refuses_what_may_not_be_in_a_command(
    argv: list[str | Slot],
) -> None:
    with pytest.raises(CommandRefused):
        check_command(tuple(argv), ATTEMPT)


def test_a_root_that_holds_apptainer_s_own_directory_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AWERE_IMAGE_STORE", str(tmp_path / "images"))
    root = tmp_path / "root"
    (root / ".singularity.d" / "env").mkdir(parents=True)
    with pytest.raises(CommandRefused, match="outside the filter"):
        Apptainer(PROGRAM).command(profile_of(root=str(root)))


def test_a_link_at_a_place_of_the_frame_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AWERE_IMAGE_STORE", str(tmp_path / "images"))
    root = tmp_path / "root"
    root.mkdir()
    (root / "sys").symlink_to("/etc")
    with pytest.raises(CommandRefused, match="a link"):
        Apptainer(PROGRAM).command(profile_of(root=str(root)))


# GPUs ---------------------------------------------------------------------------------

A100 = "NVIDIA A100 80GB PCIe"


def uuid(number: int) -> str:
    return f"GPU-{number:08x}-0000-0000-0000-{number:012x}"


# On a four-GPU Apptainer host, in PCI bus order the minor numbers are 2, 1, 0, 3.
BUSES = ("0000:17:00.0", "0000:65:00.0", "0000:ca:00.0", "0000:e3:00.0")
FOUR_GPUS = tuple(
    Gpu(uuid(index), minor, bus, A100)
    for index, (minor, bus) in enumerate(zip((2, 1, 0, 3), BUSES))
)


def information(base: Path, gpu: Gpu, model: str = A100) -> None:
    """The driver's file, as the host's 620.70 driver writes it."""
    place = base / gpu.bus
    place.mkdir(parents=True)
    (place / "information").write_text(
        f"Model: \t\t {model}\nIRQ:   \t\t 18\nGPU UUID: \t {gpu.uuid}\n"
        "Video BIOS: \t 92.00.90.00.0f\nBus Type: \t PCIe\nDMA Size: \t 47 bits\n"
        f"DMA Mask: \t 0x7fffffffffff\nBus Location: \t {gpu.bus}\n"
        f"Device Minor: \t {gpu.minor}\nGPU Firmware: \t 620.70.06\n"
        "GPU Excluded:\t No\n"
    )


def device_masks(read: Read) -> list[str]:
    return [item[1] for item in read.binds if item[1].startswith("/dev/")]


def test_a_gpu_adds_nv_its_library_path_and_masks_the_rest() -> None:
    profile = profile_of(gpu=1, environment={"LD_LIBRARY_PATH": "/opt/lib"})
    read = read_command(build(profile, FOUR_GPUS, "2,3"))
    assert "--nv" in read.flags
    variables = stage_variables(read)
    assert variables["LD_LIBRARY_PATH"] == "/.singularity.d/libs:/opt/lib"
    # Index 2 in bus order is /dev/nvidia0; the sandbox names it by UUID.
    assert variables["CUDA_VISIBLE_DEVICES"] == uuid(2)
    assert device_masks(read) == [
        "/dev/dri",
        *(f"/dev/nvidia{number}" for number in (1, 2, 3)),
    ]
    assert all(
        item[0] == "/cache/frame/nofile"
        for item in read.binds
        if item[1].startswith("/dev/nvidia")
    )
    assert (
        "/cache/frame/nofile",
        "/var/run/nvidia-persistenced/socket",
        "ro",
    ) in read.binds


def test_a_gpu_without_a_list_takes_the_first_ones_in_bus_order() -> None:
    read = read_command(build(profile_of(gpu=2), FOUR_GPUS))
    assert stage_variables(read)["LD_LIBRARY_PATH"] == "/.singularity.d/libs"
    assert stage_variables(read)["CUDA_VISIBLE_DEVICES"] == f"{uuid(0)},{uuid(1)}"
    assert device_masks(read) == ["/dev/dri", "/dev/nvidia0", "/dev/nvidia3"]


def test_no_gpu_is_no_device_and_no_variable() -> None:
    read = read_command(build(profile_of(), FOUR_GPUS))
    assert "--nv" not in read.flags
    assert "CUDA_VISIBLE_DEVICES" not in {*stage_variables(read), *read.variables}
    assert not device_masks(read)


def test_the_launch_s_own_list_is_the_grant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AWERE_IMAGE_STORE", str(tmp_path / "images"))
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "0")
    backend = Apptainer(program(tmp_path / "site", "exit 64"), gpus=FOUR_GPUS[:2])
    command = backend.command(
        profile_of(
            root=str(tmp_path),
            gpu=1,
            environment={"CUDA_VISIBLE_DEVICES": "1"},
        )
    )
    # Index 1 is /dev/nvidia1, so index 0's /dev/nvidia2 is masked.
    assert any(str(item).endswith(":/dev/nvidia2:ro") for item in command.argv)
    assert f"CUDA_VISIBLE_DEVICES={uuid(1)}" in command.argv
    assert set(command.gpu_devices) == {
        "/dev/nvidia1",
        "/dev/nvidiactl",
        "/dev/nvidia-modeset",
        "/dev/nvidia-uvm",
        "/dev/nvidia-uvm-tools",
    }


@pytest.mark.parametrize(
    ("count", "listed", "expected"),
    [
        (1, None, (0,)),
        (2, "2, 0", (2, 0)),
        (1, "3", (3,)),
        (1, uuid(2), (2,)),
        (2, f"GPU-00000003,{uuid(1)}", (3, 1)),
        (1, "GPU-00000002-0000", (2,)),
    ],
)
def test_the_grant_by_bus_index_or_uuid(
    count: int, listed: str | None, expected: tuple[int, ...]
) -> None:
    assert granted_gpus(count, FOUR_GPUS, listed) == tuple(
        FOUR_GPUS[i] for i in expected
    )


@pytest.mark.parametrize(
    ("count", "gpus", "listed"),
    [
        (1, (), None),
        (3, FOUR_GPUS[:2], None),
        (2, FOUR_GPUS, "1"),
        (1, FOUR_GPUS[:2], "2"),
        (1, FOUR_GPUS, "GPU-aaaa"),
        (1, FOUR_GPUS, "GPU-0000000"),  # a prefix of every UUID
        (1, FOUR_GPUS, "GPU-"),
        (1, FOUR_GPUS, "MIG-00000001"),
        (2, FOUR_GPUS, f"1,{uuid(1)}"),
        (1, FOUR_GPUS, ""),
    ],
)
def test_a_grant_that_cannot_be_exact_is_refused(
    count: int, gpus: tuple[Gpu, ...], listed: str | None
) -> None:
    with pytest.raises(CommandRefused):
        granted_gpus(count, gpus, listed)


def test_an_index_among_gpus_of_several_models_needs_the_bus_order() -> None:
    mixed = (FOUR_GPUS[0], replace(FOUR_GPUS[1], model="NVIDIA H100 PCIe"))
    with pytest.raises(CommandRefused) as error:
        granted_gpus(1, mixed, "1")
    assert error.value.fix is not None
    assert (
        "UUID" in error.value.fix and "CUDA_DEVICE_ORDER=PCI_BUS_ID" in error.value.fix
    )
    assert granted_gpus(1, mixed, "1", "PCI_BUS_ID") == (mixed[1],)
    assert granted_gpus(1, mixed, uuid(1)) == (mixed[1],)
    assert granted_gpus(1, mixed, None) == (mixed[0],)
    read = read_command(build(profile_of(gpu=1), mixed, "1", "PCI_BUS_ID"))
    assert stage_variables(read)["CUDA_VISIBLE_DEVICES"] == uuid(1)


def test_the_driver_s_description_gives_bus_order_not_minor_order(
    tmp_path: Path,
) -> None:
    for gpu in reversed(FOUR_GPUS):
        information(tmp_path, gpu)
    assert read_gpus(str(tmp_path)) == FOUR_GPUS
    assert [gpu.minor for gpu in read_gpus(str(tmp_path))] == [2, 1, 0, 3]
    assert read_gpus(str(tmp_path / "absent")) == ()


@pytest.mark.parametrize(
    "broken", ["no-uuid", "no-minor", "repeated-minor", "unreadable"]
)
def test_an_unknown_description_is_refused(tmp_path: Path, broken: str) -> None:
    information(tmp_path, FOUR_GPUS[0])
    path = tmp_path / FOUR_GPUS[0].bus / "information"
    if broken == "no-uuid":
        path.write_text(path.read_text().replace("GPU UUID", "UUID"))
    elif broken == "no-minor":
        path.write_text(
            path.read_text().replace("Device Minor: \t 2", "Device Minor: \t ?")
        )
    elif broken == "repeated-minor":
        information(tmp_path, replace(FOUR_GPUS[1], minor=2))
    else:
        path.unlink()
        path.mkdir()
    with pytest.raises(CommandRefused):
        read_gpus(str(tmp_path))


def test_the_description_and_the_device_nodes_must_agree(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(apptainer, "read_gpus", lambda: FOUR_GPUS)
    monkeypatch.setattr(apptainer, "_present_gpus", lambda: (0, 1, 2, 3))
    assert machine_gpus() == FOUR_GPUS
    monkeypatch.setattr(apptainer, "_present_gpus", lambda: (0, 1, 2, 3, 4))
    with pytest.raises(CommandRefused):
        machine_gpus()
    monkeypatch.setattr(apptainer, "read_gpus", lambda: ())
    with pytest.raises(CommandRefused):
        machine_gpus()


def test_planning_refuses_an_ambiguous_index_with_its_fix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AWERE_IMAGE_STORE", str(tmp_path / "images"))
    mixed = (FOUR_GPUS[0], replace(FOUR_GPUS[1], model="NVIDIA H100 PCIe"))
    profile = profile_of(
        root=str(tmp_path), gpu=1, environment={"CUDA_VISIBLE_DEVICES": "0"}
    )
    with pytest.raises(Refused) as error:
        planning._check_command("a", Apptainer(PROGRAM, gpus=mixed), profile)
    refusal = error.value.refusals[0]
    assert refusal.code == "isolation_unavailable"
    assert "CUDA_DEVICE_ORDER=PCI_BUS_ID" in refusal.fix


# Availability -------------------------------------------------------------------------


def program(tmp_path: Path, trial: str) -> str:
    tmp_path.mkdir(exist_ok=True)
    place = tmp_path / "apptainer"
    (tmp_path / "apptainer.conf").touch()
    place.write_text(
        '#!/bin/sh\nif [ "$1" = --version ]; then echo "apptainer version 1.5.5"; exit 0;'
        f' fi\nif [ "$1" = buildcfg ]; then echo "APPTAINER_CONFDIR={tmp_path}"; exit 0; fi\n'
        f"{trial}\n"
    )
    place.chmod(place.stat().st_mode | stat.S_IXUSR)
    return str(place)


@pytest.fixture
def cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AWERE_IMAGE_STORE", str(tmp_path / "cache" / "images"))


@pytest.mark.usefixtures("cache")
def test_availability_is_found_by_trying_the_stage(tmp_path: Path) -> None:
    arguments_file = tmp_path / "seen"
    availability = Apptainer(
        program(tmp_path, f'echo "$@" > {arguments_file}; exit 64')
    ).availability()
    assert availability.available
    assert availability.version == "1.5.5"
    assert availability.kernel
    seen = arguments_file.read_text()
    assert "--userns --containall --no-privs --net --network none" in seen
    assert ":/sys:ro" in seen and ":/awere:ro" in seen
    assert seen.strip().endswith("/awere/stage")


@pytest.mark.usefixtures("cache")
@pytest.mark.parametrize(
    ("trial", "reason"),
    [
        ("echo 'FATAL: no user namespace' >&2; exit 255", "no user namespace"),
        ("exit 3", "status 3"),
        ("exit 0", "status 0"),
    ],
)
def test_a_failed_trial_is_a_reason_with_the_version(
    tmp_path: Path, trial: str, reason: str
) -> None:
    availability = Apptainer(program(tmp_path, trial)).availability()
    assert not availability.available
    assert availability.version == "1.5.5"
    assert reason in str(availability.reason)


def test_no_program_is_a_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PATH", "")
    backend = Apptainer()
    assert backend.availability().reason == "apptainer is not on PATH"
    with pytest.raises(CommandRefused):
        backend.command(profile_of())


def test_the_capabilities_follow_the_devices() -> None:
    assert Apptainer(PROGRAM, gpus=FOUR_GPUS[:1]).capabilities().gpu is True
    assert Apptainer(PROGRAM, gpus=()).capabilities().gpu is False


# Planning -----------------------------------------------------------------------------


def test_the_order_is_bubblewrap_then_apptainer() -> None:
    assert planning.BACKENDS == (Bubblewrap, Apptainer)


def test_sandbox_command_slots() -> None:
    command = SandboxCommand(("x", Slot.SECCOMP, Slot.RELEASE), b"", (), {})
    assert command.slots == (Slot.SECCOMP, Slot.RELEASE)
    assert command.held is True
    assert replace(command, argv=("x",)).held is False


class Refusing:
    name = "apptainer"
    levels = frozenset({"L2"})

    def command(self, profile: SandboxProfile) -> SandboxCommand:
        raise CommandRefused("it holds something")


def test_what_a_backend_cannot_express_is_refused_by_planning() -> None:
    backend: Any = Refusing()
    with pytest.raises(Refused) as error:
        planning._check_command("a", backend, profile_of())
    refusal = error.value.refusals[0]
    assert refusal.code == "isolation_unavailable"
    assert "it holds something" in refusal.why


def test_a_store_root_gets_a_sys_place(tmp_path: Path) -> None:
    from awere.image.unpack import MOUNT_POINTS

    assert b"sys" in MOUNT_POINTS
    assert Store(tmp_path).root == tmp_path


# The host's resolver ------------------------------------------------------------------


def test_the_directory_of_the_hosts_resolver_is_masked_whatever_the_host_links_to(
    tmp_path: Path,
) -> None:
    """A site's `resolv_conf` mount puts the directory of the host's resolver file in a
    sandbox, and with systemd-resolved that holds the resolver's Varlink socket."""
    # systemd-resolved: the link points into /run/systemd/resolve (the file need not exist).
    stub = tmp_path / "resolv.conf"
    stub.symlink_to("/run/systemd/resolve/stub-resolv.conf")
    assert masked_places(str(stub)) == ("/sys", "/run/systemd/resolve")
    # A host whose resolv.conf is a link elsewhere: that directory is masked as well.
    elsewhere = tmp_path / "other" / "dns"
    elsewhere.mkdir(parents=True)
    (elsewhere / "resolv.conf").write_text("nameserver 192.0.2.1\n")
    link = tmp_path / "etc-resolv.conf"
    link.symlink_to(elsewhere / "resolv.conf")
    assert masked_places(str(link)) == ("/sys", "/run/systemd/resolve", str(elsewhere))
    # Through two links, the directory of the file that is read.
    outer = tmp_path / "outer.conf"
    outer.symlink_to(link)
    assert masked_places(str(outer))[-1] == str(elsewhere)
    # A file of its own, or a missing one: nothing more.
    plain = tmp_path / "plain.conf"
    plain.write_text("nameserver 192.0.2.1\n")
    assert masked_places(str(plain)) == ("/sys", "/run/systemd/resolve")
    assert masked_places(str(tmp_path / "absent")) == ("/sys", "/run/systemd/resolve")


@pytest.mark.parametrize("target", ["/etc/hostname", "/resolv.conf"])
def test_the_places_the_sandbox_needs_are_never_masked(
    tmp_path: Path, target: str
) -> None:
    link = tmp_path / "resolv.conf"
    link.symlink_to(target)
    assert masked_places(str(link)) == ("/sys", "/run/systemd/resolve")


def test_a_masked_place_is_bound_from_the_empty_directory() -> None:
    profile = profile_of()
    argv = (
        PROGRAM,
        *arguments(profile, FRAME, (), None, ("/sys", "/run/systemd/resolve", "/x/y")),
    )
    check_command(argv, profile.own)
    read = read_command(argv)
    assert [item for item in read.binds if item[0] == "/cache/frame/empty"] == [
        ("/cache/frame/empty", "/sys", "ro"),
        ("/cache/frame/empty", "/run/systemd/resolve", "ro"),
        ("/cache/frame/empty", "/x/y", "ro"),
    ]


def test_a_root_with_a_link_at_a_masked_place_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AWERE_IMAGE_STORE", str(tmp_path / "images"))
    root = tmp_path / "root"
    (root / "run").mkdir(parents=True)
    (root / "run" / "systemd").symlink_to("/etc")
    with pytest.raises(CommandRefused, match="a link"):
        Apptainer(PROGRAM).command(profile_of(root=str(root)))


def test_listeners_put_the_stage_s_listen_first_and_the_socket_crosses() -> None:
    profile = profile_of(ports=(18080, 18100), handover=12)
    read = read_command(build(profile))
    assert read.program[:5] == (STAGE_PATH, "listen", "12", "18080,18100", Slot.SECCOMP)
    assert profile.descriptors == (9, 12)
    argv = list(build(profile))
    at = argv.index("listen")
    for bad in (["listen", "x", "18080"], ["listen", "12", "0,1"]):
        with pytest.raises(CommandRefused):
            check_command(tuple(argv[:at] + bad + argv[at + 3 :]), profile.own)


@pytest.mark.parametrize("target_missing", [True, False])
def test_stand_in_uses_bind_mounts_for_the_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, target_missing: bool
) -> None:
    root = tmp_path / "image"
    root.mkdir()
    (root / "file").write_text("image file")
    (root / "link").symlink_to("/file")
    target = "/data/input"
    if not target_missing:
        (root / target.lstrip("/")).mkdir(parents=True)
    source = tmp_path / "data"
    source.mkdir()
    attempt = tmp_path / "attempt"
    attempt.mkdir()
    monkeypatch.chdir(attempt)
    monkeypatch.setattr(
        sys,
        "argv",
        ["apptainer", "exec", "--bind", f"{source}:{target}:ro", str(root), "/stage"],
    )
    command: list[str] = []

    def capture(_program: str, argv: list[str]) -> None:
        command.extend(argv)

    monkeypatch.setattr(apptainer_stand_in.os, "execv", capture)
    apptainer_stand_in.main()

    first_mount = command.index("ALL") + 1
    work = list(attempt.iterdir())
    if target_missing:
        assert len(work) == 1
        underlay = work[0]
        assert command[first_mount : first_mount + 3] == ["--bind", str(underlay), "/"]
        end = command.index("--remount-ro")
        assert end > command.index(target)
        assert command[end + 1] == "/"
        assert (underlay / "file").samefile(root / "file")
        assert (underlay / "link").readlink() == Path("/file")
        assert not (root / "data").exists()
    else:
        assert work == []
        assert command[first_mount : first_mount + 3] == ["--ro-bind", str(root), "/"]
        assert "--remount-ro" not in command


def test_a_bind_from_outside_the_frame_is_not_a_gpu_cover() -> None:
    argv = build(profile_of(gpu=1), FOUR_GPUS)
    changed = tuple(
        "/pool/nofile:/dev/nvidia1:ro"
        if item == "/cache/frame/nofile:/dev/nvidia1:ro"
        else item
        for item in argv
    )
    command = SandboxCommand(changed, b"", (), {})
    assert "/pool/nofile:/dev/nvidia1:ro" in apptainer.without_nv(command).argv


def test_only_the_gpu_option_and_its_covers_are_removed() -> None:
    profile = profile_of(
        gpu=1,
        read_only=(ReadOnlyData("/pool/one", "/data/one"),),
        command=(
            "/awere/code/host",
            "--nv",
            "--bind",
            "/cache/frame/empty:/dev/dri:ro",
        ),
    )
    command = SandboxCommand(build(profile, FOUR_GPUS), b"", (), {})
    read = read_command(command.argv)
    assert ("/cache/frame/empty", "/dev/dri", "ro") in read.binds
    control = apptainer.without_nv(command)
    expected = list(command.argv)
    expected.remove("--nv")
    for value in (
        "/cache/frame/empty:/dev/dri:ro",
        "/cache/frame/nofile:/var/run/nvidia-persistenced/socket:ro",
        *(f"/cache/frame/nofile:/dev/nvidia{n}:ro" for n in (0, 1, 3)),
    ):
        index = expected.index(value)
        assert expected[index - 1] == "--bind"
        del expected[index - 1 : index + 1]
    assert control == replace(command, argv=tuple(expected))
    assert read_command(control.argv).program == read.program
    check_command(control.argv, profile.own)
    with pytest.raises(CommandRefused, match="/dev/dri"):
        check_command(
            tuple(
                arg
                if arg != "/cache/frame/empty:/dev/dri:ro"
                else "/cache/frame/empty:/else:ro"
                for arg in command.argv
            ),
            ATTEMPT,
            gpu=True,
        )


@pytest.mark.usefixtures("cache")
@pytest.mark.parametrize("setting", ["always use nv", "use nvidia-container-cli"])
def test_a_site_setting_that_changes_the_gpu_option_refuses_a_grant(
    tmp_path: Path, setting: str
) -> None:
    site = tmp_path / "site"
    executable = program(site, "exit 64")
    (site / "apptainer.conf").write_text(f"# {setting} = no\n {setting} = yes\n")
    with pytest.raises(CommandRefused, match=setting):
        apptainer.check_gpu_config(executable)
    backend = Apptainer(executable, gpus=FOUR_GPUS[:1])
    with pytest.raises(CommandRefused, match=setting):
        backend.command(profile_of(root=str(tmp_path / "root"), gpu=1))
    # Without a GPU the command is built; the mount probe judges such a site.
    backend.command(profile_of(root=str(tmp_path / "root")))


@pytest.mark.usefixtures("cache")
def test_a_configuration_that_cannot_be_read_refuses_a_grant(tmp_path: Path) -> None:
    site = tmp_path / "site"
    executable = program(site, "exit 64")
    (site / "apptainer.conf").unlink()
    backend = Apptainer(executable, gpus=FOUR_GPUS[:1])
    with pytest.raises(CommandRefused, match="cannot read"):
        backend.command(profile_of(root=str(tmp_path / "root"), gpu=1))
    with pytest.raises(CommandRefused, match="cannot ask apptainer"):
        Apptainer(str(tmp_path / "absent"), gpus=FOUR_GPUS[:1]).command(
            profile_of(root=str(tmp_path / "root"), gpu=1)
        )


def test_verification_temp_directory() -> None:
    from tests.support.apptainer_tmpdir import private_directory

    # Use the tool's TMPDIR even when pytest's base lies under another account.
    with tempfile.TemporaryDirectory() as temporary:
        fallback = Path(temporary)
        scratch = fallback / "scratch"
        scratch.mkdir(mode=0o700)
        assert private_directory(scratch, fallback) == scratch
        link = fallback / "other"
        link.symlink_to(scratch)
        chosen = private_directory(link, fallback)
        assert chosen.parent == fallback and chosen.stat().st_mode & 0o777 == 0o700


@pytest.mark.usefixtures("cache")
@pytest.mark.parametrize(("visible", "requested"), [("", 0), ("1", 0), ("1", 1)])
def test_apptainer_check_reports_only_the_requested_grant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, visible: str, requested: int
) -> None:
    from awere.sandbox import check, probes
    from awere.sandbox.proberoot import ProbeRoot

    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", visible)
    root = ProbeRoot(tmp_path, "sha256:" + "0" * 64)
    monkeypatch.setattr(check, "probe_root", lambda: root)
    monkeypatch.setattr(
        probes, "_gpu_devices", lambda paths: {path: 123 for path in paths}
    )
    # Run both commands and their bootstrap exchange without namespaces.
    driver = tmp_path / "driver"
    driver.write_text(
        """import json, sys
settings = json.load(open("run/bootstrap.json"))
token = settings["token"]
if settings.get("mode") == "without_nv":
    assert "--nv" not in sys.argv
    assert not any(":/dev/" in arg or "nvidia-persistenced" in arg for arg in sys.argv)
    print(json.dumps({"token": token, "mounts": ["/", "/awere", "/awere/work"]}))
else:
    gpu = "--nv" in sys.argv
    assert gpu == ("without_nv" in settings)
    assert gpu == ("/dev/nvidia1" in settings["gpu_devices"])
    result = {"id": "filesystem/test", "expected": "ok", "observed": "ok", "detail": ""}
    output = {"token": token, "completed": ["filesystem"], "probes": [result]}
    if gpu:
        assert set(settings["gpu_covers"]) == {
            "/dev/dri", "/dev/nvidia0", "/dev/nvidia2", "/dev/nvidia3",
            "/var/run/nvidia-persistenced/socket",
        }
        assert set(settings["gpu_covers"]) <= settings["mounts"].keys()
        output["gpu_mounts"] = {"/dev/nvidia1": {"mode": 0o020666, "device_number": 123}}
        output["gpu_nodes"] = {"/dev/nvidia1": 123}
    print(json.dumps(output))
"""
    )
    executable = program(
        tmp_path,
        f'if [ -e run/bootstrap.json ]; then exec "{sys.executable}" "{driver}" "$@"; fi\nexit 64',
    )
    backend = Apptainer(executable, gpus=FOUR_GPUS)

    def suite(
        chosen: Apptainer,
        profile: SandboxProfile,
        root: ProbeRoot,
        place: Path,
        groups: tuple[str, ...],
    ) -> list[probes.ProbeResult]:
        assert profile.gpu == requested
        running = probes._start(
            chosen, profile, root, place, {"groups": groups, "token": "test"}
        )
        try:
            assert running.process.wait(timeout=10) == 0, running.err.read_text()
            return probes._read(running, "test", groups)
        finally:
            running.framework_end.close()

    monkeypatch.setattr(check, "run_suite", suite)
    options: dict[str, Any] = {"resources": {"gpu": requested}} if requested else {}
    report = check.run_check(
        backends=(lambda: backend,), groups=("filesystem",), **options
    )
    assert report.passed
    assert report.document["gpu_mounts"] == (["/dev/nvidia1"] if requested else [])


def test_the_stand_in_adds_the_driver_file_only_for_nv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "image"
    root.mkdir()
    # The scratch path can exceed the limit for a Unix socket name.
    work = tmp_path / ("w" * 110)
    work.mkdir()
    monkeypatch.chdir(work)
    commands: list[list[str]] = []

    def capture(_program: str, argv: list[str]) -> None:
        commands.append(argv)

    monkeypatch.setattr(apptainer_stand_in.os, "execv", capture)
    for flags in ([], ["--nv"]):
        monkeypatch.setattr(
            sys, "argv", ["apptainer", "exec", *flags, str(root), "/stage"]
        )
        apptainer_stand_in.main()
    point = "/opt/graphics/board.conf"
    plain, gpu = commands
    assert point not in plain
    index = gpu.index(point)
    assert gpu[index - 2 : index] == ["--ro-bind", "/usr/bin/true"]
    for target in ("/dev/nvidia0", "/dev/nvidia1", "/dev/dri/card0"):
        assert target not in plain
        index = gpu.index(target)
        assert gpu[index - 2 : index] == ["--dev-bind", "/dev/null"]
    daemon = "/var/run/nvidia-persistenced/socket"
    assert daemon not in plain
    assert Path(gpu[gpu.index(daemon) - 1]).is_socket()


@pytest.mark.parametrize(
    "target", ["/dev/dri", "/dev/nvidia17", "/var/run/nvidia-persistenced/socket"]
)
def test_stand_in_requires_nv_for_missing_gpu_destinations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, target: str
) -> None:
    root = tmp_path / "image"
    root.mkdir()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "apptainer",
            "exec",
            "--bind",
            f"/source:{target}:ro",
            str(root),
            "/stage",
            "--nv",
        ],
    )
    commands = []
    monkeypatch.setattr(
        apptainer_stand_in.os, "execv", lambda _, args: commands.append(args)
    )
    with pytest.raises(SystemExit, match=target):
        apptainer_stand_in.main()
    assert not commands
    destination = root / target.lstrip("/")
    destination.parent.mkdir(parents=True)
    destination.touch()
    apptainer_stand_in.main()
    assert target in commands[0]


@pytest.mark.usefixtures("cache")
def test_check_refuses_an_unavailable_resource(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from awere.sandbox import check
    from awere.sandbox.proberoot import ProbeRoot

    monkeypatch.setattr(
        check, "probe_root", lambda: ProbeRoot(tmp_path, "sha256:" + "0" * 64)
    )
    monkeypatch.setattr(check, "run_suite", lambda *a, **k: pytest.fail("no grant"))
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "1")
    backend = Apptainer(program(tmp_path / "site", "exit 64"), gpus=FOUR_GPUS)
    with pytest.raises(Refused, match="2 GPUs") as error:
        check.run_check(backends=(lambda: backend,), resources={"gpu": 2})
    assert error.value.refusals[0].code == "isolation_unavailable"


def test_device_driver_version_falls_back_to_the_module_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(apptainer, "DRIVER_VERSION_PATH", tmp_path / "missing")
    monkeypatch.setattr(apptainer, "PCI_DEVICES", tmp_path)
    version = tmp_path / "version"
    monkeypatch.setattr(apptainer, "NVRM_VERSION_PATH", version)
    version.write_text(
        "NVRM version: NVIDIA UNIX Open Kernel Module for x86_64  66.42.7  Example build\n"
        "GCC version: example 10.1\n"
    )
    gpu = Gpu(uuid(0), 0, "0000:01:00.0")
    assert apptainer._device_records((gpu,)) == (
        {"kind": "gpu", "driver": "nvidia", "driver_version": "66.42.7"},
    )
    version.write_text("GCC version: example 10.1\n")
    assert "driver_version" not in apptainer._device_records((gpu,))[0]
