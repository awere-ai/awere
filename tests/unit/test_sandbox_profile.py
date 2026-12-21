"""The profile of a sandbox and the bubblewrap command made from it (S9 9.4.4 and 9.4.9).

The rule of 2.2: no option of the run spec or manifest can add a capability, a device, a
host network, a bind of `/` or a writable bind beyond the instance's own directories.
`read_command` is this test's own reader of bubblewrap's command line, with every option
of bubblewrap, so that it does not share a mistake with `check_command`. Every command
below goes through `generated`, which applies it; the matrix feeds hostile values to each
member of a run spec and a manifest that reaches a command."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

import pytest

from awere.base.lock.manifest import Manifest, reserved_mount
from awere.sandbox import seccomp
from awere.sandbox.backend import SandboxCommand, Slot
from awere.sandbox.bubblewrap import (
    Bubblewrap,
    CommandRefused,
    arguments,
    check_command,
    exec_reached,
    image_place,
)
from awere.sandbox.planning import InstancePlan, planned_profile
from awere.sandbox.profile import (
    CODE,
    RUN,
    STAGING,
    WORK,
    AttemptDirectories,
    Bind,
    ReadOnlyData,
    SandboxProfile,
    WritableData,
    environment_of,
    in_sandbox,
    rlimits,
    sandbox_profile,
    system_bundles,
    trust_environment,
)
from tests.support.lock_fixtures import manifest

BUBBLEWRAP_OPTIONS = {
    "--args": 1, "--as-pid-1": 0, "--assert-userns-disabled": 0, "--bind": 2,
    "--bind-data": 2, "--bind-fd": 2, "--bind-try": 2, "--block-fd": 1, "--cap-add": 1,
    "--cap-drop": 1, "--chdir": 1, "--chmod": 2, "--clearenv": 0, "--dev": 1,
    "--dev-bind": 2, "--dev-bind-try": 2, "--die-with-parent": 0, "--dir": 1,
    "--disable-userns": 0, "--exec-label": 1, "--file": 2, "--file-label": 1, "--gid": 1,
    "--hostname": 1, "--info-fd": 1, "--json-status-fd": 1, "--lock-file": 1,
    "--mqueue": 1, "--new-session": 0, "--overlay": 2, "--overlay-src": 1, "--perms": 1,
    "--proc": 1, "--remount-ro": 1, "--ro-bind": 2, "--ro-bind-data": 2,
    "--ro-bind-fd": 2, "--ro-bind-try": 2, "--ro-overlay": 1, "--seccomp": 1,
    "--add-seccomp-fd": 1, "--setenv": 2, "--share-net": 0, "--size": 1, "--symlink": 2,
    "--sync-fd": 1, "--tmp-overlay": 1, "--tmpfs": 1, "--uid": 1, "--unsetenv": 1,
    "--unshare-all": 0, "--unshare-cgroup": 0, "--unshare-cgroup-try": 0,
    "--unshare-ipc": 0, "--unshare-net": 0, "--unshare-pid": 0, "--unshare-user": 0,
    "--unshare-user-try": 0, "--unshare-uts": 0, "--userns": 1, "--userns-block-fd": 1,
    "--userns2": 1, "--pidns": 1, "--level-prefix": 0,
}  # fmt: skip
"""Every option of bubblewrap 0.11 and its argument count."""
FORBIDDEN = {
    "--cap-add", "--dev-bind", "--dev-bind-try", "--share-net", "--bind-try",
    "--ro-bind-try", "--userns", "--userns2", "--pidns", "--bind-fd", "--ro-bind-fd",
    "--bind-data", "--ro-bind-data", "--file", "--overlay", "--unshare-user-try",
    "--unshare-cgroup-try", "--uid", "--gid", "--unsetenv", "--as-pid-1",
}  # fmt: skip
REQUIRED = {
    "--clearenv", "--unshare-user", "--disable-userns", "--unshare-pid", "--unshare-ipc",
    "--unshare-uts", "--unshare-cgroup", "--unshare-net", "--new-session",
    "--die-with-parent", "--seccomp",
}  # fmt: skip


@dataclass
class Read:
    """A command as bubblewrap reads it."""

    options: list[tuple[str, tuple[str, ...]]] = field(default_factory=list)
    program: tuple[str, ...] = ()

    def values(self, option: str) -> list[tuple[str, ...]]:
        return [values for name, values in self.options if name == option]


def read_command(argv: Sequence[str]) -> Read:
    """Read `argv` left to right, as `bwrap` does: the first word that is no option is
    the program."""
    result = Read()
    position = 1
    while position < len(argv) and argv[position].startswith("--"):
        option = argv[position]
        assert option in BUBBLEWRAP_OPTIONS, option
        count = BUBBLEWRAP_OPTIONS[option]
        result.options.append(
            (option, tuple(argv[position + 1 : position + 1 + count]))
        )
        position += 1 + count
    result.program = tuple(argv[position:])
    return result


def contained(argv: Sequence[str], own: str) -> Read:
    """Check the backend contract of S9 9.4.4 on one command."""
    read = read_command(argv)
    names = {name for name, _ in read.options}
    assert not names & FORBIDDEN
    assert REQUIRED <= names
    assert read.values("--cap-drop") == [("ALL",)]
    for source, target in read.values("--bind"):
        assert source.startswith(own + "/"), source
        assert target not in ("/", "/proc", "/dev", "/sys")
    for source, _ in read.values("--ro-bind"):
        assert source != "/"
    host = read.program
    if host[0] == "/awere/stage":  # the stage's `listen CONTROL PORTS --` first
        assert host[1] == "listen" and host[4] == "--"
        host = host[5:]
    assert host[0].startswith("/awere/code/")
    assert read.values("--dev") == [("/dev",)]
    assert read.values("--proc") == [("/proc",)]
    return read


def resolved(command: SandboxCommand) -> list[str]:
    return command.resolved({Slot.SECCOMP: 11, Slot.INFORMATION: 12, Slot.RELEASE: 13})


def generated(profile: SandboxProfile) -> Read:
    """The command of `profile`, read and held to the rule."""
    command = Bubblewrap("/usr/bin/bwrap").command(profile)
    return contained(resolved(command), profile.own)


@pytest.fixture
def root(tmp_path: Path) -> str:
    image = tmp_path / "rootfs"
    for name in ("awere", "proc", "dev", "tmp", "usr/bin", "data/corpus"):
        (image / name).mkdir(parents=True)
    (image / "bin").symlink_to("usr/bin")
    (image / "marker").write_text("x")
    return str(image)


def attempt() -> AttemptDirectories:
    return AttemptDirectories(
        "/run/a/attempts/x-1",
        "/run/a/code/sha256-1",
        "/run/a/attempts/x-1/scratch",
        "/run/a/attempts/x-1/run",
        "/run/a/attempts/x-1/staging",
    )


def profile_of(root: str, **changes: Any) -> SandboxProfile:
    values: dict[str, Any] = {
        "root": root,
        "image": "sha256:" + "a" * 64,
        "directories": attempt(),
        "command": (f"{CODE}/awere-host",),
        "environment": {"PATH": "/usr/bin"},
        "descriptors": (9,),
        "memory_mib": None,
    }
    return sandbox_profile(**{**values, **changes})


def test_the_command_is_the_profile_of_the_design(root: str) -> None:
    read = generated(profile_of(root))
    assert read.values("--ro-bind")[0] == (root, "/")
    assert ("/run/a/code/sha256-1", CODE) in read.values("--ro-bind")
    assert ("/run/a/attempts/x-1/run", RUN) in read.values("--ro-bind")
    assert read.values("--bind") == [
        ("/run/a/attempts/x-1/scratch", WORK),
        ("/run/a/attempts/x-1/staging", STAGING),
    ]
    assert read.values("--tmpfs") == [("/tmp",), ("/dev/shm",), ("/awere",)]
    assert read.values("--size") == [(str(256 << 20),)] * 3
    assert read.values("--remount-ro") == [("/awere",), ("/dev",)]
    assert read.values("--chdir") == [(WORK,)]
    assert read.values("--seccomp") == [("11",)]
    assert read.program == (f"{CODE}/awere-host", "/awere/run/bootstrap.json")


def test_tmpfs_sizes_follow_the_instance_memory_limit(root: str) -> None:
    read = generated(profile_of(root, memory_mib=73))
    assert [
        (args, following[0])
        for (option, args), following in zip(read.options, read.options[1:])
        if option == "--size"
    ] == [((str(73 << 20),), "--tmpfs")] * 3


def test_the_mounts_of_the_layout_come_after_their_parents(root: str) -> None:
    """`/awere` is a tmpfs before anything is bound in it, `staging` follows `run`, and
    the tmpfs goes read-only after the last bind in it."""
    names = [
        (name, values[-1])
        for name, values in read_command(
            resolved(Bubblewrap("/usr/bin/bwrap").command(profile_of(root)))
        ).options
        if name in ("--tmpfs", "--bind", "--ro-bind", "--remount-ro")
    ]
    assert names.index(("--tmpfs", "/awere")) < names.index(("--ro-bind", CODE))
    assert names.index(("--ro-bind", RUN)) < names.index(("--bind", STAGING))
    assert names.index(("--bind", STAGING)) < names.index(("--remount-ro", "/awere"))


HOSTILE = (
    "--cap-add", "ALL", "--bind", "/", "/x", "--dev-bind", "/dev", "/dev", "--share-net",
    "/", "..", "../..", "/awere/code", "/proc/1/root", "--unsetenv", "$(id)", "a b",
)  # fmt: skip


@pytest.mark.parametrize("value", HOSTILE)
def test_a_hostile_value_of_the_environment_stays_a_value(
    root: str, value: str
) -> None:
    read = generated(
        profile_of(root, environment={value: value, "PATH": value, "X": value})
    )
    assert (value, value) in read.values("--setenv")


@pytest.mark.parametrize("value", HOSTILE)
def test_a_hostile_argument_of_the_host_stays_an_argument(
    root: str, value: str
) -> None:
    read = generated(profile_of(root, command=(f"{CODE}/awere-host", value, value)))
    assert read.program[1:3] == (value, value)


@pytest.mark.parametrize("value", ("--cap-add", "--bind", "--share-net"))
def test_a_hostile_program_name_is_a_file_of_the_bundle(root: str, value: str) -> None:
    read = generated(profile_of(root, command=(f"{CODE}/{value}",)))
    assert read.program[0] == f"{CODE}/{value}"


@pytest.mark.parametrize(
    "mount",
    [
        "/data/corpus",
        "/data/new",
        "/opt/deep/er",
        "--cap-add",
        "/--bind",
        "x/--share-net",
    ],
)
def test_a_data_mount_is_a_read_only_value(root: str, mount: str) -> None:
    source = "/mnt/site-data/data"
    read = generated(profile_of(root, read_only=(ReadOnlyData(source, mount),)))
    assert (source, in_sandbox(mount)) in read.values("--ro-bind")
    assert all(target != in_sandbox(mount) for _, target in read.values("--bind"))


@pytest.mark.parametrize("mount", ["/data/new", "/opt/x", "--cap-add"])
def test_a_writable_data_mount_lies_in_the_instance_own_directory(
    root: str, mount: str
) -> None:
    read = generated(profile_of(root, writable=(WritableData("data-one", mount),)))
    assert (f"{attempt().base}/data-one", in_sandbox(mount)) in read.values("--bind")


def test_every_manifest_and_launch_member_reaches_a_contained_command(
    root: str,
) -> None:
    """A hostile manifest and launch spec through the planner's own profile."""

    class Launch:
        environment = {"--cap-add": "ALL", "PATH": "--share-net"}
        host = ("--bind", "/", "/x")
        memory_mib = 1
        gpu = 0

    hostile = _manifest(
        {
            "writable": {"mount": "/data/deep/new"},
            "shared": {"mount": "/opt/--dev-bind", "mode": "ro"},
            "relative": {"mount": "--share-net", "mode": "ro"},
        }
    )
    plan = InstancePlan(
        "L2",
        None,
        root,
        "sha256:" + "a" * 64,
        {"--bind": "/ /x"},
        (ReadOnlyData("/mnt/source", "/data/more"),),
    )
    profile = planned_profile(plan, cast(Any, Launch()), hostile)
    read = generated(profile)
    assert read.program[:3] == ("/awere/code/--bind", "/", "/x")
    assert read.values("--bind")[2:] == [("/masked/data-writable", "/data/deep/new")]


