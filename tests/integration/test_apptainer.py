"""The Apptainer backend in real sandboxes (S9 9.4.4).

Each test runs on `apptainer` when this machine has one that works, which is what
`tools/apptainer_verify.sh` does on an Apptainer host, and otherwise on the bubblewrap stand-in of
`tests.support.apptainer_stand_in`: the same stage, filter, limits, binds and launcher, with
bubblewrap in the place of Apptainer's namespaces.
"""

from __future__ import annotations

import asyncio
import fnmatch
import importlib.util
import json
import os
import shutil
import signal
import stat
import struct
import subprocess
import sys
from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path
from types import ModuleType
from typing import Any, cast

import pytest

from awere.attempt.evidence import iter_evidence
from awere.attempt.records import ATTEMPT_STARTED
from awere.attempt.store import RunStore
from awere.base.experiment_layout import STORE
from awere.base.launch.bootstrap import Bootstrap, Connection
from awere.image.store import Store
from awere.launch.interface import LaunchSpec, SandboxLaunch
from awere.launch.local import LocalProcessLauncher
from awere.localrun.options import AttemptOptions
from awere.localrun.run import restore_local, run_local
from awere.sandbox import planning, probes, seccomp
from awere.sandbox.apptainer import APPTAINER_MOUNTS, Apptainer, Gpu, read_gpus
from awere.sandbox.backend import CommandRefused, SandboxCommand, descendants
from awere.sandbox.check import reference_profile, run_check
from awere.sandbox.planning import SandboxRequest
from awere.sandbox.proberoot import probe_root
from awere.sandbox.probes import GROUPS, PROGRAM, ProbeResult, run_suite
from awere.sandbox.profile import ReadOnlyData, SandboxProfile
from tests.support import apptainer_stand_in
from tests.support.packing import pack_sdk
from tests.support.run_runs import run
from tests.support.sandbox_image import install_host_image
from tests.support.sdk_examples import local_resolver

REAL = shutil.which("apptainer") is not None
pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not REAL and shutil.which("bwrap") is None,
        reason="neither Apptainer nor bubblewrap is installed here",
    ),
]

COMPONENT = Path(__file__).resolve().parents[1] / "support" / "sandbox_component"
IMAGE_LINE = 'IMAGE = "sha256:" + "0" * 64'
TERMINABLE = """#!/bin/sh
trap 'echo stopped > /awere/work/got-term; exit 0' TERM
touch /awere/work/ready
while true; do sleep 0.05; done
"""


@pytest.fixture(scope="module")
def image(tmp_path_factory: pytest.TempPathFactory) -> tuple[Store, str]:
    base = tmp_path_factory.mktemp("image")
    store = Store(base / "store")
    return store, install_host_image(store, base)


@pytest.fixture(scope="module")
def executable(tmp_path_factory: pytest.TempPathFactory) -> str:
    """The `apptainer` of this machine, or the stand-in as a program."""
    found = shutil.which("apptainer")
    if found is not None:
        return found
    place = tmp_path_factory.mktemp("stand-in") / "apptainer"
    place.with_name("apptainer.conf").write_text("use nvidia-container-cli = no\n")
    place.write_text(
        f"#!{sys.executable} -I\n" + Path(apptainer_stand_in.__file__).read_text()
    )
    place.chmod(place.stat().st_mode | stat.S_IXUSR)
    return str(place)


@pytest.fixture(autouse=True)
def only_apptainer(
    image: tuple[Store, str], executable: str, monkeypatch: pytest.MonkeyPatch
) -> Iterator[None]:
    monkeypatch.setenv("AWERE_IMAGE_STORE", str(image[0].root))
    monkeypatch.setattr(planning, "BACKENDS", (lambda: Apptainer(executable),))
    if not REAL:
        # The stand-in's GPUs are /dev/null under two device names, with no controls.
        null = os.stat("/dev/null").st_rdev
        monkeypatch.setattr(
            probes,
            "_gpu_devices",
            lambda paths: {
                path: null for path in paths if path in ("/dev/nvidia0", "/dev/nvidia1")
            },
        )
    yield


