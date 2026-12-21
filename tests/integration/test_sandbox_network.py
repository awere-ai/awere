"""The stage's listener hand-over at L2 (Architecture §7, Sandbox backends and stage) on bubblewrap, and a request from
inside a sandbox through the mediator to a loopback destination. The request uses
raw bytes on a base route. The unit tier checks Apptainer's listener command. Its run
is on an Apptainer host (`tools/apptainer_verify.sh`)."""

from __future__ import annotations

import asyncio
import json
import socket
import threading
from collections.abc import Iterator
from pathlib import Path

import pytest

from awere.image.store import Store
from awere.launch.local import LocalProcessLauncher
from awere.network.confine import MINIMUM_ABI, landlock_abi
from awere.network.mediator import Mediator
from awere.network.table import PROXY_PORT, Route, RouteTable
from tests.integration.test_sandbox_l2 import (
    bootstrap,
    bundle,
    launch_spec,
    wait_for,
)
from tests.integration.test_sandbox_l2 import (
    image as image,  # noqa: PLC0414 - the module's fixture, used here
)
from tests.integration.test_sandbox_l2 import (
    image_store as image_store,  # noqa: PLC0414
)
from tests.support.run_runs import run
from tests.support.sandbox_image import needs_bubblewrap

pytestmark = [pytest.mark.integration, needs_bubblewrap]
BASE = 18100

HOST = """#!/usr/bin/python3
import json, os, socket
seen = {"environment": {k: v for k, v in os.environ.items() if "proxy" in k.lower()}}
seen["descriptors"] = sorted(os.listdir("/proc/self/fd"))
seen["connection"] = json.load(open("/awere/run/bootstrap.json"))["connection"]["fd"]
other = socket.socket()
try:
    other.bind(("127.0.0.1", 18100))
    seen["rebind"] = "bound"
except OSError as error:
    seen["rebind"] = error.strerror
outside = socket.socket()
seen["direct"] = os.strerror(outside.connect_ex(("1.1.1.1", 80)))
try:
    with socket.create_connection(("127.0.0.1", 18100), timeout=20) as client:
        client.sendall(b"GET /from-inside HTTP/1.1\\r\\nHost: x\\r\\nConnection: close\\r\\n\\r\\n")
        answer = b""
        while chunk := client.recv(65536):
            answer += chunk
    seen["answer"] = answer.decode()
except OSError as error:
    seen["answer"] = repr(error)
with open("/awere/work/seen.json", "w") as out:
    json.dump(seen, out)
open("/awere/work/ready", "w").close()
import time
time.sleep(100)
"""


@pytest.fixture
def destination() -> Iterator[int]:
    server = socket.create_server(("127.0.0.1", 0))

    def serve() -> None:
        while True:
            try:
                client, _ = server.accept()
            except OSError:
                return
            data = b""
            while b"\r\n\r\n" not in data and (chunk := client.recv(65536)):
                data += chunk
            body = b"echo:" + data.split(b" ")[1]
            client.sendall(
                b"HTTP/1.1 200 OK\r\ncontent-length: %d\r\n\r\n%s" % (len(body), body)
            )
            client.close()

    threading.Thread(target=serve, daemon=True).start()
    yield server.getsockname()[1]
    server.close()


def test_the_stage_hands_over_the_listeners_and_a_request_reaches_the_destination(
    tmp_path: Path, image: tuple[Store, str], destination: int
) -> None:
    if landlock_abi() < MINIMUM_ABI:
        pytest.skip(f"the mediator needs Landlock ABI {MINIMUM_ABI}")
    table = RouteTable(
        (
            Route(
                0,
                "plain.test",
                "http",
                "plain.test",
                80,
                base=BASE,
                address=("127.0.0.1", destination),
            ),
        ),
        {"a": (0,)},
    )
    mediator = Mediator(table)
    mediator.start()

    async def main() -> dict[str, object]:
        launcher = LocalProcessLauncher(tmp_path / "attempts")
        spec = launch_spec(
            bundle(tmp_path, HOST), image, tmp_path, listeners=table.listeners("a")
        )
        handle = await launcher.start(spec, bootstrap())
        try:
            assert sorted(handle.listeners) == [PROXY_PORT, BASE]
            assert all(
                sock.getsockname() == ("127.0.0.1", port)
                for port, sock in handle.listeners.items()
            )
            mediator.begin("a", "e1")
            mediator.listen("a", handle.listeners)
            await wait_for(handle.scratch / "ready", handle)
            settled = mediator.end("e1", "advanced")
            assert [item.outcome for item in settled] == ["ok"]
            return json.loads((handle.scratch / "seen.json").read_text())
        finally:
            await handle.terminate()
            await handle.collect()

    try:
        seen = run(main())
    finally:
        mediator.shutdown()
    assert seen["answer"].startswith("HTTP/1.1 200 OK\r\n")
    assert seen["answer"].endswith("\r\n\r\necho:/from-inside")
    assert seen["rebind"] == "Address already in use"
    assert seen["direct"] == "Network is unreachable"
    assert seen["environment"] == {
        "HTTPS_PROXY": "http://127.0.0.1:18080",
        "HTTP_PROXY": "http://127.0.0.1:18080",
        "NO_PROXY": "127.0.0.1,localhost",
        "http_proxy": "http://127.0.0.1:18080",
        "https_proxy": "http://127.0.0.1:18080",
        "no_proxy": "127.0.0.1,localhost",
    }
    descriptors = set(seen["descriptors"])  # type: ignore[arg-type]
    crossed = {"0", "1", "2", str(seen["connection"])}
    assert len(descriptors - crossed) <= 1  # `listdir` itself; no hand-over socket


def test_a_launch_in_debug_binds_ephemeral_listeners_and_points_the_proxy_there(
    tmp_path: Path,
) -> None:
    from awere.launch.interface import LaunchSpec

    code = tmp_path / "code"
    code.mkdir()
    host = code / "host"
    host.write_text('#!/bin/sh\nenv > "$PWD/environment"\ntouch ready\nsleep 100\n')
    host.chmod(0o755)

    async def main() -> tuple[str, dict[int, int]]:
        launcher = LocalProcessLauncher(tmp_path / "attempts")
        handle = await launcher.start(
            LaunchSpec(
                launcher="local",
                package_digest="sha256:" + "0" * 64,
                bundle_path=code,
                host=("host",),
                listeners=(PROXY_PORT, BASE),
            ),
            bootstrap(),
        )
        try:
            await wait_for(handle.scratch / "ready", handle)
            ports = {
                port: sock.getsockname()[1] for port, sock in handle.listeners.items()
            }
            return (handle.scratch / "environment").read_text(), ports
        finally:
            await handle.terminate()
            await handle.collect()
            for sock in handle.listeners.values():
                sock.close()

    environment, ports = asyncio.run(main())
    assert set(ports) == {PROXY_PORT, BASE} and PROXY_PORT not in ports.values()
    assert f"HTTP_PROXY=http://127.0.0.1:{ports[PROXY_PORT]}" in environment
