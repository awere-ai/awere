"""The local-process launcher, the bootstrap file and the launch watchdog (S5 5.2)."""

from __future__ import annotations

import asyncio
import dataclasses
import errno
import os
import platform
import shutil
import signal
import socket
import stat
import sys
import textwrap
import time
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from awere.base.canonical import canonical_bytes
from awere.base.launch.bootstrap import (
    Bootstrap,
    BootstrapError,
    Connection,
    parse_bootstrap,
    write_bootstrap,
)
from awere.base.protocol.redaction import Redactor
from awere.launch.interface import LaunchFailure, LaunchSpec, within_launch_limit
from awere.launch.local import LocalProcessLauncher, _handed_over
from awere.launch.process import start_sandboxed
from awere.launch.unpack import changed_paths, unpack
from awere.localrun.hosts import ProcessHosts, _package_failure
from awere.package.inspection import PackageError, package_digest
from awere.sandbox.backend import SandboxCommand, Slot
from tests.support.lock_fixtures import manifest
from tests.support.packing import change_bundle, write_package


def test_missing_listener_keeps_only_redacted_stage_error(tmp_path, monkeypatch):
    log = tmp_path / "stderr.log"
    log.write_text("bind failed with credential-secret")
    monkeypatch.setattr(socket, "recv_fds", lambda *_: (b"", [], 0, None))
    process = AsyncMock()
    monkeypatch.setattr("awere.launch.local.signal_group", Mock())
    with pytest.raises(LaunchFailure) as caught:
        asyncio.run(_handed_over(Mock(), (18080,), process, log))
    monkeypatch.setattr(ProcessHosts, "__post_init__", lambda self: None)
    pool = ProcessHosts(Mock(), Mock(), Mock(), tmp_path, {"id": "credential-secret"})
    failure = pool._launch_failure("a", caught.value)
    assert failure.code == "sandbox_not_started"
    assert "credential-secret" not in failure.message
    record = pool.host_log("a")
    assert record is not None
    assert record.stderr_tail == ("bind failed with <redacted>",)


def bootstrap(instance: str = "pilot") -> Bootstrap:
    return Bootstrap(11, 0, 0, Connection("fd", fd=0), 1 << 20, instance, "m:C", 10**9)


def make_package(root: Path, files: dict[str, str] | None = None) -> Path:
    """A code directory: what the launcher starts a host in (an unpacked bundle)."""
    root.mkdir(parents=True, exist_ok=True)
    for name, text in (files or {"m.py": "x = 1\n"}).items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text)
    return root


def pack_files(root: Path, files: dict[str, str] | None = None) -> Path:
    """A component package (`manifest.json` and `bundle.tar`) of `files`."""
    return write_package(
        make_package(root, files), manifest([], entry="m:C"), host=["host"]
    )


def host_script(tmp_path: Path, body: str) -> tuple[str, ...]:
    """A stand-in host program: `python script BOOTSTRAP`."""
    script = tmp_path / "host_script.py"
    script.write_text(
        "import json, os, sys, time, socket, subprocess, signal\n"
        "boot = json.load(open(sys.argv[1]))\n" + textwrap.dedent(body)
    )
    return (sys.executable, str(script))


def spec_for(package: Path, **changes: Any) -> LaunchSpec:
    """A launch of the code directory `package`; the launcher does not digest it (the
    bundle was verified when it was unpacked)."""
    base = LaunchSpec("local", "sha256:" + "0" * 64, package, ("host",))
    return dataclasses.replace(base, **changes)


def run(coro):  # type: ignore[no-untyped-def]
    return asyncio.run(asyncio.wait_for(coro, 60))


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    try:  # a zombie is not alive
        with open(f"/proc/{pid}/stat") as stream:
            return stream.read().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return False
    return True


# Digest ------------------------------------------------------------------------------


def test_package_digest_is_stable_and_follows_content(tmp_path: Path) -> None:
    package = pack_files(tmp_path / "p", {"a.py": "1", "sub/b.py": "2"})
    first = package_digest(package)
    assert first.startswith("sha256:") and len(first) == 71
    assert package_digest(package) == first
    change_bundle(package, {"a.py": "changed"})
    assert package_digest(package) != first


def test_package_digest_covers_every_file_whatever_its_name(tmp_path: Path) -> None:
    package = pack_files(tmp_path / "p", {"a.py": "1", "sub/b.py": "2"})
    base = package_digest(package)
    # Caches of any runtime are files like any other: none is left out.
    for planted in (
        "__pycache__/a.cpython-312.pyc",
        "sub/c.pyc",
        "sub/c.pyo",
        "d.class",
        ".hidden",
    ):
        change_bundle(package, {planted: b"cache"})
        assert package_digest(package) != base, planted
        change_bundle(package, {planted: None})
        assert package_digest(package) == base


def test_package_digest_distinguishes_names_from_content(tmp_path: Path) -> None:
    one = pack_files(tmp_path / "one", {"ab": "c"})
    two = pack_files(tmp_path / "two", {"a": "bc"})
    assert package_digest(one) != package_digest(two)


