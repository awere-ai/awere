"""The network surface of the SDK (docs/reference/api/network.md): `sdk.Need`
and `sdk.Mediated` in the manifest, `ctx.fetch` through the proxy listener in absolute
form, and the task steps and open tasks a host of protocol 1.0 names."""

from __future__ import annotations

import asyncio
import http.client
import importlib
import json
import threading
from collections.abc import Iterator
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest
from engine_support import R, make

import awere_sdk as sdk
from awere_sdk._manifest import manifest_document
from awere_sdk._wire import host_protocol_1 as wire
from awere_sdk.testing import Driver


@sdk.schema(id="test.network.config", version="1.0")
class Config(sdk.Struct):
    url: str = "http://api.example.org/v1/items?n=1"


@dataclass
class State:
    got: list[str]


class Caller(sdk.Component[Config, State]):
    network = (
        sdk.Need(
            "api.example.org",
            credentials=(
                sdk.Mediated(
                    "key",
                    header="authorization",
                    prefix="Bearer ",
                    environment="API_KEY",
                ),
            ),
        ),
        sdk.Need("*", optional=True),
    )
    tick = sdk.Timer()
    plain = sdk.Timer()

    def initialize(self, ctx: sdk.Context, config: Config) -> State:
        ctx.set_timer(self.tick, after=1)
        return State(got=[])

    @tick.handler
    async def on_tick(self, ctx: sdk.TaskContext, event: sdk.TimerEvent) -> None:
        answer = await ctx.fetch(
            "POST", self.config.url, headers={"x-test": "1"}, body=b"question"
        )
        await ctx.sleep(1)
        self.state.got = [*self.state.got, answer.body.decode()]

    @plain.handler
    def on_plain(self, ctx: sdk.Context, event: sdk.TimerEvent) -> None:
        pass


def test_the_manifest_holds_the_network_needs() -> None:
    document = manifest_document(Caller, "module:Caller")
    assert document["network"] == [
        {
            "name": "api.example.org",
            "credentials": [
                {
                    "name": "key",
                    "position": {"header": "authorization", "prefix": "Bearer "},
                    "placeholder": {"environment": "API_KEY"},
                }
            ],
        },
        {"name": "*", "optional": True},
    ]
    assert "network" not in manifest_document(Plain, "module:Plain")


class Plain(sdk.Component[Config, None]):
    def initialize(self, ctx: sdk.Context, config: Config) -> None:
        return None


class SyncCaller(sdk.Component[Config, State]):
    network = (sdk.Need("api.example.org"),)
    tick = sdk.Timer()

    def initialize(self, ctx: sdk.Context, config: Config) -> State:
        ctx.set_timer(self.tick, after=1)
        return State(got=[])

    @tick.handler
    def on_tick(self, ctx: sdk.Context, event: sdk.TimerEvent) -> None:
        answer = ctx.fetch(
            "POST", self.config.url, headers=[("x-test", "1")], body="question"
        )
        assert isinstance(answer, sdk.Fetched)
        assert answer.status == 200
        assert answer.header("Content-Length") == str(len(answer.body))
        self.state.got.append(answer.body.decode())


@pytest.mark.parametrize(
    ("arguments", "words"),
    [
        ({"header": "a", "query": "b", "environment": "E"}, "one of header"),
        ({"prefix": "x", "query": "b", "environment": "E"}, "one of header"),
        ({"body": "key", "environment": "E"}, "JSON pointer"),
        ({"query": "key"}, "environment variable or one file"),
        ({"query": "key", "environment": "E", "file": "f"}, "one file"),
    ],
)
def test_a_mediated_credential_states_one_position_and_one_placeholder(
    arguments: dict[str, Any], words: str
) -> None:
    with pytest.raises(sdk.AuthorError, match=words):
        sdk.Mediated("key", **arguments)


def test_need_names_are_unique_across_credentials_and_network_names() -> None:
    class Twice(Plain):
        key = sdk.Credential(use="insecure_plaintext", scope="x")
        network = (
            sdk.Need("a", credentials=(sdk.Mediated("key", query="k", file="k"),)),
        )

    with pytest.raises(sdk.AuthorError, match="'key' is declared twice"):
        manifest_document(Twice, "module:Twice")

    class Repeated(Plain):
        network = (sdk.Need("a"), sdk.Need("a"))

    with pytest.raises(sdk.AuthorError, match="names a network name twice"):
        manifest_document(Repeated, "module:Repeated")


def test_a_retired_credential_use_names_the_network_need_as_the_fix() -> None:
    class Header(Plain):
        key = sdk.Credential(use="http_header", destination="https://x.example")

    with pytest.raises(sdk.AuthorError, match=r"sdk\.Need.*sdk\.Mediated"):
        manifest_document(Header, "module:Header")