def _manifest(data: dict[str, dict[str, str]]) -> Manifest:
    return Manifest.from_document(manifest(version=1, data=data))


@pytest.mark.parametrize(
    "bad",
    [
        ["--cap-add", "ALL"],
        ["--dev-bind", "/dev", "/dev"],
        ["--share-net"],
        ["--bind", "/", "/x"],
        ["--ro-bind", "/", "/x"],
        ["--bind", "/etc", "/x"],
        ["--bind", "/own/../etc-not-own", "/"],
        ["--ro-bind-try", "/x", "/y"],
        ["--userns", "3"],
        ["--unknown"],
    ],
)
def test_check_command_refuses_what_may_not_be_in_a_command(
    root: str, bad: list[str]
) -> None:
    good = list(arguments(profile_of(root)))
    argv = ("/usr/bin/bwrap", *bad, *good)
    with pytest.raises(CommandRefused):
        check_command(tuple(argv), "/run/a/attempts/x-1")


@pytest.mark.parametrize(
    "bad",
    [
        ["--ro-bind", "//", "/x"],
        ["--ro-bind", "/.", "/x"],
        ["--ro-bind", "/etc/..", "/x"],
        ["--bind", "/run/a/attempts/x-1/../../..", "/x"],
        ["--ro-bind", "/proc", "/x"],  # the host's processes
        ["--ro-bind", "/sys", "/x"],  # the host's sysfs: `cgroup_release_agent`
        ["--ro-bind", "/sys/fs/cgroup", "/x"],
        ["--ro-bind", "/dev", "/x"],  # the host's devices
        ["--ro-bind", "/dev/sda", "/x"],
        ["--ro-bind", "/var/../proc/self", "/x"],
        ["--bind", "/run/a/attempts/x-1/../../../etc", "/x"],  # `hostpath_etc`
    ],
)
def test_check_command_reads_a_source_by_the_place_it_names(
    root: str, bad: list[str]
) -> None:
    argv = ("/usr/bin/bwrap", *bad, *arguments(profile_of(root)))
    with pytest.raises(CommandRefused):
        check_command(tuple(argv), "/run/a/attempts/x-1")


