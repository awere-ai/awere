"""Real sandboxes (S9 9.4.4 and 9.4.9): a component with an image, at L2, through commit
and read, and the launcher's own promises with hand-written hosts.

The image is made from this machine (`tests.support.sandbox_image`). The component declares
it with `sdk.Image`. The SDK launcher finds the image's `python3` on its `PATH`.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import shutil
import stat
import subprocess
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any, cast

import pytest

from awere.attempt.evidence import iter_evidence
from awere.attempt.records import ATTEMPT_STARTED
from awere.attempt.store import RunStore
from awere.base.experiment_layout import STORE
from awere.base.launch.bootstrap import Bootstrap, Connection
from awere.base.refusal import Refused
from awere.image.store import Store, store_path
from awere.launch.interface import LaunchSpec, SandboxLaunch
from awere.launch.local import LocalProcessHandle, LocalProcessLauncher
from awere.localrun.options import AttemptOptions
from awere.localrun.run import restore_local, run_local
from awere.sandbox import planning
from awere.sandbox.planning import SandboxRequest
from awere.sandbox.probes import ProbeResult, suite_digest
from awere.sandbox.profile import ReadOnlyData, WritableData
from tests.support.packing import pack_sdk
from tests.support.releases import write_release
from tests.support.run_runs import run
from tests.support.sandbox_image import (
    install_host_image,
    needs_bubblewrap,
    sandbox_backend,
)
from tests.support.sdk_examples import local_resolver
from tests.support.sdk_schemas import SCHEMAS

pytestmark = [pytest.mark.integration, needs_bubblewrap]

SOURCE = Path(__file__).resolve().parents[1] / "support" / "sandbox_component"
DEBUG_TAG = "developer debug mode — no containment"
IMAGE_LINE = 'IMAGE = "sha256:" + "0" * 64'


@pytest.fixture(scope="module")
def image(tmp_path_factory: pytest.TempPathFactory) -> tuple[Store, str]:
    base = tmp_path_factory.mktemp("image")
    store = Store(base / "store")
    return store, install_host_image(store, base)


@pytest.fixture(autouse=True)
def image_store(
    image: tuple[Store, str], monkeypatch: pytest.MonkeyPatch
) -> Iterator[None]:
    monkeypatch.setenv("AWERE_IMAGE_STORE", str(image[0].root))
    yield


def test_host_image_keeps_sqlite_dependencies_and_discards_the_layout(
    image: tuple[Store, str],
) -> None:
    store, digest = image
    assert not list(store.root.parent.glob("layout*"))
    sqlite = importlib.util.find_spec("_sqlite3")
    assert sqlite is not None
    if sqlite.origin == "built-in":
        return
    assert sqlite.origin is not None
    linked = subprocess.check_output(("ldd", sqlite.origin), text=True)
    for library in (word for word in linked.split() if word.startswith("/")):
        assert (store.rootfs(digest) / library.lstrip("/")).is_file(), library


def package(base: Path, digest: str) -> Path:
    """The inspector, an SDK component that declares the image `digest` with `sdk.Image`:
    packed as `awere-sdk pack` packs it, with its version-1 manifest and its launcher,
    which finds the image's `python3`."""
    source = base / "source"
    shutil.copytree(SOURCE, source, ignore=shutil.ignore_patterns("__pycache__"))
    text = (source / "inspector.py").read_text()
    assert IMAGE_LINE in text
    (source / "inspector.py").write_text(
        text.replace(IMAGE_LINE, f'IMAGE = "{digest}"')
    )
    return pack_sdk(source, base / "packages" / "inspector")


def spec(level: str = "L2", *, logical_end: str = "2", **launch: Any) -> dict[str, Any]:
    return {
        "format": "awere.run-spec",
        "version": 1,
        "components": {"inspector": {"path": "packages/inspector"}},
        "instances": {
            "a": {
                "component": "inspector",
                "config": {"name": "a"},
                "launch": {"launcher": "local", **launch},
            }
        },
        "options": {"isolation": level, "end": {"logical_end": logical_end}},
    }