class _Proxy(BaseHTTPRequestHandler):
    """A proxy that holds the reply of a tagged request until it is taken."""

    seen: list[tuple[str, str, dict[str, str], bytes]] = []
    taken: list[bytes] = []

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return

    def do_POST(self) -> None:  # noqa: N802 - the http.server name
        length = int(self.headers.get("content-length", "0"))
        body = self.rfile.read(length)
        _Proxy.seen.append((self.command, self.path, dict(self.headers), body))
        if "awere-task" in self.headers:
            lines = []
            while (line := self.rfile.readline()) not in (b"\r\n", b""):
                lines.append(line.strip())
            _Proxy.taken.append(b" | ".join(lines))
        if self.path.endswith("/denied"):
            reply = b'{"network":17,"resolved":true}'
            self.send_response(403)
            self.send_header("x-awere-network", "route_limit")
            self.send_header("content-length", str(len(reply)))
            self.end_headers()
            self.wfile.write(reply)
            return
        reply = b"answer to " + body
        self.send_response(200)
        if self.path.endswith("/chunked"):
            self.send_header("transfer-encoding", "chunked")
            self.end_headers()
            self.wfile.write(f"{len(reply):x}\r\n".encode() + reply + b"\r\n0\r\n\r\n")
            return
        self.send_header("content-length", str(len(reply)))
        self.end_headers()
        self.wfile.write(reply)


@pytest.fixture
def proxy(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[Any]]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Proxy)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("HTTP_PROXY", f"http://127.0.0.1:{server.server_address[1]}")
    _Proxy.seen, _Proxy.taken = [], []
    yield _Proxy.seen
    server.shutdown()
    server.server_close()


def test_fetch_sends_one_request_in_absolute_form_to_the_proxy(
    proxy: list[Any],
) -> None:
    with Driver(Caller, config=Config()) as driver:
        driver.run_until(3)
        assert driver.state.got == ["answer to question"]
    ((method, target, headers, body),) = proxy
    assert (method, target, body) == (
        "POST",
        "http://api.example.org/v1/items?n=1",
        b"question",
    )
    assert headers["Host"] == "api.example.org" and headers["x-test"] == "1"
    assert "Accept-Encoding" not in headers
    assert headers["awere-mark"] == "1"
    # tagged with its task and sequence number, and taken with the next number
    task = headers["awere-task"].split()[0]
    assert headers["awere-task"] == f"{task} 1"
    assert _Proxy.taken == [
        f"TAKE * HTTP/1.1 | host: awere | awere-mark: 1 | awere-task: {task} 2".encode()
    ]


def test_sync_fetch_sends_one_marked_untagged_request(proxy: list[Any]) -> None:
    with Driver(SyncCaller, config=Config()) as driver:
        driver.run_until(2)
        assert driver.state.got == ["answer to question"]
    ((method, target, headers, body),) = proxy
    assert (method, target, body) == (
        "POST",
        "http://api.example.org/v1/items?n=1",
        b"question",
    )
    assert headers["Host"] == "api.example.org" and headers["x-test"] == "1"
    assert headers["Content-Length"] == "8"
    assert "Accept-Encoding" not in headers
    assert headers["awere-mark"] == "1" and "awere-task" not in headers
    assert _Proxy.taken == []


def test_sync_fetch_raises_the_network_condition(proxy: list[Any]) -> None:
    config = Config(url="http://api.example.org/denied")
    with Driver(SyncCaller, config=config) as driver:
        with pytest.raises(sdk.NetworkError) as raised:
            driver.run_until(2)
    error = raised.value
    assert (error.code, error.status, error.network) == ("route_limit", 403, 17)
    assert error.resolved is True


@pytest.mark.parametrize("method", ["GET", "HEAD"])
@pytest.mark.parametrize("resolved", [True, False, None, 1])
def test_fetch_decodes_the_marked_resolution(method: str, resolved: object) -> None:
    from awere_sdk._network import _ProxyResponse, take

    fields = {"code": "upstream_failed", "network": 17}
    body = json.dumps(fields if resolved is None else {**fields, "resolved": resolved})
    socket = Mock()
    socket.makefile.return_value = BytesIO(
        (
            "HTTP/1.1 502 Bad Gateway\r\nx-awere-network: upstream_failed\r\n"
            f"content-length: {len(body)}\r\n\r\n{body}"
        ).encode()
    )
    response = _ProxyResponse(socket, method=method)
    response.begin()
    connection = Mock(spec=http.client.HTTPConnection)
    connection.getresponse.return_value = response
    with pytest.raises(sdk.NetworkError) as raised:
        take(connection)
    error = raised.value
    assert (error.code, error.status, error.network) == ("upstream_failed", 502, 17)
    assert error.resolved is (resolved if type(resolved) is bool else None)


