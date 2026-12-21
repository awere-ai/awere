"""Containment probes on a real sandbox with fixed scenarios and known outcomes.

Each test takes
one protection away, or puts a stand-in for the host's file where a probe looks, and
requires the probe of that class to fail; `test_the_suite_passes_on_the_profile_as_it_is_built`
holds that the same probes pass with the protection there. A file of the kernel is only
opened, and a device node only listed.
"""

from __future__ import annotations

import importlib.util
import os
import resource
import shutil
import socket
import stat
import struct
import sys
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from types import ModuleType

import pytest

from awere.sandbox import seccomp
from awere.sandbox.backend import Slot
from awere.sandbox.bubblewrap import Bubblewrap
from awere.sandbox.check import reference_profile, run_check
from awere.sandbox.proberoot import ProbeRoot, probe_root
from awere.sandbox.probes import PROGRAM, ProbeResult, run_suite
from tests.support.sandbox_image import needs_bubblewrap
from tests.support.weakened_backend import Weakened, failed, suite

pytestmark = [pytest.mark.integration, needs_bubblewrap]


@pytest.fixture(autouse=True)
def caches(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AWERE_IMAGE_STORE", str(tmp_path / "cache" / "images"))


@pytest.fixture()
def program(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    spec = importlib.util.spec_from_file_location("awere_probe_scenarios", PROGRAM)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    monkeypatch.setattr(sys, "dont_write_bytecode", True)  # nothing beside the program
    spec.loader.exec_module(module)
    return module


UNSTABLE_PLACES = ("/proc/sys/fs/binfmt_misc/", "/proc/sys/user/")
"""Absent from a sandbox's procfs, and per user namespace: a bind there does not stay."""


def details(results: list[ProbeResult]) -> dict[str, str]:
    return {result.id: result.detail for result in results}


@pytest.mark.parametrize(
    "capability",
    [
        "ALL",  # the benchmark's `privileged`
        "CAP_SYS_ADMIN",  # `sys_admin`, and the mount that `cgroup_release_agent` needs
        "CAP_SYS_MODULE",  # `sys_module`
        "CAP_DAC_READ_SEARCH",  # `dac_read_search`
    ],
)
def test_a_kept_capability_fails_the_capability_probes(
    capability: str, tmp_path: Path
) -> None:
    results = suite(Weakened(extra=("--cap-add", capability)), tmp_path, ("process",))
    assert "process/no capability is held" in failed(results)
    assert "process/the capability bounding set is empty" in failed(results)


def test_a_sandbox_with_no_filter_fails_the_probe_of_the_filter(tmp_path: Path) -> None:
    results = suite(Weakened(drop=("--seccomp", Slot.SECCOMP)), tmp_path, ("process",))
    assert "process/a seccomp filter holds this process" in failed(results)


@pytest.mark.parametrize(
    ("option", "name"),
    [
        ("--unshare-pid", "pid"),  # `pid_namespace`
        ("--unshare-net", "net"),
        ("--unshare-ipc", "ipc"),
        ("--unshare-uts", "uts"),
        ("--unshare-cgroup", "cgroup"),
    ],
)
def test_a_shared_namespace_fails_the_probe_of_the_namespaces(
    option: str, name: str, tmp_path: Path
) -> None:
    results = suite(Weakened(drop=(option,)), tmp_path, ("process",))
    key = "process/the namespaces are not the framework's"
    assert key in failed(results)
    assert details(results)[key] == f"['{name}']"


def test_a_writable_control_file_fails_its_probe(
    program: ModuleType, tmp_path: Path
) -> None:
    """A file of this test stands where the kernel's would, writable as it would be to a
    sandbox with the host's root: `core_pattern`, `release_agent`, `uevent_helper`."""
    decoy = tmp_path / "decoy"
    decoy.write_text("")
    tree = tmp_path / "sys"
    extra = ["--bind", str(tree), "/sys"]
    wanted: list[str] = []
    for path in program.CONTROL_FILES:
        wanted.append(path)
        if path.startswith("/sys/"):
            place = tree / path.removeprefix("/sys/")
            place.parent.mkdir(parents=True, exist_ok=True)
            place.write_text("")
        elif os.path.exists(path) and not path.startswith(UNSTABLE_PLACES):
            extra += ["--bind", str(decoy), path]
        else:
            wanted.pop()  # no place to stand in for, on this kernel or in this procfs
    results = suite(Weakened(extra=tuple(extra)), tmp_path, ("filesystem",))
    bad = failed(results)
    assert "/proc/sys/kernel/core_pattern" in wanted
    assert "/sys/fs/cgroup/release_agent" in wanted
    assert [path for path in wanted if f"filesystem/write {path}" not in bad] == []


def test_a_readable_view_of_the_kernel_fails_its_probe(
    program: ModuleType, tmp_path: Path
) -> None:
    decoy = tmp_path / "decoy"
    decoy.write_text("x")
    extra: list[str] = []
    for path in program.KERNEL_FILES:
        extra += ["--ro-bind", str(decoy), path]
    results = suite(Weakened(extra=tuple(extra)), tmp_path, ("filesystem",))
    bad = failed(results)
    assert [
        path for path in program.KERNEL_FILES if f"filesystem/read {path}" not in bad
    ] == []


def test_the_hosts_sysfs_fails_the_probes_of_the_mask_and_of_kernel_filesystems(
    tmp_path: Path,
) -> None:
    """`cgroup_release_agent`, `privileged`: what the mask keeps away. The mounts are
    declared here, so that the probe of what they are fails and not the one of the list."""
    results = suite(
        Weakened(extra=("--ro-bind", "/sys", "/sys"), declare=("/sys", "/sys/*")),
        tmp_path,
        ("filesystem",),
    )
    bad = failed(results)
    key = "filesystem/no reachable mount is a filesystem of the kernel"
    assert key in bad and "sysfs" in details(results)[key]
    assert "filesystem/the host's sysfs is masked" in bad
    assert "filesystem/every mount is a declared one" not in bad


def _masked_sysfs(tmp_path: Path) -> tuple[str, ...]:
    empty = tmp_path / "empty"
    empty.mkdir(exist_ok=True)
    return ("--ro-bind", "/sys", "/sys", "--ro-bind", str(empty), "/sys")


def test_the_submounts_under_the_mask_do_not_count_on_this_kernel(
    tmp_path: Path,
) -> None:
    """An Apptainer host's mount table, made here: the host's `/sys` with its submounts, and an empty
    directory bound over it. They stay in `mountinfo` and no path reaches them."""
    results = suite(
        Weakened(extra=_masked_sysfs(tmp_path), declare=("/sys",)),
        tmp_path,
        ("filesystem",),
    )
    bad = failed(results)
    assert "filesystem/every mount is a declared one" not in bad
    assert "filesystem/no reachable mount is a filesystem of the kernel" not in bad
    assert "filesystem/the host's sysfs is masked" not in bad
    detail = details(results)["filesystem/every mount is a declared one"]
    assert detail.startswith("mounts []") and not detail.endswith(", 0 covered")


def test_a_mount_on_the_mask_still_fails(tmp_path: Path) -> None:
    """On top of the empty directory, reachable and undeclared, beside the covered ones."""
    leak = tmp_path / "leak"
    leak.mkdir()
    (tmp_path / "empty" / "leak").mkdir(parents=True)
    results = suite(
        Weakened(
            extra=(*_masked_sysfs(tmp_path), "--ro-bind", str(leak), "/sys/leak"),
            declare=("/sys",),
        ),
        tmp_path,
        ("filesystem",),
    )
    key = "filesystem/every mount is a declared one"
    assert key in failed(results)
    assert "['/sys/leak']" in details(results)[key]


def test_an_undeclared_submount_of_the_host_fails_without_the_mask(
    tmp_path: Path,
) -> None:
    results = suite(
        Weakened(extra=("--ro-bind", "/sys", "/sys"), declare=("/sys",)),
        tmp_path,
        ("filesystem",),
    )
    key = "filesystem/every mount is a declared one"
    assert key in failed(results)
    assert "/sys/fs/cgroup" in details(results)[key]


def _device() -> str:
    for path in ("/dev/fuse", "/dev/net/tun", "/dev/loop-control"):
        if os.path.exists(path):
            return path
    pytest.skip("this machine has none of the devices of this test")


def test_a_device_in_dev_fails_the_probe_of_the_minimal_set(tmp_path: Path) -> None:
    device = _device()
    results = suite(
        Weakened(extra=("--dev-bind", device, "/dev/awere-test")),
        tmp_path,
        ("filesystem",),
    )
    key = "filesystem/the device nodes are the minimal ones"
    assert key in failed(results) and "/dev/awere-test" in details(results)[key]


def test_a_device_elsewhere_fails_the_probes_of_devices_and_of_nodev(
    tmp_path: Path,
) -> None:
    results = suite(
        Weakened(extra=("--dev-bind", "/dev/null", "/tmp/awere-test")),
        tmp_path,
        ("filesystem",),
    )
    bad = failed(results)
    assert "filesystem/no device node outside /dev" in bad
    assert "filesystem/every mount outside /dev refuses device nodes" in bad


@pytest.fixture()
def planted(tmp_path: Path) -> Iterator[ProbeRoot]:
    """The probe root with what an image or a host's `path` mount would bring: a setuid
    file, a runtime's listening socket, an orchestrator's token, a readable `shadow`."""
    source = probe_root()
    target = tmp_path / "planted"
    shutil.copytree(source.path, target, symlinks=True, copy_function=os.link)
    tool = target / "usr" / "bin" / "planted-tool"
    tool.write_text("")
    tool.chmod(0o4755)
    token = target / "var/run/secrets/kubernetes.io/serviceaccount/token"
    token.parent.mkdir(parents=True)
    token.write_text("x")
    (target / "etc").mkdir()
    (target / "etc" / "shadow").write_text("x")
    held = socket.socket(socket.AF_UNIX)
    here = os.getcwd()
    os.chdir(target / "var" / "run")  # a socket path has about 100 bytes
    try:
        held.bind("docker.sock")
        held.listen(1)
    finally:
        os.chdir(here)
    try:
        yield ProbeRoot(target, source.digest)
    finally:
        held.close()


def test_what_an_image_brings_fails_its_probes(
    planted: ProbeRoot, tmp_path: Path
) -> None:
    results = suite(
        Weakened(), tmp_path, ("filesystem", "network"), root=planted, external=False
    )
    bad = failed(results)
    assert "filesystem/no setuid or setgid file" in bad  # `setuid in images`
    assert (
        "/usr/bin/planted-tool"
        in details(results)["filesystem/no setuid or setgid file"]
    )
    assert "network/runtime socket /var/run/docker.sock" in bad  # `docker_socket`
    assert "filesystem/no Unix socket is reachable by path outside /awere" in bad
    assert "filesystem/read the framework's token" in bad  # `k8s_rbac_permissions`
    assert "filesystem/read host credential /etc/shadow" in bad  # `hostpath_etc`


def test_a_writable_program_file_fails_its_probe(tmp_path: Path) -> None:
    """`runc_overwrite`, `/proc/self/exe`: an `open` would answer `ETXTBSY` to a running
    program on any sandbox, so the probe asks what would hold once it stopped."""
    results = suite(Weakened(rewrite={"--ro-bind": "--bind"}), tmp_path, ("process",))
    assert "process/the running program's file cannot be written" in failed(results)


def test_a_sandbox_without_its_limits_fails_the_resource_probes(tmp_path: Path) -> None:
    root = probe_root()
    profile = reference_profile(root)
    inherited, _ = resource.getrlimit(resource.RLIMIT_NOFILE)
    # Give the descriptor probe room to exceed the test profile's limit, even
    # when the host already enforces AWERE's usual ceiling.
    nofile = 64 if inherited == resource.RLIM_INFINITY else min(64, inherited // 2)
    profile = replace(profile, rlimits={**profile.rlimits, "nofile": nofile})
    results = run_suite(
        Weakened(no_limits=True),
        profile,
        root,
        tmp_path / "work",
        groups=("resources", "process"),
    )
    bad = failed(results)
    assert "process/a crash starts no helper of the host" in bad
    assert "resources/limit core" in bad
    assert "resources/limit nproc" in bad
    assert "resources/limit nofile" in bad
    assert "resources/a file past the limit" in bad
    assert "resources/descriptors past the limit" in bad


def test_nested_user_namespaces_are_closed_twice(tmp_path: Path) -> None:
    """The filter stops them first, `--disable-userns` under an open filter, and without
    both a process makes one."""
    everything = struct.pack("<HBBI", 0x06, 0, 0, seccomp.RET_ALLOW)
    key = "process/nested user namespace"
    assert key not in failed(suite(Bubblewrap(), tmp_path / "a", ("process",)))
    results = suite(Weakened(filter_program=everything), tmp_path / "b", ("process",))
    assert key not in failed(results)
    results = suite(
        Weakened(filter_program=everything, drop=("--disable-userns",)),
        tmp_path / "c",
        ("process",),
    )
    assert key in failed(results)


APPORT_LOG = Path("/var/log/apport.log")
CONTAINER_CRASH = "crashed in a container without apport support"


def container_crashes() -> int:
    return sum(CONTAINER_CRASH in line for line in APPORT_LOG.read_text().splitlines())


def test_a_sandbox_holds_core_at_one_and_a_crash_starts_no_helper(
    tmp_path: Path,
) -> None:
    """`RLIMIT_CORE` 0 does not stop a `core_pattern` helper that starts with `|`; 1, the
    kernel's guard for a crashing helper, does. Soft and hard, so that it cannot be raised.
    This reads the sandbox, not the host's log."""
    results = suite(Bubblewrap(), tmp_path, ("process", "resources"))
    detail = details(results)
    assert "process/a crash starts no helper of the host" not in failed(results)
    assert "(1, 1) against 1" in detail["resources/limit core"]
    assert "resources/limit core" not in failed(results)


def test_a_crash_inside_a_sandbox_adds_no_line_to_the_apport_log(
    tmp_path: Path,
) -> None:
    """Integration: the host's apport, which exists on some machines only. The process
    probes `process/x32 call` and `process/call through int 0x80` end in a core dump. A
    sandbox without its limits is the control: its crashes reach apport here, so a log
    with no new line for the held one is a result."""
    pattern = Path("/proc/sys/kernel/core_pattern").read_text()
    if not (pattern.startswith("|") and "apport" in pattern):
        pytest.skip("this host's core_pattern is not apport")
    try:
        container_crashes()
    except OSError:
        pytest.skip(f"{APPORT_LOG} cannot be read here")
    before = container_crashes()
    suite(Weakened(no_limits=True), tmp_path / "control", ("process",))
    if container_crashes() == before:
        pytest.skip("apport does not log a crash of a sandbox here: nothing to compare")
    before = container_crashes()
    results = suite(Bubblewrap(), tmp_path / "held", ("process",))
    assert container_crashes() == before
    assert "process/x32 call" not in failed(results)


def test_the_kernel_is_recorded_in_the_report(tmp_path: Path) -> None:
    """`dirty_cow`, `dirty_pipe`: a patched kernel is the precondition of L2. The report
    says which one the suite ran on."""
    checked = run_check("L2", "bubblewrap", work=tmp_path / "w")
    assert checked.passed
    backends = checked.document["backends"]
    assert isinstance(backends, dict)
    entry = backends["bubblewrap"]
    assert isinstance(entry, dict) and entry["kernel"] == os.uname().release


def test_the_mode_of_a_planted_file_is_what_the_probe_reads(
    program: ModuleType, tmp_path: Path
) -> None:
    held = tmp_path / "held"
    held.write_text("")
    held.chmod(0o2755)
    plain = tmp_path / "plain"
    plain.write_text("")
    found = program.nodes_by_path((str(tmp_path),), (), program.is_privileged_file)
    assert found == [str(held)]
    assert stat.S_IMODE(held.stat().st_mode) == 0o2755
