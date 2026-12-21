"""Release probes of hostile latency packages through a real confined mediator (S9
9.16.1)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import socket
import tempfile
import threading
import time
from collections.abc import Mapping
from pathlib import Path

from awere.base.canonical import parse_json_bytes
from awere.base.lock.netpackage import read_network_package
from awere.launch.netpackage import PackageLaunch, start_package
from awere.launch.probes import hostile_model
from awere.launch.probes.support import Echo as _Echo
from awere.network.confine import Role
from awere.network.http import Incomplete, Response, parse_response, request_bytes
from awere.network.mediator import Mediator
from awere.network.table import MODEL_SECONDS, PROXY_PORT, Computed, Route, RouteTable
from awere.network.wire import Message
from awere.sandbox.backend import Backend
from awere.sandbox.proberoot import INTERPRETER, ProbeRoot
from awere.sandbox.probes import ProbeResult

SOURCE_BUDGET = 16 << 10


def write_package(out: Path, image: str) -> Path:
    """Build the test package against a locally made Python image, as site_image does."""
    bundle = out / "bundle"
    bundle.mkdir(parents=True)
    program = bundle / "serve"
    program.write_bytes(
        f"#!{INTERPRETER}\n".encode() + Path(hostile_model.__file__).read_bytes()
    )
    program.chmod(0o755)
    manifest = {
        "format": "awere.network-package",
        "version": 1,
        "package": "awere-probes/hostile-model",
        "image": {"digest": image},
        "names": [],
        "ports": [{"port": hostile_model.PORT, "protocol": "http"}],
        "start": ["serve"],
        "readiness": {"port": hostile_model.PORT, "path": "/healthz", "timeout": "10"},
        "duration": {"port": hostile_model.PORT, "path": "/duration", "parameters": {}},
        "concurrency": 2,
    }
    (out / "manifest.json").write_text(json.dumps(manifest) + "\n", encoding="utf-8")
    return out


def _request(port: int, host: str, path: str, body: bytes = b"") -> Response:
    deadline = time.monotonic() + MODEL_SECONDS + 5
    with socket.create_connection(("127.0.0.1", port), timeout=5) as client:
        client.sendall(
            request_bytes(
                "GET",
                f"http://{host}{path}",
                (("host", host), ("awere-mark", "1"), ("connection", "close")),
                body,
            )
        )
        data = bytearray()
        while True:
            client.settimeout(max(0.001, deadline - time.monotonic()))
            piece = client.recv(1 << 16)
            data += piece
            parsed = parse_response(data, 1 << 20, closed=not piece)
            if not isinstance(parsed, Incomplete):
                return parsed[0]
            if not piece:
                raise ValueError("incomplete probe response")


def _checks(
    mediator: Mediator, ports: Mapping[str, int], work: Path, records: list[Message]
) -> list[ProbeResult]:
    results: list[ProbeResult] = []

    def check(
        path: str,
        *,
        package: bool = False,
        body: bytes = b"",
        code: str = "latency_model_failed",
    ) -> None:
        before = len(records)
        response = _request(
            ports["b"], "package.test" if package else "model.test", path, body
        )
        released = [r for r in records[before:] if r.text("phase") == "release"]
        observed = response.values("x-awere-network")
        ok = response.status == 502 and observed == [code]
        ok = ok and len(released) == 1 and released[0].text("code") == code
        ok = ok and released[0].text("duration") == ""
        label = "package" if package else "model"
        results.append(
            ProbeResult(
                f"latency/{label}: {path.removeprefix('/')}",
                code,
                code if ok else "other",
                f"HTTP {response.status}; {observed!r}",
            )
        )

    # Check both callers of computed_duration: model JSON and package headers have
    # different failure codes, and neither may publish a duration on failure.
    for path in (
        "/huge",
        "/malformed",
        "/bounds",
        "/negative",
        "/fraction",
        "/subnanosecond",
    ):
        check(path)
    for path in ("/bounds", "/negative", "/fraction", "/subnanosecond"):
        check(path, package=True, code="duration_invalid")
    # The request fits the source budget; its base64 model payload plus that
    # request does not. Without payload charging this returns a valid duration.
    check("/budget", body=b"x" * 5000)

    answers: list[Response | Exception] = []
    durations: list[float] = []

    def slow() -> None:
        started = time.monotonic()
        try:
            answers.append(_request(ports["a"], "model.test", "/slow"))
        except Exception as error:
            answers.append(error)
        finally:
            durations.append(time.monotonic() - started)

    # More requests of a than sockets in the package pool: without the per-source
    # share they occupy every socket and prevent b's valid model call from running.
    before_slow = len(records)
    threads = [threading.Thread(target=slow, daemon=True) for _ in range(4)]
    for thread in threads:
        thread.start()
    until = time.monotonic() + 5
    while not (work / "slow-started").exists() and time.monotonic() < until:
        time.sleep(0.01)
    started = time.monotonic()
    control = _request(ports["b"], "model.test", "/valid")
    elapsed = time.monotonic() - started
    independent = control.status == 200 and elapsed < MODEL_SECONDS and not answers
    releases = [
        r
        for r in records[before_slow:]
        if r.text("phase") == "release" and r.text("source") == "b"
    ]
    independent = (
        independent and len(releases) == 1 and releases[0].text("duration") == "1"
    )
    results.append(
        ProbeResult(
            "latency/another source keeps its model share",
            "answered",
            "answered" if independent else "stalled",
            f"{elapsed:.3f}s",
        )
    )
    # All calls have the same whole-call deadline, including those waiting for a's
    # share. Serial deadlines would make the last call take four model deadlines.
    until = started + MODEL_SECONDS + 5
    for thread in threads:
        thread.join(max(0, until - time.monotonic()))
    bounded = len(answers) == 4 and len(durations) == 4
    bounded = bounded and max(durations, default=0) < MODEL_SECONDS + 5
    bounded = bounded and all(
        isinstance(answer, Response)
        and answer.status == 502
        and answer.values("x-awere-network") == ["latency_model_failed"]
        for answer in answers
    )
    releases = [
        r
        for r in records[before_slow:]
        if r.text("phase") == "release" and r.text("source") == "a"
    ]
    bounded = (
        bounded
        and len(releases) == 4
        and all(
            r.text("code") == "latency_model_failed" and r.text("duration") == ""
            for r in releases
        )
    )
    results.append(
        ProbeResult(
            "latency/slow calls share one model deadline",
            "latency_model_failed",
            "latency_model_failed" if bounded else "other",
            repr(durations),
        )
    )
    # Freed budget and model slots must be usable after every refusal.
    controls = [
        _request(ports["b"], host, "/valid") for host in ("model.test", "package.test")
    ]
    results.append(
        ProbeResult(
            "latency/budget and model slots are released",
            "answered",
            "answered" if all(r.status == 200 for r in controls) else "failed",
        )
    )
    return results


async def latency_group(
    backend: Backend, root: ProbeRoot, work: Path
) -> list[ProbeResult]:
    """A hostile package in its own sandbox, shared by two sources of a mediator."""
    with tempfile.TemporaryDirectory(prefix="latency-", dir=work) as directory:
        base = Path(directory)
        package = write_package(base / "hostile", root.digest)
        manifest = read_network_package(
            parse_json_bytes((package / "manifest.json").read_bytes())
        )
        destination = _Echo()
        table = RouteTable(
            (
                Route(0, "model.test", "http", "model.test", 80,
                      address=("127.0.0.1", destination.port),
                      computed=Computed("model", "hostile", hostile_model.PORT, "/duration",
                                        json.dumps({"sleep": MODEL_SECONDS * 2}))),
                Route(1, "package.test", "http", "package.test", 80,
                      target="package", package="hostile", package_port=hostile_model.PORT,
                      computed=Computed("package")),
            ),
            {"a": (0, 1), "b": (0, 1)}, packages={"hostile": (hostile_model.PORT,)},
        )  # fmt: skip
        records: list[Message] = []

        def record(_: Role, message: Message) -> None:
            records.append(message)

        mediator = Mediator(table, budget=SOURCE_BUDGET, scratch=str(base / "mediator"))
        mediator.sink = record
        running = None
        listeners: list[socket.socket] = []
        try:
            await asyncio.to_thread(mediator.start)
            running = await start_package(
                PackageLaunch(
                    "hostile",
                    manifest,
                    package / "bundle",
                    backend,
                    str(root.path),
                    root.digest,
                ),
                base,
            )
            await asyncio.to_thread(mediator.pool, "hostile", running.pool)
            running.pool = []
            state = await asyncio.to_thread(
                mediator.package,
                "hostile",
                "wait",
                port=hostile_model.PORT,
                path="/healthz",
                seconds=10,
            )
            if state != "ready":
                return [ProbeResult("latency/ran", "ready", state, running.tail())]
            ports: dict[str, int] = {}
            for source in ("a", "b"):
                listener = socket.create_server(("127.0.0.1", 0))
                listeners.append(listener)
                ports[source] = listener.getsockname()[1]
                await asyncio.to_thread(mediator.begin, source, source + ":1")
                await asyncio.to_thread(mediator.listen, source, {PROXY_PORT: listener})
            return await asyncio.to_thread(
                _checks, mediator, ports, running.work, records
            )
        except Exception as error:
            return [
                ProbeResult(
                    "latency/ran", "ran", "error", f"{type(error).__name__}: {error}"
                )
            ]
        finally:
            for listener in listeners:
                listener.close()
            with contextlib.suppress(Exception):
                await asyncio.to_thread(mediator.shutdown)
            if running is not None:
                await running.terminate()
                await running.wipe()
            destination.close()