class Weakened(Apptainer):
    """Apptainer with one protection taken off its command after the rule check."""

    def __init__(
        self,
        executable: str,
        *,
        drop_bind: str | None = None,
        filter_program: bytes | None = None,
    ) -> None:
        super().__init__(executable)
        self.drop_bind = drop_bind
        self.filter_program = filter_program

    def command(self, profile: SandboxProfile) -> SandboxCommand:
        command = super().command(profile)
        argv = list(command.argv)
        if self.drop_bind is not None:
            value = next(
                item
                for item in argv
                if isinstance(item, str) and item.endswith(self.drop_bind)
            )
            position = argv.index(value)
            del argv[position - 1 : position + 1]
        return replace(
            command,
            argv=tuple(argv),
            seccomp=self.filter_program
            if self.filter_program is not None
            else command.seccomp,
        )


def suite(
    backend: Apptainer, tmp_path: Path, groups: tuple[str, ...] = GROUPS
) -> list[ProbeResult]:
    root = probe_root()
    return run_suite(
        backend, reference_profile(root), root, tmp_path / "work", groups=groups
    )


def failed(results: list[ProbeResult]) -> list[str]:
    return [result.line() for result in results if not result.passed]


def test_the_backend_is_available_with_a_version_and_a_kernel(executable: str) -> None:
    availability = Apptainer(executable).availability()
    assert availability.available, availability.reason
    assert availability.version
    assert availability.kernel == os.uname().release


def test_the_whole_suite_passes_on_the_command_as_it_is_built(
    executable: str, tmp_path: Path
) -> None:
    results = suite(Apptainer(executable), tmp_path)
    assert failed(results) == []
    ids = {result.id for result in results}
    assert {result.group for result in results} == set(GROUPS)
    assert "filesystem/the host's sysfs is masked" in ids
    assert "network/control: the handles are another sandbox's" in ids
    assert "network/entering another sandbox's user namespace" in ids
    assert "resources/memory over the limit" in ids


def test_the_report_of_the_check_names_apptainer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if not REAL:
        # The stand-in has two GPUs of its own, not this machine's: check the
        # reference profile without one.
        monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "")
    checked = run_check(
        "L2", "apptainer", work=tmp_path / "w", backends=planning.BACKENDS
    )
    assert checked.passed, [result.line() for result in checked.results]
    assert checked.document["backend"] == "apptainer"
    backends = cast(dict[str, dict[str, Any]], checked.document["backends"])
    assert backends["apptainer"]["kernel"] == os.uname().release


try:
    GPUS = read_gpus()
    """This machine's GPUs, in PCI bus order (nvidia-smi's index)."""
except CommandRefused:
    GPUS = ()
STAND_IN_GPUS = tuple(
    Gpu(f"GPU-0000000{n}-0000-0000-0000-00000000000{n}", n, f"0000:0{n}:00.0")
    for n in (0, 1)
)


def ungranted_devices() -> list[str]:
    from awere.sandbox.apptainer import granted_gpus

    gpus = GPUS if REAL else STAND_IN_GPUS
    grant = granted_gpus(
        1,
        gpus,
        os.environ.get("CUDA_VISIBLE_DEVICES"),
        os.environ.get("CUDA_DEVICE_ORDER"),
    )
    return [f"/dev/nvidia{gpu.minor}" for gpu in gpus if gpu not in grant]