def test_package_digest_refuses_links_and_unknown_files(tmp_path: Path) -> None:
    package = pack_files(tmp_path / "p")
    elsewhere = tmp_path / "elsewhere.json"
    elsewhere.write_bytes((package / "manifest.json").read_bytes())
    (package / "manifest.json").unlink()
    (package / "manifest.json").symlink_to(elsewhere)
    with pytest.raises(PackageError) as linked:
        package_digest(package)
    assert linked.value.code == "package_invalid"
    (package / "manifest.json").unlink()
    elsewhere.rename(package / "manifest.json")
    (package / "notes.txt").write_text("x")
    with pytest.raises(PackageError) as unknown:
        package_digest(package)
    assert unknown.value.code == "package_entry_unknown"


# Unpacking -----------------------------------------------------------------------------


def test_unpacking_writes_read_only_code_and_verifies_the_digest(
    tmp_path: Path,
) -> None:
    package = pack_files(tmp_path / "p", {"m.py": "x = 1\n", "bin/tool": "#!/bin/sh\n"})
    change_bundle(package, {"bin/tool": (True, b"#!/bin/sh\n")})
    code = tmp_path / "code"
    written = unpack(package, code, package_digest(package))
    assert sorted(written) == ["bin/tool", "m.py"]
    assert (code / "m.py").read_text() == "x = 1\n"
    assert os.access(code / "bin" / "tool", os.X_OK)
    assert stat.S_IMODE((code / "m.py").stat().st_mode) == 0o444
    assert stat.S_IMODE((code / "bin" / "tool").stat().st_mode) == 0o555
    assert all(path.stat().st_mode & stat.S_IWUSR for path in (code, code / "bin"))
    assert changed_paths(code, written) == []
    (code / "added.py").write_text("x = 2\n")
    (code / "m.py").unlink()
    (code / "bin" / "tool").unlink()
    (code / "bin" / "tool").write_text("#!/bin/xx\n")
    (code / "bin" / "tool").chmod(0o555)
    assert changed_paths(code, written) == ["added.py", "bin/tool", "m.py"]
    shutil.rmtree(code)


def test_digest_mismatch_is_a_validity_launch_failure_and_unpacks_nothing(
    tmp_path: Path,
) -> None:
    package = pack_files(tmp_path / "p")
    with pytest.raises(PackageError) as refused:
        unpack(package, tmp_path / "code", "sha256:" + "0" * 64)
    assert refused.value.code == "digest_mismatch"
    assert not (tmp_path / "code").exists()
    failure = _package_failure(package, "sha256:" + "0" * 64, refused.value)
    assert failure.validity and failure.refusal.code == "digest_mismatch"


def test_byte_code_added_to_a_pool_package_is_caught_when_it_is_unpacked(
    tmp_path: Path,
) -> None:
    package = pack_files(tmp_path / "p")
    digest = package_digest(package)
    pooled = tmp_path / "components" / ("sha256-" + digest[7:])
    shutil.copytree(package, pooled)
    (pooled / "__pycache__").mkdir()
    (pooled / "__pycache__" / "m.cpython-312.pyc").write_bytes(b"planted")
    with pytest.raises(PackageError) as unknown:
        unpack(pooled, tmp_path / "code", digest)
    failure = _package_failure(pooled, digest, unknown.value)
    assert failure.validity and not failure.retryable
    assert failure.refusal.code == "package_modified"
    assert "delete it and install it again" in failure.refusal.fix
    shutil.rmtree(pooled / "__pycache__")
    change_bundle(pooled, {"__pycache__/m.cpython-312.pyc": b"planted"})
    with pytest.raises(PackageError) as changed:
        unpack(pooled, tmp_path / "code", digest)
    assert _package_failure(pooled, digest, changed.value).refusal.code == (
        "package_modified"
    )
    (pooled / "bundle.tar").unlink()
    with pytest.raises(PackageError) as missing:
        unpack(pooled, tmp_path / "code", digest)
    assert _package_failure(pooled, digest, missing.value).refusal.code == (
        "package_modified"
    )
    assert not (tmp_path / "code").exists()


# Bootstrap ---------------------------------------------------------------------------


def test_bootstrap_round_trips_and_is_private(tmp_path: Path) -> None:
    path = tmp_path / "b.json"
    original = Bootstrap(
        11, 0, 2, Connection("fd", fd=7), 1 << 24, "pilot", "m:C", 1000, "/pkg/dir"
    )
    write_bootstrap(path, original)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert parse_bootstrap(path.read_bytes()) == original
    assert path.read_bytes() == canonical_bytes(original.to_document())
    assert parse_bootstrap(path.read_bytes()).bundle == "/pkg/dir"
    with pytest.raises(FileExistsError):
        write_bootstrap(path, original)


