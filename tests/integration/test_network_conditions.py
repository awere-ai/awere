"""Network conditions are rendered by the requesting client's marking."""

from __future__ import annotations

import hashlib
import http.client
import json
import ssl
import time
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

import awere_sdk as sdk
import pytest
from awere_sdk._network import fetch, take

from awere.localrun.options import AttemptOptions
from awere.network.attempt import payload_of
from awere.network.confine import MINIMUM_ABI, landlock_abi
from awere.network.mediator import Mediator
from awere.network.replay import Occurrences, entry_of
from awere.network.table import PROXY_PORT
from awere.network.wire import Message, answer
from tests.integration.test_mediator import KEYED, PLAIN, SECRET, listeners, table
from tests.support.network_servers import Authority, Destination, echo
from tests.support.sandbox_image import needs_network_backend

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        landlock_abi() < MINIMUM_ABI, reason=f"needs Landlock ABI {MINIMUM_ABI}"
    ),
]


@needs_network_backend
@pytest.mark.parametrize(
    "query_denial", [False, True], ids=["no-route", "query-allow-list"]
)
def test_a_sync_sdk_component_at_l2_reaches_a_route_and_meets_a_denial(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, query_denial: bool
) -> None:
    from awere.image.store import Store
    from awere.localrun.network import NetworkTesting
    from awere.localrun.run import run_local
    from awere.sandbox import planning
    from tests.integration.test_network_run import network
    from tests.support.packing import pack_sdk
    from tests.support.run_runs import run
    from tests.support.sandbox_image import install_host_image, sandbox_backend
    from tests.support.sdk_examples import local_resolver

    store = Store(tmp_path / "images")
    digest = install_host_image(store, tmp_path / "image")
    monkeypatch.setenv("AWERE_IMAGE_STORE", str(store.root))
    monkeypatch.setattr(planning, "BACKENDS", (sandbox_backend,))
    source = tmp_path / "source"
    source.mkdir()
    (source / "caller.py").write_text(
        """import json
import awere_sdk as sdk

@sdk.schema(id="example.config", version="1.0")
class Config(sdk.Struct):
    name: str = "agent"

class Caller(sdk.Component[Config, None]):
    image = sdk.Image("IMAGE_DIGEST")
    network = (sdk.Need("plain.test"), sdk.Need("*", optional=True))
    tick = sdk.Timer()

    def initialize(self, ctx: sdk.Context, config: Config) -> None:
        ctx.set_timer(self.tick, after=1)

    @tick.handler
    def on_tick(self, ctx: sdk.Context, event: sdk.TimerEvent) -> None:
        got = ctx.fetch("GET", "http://plain.test/ok?beta=true")
        assert isinstance(got, sdk.Fetched) and got.status == 200
        assert json.loads(got.body)["path"] == "/ok?beta=true"
        try:
            ctx.fetch("HEAD", "DENIED_URL")
        except sdk.NetworkError as error:
            assert error.outcome == "denied" and error.resolved is True
            raise
""".replace("IMAGE_DIGEST", digest).replace(
            "DENIED_URL",
            "http://plain.test/denied?unlisted=1"
            if query_denial
            else "http://absent.test/denied",
        )
    )
    pack_sdk(source, tmp_path / "packages" / "caller")
    document = {
        "format": "awere.run-spec",
        "version": 1,
        "components": {"caller": {"path": "packages/caller"}},
        "instances": {
            "a": {
                "component": "caller",
                "config": {},
                "launch": {"launcher": "local"},
                "network": ["plain.test"],
            }
        },
        "network": {
            "routes": {
                "plain.test": {
                    "target": "real",
                    "scheme": "http",
                    "duration_source": {"kind": "declared", "duration": "1/2"},
                    "timeout": "30",
                    "limits": {"requests": "none", "bytes": "none"},
                    "side_effects": False,
                    "query": ["beta"],
                }
            }
        },
        "options": {"isolation": "L2", "end": {"logical_end": "3"}},
    }
    ca = tmp_path / "ca"
    ca.mkdir()
    destination = Destination()
    root = tmp_path / "run"
    try:
        result = run(
            run_local(
                document,
                local_resolver(tmp_path),
                root,
                seed=1,
                options=AttemptOptions(
                    network_testing=NetworkTesting(
                        {"plain.test": ("127.0.0.1", destination.port)},
                        Authority(ca).pem,
                    )
                ),
            )
        )
    finally:
        destination.close()
    assert result.state == "stopped", (result.failures, result.hold)
    assert result.hold is not None and result.hold.kind == "failure"
    settled = [r for r in network(root) if r["phase"] == "settled"]
    assert [r["outcome"] for r in settled] == ["ok", "denied"]
    assert settled[0]["response"]["status"] == 200
    code = "query_not_allowed" if query_denial else "no_route"
    assert settled[1]["code"] == code
    if query_denial:
        assert settled[1]["detail"] == "unlisted"
    assert settled[1]["resolved"] is True
    assert all("task" not in r for r in settled)
    assert result.failures["a"].code == "network_condition"
    assert result.failures["a"].class_ == "component_error"
    assert result.failures["a"].component_diagnosis == {
        "code": code,
        "network": settled[1]["network"],
    }