@pytest.mark.parametrize("component", [SyncCaller, Caller])
def test_driver_passes_direct_fetches_to_the_network_handler(component: Any) -> None:
    requests = []

    def provider(request: sdk.FetchRequest) -> sdk.Fetched:
        requests.append(request)
        return sdk.Fetched(200, (("content-length", "18"),), b"answer to question")

    with Driver(component, config=Config(), network=provider) as d:
        d.run_until(3)
        assert d.state.got == ["answer to question"]

    assert requests == [
        sdk.FetchRequest(
            "api.example.org", "POST", "/v1/items?n=1", (("x-test", "1"),), b"question"
        )
    ]


def test_driver_network_handler_survives_restore() -> None:
    def provider(request: sdk.FetchRequest) -> sdk.Fetched:
        return sdk.Fetched(200, (), b"restored reply")

    with Driver(Caller, config=Config(), network=provider, check_restore=True) as d:
        d.run_until(1)
        with d.restored(d.capture()) as restored:
            restored.run_until(3)
            assert restored.state.got == ["restored reply"]
        d.run_until(3)
        assert d.state.got == ["restored reply"]


@pytest.mark.parametrize("component", [SyncCaller, Caller])
def test_driver_fetch_without_a_proxy_or_network_handler_is_refused(
    component: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("HTTP_PROXY", raising=False)
    monkeypatch.delenv("http_proxy", raising=False)
    with Driver(component, config=Config()) as d:
        with pytest.raises(ConnectionError, match="no network route"):
            d.run_until(3)


@pytest.mark.parametrize("library", ["httpx", "httpx2"])
@pytest.mark.parametrize("async_client", [False, True], ids=["sync", "async"])
def test_driver_network_handler_serves_http_clients(
    library: str, async_client: bool
) -> None:
    module = pytest.importorskip(library, reason=f"requires optional {library}")
    condition = sdk.NetworkError("timeout", 504, 7, resolved=False)
    requests: list[sdk.FetchRequest] = []

    def provider(request: sdk.FetchRequest) -> sdk.Fetched:
        requests.append(request)
        if request.path == "/denied":
            raise condition
        return sdk.Fetched(202, (("transfer-encoding", "chunked"),), b"buffered reply")

    def verify(response: Any) -> None:
        assert response.status_code == 202
        assert response.content == b"buffered reply"
        assert "transfer-encoding" not in response.headers

    class Sync(Plain):
        tick = sdk.Timer()

        def initialize(self, ctx: sdk.Context, config: Config) -> None:
            ctx.set_timer(self.tick, after=1)

        @tick.handler
        def on_tick(self, ctx: sdk.Context, event: sdk.TimerEvent) -> None:
            transport = getattr(sdk, f"{library}_sync_transport")
            with module.Client(transport=transport(ctx)) as client:
                verify(client.post(self.config.url, content=b"question"))
                client.get("http://api.example.org/denied")

    class Async(Plain):
        tick = sdk.Timer()

        def initialize(self, ctx: sdk.Context, config: Config) -> None:
            ctx.set_timer(self.tick, after=1)

        @tick.handler
        async def on_tick(self, ctx: sdk.TaskContext, event: sdk.TimerEvent) -> None:
            transport = getattr(sdk, f"{library}_transport")
            async with module.AsyncClient(transport=transport(ctx)) as client:
                verify(await client.post(self.config.url, content=b"question"))
                await client.get("http://api.example.org/denied")

    with Driver(
        Async if async_client else Sync, config=Config(), network=provider
    ) as d:
        with pytest.raises(module.ProxyError) as raised:
            d.run_until(2)
    assert raised.value.__cause__ is condition
    first, second = requests
    assert (first.route, first.method, first.path, first.body) == (
        "api.example.org",
        "POST",
        "/v1/items?n=1",
        b"question",
    )
    assert any(name.lower() == "user-agent" for name, _ in first.headers)
    assert (second.method, second.path, second.body) == ("GET", "/denied", b"")


@pytest.mark.parametrize(
    "header", ["awere-mark", "AWERE-MARK", "awere-task", "AwErE-TaSk"]
)
def test_sync_fetch_refuses_reserved_headers(header: str, proxy: list[Any]) -> None:
    ctx: sdk.Context = make(Plain()).plain_context(0)
    with pytest.raises(sdk.AuthorError, match="SDK's own"):
        ctx.fetch("POST", "http://api.example.org/", headers={header: "1"})
    assert proxy == []


@pytest.mark.parametrize(
    ("method", "url", "body", "words"),
    [
        ("CONNECT", "http://api.example.org/", None, "method is one of"),
        ("GET", "/relative", None, "URL is absolute"),
        ("POST", "http://api.example.org/", 3, "body is bytes"),
    ],
)
def test_sync_fetch_validates_the_exchange(
    method: str, url: str, body: Any, words: str, proxy: list[Any]
) -> None:
    ctx: sdk.Context = make(Plain()).plain_context(0)
    with pytest.raises(sdk.AuthorError, match=words):
        ctx.fetch(method, url, body=body)
    assert proxy == []


@pytest.mark.parametrize("library", ["httpx", "httpx2"])
@pytest.mark.parametrize("body", [None, b"question", "question"])
def test_httpx_sync_transport_works_with_a_sync_client(
    library: str, body: bytes | str | None, proxy: list[Any]
) -> None:
    client_module = pytest.importorskip(library, reason=f"requires optional {library}")
    transport = (
        sdk.httpx2_sync_transport if library == "httpx2" else sdk.httpx_sync_transport
    )
    ctx: sdk.Context = make(Plain()).plain_context(0)
    with client_module.Client(transport=transport(ctx)) as client:
        response = client.post(
            "https://api.example.org/chunked",
            headers=[("x-test", "caf\xe9".encode("latin-1")), ("x-test", "2")],
            content=iter([body.encode() if isinstance(body, str) else body or b""]),
        )
    assert response.status_code == 200
    assert response.content == b"answer to " + (
        body.encode() if isinstance(body, str) else body or b""
    )
    assert "transfer-encoding" not in response.headers
    ((method, target, headers, sent),) = proxy
    assert (method, target) == ("POST", "https://api.example.org/chunked")
    assert headers["Host"] == "api.example.org"
    assert headers["x-test"] == "caf\xe9"
    assert headers["Content-Length"] == str(len(sent))
    assert "transfer-encoding" not in headers
    assert headers["awere-mark"] == "1" and "awere-task" not in headers


def test_httpx_sync_transport_error_is_caused_by_the_network_condition(
    proxy: list[Any],
) -> None:
    httpx = pytest.importorskip("httpx")
    ctx: sdk.Context = make(Plain()).plain_context(0)
    with httpx.Client(transport=sdk.httpx_sync_transport(ctx)) as client:
        with pytest.raises(httpx.ProxyError) as raised:
            client.post("http://api.example.org/denied")
    error = raised.value.__cause__
    assert isinstance(error, sdk.NetworkError)
    assert (error.code, error.status, error.network) == ("route_limit", 403, 17)
    assert raised.value.request.url == "http://api.example.org/denied"


@pytest.mark.parametrize("library", ["httpx", "httpx2"])
@pytest.mark.parametrize("suffix", ["transport", "sync_transport"])
def test_transports_require_their_optional_library(
    library: str,
    suffix: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    load = importlib.import_module

    def without_library(name: str, package: str | None = None) -> Any:
        if name == library:
            raise ImportError(f"{library} absent")
        return load(name, package)

    monkeypatch.setattr(importlib, "import_module", without_library)
    adapter = f"{library}_{suffix}"
    with pytest.raises(sdk.AuthorError, match=f"{adapter} needs {library}"):
        getattr(sdk, adapter)(object())


@pytest.mark.parametrize("client", [False, True])
def test_uncaught_sync_network_condition_fails_the_call(
    proxy: list[Any], client: bool
) -> None:
    from awere_sdk._handler import _in_thread
    from awere_sdk._protocol.errors import ComponentFailure

    class Failing(Plain):
        tick = sdk.Timer()

        def initialize(self, ctx: sdk.Context, config: Config) -> None:
            ctx.set_timer(self.tick, after=1)

        def advance(self, ctx: sdk.Context, batch: sdk.Batch) -> None:
            if client:
                httpx = pytest.importorskip("httpx")
                with httpx.Client(transport=sdk.httpx_sync_transport(ctx)) as c:
                    c.post("http://api.example.org/denied")
            else:
                ctx.fetch("POST", "http://api.example.org/denied")

    engine = make(Failing())
    with pytest.raises(ComponentFailure) as raised:
        asyncio.run(
            _in_thread(
                lambda: engine.advance(
                    wire.AdvanceBody(
                        bound=wire.BoundNone(),
                        execution="e1",
                        t=R,
                        timers_due=(wire.Timer(at=R, id="tick"),),
                    )
                )
            )
        )
    assert raised.value.code == "network_condition"
    assert raised.value.diagnosis == {"network": 17, "code": "route_limit"}


def test_fetch_without_a_route_and_with_a_relative_url_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("HTTP_PROXY", raising=False)
    monkeypatch.delenv("http_proxy", raising=False)
    with pytest.raises(ConnectionError, match="no network route"):
        sdk._network.fetch("GET", "http://a.example/")  # ty: ignore[unresolved-attribute]
    with pytest.raises(sdk.AuthorError, match="absolute"):
        sdk._network.fetch("GET", "/relative")  # ty: ignore[unresolved-attribute]


def test_a_coroutine_component_names_its_task_steps_and_open_tasks(
    proxy: list[Any],
) -> None:
    engine = make(Caller(), config={"url": "http://api.example.org/x"})
    first = engine.advance(
        wire.AdvanceBody(
            bound=wire.BoundNone(),
            execution="e1",
            t=R,
            timers_due=(wire.Timer(at=R, id="tick"), wire.Timer(at=R, id="plain")),
        )
    )
    # The timer's task (1) ran, and then the plain handler.
    assert first.task_steps == ("1", "handler")
    assert engine.tasks.open_ids() == ("1",)
    second = engine.advance(
        wire.AdvanceBody(bound=wire.BoundNone(), execution="e2", t=2 * R)
    )
    assert second.task_steps is None  # nothing ran: no member
    resumed = engine.advance(
        wire.AdvanceBody(
            bound=wire.BoundNone(),
            execution="e3",
            t=2 * R,
            timers_due=(wire.Timer(at=2 * R, id="~task-1-0"),),
        )
    )
    assert resumed.task_steps == ("1",)
    assert engine.tasks.open_ids() == ()


def test_a_plain_component_names_no_task_steps() -> None:
    engine = make(Plain())
    result = engine.advance(
        wire.AdvanceBody(bound=wire.BoundNone(), execution="e1", t=R)
    )
    assert result.task_steps is None


def test_the_httpx_transport_needs_httpx() -> None:
    try:
        import httpx  # noqa: F401
    except ImportError:
        with pytest.raises(sdk.AuthorError, match="needs httpx"):
            sdk.httpx_transport(object())  # ty: ignore[invalid-argument-type]
    else:
        assert sdk.httpx_transport(object()) is not None  # ty: ignore[invalid-argument-type]


@pytest.mark.parametrize(
    "header", ["awere-mark", "AWERE-MARK", "awere-task", "AwErE-TaSk"]
)
def test_fetch_refuses_author_supplied_reserved_headers(header: str) -> None:
    from awere_sdk._network import send

    with pytest.raises(sdk.AuthorError, match="SDK's own"):
        send("GET", "http://example.test/", headers={header: "1"})


def test_untagged_fetch_is_marked(proxy: list[Any]) -> None:
    from awere_sdk._network import fetch

    fetch("POST", "http://example.test/", body="hi")
    assert proxy[0][2]["awere-mark"] == "1"
    assert "awere-task" not in proxy[0][2]


@pytest.mark.parametrize("link", ["direct", "cause", "context", "cycle", "group"])
def test_a_network_condition_is_a_component_failure_with_its_diagnosis(
    link: str,
) -> None:
    import asyncio

    from awere_sdk._handler import _in_thread
    from awere_sdk._protocol.errors import ComponentFailure

    error = sdk.NetworkError("route_limit", 403, 17)

    def fail() -> None:
        if link == "direct":
            raise error
        if link == "group":

            async def grouped() -> None:
                async def fail() -> None:
                    raise error

                async with asyncio.TaskGroup() as tasks:
                    tasks.create_task(fail())

            asyncio.run(grouped())
        wrapper = RuntimeError("client failed")
        if link == "cycle":
            wrapper.__context__ = wrapper
            wrapper.__cause__ = error
            raise wrapper
        try:
            raise error
        except sdk.NetworkError:
            if link == "cause":
                raise wrapper from error
            raise wrapper

    with pytest.raises(ComponentFailure) as raised:
        asyncio.run(_in_thread(fail))
    assert raised.value.code == "network_condition"
    assert raised.value.diagnosis == {"network": 17, "code": "route_limit"}


@pytest.mark.parametrize("kind", ["violation", "connection", "component"])
def test_a_protocol_error_handling_a_network_error_is_unchanged(kind: str) -> None:
    import asyncio

    from awere_sdk._handler import _in_thread
    from awere_sdk._protocol.errors import (
        ComponentFailure,
        ConnectionLost,
        ProtocolViolation,
    )

    error = {
        "violation": ProtocolViolation("schema_invalid", "bad message"),
        "connection": ConnectionLost("closed"),
        "component": ComponentFailure("own", "own_code"),
    }[kind]

    def fail() -> None:
        try:
            raise sdk.NetworkError("no_route", 403, 4)
        except sdk.NetworkError:
            raise error

    with pytest.raises(type(error)) as raised:
        asyncio.run(_in_thread(fail))
    assert raised.value is error


def test_an_unrelated_error_handling_a_network_error_keeps_its_type_in_the_message() -> (
    None
):
    import asyncio

    from awere_sdk._handler import _in_thread
    from awere_sdk._protocol.errors import ComponentFailure

    def fail() -> None:
        try:
            raise sdk.NetworkError("timeout", 504, 3)
        except sdk.NetworkError:
            raise KeyError("fallback")

    with pytest.raises(ComponentFailure) as raised:
        asyncio.run(_in_thread(fail))
    assert raised.value.message == "KeyError: 'fallback'"
    assert raised.value.code == "network_condition"


def test_an_explicit_fail_from_a_network_condition_keeps_its_code() -> None:
    import asyncio

    from awere_sdk._handler import _in_thread
    from awere_sdk._protocol.errors import ComponentFailure

    def fail() -> None:
        try:
            raise sdk.NetworkError("timeout", 504, 3)
        except sdk.NetworkError as error:
            raise sdk.Fail("my failure", "my_code", {"own": True}) from error

    with pytest.raises(ComponentFailure) as raised:
        asyncio.run(_in_thread(fail))
    assert raised.value.code == "my_code" and raised.value.diagnosis == {"own": True}


def test_httpx_transport_error_is_caused_by_the_network_condition() -> None:
    import asyncio

    httpx = pytest.importorskip("httpx")
    condition = sdk.NetworkError("timeout", 504, 7)

    class Context:
        async def fetch(self, *args: Any, **kwargs: Any) -> Any:
            raise condition

    async def call() -> None:
        async with httpx.AsyncClient(
            transport=sdk.httpx_transport(Context())
        ) as client:
            await client.get("http://example.test/")

    with pytest.raises(httpx.TransportError) as raised:
        asyncio.run(call())
    assert raised.value.__cause__ is condition


def test_a_condition_without_a_json_body_still_raises_network_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from http.server import BaseHTTPRequestHandler

    from awere_sdk._network import fetch

    class Odd(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            body = b"not json"
            self.send_response(502)
            self.send_header("x-awere-network", "upstream_failed")
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args: Any) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Odd)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("HTTP_PROXY", f"http://127.0.0.1:{server.server_address[1]}")
    try:
        with pytest.raises(sdk.NetworkError) as raised:
            fetch("GET", "http://example.test/")
    finally:
        server.shutdown()
        server.server_close()
    found = raised.value
    assert (found.code, found.status, found.network) == ("upstream_failed", 502, None)
    assert found.resolved is None


def test_a_context_hidden_by_from_none_is_not_a_network_condition() -> None:
    import asyncio

    from awere_sdk._handler import _in_thread

    def fail() -> None:
        try:
            raise sdk.NetworkError("route_limit", 403, 5)
        except sdk.NetworkError:
            raise RuntimeError("unrelated") from None

    with pytest.raises(RuntimeError, match="unrelated"):
        asyncio.run(_in_thread(fail))


def test_bound_names_are_optional_in_the_current_manifest() -> None:
    class Bound(Plain):
        network = (sdk.Need("provider", bound=True),)

    assert sdk.Need("provider", bound=True).document() == {
        "name": "provider",
        "bound": True,
    }
    assert sdk.Need("provider", bound=False).document() == {"name": "provider"}
    assert manifest_document(Bound, "module:Bound")["version"] == 1
    assert manifest_document(Caller, "module:Caller")["version"] == 1
    assert manifest_document(Plain, "module:Plain")["version"] == 1


@pytest.mark.parametrize("name", ["api.example.org", "*", "1provider", "", "é"])
def test_a_bound_name_must_be_a_name(name: str) -> None:
    with pytest.raises(sdk.AuthorError):
        sdk.Need(name, bound=True)


@pytest.mark.parametrize("status", [403, 502, 504, 503])
@pytest.mark.parametrize("resolved", [True, False, None])
def test_network_error_outcomes(status: int, resolved: bool | None) -> None:
    error = sdk.NetworkError("condition", status, resolved=resolved)
    expected = (
        "denied"
        if status == 403
        else "failed"
        if status in (502, 504) and resolved
        else "uncertain"
    )
    assert error.outcome == expected


def test_network_error_follows_chain_groups_and_cycles() -> None:
    error = sdk.NetworkError("query_not_allowed", 403)
    wrapper = RuntimeError("wrapper")
    other = ValueError("unrelated")
    other.__cause__ = other
    group = ExceptionGroup("wrapped", [error, other])
    wrapper.__context__ = group
    assert sdk.network_error(error) is error
    assert sdk.network_error(wrapper) is error
    assert sdk.network_error(other) is None
    wrapper.__suppress_context__ = True
    assert sdk.network_error(wrapper) is None
    wrapper.__cause__ = group
    assert sdk.network_error(wrapper) is error


def test_anthropic_error_preserves_the_mediator_condition() -> None:
    from awere_sdk._network import FetchRequest

    anthropic = pytest.importorskip("anthropic")
    httpx2 = pytest.importorskip("httpx2")
    condition = sdk.NetworkError("query_not_allowed", 403)
    seen: list[FetchRequest] = []

    def provider(request: FetchRequest) -> sdk.Fetched:
        seen.append(request)
        raise condition

    class ProviderCaller(Plain):
        tick = sdk.Timer()
        network = Caller.network

        def initialize(self, ctx: sdk.Context, config: Config) -> None:
            ctx.set_timer(self.tick, after=1)

        @tick.handler
        def call(self, ctx: sdk.Context, event: sdk.TimerEvent) -> None:
            with httpx2.Client(
                transport=sdk.httpx2_sync_transport(ctx), trust_env=False
            ) as http:
                client = anthropic.Anthropic(
                    api_key="ph",
                    base_url="https://api.example.org",
                    http_client=http,
                    max_retries=0,
                )
                client.beta.messages.create(
                    max_tokens=1,
                    model="test",
                    messages=[{"role": "user", "content": "hi"}],
                    betas=["example-beta"],
                )

    with (
        pytest.MonkeyPatch.context() as env,
        pytest.raises(anthropic.APIConnectionError) as caught,
    ):
        env.setenv("API_KEY", "ph")
        with Driver(ProviderCaller, config=Config(), network=provider) as driver:
            driver.run()
    assert sdk.network_error(caught.value) is condition
    assert len(seen) == 1
    assert seen[0].path == "/v1/messages?beta=true"
    assert ("authorization", "Bearer ph") in seen[0].headers
    assert not any(name.lower() == "x-api-key" for name, _ in seen[0].headers)


@pytest.mark.parametrize(
    ("source", "value"),
    [
        ("Authorization", "ph+value"),
        ("authorization", "bEaReR ph+value"),
        ("x-api-key", "ph+value"),
        ("api-key", "ph+value"),
        ("x-goog-api-key", "ph+value"),
        ("?key", "ph%2bvalue"),
        ("?api_key", "ph%2bvalue"),
        ("?apikey", "ph%2bvalue"),
        ("?access_token", "ph%2bvalue"),
        ("?token", "ph%2bvalue"),
    ],
)
@pytest.mark.parametrize("target", ["header", "query"])
@pytest.mark.parametrize("task", [False, True], ids=["sync", "task"])
def test_placeholder_placement_agrees_in_driver_and_on_the_wire(
    source: str, value: str, target: str, task: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    from awere_sdk import _network

    monkeypatch.setenv("AWERE_NETWORK_BINDINGS", '{"provider":"Api.Example.Org."}')
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.example:18080")
    monkeypatch.setenv("API_KEY", "ph+value")
    credential = (
        sdk.Mediated("key", header="x-provider", prefix="Token ", environment="API_KEY")
        if target == "header"
        else sdk.Mediated("key", query="secret", environment="API_KEY")
    )
    headers = [("Cookie", "ph+value"), ("X-Other", "ph+value")]
    base = "https://API.EXAMPLE.ORG./items"
    query = "?other=x%2f&flag&other=0"
    url = base + query
    if source.startswith("?"):
        url += f"&{source[1:]}={value}"
    else:
        headers.append((source, value))

    class PlacementCaller(Plain):
        network = (sdk.Need("provider", bound=True, credentials=(credential,)),)
        tick = sdk.Timer()

        def initialize(self, ctx: sdk.Context, config: Config) -> None:
            ctx.set_timer(self.tick, after=1)

        if task:

            @tick.handler
            async def on_async(
                self, ctx: sdk.TaskContext, event: sdk.TimerEvent
            ) -> None:
                await ctx.fetch("GET", url, headers=headers)
        else:

            @tick.handler
            def on_sync(self, ctx: sdk.Context, event: sdk.TimerEvent) -> None:
                ctx.fetch("GET", url, headers=headers)

    seen: list[sdk.FetchRequest] = []

    def provider(request: sdk.FetchRequest) -> sdk.Fetched:
        seen.append(request)
        return sdk.Fetched(200, (), b"")

    with Driver(PlacementCaller, config=Config(), network=provider) as driver:
        driver.run()
    expected_headers = [("Cookie", "ph+value"), ("X-Other", "ph+value")]
    if target == "header":
        expected_headers.append(("x-provider", "Token ph+value"))
    else:
        query += "&secret=ph%2Bvalue"
    assert seen == [
        sdk.FetchRequest(
            "api.example.org.", "GET", "/items" + query, tuple(expected_headers), b""
        )
    ]

    connection = Mock(spec=http.client.HTTPConnection)
    connection.sock = Mock()
    connection.getresponse.return_value.status = 200
    connection.getresponse.return_value.getheaders.return_value = []
    connection.getresponse.return_value.getheader.return_value = None
    connection.getresponse.return_value.read.return_value = b""
    monkeypatch.setattr(_network, "_ProxyConnection", Mock(return_value=connection))

    with Driver(PlacementCaller, config=Config()) as driver:
        driver.run()
    connection.putrequest.assert_called_once_with(
        "GET", base + query, skip_accept_encoding=True, skip_host=False
    )
    wire_headers = [call.args for call in connection.putheader.call_args_list]
    assert [
        item for item in wire_headers if item[0] not in ("awere-mark", "awere-task")
    ] == expected_headers


@pytest.mark.parametrize(
    ("url", "headers", "target", "supplied", "expected"),
    [
        (
            "https://api.test/",
            [("x-api-key", "ph suffix")],
            "authorization",
            True,
            [("x-api-key", "ph suffix")],
        ),
        (
            "https://api.test/",
            [("x-api-key", "ph"), ("Authorization", "Bearer another")],
            "authorization",
            True,
            [("x-api-key", "ph"), ("Authorization", "Bearer another")],
        ),
        (
            "https://api.test/",
            [("x-api-key", "ph"), ("Authorization", "Bearer ph")],
            "authorization",
            True,
            [("Authorization", "Bearer ph")],
        ),
        (
            "https://api.test/",
            [("x-api-key", "ph")],
            "body",
            True,
            [("x-api-key", "ph")],
        ),
        (
            "https://other.test/",
            [("x-api-key", "ph")],
            "authorization",
            True,
            [("x-api-key", "ph")],
        ),
        (
            "https://api.test/",
            [("x-api-key", "ph")],
            "authorization",
            False,
            [("x-api-key", "ph")],
        ),
        (
            "https://api.test/",
            [("Cookie", "ph"), ("Proxy-Authorization", "ph")],
            "authorization",
            True,
            [("Cookie", "ph"), ("Proxy-Authorization", "ph")],
        ),
        (
            "https://api.test/?token=foreign",
            [("x-api-key", "ph")],
            "query",
            True,
            [("x-api-key", "ph")],
        ),
        ("https://api.test/?token=ph", [("x-api-key", "ph")], "query", True, []),
    ],
)
def test_placeholder_placement_preserves_conflicts_and_nonmatching_values(
    url: str,
    headers: list[tuple[str, str]],
    target: str,
    supplied: bool,
    expected: list[tuple[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from awere_sdk._network import CredentialPlacement

    if supplied:
        monkeypatch.setenv("API_KEY", "ph")
    else:
        monkeypatch.delenv("API_KEY", raising=False)
    position = {
        "body": {"body": "/secret"},
        "query": {"query": "token"},
        "authorization": {"header": "authorization", "prefix": "Bearer "},
    }[target]
    credential = sdk.Mediated("key", environment="API_KEY", **position)
    placement = CredentialPlacement(
        (sdk.Need("api.test", credentials=(credential,)),), {}
    )
    assert placement.place(url, headers, None) == (url, expected)


def test_placeholder_file_is_read_from_scratch_and_cached(tmp_path: Path) -> None:
    from awere_sdk._network import CredentialPlacement

    credential = sdk.Mediated("key", header="x-provider", file="provider.key")
    placement = CredentialPlacement(
        (sdk.Need("api.test", credentials=(credential,)),), {}
    )
    url = "https://api.test/"
    headers = [("x-api-key", "ph")]
    assert placement.place(url, headers, tmp_path) == (url, headers)
    file = tmp_path / "provider.key"
    file.write_text("ph")
    assert placement.place(url, headers, tmp_path) == (url, [("x-provider", "ph")])
    file.unlink()
    assert placement.place(url, headers, tmp_path) == (url, [("x-provider", "ph")])


def test_explicit_host_is_sent_once(monkeypatch):
    from awere_sdk import _network

    sent = []
    monkeypatch.setattr(_network, "_proxy", lambda: ("localhost", 80))
    monkeypatch.setattr(
        _network._ProxyConnection, "send", lambda self, data: sent.append(data)
    )
    url = "http://example.org/"
    headers = [("hOst", "example.org")]
    assert _network.request_of("GET", url, headers, None).headers == tuple(headers)
    _network.send("GET", url, headers)
    assert b"".join(sent).lower().count(b"\r\nhost:") == 1
    with pytest.raises(sdk.AuthorError):
        _network.request_of("GET", url, headers * 2, None)