@pytest.mark.parametrize(
    "mutation",
    [
        lambda d: d.pop("entry"),
        lambda d: d["connection"].update(kind="tcp"),
        lambda d: d["connection"].pop("fd"),
        lambda d: d["protocol"].update(minor_min=3),
        lambda d: d.update(frame_limit=1000),
        lambda d: d.update(instance=""),
        lambda d: d.pop("timebase"),
        lambda d: d.pop("bundle"),
        lambda d: d.update(bundle=""),
        lambda d: d.update(bundle="relative/dir"),
        lambda d: d.update(bundle=7),
        lambda d: d.update(timebase=0),
        lambda d: d["connection"].update(token="credential"),
        lambda d: d["connection"].update(path="/tmp/x", address="a:1"),
    ],
)
def test_bootstrap_is_read_strictly(mutation) -> None:  # type: ignore[no-untyped-def]
    import json

    document = replace(bootstrap(), bundle="/pkg/dir").to_document()
    document["connection"] = {"kind": "fd", "fd": 3}
    document["bundle"] = "/pkg/dir"
    mutation(document)
    with pytest.raises(BootstrapError):
        parse_bootstrap(json.dumps(document).encode())


@pytest.mark.parametrize("sdk", [False, True])
def test_bootstrap_accepts_its_major_and_refuses_other_versions(sdk: bool) -> None:
    import json

    from awere_sdk._launch import bootstrap as sdk_bootstrap

    from awere.base.launch.bootstrap import BOOTSTRAP_FORMAT, BOOTSTRAP_FORMAT_VERSION

    read = sdk_bootstrap.parse_bootstrap if sdk else parse_bootstrap
    error = sdk_bootstrap.BootstrapError if sdk else BootstrapError

    document = replace(bootstrap(), bundle="/pkg/dir").to_document()
    document["bundle"] = "/pkg/dir"
    assert document["format"] == BOOTSTRAP_FORMAT
    assert document["version"] == BOOTSTRAP_FORMAT_VERSION
    read(json.dumps(document).encode())
    assert BOOTSTRAP_FORMAT_VERSION == "1.0"
    for version in ("1.7", "1.120"):
        assert (
            read(
                json.dumps({**document, "version": version, "future": True}).encode()
            ).bundle
            == "/pkg/dir"
        )
    for version in ("0.0", "2.0", "1.01", "1.-1", 1, True, None, "1"):
        with pytest.raises(error, match="reads version 1.x") as refusal:
            read(json.dumps({**document, "version": version}).encode())
        assert getattr(refusal.value, "code") == "version_unsupported"
        assert "S5 5.2.2" in getattr(refusal.value, "fix")
    with pytest.raises(error, match="not an awere.bootstrap document"):
        read(json.dumps({**document, "format": "other"}).encode())


def test_a_host_ignores_unknown_bootstrap_members() -> None:
    import json

    document = replace(bootstrap(), bundle="/pkg/dir").to_document()
    document["future"] = {"x": 1}
    found = parse_bootstrap(json.dumps(document).encode())
    assert found.bundle == "/pkg/dir"