def reports(root: Path) -> tuple[dict[str, Any], list[dict[str, Any]], list[str]]:
    """The attempt's containment, what the component saw, and the run's tags."""
    with RunStore(root / STORE, read_only=True) as store:
        attempt = store.attempts()[0][0]
        started = next(
            record.payload
            for _, record in store.iterate(attempt)
            if record.record_type == ATTEMPT_STARTED
        )
        evidence = [
            json.loads(cast(dict[str, str], item.record)["report"])
            for item in iter_evidence(store)
        ]
        tags = cast(list[str], store.run()[1]["tags"])
    return cast(dict[str, Any], started["containment"]), evidence, tags


def test_an_sdk_component_runs_at_l2_through_commit_and_read(
    tmp_path: Path, image: tuple[Store, str]
) -> None:
    package(tmp_path, image[1])
    root = tmp_path / "run"
    result = run(run_local(spec(), local_resolver(tmp_path), root, seed=1))
    assert result.state == "succeeded", result.failures
    containment, seen, tags = reports(root)
    entry = containment["instances"]["a"]
    assert entry["level"] == "L2"
    assert entry["backend"] == "bubblewrap"
    assert entry["image"] == image[1]
    assert containment["backends"]["bubblewrap"]["version"]
    assert containment["probes"]["profile_results"] == {entry["profile"]: "passed"}
    assert containment["resources"] == "rlimit"
    assert containment["probes"]["suite"] == suite_digest()
    assert containment["probes"]["image"].startswith("sha256:")
    assert DEBUG_TAG not in tags
    report = seen[0]
    # The SDK's host marks its connection close-on-exec: a child that keeps every
    # descriptor it is given still does not hold it.
    # (`ls` holds one descriptor of its own, 3.)
    assert max(map(int, report["descriptors"])) > 3
    assert [n for n in report["inheriting_child_descriptors"] if int(n) > 3] == []
    assert report["scratch"] == report["cwd"] == report["home"] == "/awere/work"
    assert report["tmpdir"] == "/awere/work/.tmp"
    assert report["path"] == "/usr/bin:/bin"
    assert report["image_variable"] == "1"
    assert report["listing"] == ["code", "run", "work"]
    assert report["pid"] < 10
    assert report["writes"] == {
        "/awere/work/note": "written",
        "/awere/work/.tmp/note": "written",
        "/awere/run/staging/note": "written",
        "/tmp/note": "written",
        "/awere/code/note": "EROFS",
        "/awere/run/note": "EROFS",
        "/awere/note": "EROFS",
        "/etc/note": "ENOENT",
        "/note": "EROFS",
    }
    assert report["sockets"] == {
        "unix": "made",
        "inet": "made",
        "packet": "EAFNOSUPPORT",
        "vsock": "EAFNOSUPPORT",
        "netlink_route": "made",
        "netlink_audit": "EAFNOSUPPORT",
    }
    assert report["calls"] == {
        "unshare": "EPERM",
        "umount2": "EPERM",
        "keyctl": "EPERM",
        "bpf": "EPERM",
        "io_uring_setup": "EPERM",
        "clone3": "ENOSYS",
    }
    assert report["connect"] == "ENETUNREACH"
    assert "4096" in report["limits"][1]


def test_a_run_at_l2_is_fresh_in_each_attempt_and_restores(
    tmp_path: Path, image: tuple[Store, str]
) -> None:
    package(tmp_path, image[1])
    root = tmp_path / "run"
    document = spec(logical_end="3")
    document["options"]["checkpoints"] = ["2"]
    resolver = local_resolver(tmp_path)

    result = run(run_local(document, resolver, root, seed=1))
    assert result.state == "succeeded", result.failures
    checkpoint = "cp-1-1"

    async def again() -> Any:
        local = await restore_local(root, checkpoint, resolver)
        await local.drive()
        return await local.finish()

    restored = run(again())
    assert restored.state == "succeeded", restored.failures
    with RunStore(root / STORE, read_only=True) as store:
        attempts = store.attempts()
        seen = [
            json.loads(cast(dict[str, str], item.record)["report"])
            for item in iter_evidence(store)
        ]
    assert len(attempts) == 2
    assert [report["first_tick_here"] for report in seen] == [True, False, True]


