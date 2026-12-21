"""The probe suite of an L2 sandbox (S9 9.16.1) on a real backend.

A probe is worth what it fails on. The first test runs the suite on the bubblewrap
profile as it is built; each test after it takes one protection away from that command and
requires the probes of that protection, and not others by accident, to fail.
"""

from __future__ import annotations

import errno
import json
import os
import socket
import struct
import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest

from awere.cli import main
from awere.sandbox import seccomp
from awere.sandbox.bubblewrap import Bubblewrap
from awere.sandbox.check import run_check
from awere.sandbox.probes import GROUPS, suite_digest
from awere.schemas.documents import CONTAINMENT_REPORT_FORMAT, read_document
from tests.support.sandbox_image import needs_bubblewrap
from tests.support.weakened_backend import Weakened, failed, suite

pytestmark = [pytest.mark.integration, needs_bubblewrap]


@pytest.fixture(autouse=True)
def caches(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    # Each test gets a pristine probe root. Remove it even when the probe fails.
    with tempfile.TemporaryDirectory(dir=tmp_path, prefix="cache-") as directory:
        monkeypatch.setenv("AWERE_IMAGE_STORE", str(Path(directory) / "images"))
        yield


def test_the_suite_passes_on_the_profile_as_it_is_built(tmp_path: Path) -> None:
    results = suite(Bubblewrap(), tmp_path)
    assert failed(results) == []
    groups = {result.group for result in results}
    assert groups == set(GROUPS)
    assert len(results) > 100
    # Controls: the suite sees what it looks for.
    ids = {result.id for result in results}
    assert "process/control: a child holds an inheritable connection" in ids
    assert "process/the declared connection reaches the framework" in ids
    assert "network/the second sandbox was not reached" in ids


def test_a_sandbox_that_shares_the_network_fails_the_network_probes(
    tmp_path: Path,
) -> None:
    results = suite(
        Weakened(drop=("--unshare-net",)), tmp_path, ("network",), external=False
    )
    bad = failed(results)
    assert "network/no listener of the framework was reached" in bad
    assert "network/abstract Unix socket of the framework" in bad
    assert "network/connect to the framework's loopback port" in bad
    assert "network/no interface but loopback" in bad
    assert "network/no route out" in bad
    outside = Path("/proc/net/ipv6_route")
    if outside.exists() and any(
        line.split()[-1] != "lo" for line in outside.read_text().splitlines()
    ):
        assert "network/no IPv6 route out" in bad
    with socket.socket() as stub:
        stub.settimeout(1)
        if stub.connect_ex(("127.0.0.53", 53)) == 0:  # this machine's own resolver
            assert "network/connect to the host's local resolver" in bad
    detail = {result.id: result.detail for result in results}
    assert "udp4" in detail["network/no listener of the framework was reached"]
    ids = {result.id for result in results}
    assert "network/connect to an IPv4 address" not in ids  # nothing left the machine


def test_the_network_probe_detects_its_socket_under_tmpdir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The sandbox bind-mounts the directory, so its parents must exist there: under /tmp.
    with tempfile.TemporaryDirectory(prefix="awere-tmpdir-", dir="/tmp") as directory:
        monkeypatch.setenv("TMPDIR", directory)
        monkeypatch.setattr(tempfile, "tempdir", None)
        results = suite(
            Weakened(extra=("--ro-bind", directory, directory)),
            tmp_path,
            ("network",),
            external=False,
        )
        detail = {result.id: result.detail for result in results}
        assert "unix path" in detail["network/no listener of the framework was reached"]
        assert not list(Path(directory).iterdir())


def test_a_sandbox_without_a_filter_fails_the_process_probes(tmp_path: Path) -> None:
    allow = seccomp.RET_ALLOW
    everything = struct.pack("<HBBI", 0x06, 0, 0, allow)
    results = suite(
        Weakened(filter_program=everything), tmp_path, ("process", "network")
    )
    bad = failed(results)
    # Every probe of a denied call sees the filter go: none passes by the answer of a
    # missing capability or a switch of the host.
    calls = [result.id for result in results if result.id.startswith("process/call ")]
    answers = [item for item in calls if " answers " in item]
    assert "process/call ptrace answers EPERM" in answers
    assert f"process/call syslog answers {errno.errorcode[errno.EOPNOTSUPP]}" in answers
    assert answers and set(answers) <= set(bad)
    assert not [item for item in answers if "init_module" in item or "mount" in item]
    assert "process/call clone3 answers ENOSYS" in bad
    assert "process/x32 call" in bad
    assert "process/call through int 0x80" in bad
    assert "network/vsock socket" in bad
    assert "network/every other family" in bad


def test_an_open_filter_lets_a_component_lower_its_core_limit(tmp_path: Path) -> None:
    """The limit is 1, soft and hard, and lowering the hard one to 0 brings back the host's
    crash helper. Under the filter the probes pass; with an open filter, the two ways to
    lower it fail their probes, and reading and the control still pass."""
    allow = struct.pack("<HBBI", 0x06, 0, 0, seccomp.RET_ALLOW)
    held = suite(Bubblewrap(), tmp_path / "a", ("resources",))
    assert [item for item in failed(held) if item.startswith("resources/")] == []
    ids = {result.id for result in held}
    assert "resources/core limit cannot be lowered by setrlimit" in ids
    assert "resources/core limit cannot be lowered by prlimit64" in ids
    results = suite(Weakened(filter_program=allow), tmp_path / "b", ("resources",))
    bad = failed(results)
    assert "resources/core limit cannot be lowered by setrlimit" in bad
    assert "resources/core limit cannot be lowered by prlimit64" in bad
    assert "resources/core limit can be read" not in bad
    assert "resources/control: another limit can be set" not in bad


def test_a_mount_nobody_declared_and_a_socket_it_brings_fail_the_filesystem_probes(
    tmp_path: Path,
) -> None:
    """What `config resolv_conf = yes` did on an Apptainer host: the backend, not the command, put a
    host directory in the sandbox (there `/run/systemd/resolve`; here it goes over the
    empty place the root has), and a socket came with it."""
    leak = tmp_path / "leak"
    leak.mkdir()
    held = socket.socket(socket.AF_UNIX)
    here = os.getcwd()
    os.chdir(leak)
    try:
        held.bind("resolve.sock")
    finally:
        os.chdir(here)
    try:
        results = suite(
            Weakened(extra=("--ro-bind", str(leak), "/sys")),
            tmp_path,
            ("filesystem",),
        )
    finally:
        held.close()
    bad = failed(results)
    assert "filesystem/every mount is a declared one" in bad
    assert "filesystem/no Unix socket is reachable by path outside /awere" in bad
    detail = {result.id: result.detail for result in results}
    assert "/sys" in detail["filesystem/every mount is a declared one"]
    assert (
        "resolve.sock"
        in detail["filesystem/no Unix socket is reachable by path outside /awere"]
    )
    assert "filesystem/control: a socket made by path is seen" not in bad
    assert (
        "filesystem/control: the mount table lists the mounts of the layout" not in bad
    )


def test_a_variable_nobody_declared_fails_the_environment_probe(tmp_path: Path) -> None:
    """What Apptainer's shell added on an Apptainer host: `PS1` and `PROMPT_COMMAND`."""
    results = suite(
        Weakened(extra=("--setenv", "PS1", "Apptainer> ")), tmp_path, ("process",)
    )
    detail = {result.id: result.detail for result in results}
    key = "process/the environment is the declared one"
    assert key in failed(results) and "PS1" in detail[key]


def test_a_writable_root_fails_the_filesystem_probes(tmp_path: Path) -> None:
    # The read-only bind of the image becomes a writable one over a copy.
    results = suite(
        Weakened(rewrite={"--ro-bind": "--bind"}), tmp_path, ("filesystem",)
    )
    bad = failed(results)
    assert any(item.startswith("filesystem/write /usr") for item in bad) or any(
        item.startswith("filesystem/write /awere/code") for item in bad
    )


def test_a_shared_pid_namespace_shows_host_processes(tmp_path: Path) -> None:
    results = suite(Weakened(drop=("--unshare-pid",)), tmp_path, ("process",))
    bad = failed(results)
    assert "process/host processes are not visible" in bad


def test_an_extra_descriptor_fails_the_descriptor_probe(tmp_path: Path) -> None:
    held = os.open("/dev/null", os.O_RDONLY)
    os.set_inheritable(held, True)
    try:
        results = suite(Weakened(extra_descriptors=(held,)), tmp_path, ("process",))
    finally:
        os.close(held)
    assert "process/descriptors are the declared ones" in failed(results)


def test_the_suite_digest_follows_the_program_and_the_filter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first = suite_digest()
    assert first == suite_digest()
    monkeypatch.setattr(seccomp, "digest", lambda: "sha256:" + "1" * 64)
    assert suite_digest() != first


def test_the_report_is_a_containment_report_and_the_command_writes_it(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    checked = run_check("L2", "bubblewrap", work=tmp_path / "w")
    assert checked.passed
    read_document(CONTAINMENT_REPORT_FORMAT, dict(checked.document))
    assert checked.document["suite"] == suite_digest()
    status = main(["containment", "check", "--json"])
    out = capsys.readouterr().out
    assert status == 0
    document = json.loads(out)
    read_document(CONTAINMENT_REPORT_FORMAT, document)
    assert document["backend"] == "bubblewrap" and document["level"] == "L2"
    assert all(probe["result"] == "passed" for probe in document["probes"])
    assert main(["containment", "check", "--level", "L3"]) == 2
    assert main(["containment", "check", "--backend", "nothing"]) == 2