def test_sdk_host_reports_how_to_repair_an_unsupported_bootstrap(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from awere_sdk.host import main

    path = tmp_path / "bootstrap.json"
    path.write_text('{"format":"awere.bootstrap","version":"2.0"}')
    assert main([str(path)]) == 2
    assert (
        "use a launcher that writes awere.bootstrap version 1.x"
        in capsys.readouterr().err
    )


def test_a_file_is_not_written_before_the_launcher_names_the_cited_object(
    tmp_path: Path,
) -> None:
    with pytest.raises(BootstrapError, match="bundle root"):
        write_bootstrap(tmp_path / "b.json", bootstrap())


def test_a_bootstrap_without_its_cited_object_makes_no_document() -> None:
    with pytest.raises(BootstrapError, match="bundle root"):
        bootstrap().to_document()


def test_bootstrap_refuses_invalid_json() -> None:
    with pytest.raises(BootstrapError):
        parse_bootstrap(b"{")


# The launcher ------------------------------------------------------------------------


def test_the_sdk_host_never_writes_byte_code(monkeypatch: pytest.MonkeyPatch) -> None:
    from awere_sdk import host

    monkeypatch.setattr(sys, "dont_write_bytecode", False)
    assert host.main([]) == 2  # a usage error, but the setting is made first
    assert sys.dont_write_bytecode is True


def test_changing_the_package_after_planning_is_caught(tmp_path: Path) -> None:
    package = pack_files(tmp_path / "p")
    planned = package_digest(package)
    change_bundle(package, {"m.py": "x = 2\n"})
    with pytest.raises(PackageError) as refused:
        unpack(package, tmp_path / "code", planned)
    assert _package_failure(package, planned, refused.value).validity


def test_wrong_launcher_kind_and_missing_cited_object(tmp_path: Path) -> None:
    package = make_package(tmp_path / "p")
    launcher = LocalProcessLauncher(
        tmp_path / "attempts", command=host_script(tmp_path, "")
    )

    async def scenario() -> None:
        with pytest.raises(LaunchFailure) as other:
            await launcher.start(spec_for(package, launcher="slurm"), bootstrap())
        assert not other.value.validity
        with pytest.raises(LaunchFailure):
            await launcher.start(spec_for(package, bundle_path=None), bootstrap())

    run(scenario())


def test_host_gets_one_argument_a_private_bootstrap_scratch_and_a_scrubbed_environment(
    tmp_path: Path,
) -> None:
    package = make_package(tmp_path / "p")
    out = tmp_path / "seen.json"
    command = host_script(
        tmp_path,
        f"""
        import json, os, stat, sys
        report = {{
            "argc": len(sys.argv) - 1,
            "mode": stat.S_IMODE(os.stat(sys.argv[1]).st_mode),
            "scratch": os.listdir(os.getcwd()),
            "cwd": os.getcwd(),
            "env": sorted(os.environ),
            "fd_is_socket": stat.S_ISSOCK(os.fstat(boot["connection"]["fd"]).st_mode),
            "boot": boot,
            "pythonpath": os.environ.get("PYTHONPATH"),
            "extra": os.environ.get("CAUSAL"),
            "path": os.environ.get("PATH"),
        }}
        open({str(out)!r}, "w").write(json.dumps(report))
        """,
    )
    os.environ["AWERE_TEST_LEAK"] = "leaked"
    launcher = LocalProcessLauncher(tmp_path / "attempts", command=command)

    async def scenario() -> None:
        handle = await launcher.start(
            spec_for(package, environment={"CAUSAL": "yes"}), bootstrap("pilot")
        )
        assert await handle.wait_exit() == 0
        await handle.collect()

    try:
        run(scenario())
    finally:
        del os.environ["AWERE_TEST_LEAK"]
    import json

    seen = json.loads(out.read_text())
    assert seen["argc"] == 1
    assert seen["mode"] == 0o600
    assert seen["scratch"] == []  # the scratch directory starts empty
    assert seen["fd_is_socket"] is True
    assert "AWERE_TEST_LEAK" not in seen["env"]
    assert (
        seen["pythonpath"] is None
    )  # no PYTHONPATH: the SDK host finds its bundle itself
    assert seen["extra"] == "yes"
    assert seen["path"] == os.environ["PATH"]  # the caller's (S5 5.2.1 item 6)
    assert sorted(seen["env"]) == [
        "AWERE_DATA_MOUNTS",
        "CAUSAL",
        "HOME",
        "LC_ALL",
        "PATH",
        "TMPDIR",
    ]
    assert seen["boot"]["instance"] == "pilot" and seen["boot"]["entry"] == "m:C"
    assert seen["boot"]["connection"]["kind"] == "fd"
    assert seen["boot"]["bundle"] == str(package.resolve())  # the launcher fills it
    assert seen["boot"]["format"] == "awere.bootstrap"
    assert seen["cwd"].endswith("scratch")


def test_logs_are_captured_redacted_and_scratch_is_wiped(tmp_path: Path) -> None:
    package = make_package(tmp_path / "p")
    command = host_script(
        tmp_path,
        """
        open("note.txt", "w").write("scratch data")
        print("stdout says hunter2")
        print("stderr says hunter2", file=sys.stderr)
        sys.exit(3)
        """,
    )
    launcher = LocalProcessLauncher(tmp_path / "attempts", command=command)

    async def scenario() -> None:
        handle = await launcher.start(spec_for(package), bootstrap())
        scratch = handle.scratch
        assert await handle.wait_exit() == 3
        assert handle.status().state == "exited" and handle.status().exit_status == 3
        assert (scratch / "note.txt").read_text() == "scratch data"
        collected = await handle.collect(Redactor(["hunter2"]))
        assert collected.exit_status == 3
        assert collected.stdout.strip() == "stdout says <redacted>"
        assert collected.stderr.strip() == "stderr says <redacted>"
        assert not scratch.exists() and not handle.attempt.exists()
        assert list((tmp_path / "attempts").iterdir()) == []

    run(scenario())


def test_logs_are_bounded_to_their_tail(tmp_path: Path) -> None:
    package = make_package(tmp_path / "p")
    command = host_script(tmp_path, "sys.stdout.write('a' * 200000 + 'END')\n")
    launcher = LocalProcessLauncher(tmp_path / "attempts", command=command)

    async def scenario() -> None:
        handle = await launcher.start(spec_for(package), bootstrap())
        await handle.wait_exit()
        collected = await handle.collect()
        assert len(collected.stdout) == 64 * 1024 and collected.stdout.endswith("END")

    run(scenario())


def test_attempt_files_are_private(tmp_path: Path) -> None:
    package = make_package(tmp_path / "p")
    command = host_script(tmp_path, "time.sleep(30)\n")
    launcher = LocalProcessLauncher(tmp_path / "attempts", command=command)

    async def scenario() -> None:
        handle = await launcher.start(spec_for(package), bootstrap())
        try:
            for path in (handle.attempt, handle.scratch):
                assert stat.S_IMODE(path.stat().st_mode) == 0o700
            for name in ("bootstrap.json", "stdout.log", "stderr.log"):
                assert stat.S_IMODE((handle.attempt / name).stat().st_mode) == 0o600
        finally:
            await handle.terminate()
            await handle.collect()

    run(scenario())


def test_terminate_signals_the_whole_process_group(tmp_path: Path) -> None:
    package = make_package(tmp_path / "p")
    pids = tmp_path / "pids"
    command = host_script(
        tmp_path,
        f"""
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        open({str(pids)!r}, "w").write(str(child.pid))
        time.sleep(60)
        """,
    )
    launcher = LocalProcessLauncher(
        tmp_path / "attempts", command=command, grace_seconds=5
    )

    async def scenario() -> None:
        handle = await launcher.start(spec_for(package), bootstrap())
        for _ in range(500):
            if pids.exists() and pids.read_text():
                break
            await asyncio.sleep(0.02)
        grandchild = int(pids.read_text())
        assert alive(grandchild) and handle.status().state == "running"
        await handle.terminate()
        for _ in range(100):
            if not alive(grandchild):
                break
            await asyncio.sleep(0.02)
        assert not alive(grandchild)
        assert handle.status().state == "exited"
        assert handle.status().exit_status == -signal.SIGTERM
        await handle.terminate()  # idempotent
        await handle.collect()

    run(scenario())


def test_terminate_escalates_to_kill_after_the_grace_period(tmp_path: Path) -> None:
    package = make_package(tmp_path / "p")
    command = host_script(
        tmp_path,
        """
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        print("ready", flush=True)
        time.sleep(60)
        """,
    )
    launcher = LocalProcessLauncher(
        tmp_path / "attempts", command=command, grace_seconds=0.3
    )

    async def scenario() -> None:
        handle = await launcher.start(spec_for(package), bootstrap())
        await asyncio.sleep(0.5)
        started = time.monotonic()
        await handle.terminate()
        assert 0.25 < time.monotonic() - started < 10
        assert handle.status().exit_status == -signal.SIGKILL
        await handle.collect()

    run(scenario())


def test_the_connection_is_a_socket_to_the_host(tmp_path: Path) -> None:
    package = make_package(tmp_path / "p")
    command = host_script(
        tmp_path,
        """
        sock = socket.socket(fileno=boot["connection"]["fd"])
        sock.sendall(b"hello from the host")
        sock.recv(1)
        """,
    )
    launcher = LocalProcessLauncher(tmp_path / "attempts", command=command)

    async def scenario() -> None:
        handle = await launcher.start(spec_for(package), bootstrap())
        assert isinstance(handle.connection, socket.socket)
        loop = asyncio.get_running_loop()
        data = await loop.sock_recv(handle.connection, 100)
        assert data == b"hello from the host"
        handle.connection.sendall(b"x")
        assert await handle.wait_exit() == 0
        await handle.collect()

    run(scenario())


# The launch watchdog ----------------------------------------------------------------------


def test_launch_watchdog_terminates_a_host_that_never_says_hello(
    tmp_path: Path,
) -> None:
    package = make_package(tmp_path / "p")
    command = host_script(tmp_path, "time.sleep(60)\n")
    launcher = LocalProcessLauncher(
        tmp_path / "attempts", command=command, grace_seconds=0.2
    )

    async def scenario() -> None:
        handle = await launcher.start(spec_for(package), bootstrap())
        started = time.monotonic()
        with pytest.raises(LaunchFailure) as failed:
            await within_launch_limit(handle, asyncio.sleep(3600), 0.3)
        assert 0.25 < time.monotonic() - started < 10
        assert (
            failed.value.refusal.code == "launch_timeout" and not failed.value.validity
        )
        assert handle.status().state == "exited"
        await handle.collect()

    run(scenario())


def test_launch_watchdog_reports_a_host_that_exits_first(tmp_path: Path) -> None:
    package = make_package(tmp_path / "p")
    command = host_script(tmp_path, "print('boom', file=sys.stderr); sys.exit(7)\n")
    launcher = LocalProcessLauncher(tmp_path / "attempts", command=command)

    async def scenario() -> None:
        handle = await launcher.start(spec_for(package), bootstrap())
        with pytest.raises(LaunchFailure) as failed:
            await within_launch_limit(handle, asyncio.sleep(3600), 30)
        assert failed.value.refusal.code == "host_exited"
        assert "7" in failed.value.refusal.stopped
        collected = await handle.collect()
        assert "boom" in collected.stderr

    run(scenario())


def test_launch_watchdog_lets_a_timely_handshake_through(tmp_path: Path) -> None:
    package = make_package(tmp_path / "p")
    command = host_script(tmp_path, "time.sleep(60)\n")
    launcher = LocalProcessLauncher(
        tmp_path / "attempts", command=command, grace_seconds=0.2
    )

    async def scenario() -> None:
        handle = await launcher.start(spec_for(package), bootstrap())

        async def handshake() -> str:
            await asyncio.sleep(0.05)
            return "welcome"

        assert await within_launch_limit(handle, handshake(), 5) == "welcome"
        assert (
            handle.status().state == "running"
        )  # the watchdog does not end a good host
        assert await within_launch_limit(handle, handshake(), None) == "welcome"
        await handle.terminate()
        await handle.collect()

    run(scenario())


def test_no_attempt_directories_remain_after_failures(tmp_path: Path) -> None:
    package = make_package(tmp_path / "p")
    launcher = LocalProcessLauncher(
        tmp_path / "attempts", command=("/nonexistent/host-program",)
    )

    async def scenario() -> None:
        with pytest.raises(LaunchFailure) as refused:
            await launcher.start(spec_for(package), bootstrap())
        assert refused.value.refusal.code == "host_not_started"
        assert not refused.value.retryable

    run(scenario())
    assert list((tmp_path / "attempts").iterdir()) == []


# The host program of the package (S5 5.2.1) --------------------------------------


def package_with_host(root: Path, body: str = "", *, mode: int = 0o755) -> Path:
    """A package whose `bin/host` is a Python script that records what it got."""
    package = make_package(root)
    program = package / "bin" / "host"
    program.parent.mkdir()
    program.write_text(
        f"#!{sys.executable}\nimport json, os, sys\n"
        "boot = json.load(open(sys.argv[-1]))\n" + textwrap.dedent(body)
    )
    program.chmod(mode)
    return package


def test_the_launcher_runs_the_declared_host_with_its_arguments_and_the_bootstrap(
    tmp_path: Path,
) -> None:
    out = tmp_path / "seen.json"
    package = package_with_host(
        tmp_path / "p",
        f"""
        open({str(out)!r}, "w").write(json.dumps(
            {{"argv": sys.argv, "cwd": os.getcwd(), "path": os.environ["PATH"]}}
        ))
        """,
    )
    launcher = LocalProcessLauncher(tmp_path / "attempts")

    async def scenario() -> None:
        handle = await launcher.start(
            spec_for(package, host=("bin/host", "--flag", "")), bootstrap()
        )
        assert await handle.wait_exit() == 0
        await handle.collect()

    run(scenario())
    import json

    seen = json.loads(out.read_text())
    program, *arguments = seen["argv"]
    assert Path(program) == (package / "bin" / "host").resolve()
    assert arguments[:2] == ["--flag", ""] and len(arguments) == 3
    assert arguments[2].endswith("bootstrap.json")
    assert seen["path"] == os.environ["PATH"]  # the caller's, as always


def test_a_launcher_command_replaces_the_declared_host(tmp_path: Path) -> None:
    marker = tmp_path / "declared"
    package = package_with_host(
        tmp_path / "p", f"open({str(marker)!r}, 'w').write('x')\n"
    )
    launcher = LocalProcessLauncher(
        tmp_path / "attempts", command=host_script(tmp_path, "")
    )

    async def scenario() -> None:
        handle = await launcher.start(
            spec_for(package, host=("bin/host",)), bootstrap()
        )
        assert await handle.wait_exit() == 0
        await handle.collect()

    run(scenario())
    assert not marker.exists()


@pytest.mark.parametrize(
    ("host", "mode", "code", "retryable", "validity"),
    [
        (("bin/nothing",), 0o755, "host_program_missing", False, False),
        (("bin",), 0o755, "host_program_missing", False, False),
        (("bin/host",), 0o644, "host_program_not_executable", False, False),
        (("../outside",), 0o755, "host_program_outside", False, True),
        (("/bin/sh",), 0o755, "host_program_outside", False, True),
        (("bin/../../outside",), 0o755, "host_program_outside", False, True),
        ((".",), 0o755, "host_program_outside", False, True),
    ],
)
def test_a_declared_host_that_is_missing_unrunnable_or_outside_is_a_launch_failure(
    tmp_path: Path,
    host: tuple[str, ...],
    mode: int,
    code: str,
    retryable: bool,
    validity: bool,
) -> None:
    package = package_with_host(tmp_path / "p", mode=mode)
    (tmp_path / "outside").write_text("#!/bin/sh\n")
    (tmp_path / "outside").chmod(0o755)
    launcher = LocalProcessLauncher(tmp_path / "attempts")

    async def scenario() -> None:
        with pytest.raises(LaunchFailure) as refused:
            await launcher.start(spec_for(package, host=host), bootstrap())
        failure = refused.value
        assert failure.refusal.code == code
        assert failure.retryable is retryable
        assert failure.validity is validity
        refusal = failure.refusal  # stopped, why and fix are stated
        assert refusal.stopped and refusal.why and refusal.fix

    run(scenario())
    assert not (tmp_path / "attempts").exists() or not list(
        (tmp_path / "attempts").iterdir()
    )


def test_a_host_program_reached_through_a_symbolic_link_out_of_the_package_is_refused(
    tmp_path: Path,
) -> None:
    from awere.launch.local import _host_command

    package = package_with_host(tmp_path / "p")
    outside = tmp_path / "elsewhere"
    outside.write_text("#!/bin/sh\n")
    outside.chmod(0o755)
    (package / "bin" / "link").symlink_to(outside)
    (package / "dir").symlink_to(tmp_path)
    for program in ("bin/link", "dir/elsewhere"):
        with pytest.raises(LaunchFailure) as refused:
            _host_command(spec_for_unchecked(package, (program,)), package)
        assert refused.value.refusal.code == "host_program_outside"
    # A link that stays inside the package is fine once resolved.
    (package / "bin" / "inner").symlink_to(package / "bin" / "host")
    resolved = _host_command(spec_for_unchecked(package, ("bin/inner", "a")), package)
    assert resolved == (str((package / "bin" / "host").resolve()), "a")


def spec_for_unchecked(package: Path, host: tuple[str, ...]) -> LaunchSpec:
    """A spec with a made-up digest: the launcher starts code that was verified when
    it was unpacked."""
    return LaunchSpec("local", "sha256:" + "0" * 64, package, host)


@pytest.mark.parametrize(
    "kind", ["foreign-elf", "unknown-elf", "text", "interpreter", "mode"]
)
def test_a_program_the_system_cannot_execute_reports_the_cause_and_fix(
    tmp_path: Path, kind: str
) -> None:
    package = package_with_host(tmp_path / "p")
    program = package / "bin" / "host"
    command = None
    if kind in ("foreign-elf", "unknown-elf"):
        target = platform.machine()
        if kind == "unknown-elf":
            machine, architecture = 0x1234, "ELF machine 4660"
        elif target in ("aarch64", "arm64"):
            machine, architecture = 62, "x86-64"
        else:
            machine, architecture = 183, "AArch64"
        byte_order = "big" if kind == "unknown-elf" else "little"
        encoding = b"\x02" if byte_order == "big" else b"\x01"
        program.write_bytes(
            b"\x7fELF\x02"
            + encoding
            + b"\x01"
            + bytes(11)
            + machine.to_bytes(2, byte_order)
        )
        number = errno.ENOEXEC
        detail = (
            f"The ELF program was built for {architecture}. This machine runs {target}."
        )
        fix = f"put a program for {target} in the bundle and pack again"
    elif kind == "text":
        program.write_text("not a program\n")
        number = errno.ENOEXEC
        detail = "The program has no shebang line."
        fix = "make the program executable, with a shebang line if it is a script"
    elif kind == "interpreter":
        interpreter = "/nonexistent/awere-test-interpreter"
        program.write_text(f"#! \t{interpreter} --option\n")
        number = errno.ENOENT
        detail = (
            f"The interpreter {interpreter!r} named on the first line was not found."
        )
        fix = (
            "install the interpreter at the path on the first line, or update "
            "the shebang to use an installed interpreter"
        )
    else:
        program.chmod(0o644)
        # Bypass the preflight execute-bit check to exercise the kernel's EACCES.
        command = (str(program.resolve()),)
        number = errno.EACCES
        detail = ""
        fix = "make the program executable (chmod +x)"
    launcher = LocalProcessLauncher(tmp_path / "attempts", command=command)

    async def scenario() -> None:
        with pytest.raises(LaunchFailure) as refused:
            await launcher.start(spec_for(package, host=("bin/host",)), bootstrap())
        refusal = refused.value.refusal
        assert refusal.code == "host_not_started"
        why = f"the system refused to start it: {OSError(number, os.strerror(number), str(program.resolve()))}"
        if detail:
            why = f"{why}. {detail}"
        assert refusal.why == why
        assert refusal.fix == fix
        assert not refused.value.retryable

    run(scenario())
    assert list((tmp_path / "attempts").iterdir()) == []


def test_host_start_diagnosis_keeps_the_os_error_when_the_header_cannot_be_read(
    tmp_path: Path,
) -> None:
    from awere.launch.local import _host_start_diagnosis

    package = make_package(tmp_path / "p")
    program = package / "bin" / "host"
    outside = make_package(tmp_path / "outside", {"host": "not a program\n"})
    error = OSError(errno.ENOEXEC, os.strerror(errno.ENOEXEC), str(program))
    expected = (
        f"the system refused to start it: {error}",
        "correct the reported system error and try again",
    )
    assert _host_start_diagnosis(error, package, str(program)) == expected
    program.parent.symlink_to(outside, target_is_directory=True)
    assert _host_start_diagnosis(error, package, str(program)) == expected


def test_a_launch_without_a_host_program_is_refused_there_is_no_default_host(
    tmp_path: Path,
) -> None:
    from awere.launch.local import _host_command

    package = make_package(tmp_path / "p")
    with pytest.raises(LaunchFailure) as refused:
        _host_command(spec_for_unchecked(package, ()), package)
    assert refused.value.refusal.code == "host_program_missing"
    assert "default host" in refused.value.refusal.why
    assert not refused.value.retryable


def test_current_bootstrap_ignores_unknown_members() -> None:
    document = replace(bootstrap(), bundle="/pkg/dir").to_document()
    document["future"] = {"ignored": True}
    assert isinstance(document["protocol"], dict)
    document["protocol"]["future"] = 7
    assert isinstance(document["connection"], dict)
    document["connection"]["future"] = "ignored"
    assert parse_bootstrap(canonical_bytes(document)) == replace(
        bootstrap(), bundle="/pkg/dir"
    )


def test_absolute_debug_mount_fix_names_bound_data(
    tmp_path: Path,
) -> None:
    from awere.launch.local import _mount

    with pytest.raises(LaunchFailure) as caught:
        _mount(tmp_path, "/data/experiment", tmp_path / "part")
    refusal = caught.value.refusal
    assert refusal.code == "data_mount_unsupported"
    assert "L2" in refusal.fix and "bound data entry" in refusal.fix
    assert "relative packaged data" in refusal.fix


# The steps of a start: each failure keeps its refusal and leaves no attempt ----------

_SPACE = OSError("no space")
_KEEP = "check the space and permissions of the run directory"


class _RefusingBackend:
    name = "refusing"

    def command(self, profile: Any) -> Any:
        from awere.sandbox.backend import CommandRefused

        raise CommandRefused("it cannot be expressed", fix="name another backend")


def _start_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    step: str,
    error: BaseException,
) -> pytest.ExceptionInfo[BaseException]:
    from awere.launch import local
    from awere.launch.interface import SandboxLaunch

    def fail(*args: Any, **options: Any) -> Any:
        raise error

    package = package_with_host(tmp_path / "p")
    spec = spec_for(package, host=("bin/host",))
    launcher = LocalProcessLauncher(tmp_path / "attempts")
    if step == "data":
        spec = replace(spec, data=(("d", tmp_path / "part"),))
        monkeypatch.setattr(local, "_mount", fail)
    elif step == "restore":
        monkeypatch.setattr(local, "_restore_trees", fail)
    elif step == "placeholder":
        spec = replace(spec, placeholder_files=(("p/f", "ph-1"),))
        monkeypatch.setattr(local, "write_placeholder", fail)
    elif step == "trust":
        spec = replace(spec, trust="PEM")
        monkeypatch.setattr(local, "_write_trust", fail)
    elif step == "spawn":
        monkeypatch.setattr(local, "_environment", fail)
    elif step == "sandbox":
        root = tmp_path / "image"
        root.mkdir()
        sandbox = SandboxLaunch(cast_any(_RefusingBackend()), str(root), "sha256:i", {})
        spec = replace(spec, sandbox=sandbox)

    async def scenario() -> None:
        await launcher.start(spec, bootstrap())

    with pytest.raises(BaseException) as caught:
        run(scenario())
    assert list((tmp_path / "attempts").iterdir()) == []
    return caught


