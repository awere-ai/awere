"""The start of a held sandbox (S9 9.4.9), on both of its paths: a launch's
(`launch.process.start_sandboxed`) and the probes' (`sandbox.probes._start`).

A stand-in backend command plays bubblewrap's part: it reads the filter from its slot,
reports itself as the first process on the information pipe, waits for the release and
then says what it saw. Nothing is sandboxed here.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from awere.launch import process as launch_process
from awere.launch.interface import LaunchFailure
from awere.launch.process import start_sandboxed
from awere.sandbox import probes
from awere.sandbox.backend import SandboxCommand, Slot
from awere.sandbox.profile import AttemptDirectories, SandboxProfile, sandbox_profile

FILTER = b"the filter of this sandbox"
LIMITS = {"nofile": 512}

_STAND_IN = """
import json, os, resource, sys
seccomp, information, release = (int(item) for item in sys.argv[1:4])
program = os.read(seccomp, 4096).decode()
os.write(information, json.dumps({"child-pid": os.getpid()}).encode() + b"\\n")
os.close(information)
released = os.read(release, 1).decode()
os.close(seccomp)
os.close(release)
print(json.dumps({
    "filter": program,
    "released": released,
    "nofile": resource.getrlimit(resource.RLIMIT_NOFILE),
    "descriptors": sorted(int(item) for item in os.listdir("/proc/self/fd")),
}))
"""

_UNHELD = """
import json, os, sys
print(json.dumps({"seccomp": os.read(int(sys.argv[1]), 4096).decode()}))
"""


def held_command(descriptors: tuple[int, ...] = ()) -> SandboxCommand:
    argv = (
        sys.executable,
        "-c",
        _STAND_IN,
        Slot.SECCOMP,
        Slot.INFORMATION,
        Slot.RELEASE,
    )
    return SandboxCommand(argv, FILTER, descriptors, LIMITS, {"PATH": "/usr/bin"})


def open_descriptors() -> set[int]:
    """This process's descriptors, without the one that listed them."""
    listed = os.listdir("/proc/self/fd")
    return {int(item) for item in listed if os.path.lexists(f"/proc/self/fd/{item}")}


def seen(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text().splitlines()[-1])


@pytest.mark.timeout(30)
def test_a_launch_sets_the_limits_of_the_first_process_before_its_release(
    tmp_path: Path,
) -> None:
    before = open_descriptors()
    out_path = tmp_path / "out"

    async def start() -> tuple[int | None, int, int]:
        out = os.open(out_path, os.O_WRONLY | os.O_CREAT, 0o600)
        try:
            process, first = await start_sandboxed(held_command(), tmp_path, out, out)
        finally:
            os.close(out)
        return first, process.pid, await process.wait()

    first, pid, status = asyncio.run(start())
    assert (first, status) == (pid, 0)
    found = seen(out_path)
    assert found["filter"] == FILTER.decode()
    assert found["released"] == "1"
    assert found["nofile"] == [512, 512]
    # Its standard streams and the directory it lists: nothing else crossed.
    assert len(found["descriptors"]) == 4
    assert open_descriptors() == before


@pytest.mark.timeout(30)
def test_a_launch_of_a_backend_that_is_not_held_reports_no_first_process(
    tmp_path: Path,
) -> None:
    before = open_descriptors()
    out_path = tmp_path / "out"
    command = SandboxCommand(
        (sys.executable, "-c", _UNHELD, Slot.SECCOMP), FILTER, (), LIMITS, {}
    )

    async def start() -> tuple[int | None, int]:
        out = os.open(out_path, os.O_WRONLY | os.O_CREAT, 0o600)
        try:
            process, first = await start_sandboxed(command, tmp_path, out, out)
        finally:
            os.close(out)
        return first, await process.wait()

    assert asyncio.run(start()) == (None, 0)
    assert seen(out_path) == {"seccomp": FILTER.decode()}
    assert open_descriptors() == before


class _StandIn:
    """A backend whose command is the stand-in, with the profile's descriptors."""

    name = "stand-in"

    def command(self, profile: SandboxProfile) -> SandboxCommand:
        return held_command(profile.descriptors)

    def expected_mounts(
        self, command: SandboxCommand, profile: SandboxProfile
    ) -> dict[str, str]:
        return {}


@pytest.mark.timeout(30)
def test_the_probes_start_their_sandbox_as_a_launch_does(tmp_path: Path) -> None:
    template = sandbox_profile(
        root=str(tmp_path / "image"),
        image="sha256:image",
        directories=AttemptDirectories.masked(),
        command=("/awere/code/host",),
        environment={},
        descriptors=(0,),
        memory_mib=None,
    )
    root = cast(Any, SimpleNamespace(path=tmp_path / "root", digest="sha256:root"))
    before = open_descriptors()
    running = probes._start(  # noqa: SLF001 - the probes' own start
        cast(Any, _StandIn()), template, root, tmp_path / "base", {"mode": "x"}
    )
    try:
        assert running.process.wait(timeout=20) == 0
        assert running.first == running.process.pid
        found = seen(running.out)
        assert found["filter"] == FILTER.decode()
        assert found["released"] == "1"
        assert found["nofile"] == [512, 512]
        # The standard streams, the directory it lists and the host's connection.
        assert len(found["descriptors"]) == 5
        assert open_descriptors() == before | {running.framework_end.fileno()}
    finally:
        running.framework_end.close()


@pytest.mark.timeout(30)
def test_a_launch_whose_backend_reports_no_first_process_in_time_is_killed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(launch_process, "SANDBOX_START_SECONDS", 0.5)
    before = open_descriptors()
    silent = SandboxCommand(
        (
            sys.executable,
            "-c",
            "import os,time; os.write(2,b'backend failed'); time.sleep(60)",
            Slot.INFORMATION,
        )
        + (Slot.SECCOMP, Slot.RELEASE),
        FILTER,
        (),
        LIMITS,
        {},
    )

    async def start() -> None:
        out = os.open(tmp_path / "stderr.log", os.O_WRONLY | os.O_CREAT, 0o600)
        try:
            await start_sandboxed(silent, tmp_path, out, out)
        finally:
            os.close(out)

    with pytest.raises(LaunchFailure) as failure:
        asyncio.run(start())
    assert failure.value.refusal.code == "sandbox_not_started"
    assert failure.value.stderr == "backend failed"
    assert "TimeoutError" in failure.value.refusal.why
    assert open_descriptors() == before