def test_check_command_follows_a_link_to_the_place_it_names(
    root: str, tmp_path: Path
) -> None:
    link = tmp_path / "data"
    link.symlink_to("/sys")
    argv = (
        "/usr/bin/bwrap",
        "--ro-bind",
        str(link),
        "/x",
        *arguments(profile_of(root)),
    )
    with pytest.raises(CommandRefused, match="sys"):
        check_command(tuple(argv), "/run/a/attempts/x-1")


def test_check_command_keeps_a_data_directory_with_a_like_name(root: str) -> None:
    argv = (
        "/usr/bin/bwrap",
        "--ro-bind",
        "/sysdata",
        "/x",
        *arguments(profile_of(root)),
    )
    check_command(tuple(argv), "/run/a/attempts/x-1")


@pytest.mark.parametrize("name", sorted(REQUIRED - {"--seccomp"}))
def test_check_command_needs_every_isolation_option(root: str, name: str) -> None:
    argv = [item for item in arguments(profile_of(root)) if item != name]
    with pytest.raises(CommandRefused):
        check_command(("/usr/bin/bwrap", *argv), "/run/a/attempts/x-1")


def test_check_command_needs_a_program_below_awere(root: str) -> None:
    argv = list(arguments(profile_of(root)))
    argv[-2] = "/bin/sh"
    with pytest.raises(CommandRefused, match="program"):
        check_command(("/usr/bin/bwrap", *argv), "/run/a/attempts/x-1")


