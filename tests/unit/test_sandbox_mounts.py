"""Every mount of a sandbox is a declared one, and no socket by path lies outside `/awere`
(S9 9.16.1): what each backend declares, and how the probe program reads a mount
table and looks for sockets."""

from __future__ import annotations

import importlib.util
import os
import pwd
import socket
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

from awere.sandbox import bubblewrap
from awere.sandbox.apptainer import (
    APPTAINER_MOUNTS,
    Apptainer,
    arguments,
    masked_places,
)
from awere.sandbox.backend import SandboxCommand
from awere.sandbox.bubblewrap import Bubblewrap
from awere.sandbox.frame import Frame
from awere.sandbox.probes import PROGRAM
from awere.sandbox.profile import (
    AttemptDirectories,
    ReadOnlyData,
    SandboxProfile,
    environment_of,
    sandbox_profile,
)

ATTEMPT = "/run/a/attempts/x-1"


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


@pytest.fixture()
def program(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    spec = importlib.util.spec_from_file_location("awere_probe_program_mounts", PROGRAM)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    monkeypatch.setattr(sys, "dont_write_bytecode", True)  # nothing beside the program
    spec.loader.exec_module(module)
    return module


def test_bubblewrap_declares_what_its_command_mounts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    root = tmp_path / "root"
    for name in ("proc", "dev", "tmp", "sys", "awere", "data"):
        (root / name).mkdir(parents=True)
    profile = profile_of(
        root=str(root), read_only=(ReadOnlyData("/pool/one", "/data/one"),)
    )
    command = SandboxCommand(
        (
            "bwrap",
            *bubblewrap.arguments(profile),
        ),
        b"",
        (),
        {},
    )
    mounts = bubblewrap.declared_mounts(command.argv)
    assert set(mounts) == {
        "/",
        "/proc",
        "/dev",
        "/dev/*",
        "/dev/shm",
        "/tmp",
        "/sys",  # the image's own entry, bound on the assembled root
        "/awere",
        "/awere/code",
        "/awere/work",
        "/awere/run",
        "/awere/run/staging",
        "/data/one",
    }
    assert all(mounts.values())
    assert Bubblewrap("bwrap").expected_mounts(command, profile) == mounts


def test_apptainer_lists_its_own_mounts_one_by_one_with_a_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HOME", "/home/someone")
    profile = profile_of()
    argv = ("apptainer", *arguments(profile, Frame(Path("/cache/frame")), (), None))
    command = SandboxCommand(argv, b"", (), {})
    mounts = Apptainer("apptainer").expected_mounts(command, profile)
    assert all(mounts.values()), "each has its reason"
    assert set(APPTAINER_MOUNTS) <= set(mounts)
    # The home is the passwd entry's, which Apptainer mounts, not `$HOME`.
    home = pwd.getpwuid(os.getuid()).pw_dir
    assert mounts[home].startswith("`--containall`")
    if home != "/home/someone":
        assert "/home/someone" not in mounts
    # The site's bind path entries are listed, not left to a prefix such as `/etc/`.
    assert {"/etc/localtime", "/etc/hosts"} <= set(mounts)
    assert not any(name.rstrip("/*") in ("/etc", "/run", "/var") for name in mounts)
    # The command's own binds, with the masks.
    assert {"/awere", "/awere/code", "/sys", "/run/systemd/resolve"} <= set(mounts)
    assert "/.singularity.d/libs/*" not in mounts
    gpu = Apptainer("apptainer").expected_mounts(command, profile_of(gpu=1))
    assert gpu == mounts
    assert "/usr/share/nvidia/*" not in mounts


def test_a_resolver_directory_elsewhere_is_declared_by_the_command(
    tmp_path: Path,
) -> None:
    link = tmp_path / "resolv.conf"
    target = tmp_path / "net" / "resolv.conf"
    target.parent.mkdir()
    target.write_text("")
    link.symlink_to(target)
    profile = profile_of()
    argv = (
        "apptainer",
        *arguments(
            profile, Frame(Path("/cache/frame")), (), None, masked_places(str(link))
        ),
    )
    mounts = Apptainer("apptainer").expected_mounts(
        SandboxCommand(argv, b"", (), {}), profile
    )
    assert str(target.parent) in mounts


def test_a_mount_table_is_read_with_its_escapes(program: ModuleType) -> None:
    table = (
        "21 1 8:1 / / rw - ext4 /dev/sda1 rw\n"
        "22 21 0:5 / /proc rw - proc proc rw\n"
        "23 21 8:1 /a /with\\040space rw - ext4 /dev/sda1 rw\n"
        "short\n"
    )
    assert program.mount_points(table) == ["/", "/proc", "/with space"]


def test_a_mount_is_declared_by_its_place_or_a_pattern(program: ModuleType) -> None:
    declared = {"/": "root", "/proc": "procfs", "/dev/*": "devices"}
    points = [
        "/",
        "/proc",
        "/dev/null",
        "/dev/pts/0",
        "/run/systemd/resolve",
        "/proc/x",
    ]
    assert program.undeclared_mounts(points, declared) == [
        "/run/systemd/resolve",
        "/proc/x",
    ]


APPTAINER_TABLE = """\
1300 1200 0:75 / / ro,nosuid,nodev,relatime - overlay overlay ro
1301 1300 0:20 / /proc rw,nosuid,nodev,noexec,relatime - proc proc rw
1302 1300 0:71 / /dev rw,nosuid,relatime - tmpfs tmpfs rw
1303 1302 0:5 /null /dev/null rw,nosuid master:2 - devtmpfs udev rw
1304 1300 0:72 / /tmp rw,nosuid,nodev,relatime - tmpfs tmpfs rw
1305 1300 8:2 /frame /awere ro,nosuid,nodev,relatime - ext4 /dev/sda2 rw
1306 1305 8:2 /work /awere/work rw,nosuid,nodev,relatime - ext4 /dev/sda2 rw
1310 1300 0:22 / /sys ro,nosuid,nodev,noexec,relatime master:7 - sysfs sysfs rw
1311 1310 0:7 / /sys/kernel/security ro,nosuid master:8 - securityfs securityfs rw
1312 1310 0:27 / /sys/fs/cgroup ro,nosuid master:9 - cgroup2 cgroup2 rw
1313 1310 0:28 / /sys/fs/pstore ro,nosuid master:10 - pstore pstore rw
1314 1310 0:29 / /sys/fs/bpf ro,nosuid master:11 - bpf bpf rw
1315 1310 0:6 / /sys/kernel/debug ro,nosuid master:12 - debugfs debugfs rw
1316 1315 0:12 / /sys/kernel/debug/tracing ro,nosuid master:13 - tracefs tracefs rw
1317 1310 0:12 / /sys/kernel/tracing ro,nosuid master:13 - tracefs tracefs rw
1320 1310 8:2 /frame/empty /sys ro,nosuid,nodev,relatime - ext4 /dev/sda2 rw
"""
"""A mount table of the shape an Apptainer host showed, with debugfs, tracefs, bpf and
cgroup2 below `/sys`. The numbers and the other mounts are illustrative. The same shape, on
a real kernel, is `test_the_submounts_under_the_mask_do_not_count_on_this_kernel`."""
APPTAINER_DECLARED = {
    "/": "root",
    "/proc": "procfs",
    "/dev": "dev",
    "/dev/*": "devices",
    "/tmp": "tmpfs",
    "/awere": "frame",
    "/awere/work": "work",
    "/sys": "mask",
}


def reachable(program: ModuleType, table: str) -> list[str]:
    return [item.point for item in program.reachable_mounts(program.mounts_of(table))]


def test_what_a_later_mount_covers_in_apptainer_does_not_count(
    program: ModuleType,
) -> None:
    """The failure of `filesystem/every mount is a declared one` on the Apptainer host."""
    all_points = program.mount_points(APPTAINER_TABLE)
    assert program.undeclared_mounts(all_points, APPTAINER_DECLARED) != []
    points = reachable(program, APPTAINER_TABLE)
    assert program.undeclared_mounts(points, APPTAINER_DECLARED) == []
    assert not [point for point in points if point.startswith("/sys/")]
    # The cover is what remains at `/sys`, and it is not a filesystem of the kernel.
    assert [
        item.filesystem
        for item in program.reachable_mounts(program.mounts_of(APPTAINER_TABLE))
        if item.point == "/sys"
    ] == ["ext4"]


def test_the_order_of_the_table_does_not_decide_what_is_covered(
    program: ModuleType,
) -> None:
    """The kernel lists by mount id since 6.8 and in tree order before: only `parent`
    says what lay on top."""
    lines = APPTAINER_TABLE.splitlines()
    assert set(reachable(program, "\n".join(reversed(lines)))) == set(
        reachable(program, APPTAINER_TABLE)
    )


@pytest.mark.parametrize(
    ("line", "point"),
    [
        # On the cover, over the mask: an undeclared mount that a path reaches.
        ("1330 1320 8:2 /leak /sys/leak ro,nosuid - ext4 /dev/sda2 rw", "/sys/leak"),
        # On the root: a name that starts as a covered place does but is not below it.
        ("1330 1300 8:2 /leak /sys2/leak ro,nosuid - ext4 /dev/sda2 rw", "/sys2/leak"),
        (
            "1330 1300 8:2 /leak /run/resolve ro,nosuid - ext4 /dev/sda2 rw",
            "/run/resolve",
        ),
        # The directory of a mount that another branch covers is not this mount's.
        ("1330 1305 8:2 /leak /sys/other ro,nosuid - ext4 /dev/sda2 rw", "/sys/other"),
    ],
)
def test_an_uncovered_undeclared_mount_still_fails(
    program: ModuleType, line: str, point: str
) -> None:
    points = reachable(program, APPTAINER_TABLE + line + "\n")
    assert program.undeclared_mounts(points, APPTAINER_DECLARED) == [point]


def test_a_mount_counts_only_when_something_stands_over_it(program: ModuleType) -> None:
    table = (
        "1 0 8:1 / / rw - ext4 a rw\n"
        "2 1 8:1 / /a rw - ext4 a rw\n"  # a mount with one on top: gone
        "3 2 8:1 / /a rw - ext4 a rw\n"  # the top one
        "4 2 8:1 / /a/under rw - ext4 a rw\n"  # below the covered one: gone
        "5 3 8:1 / /a/over rw - ext4 a rw\n"  # on the top one
        "6 5 8:1 / /a/over/deep rw - ext4 a rw\n"
        "7 1 8:1 / /b/deep rw - ext4 a rw\n"  # its ancestor comes later: gone
        "8 1 8:1 / /b rw - ext4 a rw\n"
        "9 1 8:1 / /b-other rw - ext4 a rw\n"
    )
    assert reachable(program, table) == [
        "/",
        "/a",
        "/a/over",
        "/a/over/deep",
        "/b",
        "/b-other",
    ]


def test_a_table_with_a_loop_of_parents_ends(program: ModuleType) -> None:
    assert reachable(program, "1 2 8:1 / /a rw - x a\n2 1 8:1 / /b rw - x a\n") == [
        "/a",
        "/b",
    ]


def test_the_lines_of_a_table_hold_options_and_filesystem(program: ModuleType) -> None:
    table = (
        "21 1 8:1 / /with\\040space rw,nosuid master:1 shared:2 - ext4 /dev/sda1 rw\n"
        "short\n"
    )
    assert program.mounts_of(table) == [
        program.Mount(
            21,
            1,
            "/with space",
            frozenset({"rw", "nosuid"}),
            "ext4",
            "8:1",
            "/",
            frozenset({"rw"}),
        )
    ]


def test_a_mount_that_lacks_an_option_is_named(program: ModuleType) -> None:
    """A loader or device protection that bubblewrap cannot be told to leave off."""
    mounts = program.mounts_of(
        "1 0 8:1 / / ro,nosuid,nodev - ext4 a rw\n"
        "2 1 8:1 / /data ro,nodev - ext4 a rw\n"
        "3 1 8:1 / /more ro,nosuid - ext4 a rw\n"
    )
    assert program.mounts_lacking(mounts, "nosuid") == ["/data"]
    assert program.mounts_lacking(mounts, "nodev") == ["/more"]


def test_a_socket_by_path_is_found_wherever_it_lies_but_not_in_the_places_skipped(
    program: ModuleType, tmp_path: Path
) -> None:
    inside = tmp_path / "awere"
    outside = tmp_path / "run" / "systemd" / "resolve"
    inside.mkdir()
    outside.mkdir(parents=True)
    held: list[socket.socket] = []
    here = os.getcwd()
    try:
        for directory in (inside, outside):
            os.chdir(directory)  # a socket path has about 100 bytes
            sock = socket.socket(socket.AF_UNIX)
            sock.bind("s.sock")
            held.append(sock)
        (tmp_path / "link").symlink_to(outside / "s.sock")  # a link is not a socket
        found = program.sockets_by_path((str(tmp_path),), (str(inside),))
        assert found == [str(outside / "s.sock")]
        both = program.sockets_by_path((str(tmp_path),), ())
        assert str(inside / "s.sock") in both and len(both) == 2
    finally:
        os.chdir(here)
        for sock in held:
            sock.close()


DRIVER = "/opt/graphics/board.conf"
DRIVER_TABLE = (
    "1 0 0:1 / / ro - overlay overlay ro\n"
    "2 1 8:2 /vendor/data/board\\040settings /opt/graphics/board.conf "
    "ro,nosuid,nodev - ext4 /dev/example rw\n"
)
HOST = "11 0 8:2 /vendor /installed\\040files rw - ext4 /dev/example rw\n"


@pytest.mark.parametrize(
    ("kind", "options", "uid", "mode", "problem"),
    [
        (0o100000, "ro,nosuid,nodev", 0, 0o644, ""),
        (0o100000, "rw,nosuid,nodev", 0, 0o644, "ro"),
        (0o100000, "ro,nodev", 0, 0o644, "nosuid"),
        (0o100000, "ro,nosuid", 0, 0o644, "nodev"),
        (0o040000, "ro,nosuid,nodev", 0, 0o755, "directory"),
        (0o140000, "ro,nosuid,nodev", 0, 0o644, "socket"),
        (0o020000, "rw,nosuid", 0, 0o644, "device"),
        (0o060000, "rw,nosuid", 0, 0o644, "device"),
        (0o100000, "ro,nosuid,nodev", 123, 0o644, "root"),
        (0o100000, "ro,nosuid,nodev", 0, 0o640, "readable"),
        (0o100000, "ro,nosuid,nodev", 0, 0o664, "writable"),
        (0o100000, "ro,nosuid,nodev", 0, 0o646, "writable"),
    ],
)
def test_gpu_files_by_origin_and_kind(
    program: ModuleType, kind: int, options: str, uid: int, mode: int, problem: str
) -> None:
    from awere.sandbox import probes

    def inside(path: str) -> os.stat_result:
        assert path == DRIVER
        return os.stat_result(
            (kind | mode, 32, os.makedev(8, 2), 1, 65534, 0, 0, 0, 0, 0)
        )

    def host(path: str) -> os.stat_result:
        assert path == "/installed files/data/board settings"
        return os.stat_result(
            (kind | mode, 32, os.makedev(8, 2), 1, uid, 0, 0, 0, 0, 0)
        )

    mounts = program.mounts_of(DRIVER_TABLE.replace("ro,nosuid,nodev", options))
    added = program.gpu_mounts(mounts, ["/"], inside)
    result = probes.gpu_result(added, {}, HOST, host, nodes={})
    assert result.gpu_mounts == (DRIVER,)
    if problem:
        assert not result.passed
        assert DRIVER in result.detail and problem in result.detail
    else:
        assert result.passed, result.detail

        def other_inode(path: str) -> os.stat_result:
            info = host(path)
            return os.stat_result((info.st_mode, 33, *info[2:]))

        for table, lookup in (("", host), (HOST, other_inode)):
            mismatch = probes.gpu_result(added, {}, table, lookup, nodes={})
            assert not mismatch.passed and DRIVER in mismatch.detail


def test_a_site_mount_is_still_undeclared_with_nv(program: ModuleType) -> None:
    from awere.sandbox import probes

    mounts = program.mounts_of(DRIVER_TABLE)
    added = program.gpu_mounts(mounts, ["/", DRIVER], os.stat)
    assert added == {}
    assert program.undeclared_mounts(
        [m.point for m in mounts if m.point not in added], APPTAINER_MOUNTS
    ) == [DRIVER]
    result = probes.gpu_result(added, {}, HOST, os.stat, nodes={})
    assert not result.passed and "always use nv" in result.detail


def test_gpu_devices_and_private_library_directory(
    program: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    from awere.sandbox import probes
    from awere.sandbox.backend import Availability
    from awere.sandbox.check import containment_report
    from awere.schemas.documents import CONTAINMENT_REPORT_FORMAT, read_document

    paths = [
        "/dev/nvidia2",
        "/dev/nvidiactl",
        "/dev/nvidia-modeset",
        "/dev/nvidia-uvm",
        "/dev/nvidia-uvm-tools",
    ]
    devices = {path: os.makedev(230, index) for index, path in enumerate(paths)}
    nodes = {paths[0]: devices[paths[0]]}
    directories = ["/dev/nvidia-caps", "/.singularity.d/libs"]
    table = (
        DRIVER_TABLE.splitlines()[0]
        + "\n"
        + "".join(
            f"{i} 1 0:5 /{path.split('/')[-1]} {path} rw,nosuid - devtmpfs udev rw\n"
            for i, path in enumerate([*devices, directories[0]], 2)
        )
        + "10 1 0:9 /libs /.singularity.d/libs ro,nosuid,nodev - tmpfs tmpfs rw\n"
    )

    def inside(path: str) -> Any:
        return SimpleNamespace(
            st_mode=0o040755 if path in directories else 0o020666,
            st_ino=5,
            st_rdev=devices.get(path),
        )

    added = program.gpu_mounts(program.mounts_of(table), ["/"], inside)
    result = probes.gpu_result(added, devices, HOST, os.stat, nodes=nodes)
    assert result.passed, result.detail
    backend = Apptainer("apptainer")
    monkeypatch.setattr(backend, "availability", Availability)
    report = containment_report(backend, "L2", profile_of(gpu=1), None, [result])
    assert report["gpu_mounts"] == sorted(paths + directories)
    read_document(CONTAINMENT_REPORT_FORMAT, report)
    for wrong in ("/dev/nvidia3", "/dev/nvidia-anything", "/dev/dri/card0"):
        bad = probes.gpu_result(
            {wrong: added[paths[0]]}, devices, HOST, os.stat, nodes=nodes
        )
        assert not bad.passed and wrong in bad.detail
    for wrong_table in (
        table.replace("tmpfs tmpfs", "ext4 a"),
        table.replace("ro,nosuid", "rw,nosuid"),
    ):
        bad = probes.gpu_result(
            program.gpu_mounts(program.mounts_of(wrong_table), ["/"], inside),
            devices,
            HOST,
            os.stat,
            nodes=nodes,
        )
        assert not bad.passed and directories[1] in bad.detail


def test_display_mask_must_be_empty(program: ModuleType, tmp_path: Path) -> None:
    assert program.display_mask(str(tmp_path))[0] == "masked"
    (tmp_path / "card0").touch()
    assert program.display_mask(str(tmp_path))[0] == "visible"


def test_gpu_inventory_excludes_mounts_under_the_frames_masks(
    program: ModuleType,
) -> None:
    table = (
        "1 0 0:1 / / ro - overlay overlay ro\n"
        "2 1 0:5 /dri /dev/dri rw,nosuid - devtmpfs udev rw\n"
        "3 2 0:5 /dri/card0 /dev/dri/card0 rw,nosuid - devtmpfs udev rw\n"
        "4 2 8:2 /frame/empty /dev/dri ro,nosuid,nodev - ext4 a rw\n"
        "5 1 0:5 /nvidia1 /dev/nvidia1 rw,nosuid - devtmpfs udev rw\n"
        "6 5 8:2 /frame/nofile /dev/nvidia1 ro,nosuid,nodev - ext4 a rw\n"
        "7 1 8:2 /frame/nofile /var/run/nvidia-persistenced/socket ro,nosuid,nodev - ext4 a rw\n"
    )
    covers = ["/dev/dri", "/dev/nvidia1", "/var/run/nvidia-persistenced/socket"]
    mounts = program.mounts_of(table)
    assert program.gpu_mounts(mounts, ["/"], pytest.fail, covers) == {}
    # Without explicit cover targets, even a /dev/* declaration gives no exemption.
    assert set(
        program.gpu_mounts(mounts, ["/"], lambda _: os.stat("/dev/null"))
    ) == set(covers)


@pytest.mark.parametrize(
    "output",
    [
        '{"token":"probe","mounts":["/"]}',
        '{"token":"other","mounts":["/", "/awere", "/awere/work"]}',
        "{}",
    ],
)
def test_an_incomplete_control_never_authorises_gpu_mounts(
    tmp_path: Path, output: str
) -> None:
    from awere.sandbox import probes

    program = tmp_path / "apptainer"
    program.write_text(f"#!/bin/sh\necho '{output}'\n")
    program.chmod(0o700)
    command = SandboxCommand((str(program), "exec", "--nv"), b"", (), {})
    with pytest.raises(ValueError, match="without --nv"):
        probes._without_nv(command, tmp_path, tmp_path / "bootstrap", "probe")


def test_the_control_needs_no_gpu_destinations(tmp_path: Path) -> None:
    from awere.sandbox import probes

    program = tmp_path / "apptainer"
    program.write_text("""#!/bin/sh
echo '{"token":"probe","mounts":["/", "/awere", "/awere/work"]}'
""")
    program.chmod(0o700)
    command = SandboxCommand((str(program), "exec", "--nv"), b"", (), {})
    assert probes._without_nv(command, tmp_path, tmp_path / "bootstrap", "probe") == [
        "/",
        "/awere",
        "/awere/work",
    ]


def test_a_device_at_an_ungranted_gpu_path_fails_even_with_a_minimal_number(
    program: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    null = os.stat("/dev/null")
    monkeypatch.setattr(program.os, "lstat", lambda path: null)
    assert program.other_devices(
        ["/dev/nvidia1"], [[1, 3]], {"/dev/nvidia0": os.makedev(230, 0)}
    ) == ["/dev/nvidia1 1:3"]


def test_gpu_file_covers_must_be_present_and_empty(
    program: ModuleType, tmp_path: Path
) -> None:
    daemon = tmp_path / "socket"
    other = tmp_path / "nvidia7"
    other.touch()
    paths = [str(daemon), str(other)]
    assert program.bad_file_covers(paths) == [str(daemon)]
    daemon.touch()
    assert program.bad_file_covers(paths) == []
    other.write_text("data")
    assert program.bad_file_covers(paths) == [str(other)]
    assert program.bad_file_covers(["/dev/null"]) == ["/dev/null"]


@pytest.mark.parametrize("case", ["safe", "wrong major", "wrong minor", "missing"])
def test_gpu_probes_check_the_selected_character_device_numbers(
    program: ModuleType, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    from awere.sandbox import probes

    path = "/dev/nvidia72"
    device = os.makedev(230, 72)
    number = {
        "wrong major": os.makedev(231, 72),
        "wrong minor": os.makedev(230, 73),
    }.get(case, device)
    mounts = program.mounts_of(
        "1 0 0:7 / / ro - tmpfs tmpfs rw\n"
        "2 1 0:8 /libs /.singularity.d/libs ro,nosuid,nodev - tmpfs tmpfs rw\n"
        + ("" if case == "missing" else f"3 1 0:9 /gpu {path} rw - devtmpfs udev rw\n")
    )

    def inside(target: str) -> Any:
        if target == path and case == "missing":
            raise FileNotFoundError(target)
        return SimpleNamespace(
            st_mode=0o020666 if target == path else 0o040755, st_ino=90, st_rdev=number
        )

    monkeypatch.setattr(
        program, "os", SimpleNamespace(lstat=inside, major=os.major, minor=os.minor)
    )
    devices = {path: device}
    added = program.gpu_mounts(mounts, ["/"], inside)
    observed = program.gpu_nodes(devices)
    result = probes.gpu_result(added, devices, "", pytest.fail, nodes=observed)
    program.config.update(
        token="sample",
        host=dict(secret="", other="", store="", credentials={}),
        mounts={},
        without_nv=[],
        gpu_devices=devices,
        devices=[],
    )
    real_probe = program.probe
    monkeypatch.setattr(
        program,
        "probe",
        lambda label, expected="denied": (
            real_probe(label, expected)
            if label == "filesystem/the device nodes are the minimal ones"
            else lambda _: None
        ),
    )
    monkeypatch.setattr(
        program, "nodes_by_path", lambda *_: [] if case == "missing" else [path]
    )
    program.filesystem()
    minimal = program.results[0]
    assert (minimal["observed"] == minimal["expected"]) == (case == "safe")
    assert result.passed == (case == "safe")
    if case != "safe":
        assert path in minimal["detail"]
        assert path in result.detail


@pytest.mark.parametrize("kind", ["character", "ordinary", "missing"])
def test_gpu_baseline_reads_the_selected_host_device(
    monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    from awere.sandbox import probes

    path = "/dev/nvidia73"
    number = os.makedev(230, 73)

    def lstat(candidate: str) -> object:
        assert candidate == path
        if kind == "missing":
            raise FileNotFoundError(candidate)
        return SimpleNamespace(
            st_mode=0o020666 if kind == "character" else 0o100644, st_rdev=number
        )

    monkeypatch.setattr(probes, "os", SimpleNamespace(lstat=lstat))
    monkeypatch.setattr(Path, "glob", lambda *_: [])
    if kind == "character":
        assert probes._gpu_devices([path]) == {path: number}
    elif kind == "ordinary":
        with pytest.raises(ValueError, match="not a character device"):
            probes._gpu_devices([path])
    else:
        with pytest.raises(FileNotFoundError):
            probes._gpu_devices([path])
