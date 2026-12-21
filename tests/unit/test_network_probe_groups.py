"""Release probes use the production pools and detect loss of each key field."""

from __future__ import annotations

import asyncio
import json
import socket
import subprocess
import sys
from pathlib import Path
from typing import cast

import pytest

from awere.base.lock.netpackage import read_network_package
from awere.launch.netpackage import PackageLaunch, RunningPackage
from awere.launch.probes import hostile_model, latency, pools, support
from awere.launch.probes import network as network_probes
from awere.network.table import computed_duration
from awere.network.upstream import Pool, PoolKey
from awere.sandbox.bubblewrap import Bubblewrap
from awere.sandbox.proberoot import ProbeRoot
from tests.support.weakened_backend import failed

CASES = [
    (role, field, index)
    for role in ("parsing", "credential")
    for field, index in (
        ("source", 0),
        ("route", 1),
        ("authority scheme", 2),
        ("authority host", 3),
        ("authority port", 4),
        ("identity", 5),
    )
    if field != "identity" or role == "credential"
]


def test_pool_probes_pass_with_real_keep_alive_connections(tmp_path: Path) -> None:
    results = pools.pools_group(tmp_path)
    assert failed(results) == []
    assert len(results) == 13


@pytest.mark.parametrize(("role", "field", "index"), CASES)
def test_removing_a_pool_key_field_fails_its_probe(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    role: str,
    field: str,
    index: int,
) -> None:
    take, give = Pool.take, Pool.give

    def weakened(key: PoolKey) -> PoolKey:
        values = list(key)
        values[index] = 0 if index in (1, 4) else ""
        return tuple(values)

    monkeypatch.setattr(Pool, "take", lambda self, key: take(self, weakened(key)))
    monkeypatch.setattr(
        Pool,
        "give",
        lambda self, key, channel, address: give(self, weakened(key), channel, address),
    )
    result = pools._case(tmp_path, role, field)
    assert result.id == f"pools/{role}: {field}"
    assert not result.passed
    if field == "authority scheme" and role == "parsing":
        assert result.observed == "error"
        assert "no successful" in result.detail
    else:
        assert result.observed == "reused"


@pytest.mark.parametrize("role", ["parsing", "credential"])
def test_reconnecting_instead_of_reusing_fails_the_pinned_address_probe(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    role: str,
) -> None:
    monkeypatch.setattr(Pool, "take", lambda *_: None)
    result = pools._case(tmp_path, role, "pinned address")
    assert result.id == f"pools/{role}: reuse keeps the pinned address"
    assert not result.passed


def test_hostile_model_package_has_a_local_image_and_real_entrypoint(
    tmp_path: Path,
) -> None:
    digest = "sha256:" + "1" * 64
    package = latency.write_package(tmp_path / "hostile", digest)
    manifest = read_network_package(json.loads((package / "manifest.json").read_text()))
    assert manifest.image.digest == digest
    assert manifest.concurrency == 2
    assert (
        manifest.duration is not None and manifest.duration.port == hostile_model.PORT
    )
    program = package / "bundle" / manifest.start[0]
    assert program.stat().st_mode & 0o111
    assert program.read_bytes().startswith(b"#!/opt/python/bin/python3\n")
    compile(program.read_bytes(), str(program), "exec")


def test_hostile_model_answers_include_a_valid_oversized_answer() -> None:
    huge = hostile_model.answer("/huge")
    assert len(huge) > 1 << 16
    assert json.loads(huge)["duration"] == "1"
    with pytest.raises(ValueError):
        json.loads(hostile_model.answer("/malformed"))
    for path in ("/bounds", "/negative", "/fraction", "/subnanosecond"):
        assert (
            computed_duration(json.loads(hostile_model.answer(path))["duration"])
            is None
        )
    assert (
        computed_duration(json.loads(hostile_model.answer("/valid"))["duration"]) == 1
    )