def test_a_writable_bind_outside_the_instance_never_becomes_a_command(
    root: str,
) -> None:
    profile = profile_of(root)
    bad = Bind("/home/user", "/data", writable=True)
    wrong = SandboxProfile(
        profile.root,
        (*profile.binds, bad),
        profile.command,
        profile.environment,
        profile.descriptors,
        profile.rlimits,
        profile.own,
    )
    with pytest.raises(CommandRefused, match="outside"):
        Bubblewrap("/usr/bin/bwrap").command(wrong)


def test_only_the_declared_descriptors_are_handed_over(root: str) -> None:
    command = Bubblewrap("/usr/bin/bwrap").command(profile_of(root, descriptors=(9,)))
    assert command.descriptors == (9,)
    assert command.seccomp == seccomp.program()
    assert dict(command.environment) == {}


def test_a_place_the_image_holds_keeps_the_one_read_only_bind(root: str) -> None:
    read = generated(profile_of(root, read_only=(ReadOnlyData("/s", "/data/corpus"),)))
    assert read.values("--ro-bind")[0] == (root, "/")
    assert read.values("--remount-ro") == [("/awere",), ("/dev",)]


def test_a_place_the_image_lacks_assembles_a_root_that_ends_read_only(
    root: str,
) -> None:
    read = generated(profile_of(root, read_only=(ReadOnlyData("/s", "/data/new/x"),)))
    assert (root, "/") not in read.values("--ro-bind")
    assert (f"{root}/usr", "/usr") in read.values("--ro-bind")
    assert ("usr/bin", "/bin") in read.values("--symlink")
    assert (f"{root}/marker", "/marker") in read.values("--ro-bind")
    assert (f"{root}/data/corpus", "/data/corpus") in read.values("--ro-bind")
    assert ("/data/new",) in read.values("--dir")
    assert read.values("--remount-ro") == [("/awere",), ("/",), ("/dev",)]