def test_the_backend_can_be_named_and_a_wrong_name_is_refused(
    tmp_path: Path, image: tuple[Store, str]
) -> None:
    package(tmp_path, image[1])
    with pytest.raises(Refused, match="no backend is named nowhere"):
        run(
            run_local(
                spec(),
                local_resolver(tmp_path),
                tmp_path / "run",
                seed=1,
                options=AttemptOptions(sandbox=SandboxRequest(backend="nowhere")),
            )
        )
    result = run(
        run_local(
            spec(),
            local_resolver(tmp_path),
            tmp_path / "run-2",
            seed=1,
            options=AttemptOptions(sandbox=SandboxRequest(backend="bubblewrap")),
        )
    )
    assert result.state == "succeeded"


def test_debug_with_the_flag_runs_outside_with_its_tags(
    tmp_path: Path, image: tuple[Store, str]
) -> None:
    package(tmp_path, image[1])
    root = tmp_path / "run"
    document = spec("debug")
    with pytest.raises(Refused) as error:
        run(run_local(document, local_resolver(tmp_path), root, seed=1))
    assert error.value.refusals[0].code == "image_without_sandbox"
    result = run(
        run_local(
            document,
            local_resolver(tmp_path),
            root,
            seed=1,
            options=AttemptOptions(
                sandbox=SandboxRequest(allow_environment_mismatch=True)
            ),
        )
    )
    assert result.state == "succeeded", result.failures
    containment, seen, tags = reports(root)
    assert containment["instances"] == {"a": {"level": "debug"}}
    assert seen[0]["scratch"].startswith(str(root))
    assert tags[:2] == ["environment not as declared", DEBUG_TAG]