@pytest.fixture
def running(tmp_path: Path) -> Iterator[tuple[Mediator, dict[int, int], list[Message]]]:
    ca = Authority(tmp_path)

    def respond(seen: dict[str, object]) -> tuple:
        if seen["path"] == "/slow":
            time.sleep(1.5)
        if seen["body"] == "malformed-response":
            return 200, [("content-length", "42")], b""
        return echo(seen)

    plain = Destination(respond)
    keyed = Destination(respond, tls=ca, names=("key.test",))
    original = table((plain.port, keyed.port))
    routes = tuple(replace(r, timeout=1) for r in original.routes)
    mediator = Mediator(replace(original, routes=routes), {"k": SECRET}, trust=ca.pem)
    records: list[Message] = []
    mediator.sink = lambda role, message: records.append(message)
    mediator.start()
    made, ports = listeners((PROXY_PORT, PLAIN, KEYED))
    mediator.listen("a", made)
    mediator.begin("a", "e1")
    try:
        yield mediator, ports, records
    finally:
        mediator.shutdown()
        plain.close()
        keyed.close()


def request(running: tuple, path: str, marked: bool) -> http.client.HTTPConnection:
    mediator, ports, _ = running
    port = KEYED if path == "base" else PLAIN if path == "timeout" else PROXY_PORT
    connection = http.client.HTTPConnection("127.0.0.1", ports[port], timeout=5)
    if path == "tunnel":
        connection.set_tunnel("key.test", 443)
        connection.connect()
        context = ssl.create_default_context(cadata=mediator.ca)
        # A ragged TLS EOF would raise: b"" proves close_notify, not just TCP EOF.
        connection.sock = context.wrap_socket(
            connection.sock, server_hostname="key.test", suppress_ragged_eofs=False
        )
        target, method = "/v1", "GET"
    elif path == "connect":
        target, method = "absent.test:443", "CONNECT"
    elif path == "absolute":
        target, method = "http://absent.test/", "GET"
    else:
        target, method = "/slow" if path == "timeout" else "/v1", "GET"
    headers = {"awere-mark": "1"} if marked else {}
    if path == "tunnel":
        headers["Host"] = "key.test"
    connection.request(method, target, headers=headers)
    return connection


@pytest.mark.parametrize("path", ["connect", "tunnel", "absolute", "base", "timeout"])
@pytest.mark.parametrize("marked", [False, True])
def test_conditions_on_every_client_path(
    running: tuple, path: str, marked: bool
) -> None:
    started = time.monotonic()
    connection = request(running, path, marked)
    _, _, records = running
    try:
        if marked:
            with pytest.raises(sdk.NetworkError) as raised:
                take(connection)
            error = raised.value
            settled = [r for r in records if r.text("phase") == "settled"][-1]
            assert isinstance(error, ConnectionError)
            assert error.code == settled.text("code")
            assert error.status == (504 if path == "timeout" else 403)
            assert error.network == settled.integer("network")
            assert error.resolved is (path != "timeout")
            assert error.resolved is bool(settled.integer("resolved"))
            assert settled.data("response_body") == b""
        else:
            assert connection.sock is not None
            assert connection.sock.recv(4096) == b""
        if path == "timeout":
            assert time.monotonic() - started >= 1
    finally:
        connection.close()