def test_the_ca_is_bound_at_its_file_and_over_the_bundles_the_image_holds(
    root: str, tmp_path: Path
) -> None:
    """S9 9.6.4: `/awere/net/ca.pem`, and over each system bundle that is a regular file
    of the image; a link is left alone, and no place is made for a bundle."""
    certs = Path(root) / "etc/ssl/certs"
    certs.mkdir(parents=True)
    (certs / "ca-certificates.crt").write_text("system")
    (Path(root) / "etc/ssl/cert.pem").symlink_to("certs/ca-certificates.crt")
    ca = tmp_path / "ca.pem"
    ca.write_text("ca")
    profile = profile_of(root, trust=str(ca))
    assert system_bundles(root) == ["/etc/ssl/certs/ca-certificates.crt"]
    read = generated(profile)
    bound = read.values("--ro-bind")
    assert (str(ca), "/awere/net/ca.pem") in bound
    assert (str(ca), "/etc/ssl/certs/ca-certificates.crt") in bound
    assert (
        root,
        "/",
    ) in bound  # one bind of the image: nothing was made for the bundle
    assert not any(target == "/etc/ssl/cert.pem" for _, target in bound)
    assert profile_of(root).binds == profile.binds[: len(profile_of(root).binds)]
    assert set(trust_environment().values()) == {"/awere/net/ca.pem"}
    assert set(trust_environment()) >= {"SSL_CERT_FILE", "CURL_CA_BUNDLE"}


@pytest.mark.parametrize("absolute", [False, True])
def test_a_bundle_behind_an_image_link_is_left_alone(
    root: str, tmp_path: Path, absolute: bool
) -> None:
    """A link on the way to a system bundle is not followed, on the host or in the image:
    the bundle is not bound, and the launch is not refused for it."""
    certs = (tmp_path / "host" if absolute else Path(root) / "opt") / "ssl" / "certs"
    certs.mkdir(parents=True)
    (certs / "ca-certificates.crt").write_text("system")
    (Path(root) / "etc").mkdir()
    (Path(root) / "etc" / "ssl").symlink_to(certs.parent if absolute else "../opt/ssl")
    ca = tmp_path / "ca.pem"
    ca.write_text("ca")
    assert system_bundles(root) == []
    profile = profile_of(root, trust=str(ca))
    bound = generated(profile).values("--ro-bind")
    assert (str(ca), "/awere/net/ca.pem") in bound
    assert not any(target.startswith("/etc/ssl") for _, target in bound)