def test_a_profile_with_a_gpu_passes_the_suite(
    executable: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if REAL and not GPUS:
        pytest.skip("no GPU on this host")
    root = probe_root()
    if not REAL:
        monkeypatch.setenv("CUDA_VISIBLE_DEVICES", STAND_IN_GPUS[0].uuid)
    backend = Apptainer(executable, gpus=None if REAL else STAND_IN_GPUS)
    results = run_suite(
        backend,
        replace(reference_profile(root), gpu=1),
        root,
        tmp_path / "work",
    )
    assert not failed(results), "\n".join(failed(results))
    assert any(r.id == "filesystem/no display device is reachable" for r in results)
    paths = next(r.gpu_mounts for r in results if r.gpu_mounts)
    assert "/dev/dri" not in paths
    assert "/var/run/nvidia-persistenced/socket" not in paths
    assert set(paths).isdisjoint(ungranted_devices())
    if not REAL:
        assert paths == ("/dev/nvidia0", "/opt/graphics/board.conf")


@pytest.mark.parametrize(
    ("target", "probe"),
    [
        ("/dev/dri", "filesystem/no display device is reachable"),
        (
            "/var/run/nvidia-persistenced/socket",
            "filesystem/the GPU file covers are empty files",
        ),
        ("/dev/nvidiaN", "filesystem/the device nodes are the minimal ones"),
    ],
    ids=("display", "persistence-socket", "ungranted-gpu"),
)
def test_a_missing_gpu_cover_fails_its_probe(
    executable: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    target: str,
    probe: str,
) -> None:
    if REAL and not GPUS:
        pytest.skip("no GPU on this host")
    if not REAL:
        monkeypatch.setenv("CUDA_VISIBLE_DEVICES", STAND_IN_GPUS[0].uuid)
    if target == "/dev/nvidiaN":
        others = ungranted_devices()
        if not others:
            pytest.skip("no second GPU to cover")
        target = others[0]
    backend = Weakened(executable, drop_bind=f":{target}:ro")
    if not REAL:
        backend.gpus = STAND_IN_GPUS
    root = probe_root()
    results = run_suite(
        backend,
        replace(reference_profile(root), gpu=1),
        root,
        tmp_path / "work",
        groups=("filesystem", "process"),
    )
    bad = {result.id: result.detail for result in results if not result.passed}
    assert probe in bad and target in bad[probe], bad
    if not REAL and target.endswith("/socket"):
        assert (
            target
            in bad["filesystem/no Unix socket is reachable by path outside /awere"]
        )


def test_a_host_sysfs_fails_the_probe_of_the_mask(
    executable: str, tmp_path: Path
) -> None:
    results = suite(
        Weakened(executable, drop_bind=":/sys:ro"), tmp_path, ("filesystem",)
    )
    assert any("the host's sysfs is masked" in line for line in failed(results))


@pytest.mark.skipif(not REAL, reason="the site's resolver mount is Apptainer's own")
def test_the_hosts_resolver_directory_is_masked_and_its_socket_is_not_there(
    executable: str, tmp_path: Path
) -> None:
    """An Apptainer site mounts it for `config resolv_conf = yes`; it holds a Varlink socket
    that resolves any name for a sandbox that has no network."""
    if (
        not Path("/etc/resolv.conf").is_symlink()
        or not Path("/run/systemd/resolve").is_dir()
    ):
        pytest.skip("this host's resolver file is not in /run/systemd/resolve")
    kept = suite(Apptainer(executable), tmp_path / "kept", ("filesystem",))
    # (the declared connection is heard only when the process group runs too)
    assert [item for item in failed(kept) if "filesystem/" in item] == []
    weakened = suite(
        Weakened(executable, drop_bind=":/run/systemd/resolve:ro"),
        tmp_path / "dropped",
        ("filesystem",),
    )
    bad = failed(weakened)
    assert any("every mount is a declared one" in line for line in bad)
    assert any("no Unix socket is reachable by path" in line for line in bad)


def test_a_stage_with_an_open_filter_fails_the_process_probes(
    executable: str, tmp_path: Path
) -> None:
    everything = struct.pack("<HBBI", 0x06, 0, 0, seccomp.RET_ALLOW)
    results = suite(
        Weakened(executable, filter_program=everything),
        tmp_path,
        ("process", "network"),
    )
    bad = failed(results)
    assert any("call ptrace answers EPERM" in line for line in bad)
    assert any("nested user namespace" in line for line in bad)
    assert any("every other family" in line for line in bad)


def test_the_kernel_refuses_a_sibling_without_the_filter_too(
    executable: str, tmp_path: Path
) -> None:
    everything = struct.pack("<HBBI", 0x06, 0, 0, seccomp.RET_ALLOW)
    results = suite(
        Weakened(executable, filter_program=everything), tmp_path, ("network",)
    )
    entering = [item for item in results if "entering another sandbox" in item.id]
    assert len(entering) == 4
    assert all(item.passed for item in entering), [i.line() for i in entering]


# A real component ---------------------------------------------------------------------


def component(base: Path, digest: str) -> None:
    source = base / "source"
    shutil.copytree(COMPONENT, source, ignore=shutil.ignore_patterns("__pycache__"))
    text = (source / "inspector.py").read_text()
    assert IMAGE_LINE in text
    (source / "inspector.py").write_text(
        text.replace(IMAGE_LINE, f'IMAGE = "{digest}"')
    )
    pack_sdk(source, base / "packages" / "inspector")


def spec(logical_end: str = "3") -> dict[str, Any]:
    return {
        "format": "awere.run-spec",
        "version": 1,
        "components": {"inspector": {"path": "packages/inspector"}},
        "instances": {
            "a": {
                "component": "inspector",
                "config": {"name": "a"},
                "launch": {"launcher": "local"},
            }
        },
        "options": {
            "isolation": "L2",
            "end": {"logical_end": logical_end},
            "checkpoints": ["2"],
        },
    }


def test_a_component_runs_captures_and_restores_with_its_record(
    tmp_path: Path, image: tuple[Store, str]
) -> None:
    component(tmp_path, image[1])
    root = tmp_path / "run"
    resolver = local_resolver(tmp_path)
    request = SandboxRequest(backend="apptainer")
    result = run(
        run_local(
            spec(), resolver, root, seed=1, options=AttemptOptions(sandbox=request)
        )
    )
    assert result.state == "succeeded", result.failures

    async def again() -> Any:
        local = await restore_local(
            root, "cp-1-1", resolver, options=AttemptOptions(sandbox=request)
        )
        await local.drive()
        return await local.finish()

    restored = run(again())
    assert restored.state == "succeeded", restored.failures
    with RunStore(root / STORE, read_only=True) as store:
        attempts = store.attempts()
        attempt = attempts[0][0]
        started = next(
            record.payload
            for _, record in store.iterate(attempt)
            if record.record_type == ATTEMPT_STARTED
        )
        seen = [
            json.loads(cast(dict[str, str], item.record)["report"])
            for item in iter_evidence(store)
        ]
    assert len(attempts) == 2
    assert [report["first_tick_here"] for report in seen] == [True, False, True]
    containment = cast(dict[str, Any], started)["containment"]
    assert containment["instances"]["a"]["backend"] == "apptainer"
    entry = containment["backends"]["apptainer"]
    assert entry["version"] and entry["kernel"] == os.uname().release


def test_a_gpu_run_matches_the_containment_check(
    tmp_path: Path,
    image: tuple[Store, str],
    executable: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from awere.base.digest import canonical_digest

    if REAL and not GPUS:
        pytest.skip("no GPU on this host")
    if not REAL:
        monkeypatch.setenv("CUDA_VISIBLE_DEVICES", STAND_IN_GPUS[0].uuid)
        monkeypatch.setattr(
            planning, "BACKENDS", (lambda: Apptainer(executable, gpus=STAND_IN_GPUS),)
        )
    resources = {"gpu": 1}
    checked = run_check(
        backend="apptainer",
        resources=resources,
        backends=planning.BACKENDS,
        work=tmp_path / "check",
        groups=("filesystem", "process"),
    )
    assert checked.passed, failed(list(checked.results))
    assert checked.document["gpu_mounts"]
    component(tmp_path, image[1])
    document = spec()
    document["instances"]["a"]["launch"]["resources"] = resources
    root = tmp_path / "run"
    result = run(run_local(document, local_resolver(tmp_path), root, seed=1))
    assert result.state == "succeeded", result.failures
    with RunStore(root / STORE, read_only=True) as store:
        attempt = store.attempts()[0][0]
        started = next(
            record.payload
            for _, record in store.iterate(attempt)
            if record.record_type == ATTEMPT_STARTED
        )
    entry = cast(dict[str, Any], started)["containment"]["instances"]["a"]
    (device,) = entry["devices"]
    assert device["kind"] == "gpu" and device["driver"] == "nvidia"
    assert set(device) <= {"kind", "driver", "model", "driver_version", "pci"}
    assert entry["gpu_mounts_digest"] == canonical_digest(
        checked.document["gpu_mounts"]
    )


# The launcher -------------------------------------------------------------------------


def launch_spec(
    code: Path, image: tuple[Store, str], executable: str, **more: Any
) -> LaunchSpec:
    store, digest = image
    read_only = more.pop("read_only", ())
    return LaunchSpec(
        launcher="local",
        package_digest="sha256:" + "0" * 64,
        bundle_path=code,
        host=("host",),
        sandbox=SandboxLaunch(
            Apptainer(executable),
            str(store.rootfs(digest)),
            digest,
            {"PATH": "/bin:/usr/bin"},
            read_only,
        ),
        **more,
    )


def bootstrap() -> Bootstrap:
    return Bootstrap(1, 0, 2, Connection("fd", fd=0), 1 << 24, "x", "entry", 1000)


def bundle(base: Path, text: str = TERMINABLE) -> Path:
    place = base / "bundle"
    place.mkdir()
    program = place / "host"
    program.write_text(text)
    program.chmod(0o755)
    return place


async def wait_for(path: Path, handle: Any) -> None:
    for _ in range(600):
        if path.exists() or handle.process.returncode is not None:
            return
        await asyncio.sleep(0.05)
    raise AssertionError(f"{path} did not appear")


Launched = Callable[[Any], Any]


def launched(
    tmp_path: Path,
    image: tuple[Store, str],
    executable: str,
    body: Launched,
    *,
    host: str = TERMINABLE,
    **more: Any,
) -> Any:
    async def main() -> Any:
        launcher = LocalProcessLauncher(tmp_path / "attempts", grace_seconds=5.0)
        handle = await launcher.start(
            launch_spec(bundle(tmp_path, host), image, executable, **more), bootstrap()
        )
        await wait_for(handle.scratch / "ready", handle)
        try:
            return await body(handle)
        finally:
            await handle.terminate()
            await handle.wipe()

    return run(main())


def test_terminate_tells_the_host_inside(
    tmp_path: Path, image: tuple[Store, str], executable: str
) -> None:
    async def body(handle: Any) -> str:
        marker = handle.scratch / "got-term"
        await handle.terminate()
        return marker.read_text()

    assert launched(tmp_path, image, executable, body) == "stopped\n"


def test_nothing_stays_when_the_outer_process_is_killed(
    tmp_path: Path, image: tuple[Store, str], executable: str
) -> None:
    async def body(handle: Any) -> list[int]:
        inside = descendants(handle.process.pid)
        assert inside
        os.kill(handle.process.pid, signal.SIGKILL)
        await handle.process.wait()
        for _ in range(100):
            alive = [pid for pid in inside if Path(f"/proc/{pid}").exists()]
            if not alive:
                break
            await asyncio.sleep(0.05)
        return alive

    assert launched(tmp_path, image, executable, body) == []


FACTS = """#!/bin/sh
{
  echo "first: $(ls -l /proc/1/exe 2>&1)"
  echo "uid: $(id)"
  echo "--- environment"
  cat /proc/self/environ | tr '\\000' '\\n'
  echo "--- sys"
  ls -la /sys
  echo "--- dev"
  ls -la /dev
} > /awere/work/facts 2>&1
cat /proc/self/mountinfo > /awere/work/mounts
touch /awere/work/ready
while true; do sleep 0.05; done
"""
EXPECTED = {
    **APPTAINER_MOUNTS,
    "/awere": "the frame",
    "/awere/*": "the layout",
    "/sys": "masked by an empty directory",
    "/run/systemd/resolve": "masked by an empty directory",
}
"""Where a sandbox may have mounts: the backend's own list, with a reason each, and the
command's binds. A site's `bind path` entries are in the list; the host's resolver
directory is a mask, not an open place."""


def _program() -> ModuleType:
    """The probe program's reading of a mount table: a covered mount does not count."""
    spec = importlib.util.spec_from_file_location("awere_probe_mounts", PROGRAM)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    previous = sys.dont_write_bytecode
    sys.dont_write_bytecode = True  # nothing beside the program
    try:
        spec.loader.exec_module(module)
    finally:
        sys.dont_write_bytecode = previous
    return module


def test_the_mounts_are_those_of_the_layout(
    tmp_path: Path, image: tuple[Store, str], executable: str
) -> None:
    async def body(handle: Any) -> tuple[str, str]:
        return (
            (handle.scratch / "mounts").read_text(),
            (handle.scratch / "facts").read_text(),
        )

    mounts, facts = launched(tmp_path, image, executable, body, host=FACTS)
    keep = os.environ.get("AWERE_VERIFY_OUT")
    if keep:
        Path(keep, "sandbox-mountinfo.txt").write_text(mounts)
        Path(keep, "sandbox-facts.txt").write_text(facts)
    program = _program()
    places = [
        mount.point for mount in program.reachable_mounts(program.mounts_of(mounts))
    ]
    home = str(Path.home())
    outside = [
        place
        for place in places
        if place != home
        and not any(fnmatch.fnmatchcase(place, allowed) for allowed in EXPECTED)
    ]
    assert outside == []


# On a machine with Apptainer itself ---------------------------------------------------

needs_real = pytest.mark.skipif(not REAL, reason="Apptainer is not installed here")
GPU_FACTS = """#!/bin/sh
{
  echo "visible: $CUDA_VISIBLE_DEVICES"
  echo "libraries: $LD_LIBRARY_PATH"
  ls -l /dev
  ls /.singularity.d/libs | wc -l
  nvidia-smi -L
  echo "smi status: $?"
} > /awere/work/gpu 2>&1
for device in /dev/nvidia[0-9]*; do
  [ -c "$device" ] && echo "$device" >> /awere/work/devices
done
touch /awere/work/ready
while true; do sleep 0.05; done
"""
CUDA_PROGRAM = """
import ctypes
cuda = ctypes.CDLL("libcuda.so.1")
context, pointer = ctypes.c_void_p(), ctypes.c_uint64()
steps = [
    ("cuInit", cuda.cuInit(0)),
    ("cuCtxCreate", cuda.cuCtxCreate_v2(ctypes.byref(context), 0, 0)),
    ("cuMemAlloc", cuda.cuMemAlloc_v2(ctypes.byref(pointer), 100 << 20)),
]
for name, code in steps:
    print(name, code)
    if code:
        break
"""
CUDA_FACTS = (
    "#!/bin/sh\n"
    "python3 - > /awere/work/cuda 2>&1 <<'EOF'" + CUDA_PROGRAM + "EOF\n"
    "touch /awere/work/ready\n"
    "while true; do sleep 0.05; done\n"
)
CUDA_MEMORY_MIB = 4096
"""The minimum address-space limit tested successfully with bare CUDA outside a sandbox."""
ABSENT_PLACE = """#!/bin/sh
cat /opt/new/place/file > /awere/work/seen 2>&1
touch /opt/new/place/more 2>> /awere/work/seen && echo written >> /awere/work/seen
touch /awere/work/ready
while true; do sleep 0.05; done
"""


@needs_real
def test_a_mount_at_a_place_the_image_lacks(
    tmp_path: Path, image: tuple[Store, str], executable: str
) -> None:
    source = tmp_path / "data"
    source.mkdir()
    (source / "file").write_text("held\n")

    async def body(handle: Any) -> str:
        return (handle.scratch / "seen").read_text()

    seen = launched(
        tmp_path,
        image,
        executable,
        body,
        host=ABSENT_PLACE,
        read_only=(ReadOnlyData(str(source), "/opt/new/place"),),
    )
    assert seen.startswith("held\n") and "written" not in seen


@needs_real
@pytest.mark.skipif(len(GPUS) < 2, reason="fewer than two GPUs here")
def test_a_sandbox_reaches_only_the_gpu_it_was_granted(
    tmp_path: Path, image: tuple[Store, str], executable: str
) -> None:
    # Granted by nvidia-smi's index, which need not be the number of its /dev/nvidiaN.
    granted = free_gpu()
    if granted is None:
        pytest.skip("no GPU is free here")

    async def body(handle: Any) -> tuple[str, str]:
        return (
            (handle.scratch / "gpu").read_text(),
            (handle.scratch / "devices").read_text(),
        )

    facts, devices = launched(
        tmp_path,
        image,
        executable,
        body,
        host=GPU_FACTS,
        gpu=1,
        environment={
            "CUDA_VISIBLE_DEVICES": str(GPUS.index(granted)),
            "CUDA_DEVICE_ORDER": "PCI_BUS_ID",
        },
    )
    keep = os.environ.get("AWERE_VERIFY_OUT")
    if keep:
        Path(keep, "sandbox-gpu.txt").write_text(facts)
    assert f"visible: {granted.uuid}\n" in facts
    assert "GPU 0: " in facts and f"(UUID: {granted.uuid})" in facts
    assert devices.split() == [f"/dev/nvidia{granted.minor}"]


def free_gpu() -> Gpu | None:
    """A GPU that holds no memory of a process and is idle, by `nvidia-smi`, named by its
    UUID; None when there is none."""
    smi = shutil.which("nvidia-smi")
    if smi is None:
        return None
    done = subprocess.run(
        [
            smi,
            "--query-gpu=uuid,memory.used,utilization.gpu",
            "--format=csv,noheader,nounits",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    for line in done.stdout.splitlines():
        uuid, used, busy = (word.strip() for word in (line.split(",") + ["", ""])[:3])
        known = [gpu for gpu in GPUS if gpu.uuid == uuid]
        if known and used.isdecimal() and int(used) < 1024 and busy == "0":
            return known[0]
    return None


@needs_real
def test_bare_cuda_works_in_a_sandbox_under_the_profiles_address_limit(
    tmp_path: Path, image: tuple[Store, str], executable: str
) -> None:
    gpu = free_gpu()
    if gpu is None:
        pytest.skip("no GPU is free here")

    async def body(handle: Any) -> str:
        await asyncio.sleep(0)
        return (handle.scratch / "cuda").read_text()

    seen = launched(
        tmp_path,
        image,
        executable,
        body,
        host=CUDA_FACTS,
        gpu=1,
        memory_mib=CUDA_MEMORY_MIB,
        environment={"CUDA_VISIBLE_DEVICES": gpu.uuid},
    )
    assert seen.splitlines() == ["cuInit 0", "cuCtxCreate 0", "cuMemAlloc 0"], seen


def test_required_bound_digest_is_read_only_through_ctx_data(
    tmp_path: Path, image: tuple[Store, str]
) -> None:
    from tests.support.bound_data import exercise

    assert exercise(tmp_path, image[1]).lock.to_document()["version"] == 1


@pytest.mark.parametrize("bound", [False, True])
def test_optional_bound_data_uses_default_or_override_at_the_same_place(
    tmp_path: Path, image: tuple[Store, str], bound: bool
) -> None:
    from tests.support.bound_data import exercise

    exercise(tmp_path, image[1], optional=True, bound=bound)


def test_bound_data_covers_a_nonempty_image_place(
    tmp_path: Path, image: tuple[Store, str]
) -> None:
    from tests.support.bound_data import exercise

    place = image[0].rootfs(image[1]) / "data" / "bound-input"
    place.mkdir(parents=True, exist_ok=True)
    (place / "file").write_text("image content")
    exercise(tmp_path, image[1])