def test_a_preflight_refuses_a_profile_this_machine_cannot_build(
    tmp_path: Path, image: tuple[Store, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    package(tmp_path, image[1])

    def failed(*arguments: Any, **options: Any) -> list[ProbeResult]:
        return [ProbeResult("filesystem/write /", "denied", "allowed", "EROFS")]

    monkeypatch.setattr(planning, "run_suite", failed)
    shutil.rmtree(store_path().with_name("probes"), ignore_errors=True)
    with pytest.raises(Refused) as error:
        run(run_local(spec(), local_resolver(tmp_path), tmp_path / "run", seed=1))
    assert error.value.refusals[0].code == "probe_failed"
    assert "filesystem/write /: expected denied, observed allowed" in str(
        error.value.refusals[0].why
    )
    assert not store_path().with_name("probes").exists()


def test_a_pass_is_kept_for_the_profile_the_boot_and_the_backend_and_a_failure_is_not(
    tmp_path: Path, image: tuple[Store, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    package(tmp_path, image[1])
    shutil.rmtree(store_path().with_name("probes"), ignore_errors=True)
    original = planning.run_suite
    calls: list[str] = []

    def counting(*arguments: Any, **options: Any) -> list[ProbeResult]:
        calls.append("suite")
        return original(*arguments, **options)

    monkeypatch.setattr(planning, "run_suite", counting)
    for name in ("first", "second"):
        result = run(
            run_local(spec(), local_resolver(tmp_path), tmp_path / name, seed=1)
        )
        assert result.state == "succeeded", result.failures
    assert calls == ["suite"]
    assert len(list(store_path().with_name("probes").iterdir())) == 1
    # Another boot is another key.
    monkeypatch.setattr(planning, "_boot_id", lambda: "another boot")
    run(run_local(spec(), local_resolver(tmp_path), tmp_path / "third", seed=1))
    assert calls == ["suite", "suite"]


# The launcher, with a host of three lines -------------------------------------------------


HOST = """#!/bin/sh
exec 2>&1
ls -l /proc/self/fd > /awere/work/descriptors
sh -c 'ls /proc/self/fd' > /awere/work/child
cat /awere/run/bootstrap.json > /awere/work/bootstrap
ls -ld /proc/1/exe > /awere/work/first 2>&1
for name in /data/rw /data/ro /awere/work/ro /awere/work/rw /opt/new/place; do
  ls "$name" >> /awere/work/mounts 2>&1
  touch "$name/note" >> /awere/work/mounts 2>&1 && echo "$name written" >> /awere/work/mounts
done
{ cat /proc/self/limits | while read -r line; do echo "$line"; done; } > /awere/work/limits
touch /awere/work/ready
sleep 100 &
sleep 100
"""


def bundle(base: Path, text: str = HOST) -> Path:
    code = base / "bundle"
    code.mkdir(parents=True)
    host = code / "host"
    host.write_text(text)
    host.chmod(host.stat().st_mode | stat.S_IXUSR)
    return code


def bootstrap() -> Bootstrap:
    return Bootstrap(1, 0, 2, Connection("fd", fd=0), 1 << 24, "x", "entry", 1000)


def launch_spec(
    code: Path, image: tuple[Store, str], base: Path, **more: Any
) -> LaunchSpec:
    store, digest = image
    options: dict[str, Any] = {
        "read_only": (),
        "writable": (),
        **{key: more.pop(key) for key in ("read_only", "writable") if key in more},
    }
    return LaunchSpec(
        launcher="local",
        package_digest="sha256:" + "0" * 64,
        bundle_path=code,
        host=("host",),
        sandbox=SandboxLaunch(
            sandbox_backend(),
            str(store.rootfs(digest)),
            digest,
            {"PATH": "/bin:/usr/bin"},
            **options,
        ),
        **more,
    )


HANG_SECONDS = 300
"""How long `wait_for` waits for a host that neither gets there nor ends: a guard
against a hang (below the gate's 600 s a test), not a measure. A sandboxed host's start
and work take seconds when the machine is quiet and many times that under load."""


async def wait_for(path: Path, handle: LocalProcessHandle) -> None:
    """Until the host makes `path`; it must not end first."""
    deadline = time.monotonic() + HANG_SECONDS
    while time.monotonic() < deadline:
        if path.exists():
            return
        if handle.status().state == "exited":
            logs = await handle.collect()
            raise AssertionError(f"the host ended: {logs.stderr} {logs.stdout}")
        await asyncio.sleep(0.01)
    raise AssertionError(f"the host did not get there in {HANG_SECONDS} s")


def test_only_the_connection_and_the_standard_streams_cross(
    tmp_path: Path, image: tuple[Store, str]
) -> None:
    """Descriptors of the framework stay out, marked inheritable or not, in the host and
    in what it starts; the backend's own are closed before the host runs."""

    async def main() -> tuple[str, str, str, int]:
        leaked = os.open("/etc/hostname", os.O_RDONLY)
        os.set_inheritable(leaked, True)
        launcher = LocalProcessLauncher(tmp_path / "attempts")
        handle = await launcher.start(
            launch_spec(bundle(tmp_path), image, tmp_path), bootstrap()
        )
        try:
            await wait_for(handle.scratch / "ready", handle)
            work = handle.scratch
            found = (
                (work / "descriptors").read_text(),
                (work / "child").read_text(),
                (work / "bootstrap").read_text(),
            )
            return (*found, leaked)
        finally:
            os.close(leaked)
            await handle.terminate()
            await handle.collect()

    descriptors, child, document, leaked = run(main())
    numbers = [line.split()[-3] for line in descriptors.splitlines() if " -> " in line]
    connection = json.loads(document)["connection"]["fd"]
    assert sorted(numbers, key=int)[:3] == ["0", "1", "2"]
    assert set(numbers) - {"0", "1", "2", str(connection)} <= {"3"}  # `ls` itself
    assert "socket:" in next(
        line for line in descriptors.splitlines() if f" {connection} -> " in line
    )
    assert str(leaked) not in set(numbers) - {str(connection), "3"}
    assert json.loads(document)["bundle"] == "/awere/code"
    assert set(child.split()) - {"0", "1", "2", str(connection)} <= {"3"}


def test_terminate_ends_everything_inside(
    tmp_path: Path, image: tuple[Store, str]
) -> None:
    async def main() -> tuple[int, list[int]]:
        launcher = LocalProcessLauncher(tmp_path / "attempts")
        handle = await launcher.start(
            launch_spec(bundle(tmp_path), image, tmp_path), bootstrap()
        )
        await wait_for(handle.scratch / "ready", handle)
        marker = str(handle.scratch)
        await handle.terminate()
        logs = await handle.collect()
        alive = []
        for name in os.listdir("/proc"):
            if name.isdigit():
                try:
                    command = Path(f"/proc/{name}/cmdline").read_bytes()
                except OSError:
                    continue
                if marker.encode() in command:
                    alive.append(int(name))
        assert logs.exit_status is not None
        return logs.exit_status, alive

    status, alive = run(main())
    assert status != 0
    assert alive == []


TERMINABLE = """#!/bin/sh
trap 'echo stopped > /awere/work/got-term; exit 0' TERM
touch /awere/work/ready
while true; do sleep 0.05; done
"""

STUBBORN = """#!/bin/sh
trap 'echo heard > /awere/work/got-term' TERM
touch /awere/work/ready
while true; do sleep 0.05; done
"""


def test_a_host_at_l2_gets_sigterm_and_may_end_by_itself(
    tmp_path: Path, image: tuple[Store, str]
) -> None:
    """S5 5.13 item 3: SIGTERM first. A host that handles it ends with its own status,
    and what it wrote while handling it is there."""

    async def main() -> tuple[int | None, str]:
        launcher = LocalProcessLauncher(tmp_path / "attempts", grace_seconds=10.0)
        handle = await launcher.start(
            launch_spec(bundle(tmp_path, TERMINABLE), image, tmp_path), bootstrap()
        )
        await wait_for(handle.scratch / "ready", handle)
        await handle.terminate()
        written = (handle.scratch / "got-term").read_text()
        return (await handle.collect()).exit_status, written

    status, written = run(main())
    assert written == "stopped\n"
    assert status == 0


def test_a_host_at_l2_that_ignores_sigterm_is_killed_after_the_grace_period(
    tmp_path: Path, image: tuple[Store, str]
) -> None:
    async def main() -> tuple[int | None, str, float]:
        launcher = LocalProcessLauncher(tmp_path / "attempts", grace_seconds=0.5)
        handle = await launcher.start(
            launch_spec(bundle(tmp_path, STUBBORN), image, tmp_path), bootstrap()
        )
        await wait_for(handle.scratch / "ready", handle)
        began = time.monotonic()
        await handle.terminate()
        took = time.monotonic() - began
        written = (handle.scratch / "got-term").read_text()
        return (await handle.collect()).exit_status, written, took

    status, written, took = run(main())
    assert written == "heard\n"
    assert status is not None and status != 0
    assert took >= 0.5


def test_the_memory_limit_and_the_mounts_are_those_of_the_spec(
    tmp_path: Path, image: tuple[Store, str]
) -> None:
    part = tmp_path / "part"
    part.mkdir()
    (part / "seed").write_text("seed")
    os.chmod(part / "seed", 0o644)
    shared = tmp_path / "shared"
    shared.mkdir()
    (shared / "held").write_text("held")

    async def main() -> tuple[str, str, list[str]]:
        launcher = LocalProcessLauncher(tmp_path / "attempts")
        handle = await launcher.start(
            launch_spec(
                bundle(tmp_path),
                image,
                tmp_path,
                memory_mib=512,
                data=(("rw", part),),
                read_only=(
                    ReadOnlyData(str(shared), "/data/ro"),
                    ReadOnlyData(str(shared), "ro"),
                    ReadOnlyData(str(shared), "/opt/new/place"),
                ),
                writable=((WritableData("data-one", "/data/rw"), part),),
            ),
            bootstrap(),
        )
        await wait_for(handle.scratch / "ready", handle)
        try:
            copy = handle.attempt / "data-one"
            return (
                (handle.scratch / "limits").read_text(),
                (handle.scratch / "mounts").read_text(),
                sorted(os.listdir(copy)),
            )
        finally:
            await handle.terminate()
            await handle.collect()

    limits, mounts, copied = run(main())
    assert f"{512 << 20}" in next(
        line for line in limits.splitlines() if "address" in line
    )
    assert "/data/rw written" in mounts
    assert "/awere/work/rw written" in mounts
    for place in ("/data/ro", "/awere/work/ro", "/opt/new/place"):
        assert f"{place} written" not in mounts
    assert "note" in copied and "seed" in copied
    assert not (shared / "note").exists()


def test_a_backend_that_dies_early_is_a_failed_launch(
    tmp_path: Path, image: tuple[Store, str]
) -> None:
    """A sandbox that cannot be made ends before its first process: no hang, and the
    backend's words are in the log."""

    async def main() -> str:
        spec_ = launch_spec(bundle(tmp_path), image, tmp_path)
        assert spec_.sandbox is not None
        broken = SandboxLaunch(
            spec_.sandbox.backend,
            "/nonexistent-root",
            spec_.sandbox.image,
            spec_.sandbox.image_environment,
        )
        launcher = LocalProcessLauncher(tmp_path / "attempts")
        handle = await launcher.start(
            LaunchSpec(
                launcher="local",
                package_digest=spec_.package_digest,
                bundle_path=spec_.bundle_path,
                host=spec_.host,
                sandbox=broken,
            ),
            bootstrap(),
        )
        status = await handle.wait_exit()
        assert status != 0
        return (await handle.collect()).stderr

    assert "nonexistent-root" in run(main())


def test_component_check_at_l2_runs_the_whole_suite_in_the_sandbox(
    tmp_path: Path, image: tuple[Store, str]
) -> None:
    """The subject runs under its image at L2 and the requester stays outside
    with the framework (docs/reference/conformance-in-python.md). At debug the
    package needs an explicit environment mismatch allowance (S9 9.4.1)."""
    from awere.component_conformance import check_package

    target = package(tmp_path, image[1])
    scenario = {"format": "awere.conformance-scenario", "version": 1, "end": "2"}
    schema = SCHEMAS[("example.config", "1.0")]
    assert isinstance(schema, dict)
    schemas = [write_release(tmp_path / "schemas", "example", [schema])]
    report = check_package(
        target,
        scenario,
        work=tmp_path / "work",
        schemas=schemas,
        isolation="L2",
        checks=["declarations", "run"],
    )
    assert report.ok, report.format(verbose=True)
    refused = check_package(
        target, scenario, work=tmp_path / "work2", schemas=schemas, checks=["run"]
    )
    assert not refused.ok
    assert "image_without_sandbox" in refused.format(verbose=True)
    allowed = check_package(
        target,
        scenario,
        work=tmp_path / "work3",
        schemas=schemas,
        allow_environment_mismatch=True,
        checks=["declarations", "run"],
    )
    assert allowed.ok, allowed.format(verbose=True)


def test_the_command_line_takes_isolation_and_refuses_the_rest(
    tmp_path: Path, image: tuple[Store, str]
) -> None:
    import subprocess
    import sys

    target = package(tmp_path, image[1])
    (target / "conformance.json").write_text(
        json.dumps({"format": "awere.conformance-scenario", "version": 1, "end": "2"})
    )
    schema = SCHEMAS[("example.config", "1.0")]
    assert isinstance(schema, dict)
    schemas = write_release(tmp_path / "schemas", "example", [schema])
    base = [sys.executable, "-m", "awere", "component", "check", str(target)]
    base += ["--schemas", str(schemas), "--check", "run", "--json"]

    def checked(*more: str) -> tuple[int, dict[str, Any]]:
        done = subprocess.run(
            [*base, "--work", str(tmp_path / f"w{len(more)}"), *more],
            capture_output=True,
            text=True,
            cwd=tmp_path,
        )
        return done.returncode, json.loads(done.stdout)

    status, document = checked("--isolation", "L2")
    assert status == 0 and document["ok"] is True, document
    status, document = checked()
    assert status == 1 and document["ok"] is False
    assert "image_without_sandbox" in json.dumps(document)
    done = subprocess.run(
        [*base, "--isolation", "L9"], capture_output=True, text=True, cwd=tmp_path
    )
    assert done.returncode == 64


def test_installed_experimenter_data_is_readable_and_read_only_at_l2(
    tmp_path: Path, image: tuple[Store, str]
) -> None:
    from awere.directories.sources import install_data

    source = tmp_path / "source"
    source.mkdir()
    (source / "input").write_text("experiment input")
    _, entry, _ = install_data(tmp_path / "data-pool", source)
    host = """#!/bin/sh
cat /data/experiment/input > /awere/work/value
if touch /data/experiment/new 2>/dev/null; then exit 1; fi
if printf changed > /data/experiment/input 2>/dev/null; then exit 2; fi
touch /awere/work/ready
sleep 100
"""

    async def main() -> str:
        launcher = LocalProcessLauncher(tmp_path / "attempts")
        handle = await launcher.start(
            launch_spec(
                bundle(tmp_path, host),
                image,
                tmp_path,
                read_only=(ReadOnlyData(str(entry), "/data/experiment"),),
            ),
            bootstrap(),
        )
        try:
            await wait_for(handle.scratch / "ready", handle)
            return (handle.scratch / "value").read_text()
        finally:
            await handle.terminate()
            await handle.collect()

    assert run(main()) == "experiment input"
    assert (entry / "input").read_text() == "experiment input"
    assert not (entry / "new").exists()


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