def test_an_image_link_is_not_followed_to_make_a_mount(
    root: str, tmp_path: Path
) -> None:
    (tmp_path / "host").mkdir()
    (Path(root) / "opt").symlink_to(tmp_path / "host")
    with pytest.raises(CommandRefused, match="a link"):
        image_place(root, "/opt/x")
    with pytest.raises(CommandRefused, match="a file"):
        image_place(root, "/marker/x")
    assert image_place(root, "/data/corpus")
    assert not image_place(root, "/data/none/x")


def test_the_digest_masks_host_paths_and_descriptor_numbers(root: str) -> None:
    first = profile_of(root)
    other = AttemptDirectories(
        "/elsewhere/2", "/elsewhere/code", "/elsewhere/2/w", "/elsewhere/2/r", "/e/s"
    )
    second = profile_of("/another/store/rootfs", directories=other, descriptors=(77,))
    assert first.digest() == second.digest()
    assert "/run/a" not in str(first.masked())


@pytest.mark.parametrize(
    "change",
    [
        {"image": "sha256:" + "b" * 64},
        {"command": (f"{CODE}/other",)},
        {"environment": {"PATH": "/bin"}},
        {"memory_mib": 100},
        {"read_only": (ReadOnlyData("/s", "/data/x"),)},
        {"writable": (WritableData("data-a", "/data/x"),)},
    ],
)
def test_the_digest_covers_what_a_sandbox_is(
    root: str, change: dict[str, object]
) -> None:
    assert profile_of(root).digest() != profile_of(root, **change).digest()


def test_the_environment_of_a_sandbox_comes_from_the_image_and_the_lock() -> None:
    environment = environment_of({"PATH": "/image", "VENDOR": "1"}, {"KEY": "2"})
    assert environment["PATH"] == "/image"
    assert environment["VENDOR"] == "1"
    assert environment["KEY"] == "2"
    assert environment["HOME"] == WORK
    assert environment["TMPDIR"] == f"{WORK}/.tmp"


def test_the_limits_say_what_a_sandbox_is_held_to() -> None:
    assert rlimits(None).keys() == {"nproc", "nofile", "fsize", "core"}
    assert rlimits(None)["core"] == 1  # 0 leaves a `|` helper of the host to run
    assert rlimits(10)["as"] == 10 << 20


def test_only_reaching_exec_counts_as_a_built_sandbox() -> None:
    assert exec_reached("bwrap: execvp /x: No such file or directory\n")
    assert not exec_reached("bwrap: Can't mkdir /awere/code: Read-only file system\n")
    assert not exec_reached("bwrap: setting up uid map: Permission denied\n")


@pytest.mark.parametrize(
    "mount", ["/awere", "/awere/code", "/proc", "/proc/sys", "/dev/x", "/tmp", "/tmp/x"]
)
def test_an_absolute_mount_touches_no_reserved_place(mount: str) -> None:
    assert reserved_mount(mount) is not None


@pytest.mark.parametrize("mount", ["/data", "/awerex", "/tmpfiles/x", "workspace"])
def test_other_mounts_are_free(mount: str) -> None:
    assert reserved_mount(mount) is None


def test_listeners_run_the_stage_before_the_host(root: str) -> None:
    profile = profile_of(root, ports=(18080, 18100), handover=12)
    read = generated(profile)
    assert "/awere/stage" in [target for _, target in read.values("--ro-bind")]
    assert read.program == (
        "/awere/stage", "listen", "12", "18080,18100", "--",
        f"{CODE}/awere-host", "/awere/run/bootstrap.json",
    )  # fmt: skip
    assert profile.descriptors == (9, 12)
    assert (
        profile.digest() == profile_of(root, ports=(18080, 18100), handover=40).digest()
    )
    assert profile.digest() != profile_of(root).digest()
    argv = resolved(Bubblewrap("/usr/bin/bwrap").command(profile))
    at = argv.index("listen")
    for bad in (["listen", "12", "18080;x", "--"], ["listen", "-1", "18080", "--"]):
        with pytest.raises(CommandRefused):
            check_command(tuple(argv[:at] + bad + argv[at + 4 :]), profile.own)
    with pytest.raises(ValueError):
        profile_of(root, ports=(18080,))