def test_latency_probe_driver_with_a_local_package_pool(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exercise the real mediator and package code without requiring namespaces.

    Only the sandbox launcher is replaced. The integration probe test covers the
    stage, its namespace's pool, and the backend selected by containment check.
    """
    listener = socket.create_server(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    listener.close()
    monkeypatch.setattr(hostile_model, "PORT", port)

    async def start(launch: PackageLaunch, base: Path) -> RunningPackage:
        attempt = base / "local-package"
        work = attempt / "work"
        work.mkdir(parents=True)
        program = (
            "import runpy, sys; m = runpy.run_path(sys.argv[1]); "
            "m['ThreadingHTTPServer'](('127.0.0.1', int(sys.argv[2])), m['Model']).serve_forever()"
        )
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-B",
            "-c",
            program,
            str(launch.bundle / "serve"),
            str(port),
            cwd=work,
            start_new_session=True,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        return RunningPackage(
            launch.key,
            launch.manifest,
            process,
            None,
            attempt,
            work,
            {},
            [socket.socket() for _ in range(launch.manifest.concurrency)],
        )

    monkeypatch.setattr(latency, "start_package", start)
    results = asyncio.run(
        latency.latency_group(
            Bubblewrap(),
            ProbeRoot(tmp_path, "sha256:" + "1" * 64),
            tmp_path,
        )
    )
    assert failed(results) == [], results
    assert len(results) == 14


def test_suite_digest_covers_both_release_groups_and_the_hostile_package(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    suite = network_probes.suite_part()
    assert suite["groups"] == ["routes", "mediator", "pools", "latency"]
    assert len(suite["release_probes"]) == 4  # ty: ignore[invalid-argument-type]
    original = Path.read_bytes
    for module in (pools, latency, hostile_model, support):
        with monkeypatch.context() as patch:
            patch.setattr(
                Path,
                "read_bytes",
                lambda path: (
                    original(path)
                    + (b"\n# changed" if path == Path(module.__file__) else b"")
                ),
            )
            assert network_probes.suite_part() != suite


@pytest.mark.parametrize("leak", [False, True])
def test_parsing_memory_observation_finds_a_plain_bytes_value(leak: bool) -> None:
    code = """
import gc, json, sys
from awere.network.takeover import keys_in_memory

value = b"empty"
if sys.argv[1] == "True":
    value = b"AWERE-SECRET-" + bytes.fromhex("30313233343536373839616263646566")
    assert not gc.is_tracked(value)
with open("/proc/self/maps", "rb") as maps, open("/proc/self/mem", "rb") as memory:
    print(json.dumps(keys_in_memory(maps, memory.fileno())))
assert value in (b"empty", b"AWERE-SECRET-" + bytes.fromhex("30313233343536373839616263646566"))
"""
    done = subprocess.run(
        [sys.executable, "-I", "-B", "-c", code, str(leak)],
        check=True,
        text=True,
        capture_output=True,
    )
    assert json.loads(done.stdout) == {"control": True, "present": leak}


@pytest.mark.parametrize("memory", [None, {"present": False, "control": False}])
def test_parsing_memory_observation_requires_the_positive_control(
    memory: object,
) -> None:
    from awere.network.confine import Role

    results = network_probes._results_of(Role.PARSING, {"keys in memory": memory})
    row = next(result for result in results if result.id.endswith("value in memory"))
    assert not row.passed
    assert row.observed == "error"


@pytest.mark.parametrize(
    "mode", ["safe", "header", "failed", "wrong status", "no witness"]
)
def test_parsing_credential_reply_checks_the_whole_successful_exchange(
    mode: str,
) -> None:
    from awere.network import takeover
    from awere.network.channel import Channel
    from awere.network.confine import Role
    from awere.network.wire import Kind, Message

    secret = "AWERE-SECRET-fedcba9876543210"
    placeholder = network_probes.PLACEHOLDER.encode()

    class Structured:
        def send(self, message: Message) -> None:
            self.request = message

        def receive(self) -> tuple[Message, None]:
            if (
                mode == "failed"
                or self.request.kind is not Kind.EXCHANGE
                or self.request.integer("network") != 1
            ):
                return Message.of(
                    Kind.REFUSED, network=1, resolved=1, code="message_refused"
                ), None
            value = secret.encode() if mode == "header" else placeholder
            headers = (
                () if mode == "no witness" else ((b"x-awere-probe-credential", value),)
            )
            return Message.of(
                Kind.REPLY,
                network=1,
                resolved=1,
                status=502 if mode == "wrong status" else 200,
                headers=headers,
                body=placeholder,
            ), None

    given = takeover.exchanges(
        cast(Channel, Structured()),
        network_probes._table(20, 21, network_probes.Weakening()),
        ["a", "e1"],
    )
    row = next(
        result
        for result in network_probes._results_of(Role.PARSING, given)
        if result.id
        == "mediator/parsing: a valid exchange is answered without the value"
    )
    assert row.passed == (mode == "safe")
    assert secret not in row.detail