def cast_any(value: object) -> Any:
    return value


@pytest.mark.parametrize(
    ("step", "expected", "retryable"),
    [
        (
            "data",
            ("data_unavailable", "the data mounts of pilot",
             "a data part cannot be put at its mount: no space", _KEEP),
            True,
        ),
        (
            "restore",
            ("data_unavailable", "the snapshot directories of pilot",
             "a directory cannot be written: no space", _KEEP),
            False,
        ),
        (
            "placeholder",
            ("data_unavailable", "the placeholder files of pilot",
             "a placeholder cannot be put at its file: no space",
             _KEEP + ", and that no restored directory holds a link or a directory there"),
            False,
        ),
        (
            "trust",
            ("data_unavailable", "the CA certificate of pilot",
             "it cannot be written to the attempt's directory: no space", _KEEP),
            False,
        ),
        (
            "spawn",
            ("host_not_started", "the host program {host}",
             "the system refused to start it: no space",
             "correct the reported system error and try again"),
            False,
        ),
        (
            "sandbox",
            ("sandbox_not_started", "the sandbox of a host", "it cannot be expressed",
             "name another backend"),
            False,
        ),
    ],
)  # fmt: skip
def test_each_step_of_a_start_keeps_its_refusal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    step: str,
    expected: tuple[str, str, str, str],
    retryable: bool,
) -> None:
    caught = _start_failure(tmp_path, monkeypatch, step, _SPACE)
    failure = caught.value
    assert isinstance(failure, LaunchFailure)
    refusal = failure.refusal
    host = str((tmp_path / "p" / "bin" / "host").resolve())
    code, stopped, why, fix = expected
    assert (refusal.code, refusal.stopped, refusal.why, refusal.fix) == (
        code,
        stopped.format(host=host),
        why,
        fix,
    )
    assert refusal.refusal_class.value == "engineering"
    assert failure.retryable is retryable
    assert failure.__suppress_context__