def test_fetch_marks_and_the_destination_and_records_never_hold_the_marker(
    running: tuple,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mediator, ports, records = running
    monkeypatch.setenv("HTTP_PROXY", f"http://127.0.0.1:{ports[PROXY_PORT]}")
    got = fetch("GET", "http://plain.test/ok")
    assert "awere-mark" not in dict(json.loads(got.body)["headers"])
    connection = http.client.HTTPConnection("127.0.0.1", ports[PROXY_PORT], timeout=5)
    connection.request(
        "GET", "http://plain.test/ok", headers={"Accept-Encoding": "identity"}
    )
    connection.getresponse().read()
    connection.close()
    requests = [r for r in records if r.text("phase") == "settled"]
    assert len(requests) == 2
    assert requests[0].pairs("headers") == requests[1].pairs("headers")

    def put(data: bytes) -> dict[str, object]:
        return {
            "digest": "sha256:" + hashlib.sha256(data).hexdigest(),
            "size": len(data),
            "media_type": "application/octet-stream",
        }

    payloads = [payload_of(r, mediator.table, put, t=0) for r in requests]
    first, second = cast(list[dict[str, Any]], payloads)
    assert first["request"]["digest"] == second["request"]["digest"]
    assert "awere-mark" not in json.dumps(payloads)
    recording = entry_of(first, "attempt", lambda ref: b"")
    assert recording is not None
    assert Occurrences.of([recording]).take(second["request"]["digest"]) is recording
    assert all(k != b"awere-mark" for r in records for k, _ in r.pairs("headers"))
    with pytest.raises(sdk.NetworkError) as raised:
        fetch("GET", "http://absent.test/")
    assert raised.value.code == "no_route" and raised.value.network is not None


@pytest.mark.parametrize("marked", [False, True])
def test_credentialed_failure_preserves_resolution_on_the_marked_channel(
    running: tuple, marked: bool
) -> None:
    _, ports, records = running
    connection = http.client.HTTPConnection("127.0.0.1", ports[KEYED], timeout=5)
    headers = {"authorization": "Bearer ph-k"}
    if marked:
        headers["awere-mark"] = "1"
    try:
        connection.request("POST", "/v1", b"malformed-response", headers=headers)
        if marked:
            with pytest.raises(sdk.NetworkError) as raised:
                take(connection)
            assert raised.value.resolved is False
        else:
            assert connection.sock is not None
            assert connection.sock.recv(4096) == b""
        settled = [r for r in records if r.text("phase") == "settled"]
        assert len(settled) == 1 and settled[0].integer("resolved") == 0
        assert settled[0].text("outcome") == "failed"
        if marked:
            assert raised.value.network == settled[0].integer("network")
    finally:
        connection.close()


def test_replay_renders_by_the_replaying_request(running: tuple) -> None:
    mediator, ports, records = running
    mediator.end("e1", "advanced")

    def replay(role: object, message: Message) -> Message | None:
        records.append(message)
        if message.text("phase") == "lookup":
            return answer(
                message.integer("network"), "deny", status=504, code="timeout"
            )
        return None

    mediator.sink = replay
    mediator.begin("a", "replay", lookup=True)
    for marked in (False, True):
        connection = http.client.HTTPConnection(
            "127.0.0.1", ports[PROXY_PORT], timeout=5
        )
        connection.request(
            "GET",
            "http://plain.test/same",
            headers={"awere-mark": "1"} if marked else {},
        )
        try:
            if marked:
                with pytest.raises(sdk.NetworkError) as raised:
                    take(connection)
                assert raised.value.code == "timeout" and raised.value.status == 504
                assert raised.value.network == records[-1].integer("network")
                assert raised.value.resolved is True
            else:
                assert connection.sock.recv(4096) == b""
        finally:
            connection.close()
    lookups = [r for r in records if r.text("phase") == "lookup"]
    assert lookups[0].pairs("headers") == lookups[1].pairs("headers")


def test_marking_is_per_request_on_a_persistent_connection(running: tuple) -> None:
    _, ports, _ = running
    connection = http.client.HTTPConnection("127.0.0.1", ports[PROXY_PORT], timeout=5)
    try:
        connection.request("GET", "http://plain.test/ok", headers={"awere-mark": "1"})
        assert connection.getresponse().read()
        connection.request(
            "GET",
            "http://plain.test/ws",
            headers={"Upgrade": "websocket", "Connection": "Upgrade"},
        )
        assert connection.sock.recv(4096) == b""
    finally:
        connection.close()


@pytest.mark.parametrize("streamed", [False, True])
def test_a_recording_cannot_forge_a_network_condition(
    running: tuple, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, streamed: bool
) -> None:
    from tests.unit.test_network_recovery import BODY

    mediator, ports, _ = running
    headers = ((b"X-Awere-Network", b"forged"), (b"x-kept", b"yes"))
    body = BODY
    mediator.end("e1", "advanced")

    def replay(role: object, message: Message) -> Message | None:
        if message.text("phase") == "lookup":
            return answer(
                message.integer("network"),
                "serve",
                status=200,
                headers=headers,
                body=body,
                known=True,
                segments=(0, 2) if streamed else (),
            )
        return None

    mediator.sink = replay
    mediator.begin("a", "replay", lookup=True)
    monkeypatch.setenv("HTTP_PROXY", f"http://127.0.0.1:{ports[PROXY_PORT]}")
    got = fetch("GET", "http://plain.test/recorded")
    assert got.status == 200 and got.body == BODY
    assert all(k.lower() != "x-awere-network" for k, _ in got.headers)
    assert dict(got.headers)["x-kept"] == "yes"
    if streamed:
        assert dict(got.headers)["transfer-encoding"] == "chunked"