@pytest.mark.parametrize("step", ["data", "restore", "placeholder", "trust", "spawn"])
def test_an_unexpected_error_of_a_start_is_raised_as_it_is(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    error = RuntimeError("a defect")
    assert _start_failure(tmp_path, monkeypatch, step, error).value is error


def test_a_backend_losing_its_reported_child_preserves_the_failure_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class FailedBackend:
        pid = 123

        async def wait(self) -> int:
            return 7

    async def spawn(*argv: str, stderr: int, **kwargs: object) -> FailedBackend:
        os.write(int(argv[-2]), b'{"child-pid":123}')
        os.write(stderr, b"the backend failed\n")
        return FailedBackend()

    async def read_first(read: Any) -> Any:
        return read()

    def vanished(pid: int, limits: object) -> None:
        assert pid == 123
        raise ProcessLookupError

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(asyncio, "to_thread", read_first)
    monkeypatch.setattr("awere.sandbox.backend.limit_process", vanished)
    command = SandboxCommand(
        ("backend", Slot.INFORMATION, Slot.RELEASE), b"", (), {"nofile": 100}
    )
    log = tmp_path / "stderr"

    async def launch(out: int, err: int) -> tuple[int, int | None]:
        process, first = await start_sandboxed(command, tmp_path, out, err)
        return await process.wait(), first

    with (tmp_path / "stdout").open("wb") as out, log.open("wb") as err:
        assert asyncio.run(launch(out.fileno(), err.fileno())) == (7, None)
    assert log.read_text() == "the backend failed\n"
