"""Debug mediator startup, connection diagnostics and buffered marked replies."""

from __future__ import annotations

import socket
from collections.abc import Iterator
from dataclasses import replace
from typing import Any

import awere_sdk as sdk
import pytest
from awere_sdk._network import send, take

from awere.network.attempt import payload_of
from awere.network.mediator import Mediator
from awere.network.table import PROXY_PORT, Route, RouteTable
from awere.network.wire import Message
from tests.integration.test_mediator import listeners, table
from tests.support.network_servers import Authority, Destination


@pytest.fixture
def buffered(tmp_path: Any) -> Iterator[tuple[Mediator, int, list[Message]]]:
    pytest.importorskip("cryptography")
    ca = Authority(tmp_path)

    def reply(seen: dict[str, object]) -> tuple:
        return (
            200,
            [("content-type", "text/event-stream")],
            [(0, b"first"), (1.5, b"last")],
        )

    plain = Destination(reply)
    keyed = Destination(reply, tls=ca, names=("key.test",))
    original = table((plain.port, keyed.port))
    routes = tuple(
        replace(route, timeout=1, methods=("GET", "POST")) for route in original.routes
    )
    mediator = Mediator(
        replace(original, routes=routes),
        {"k": "AWERE-SECRET-placeholder"},
        trust=ca.pem,
        without_landlock=True,
    )
    records: list[Message] = []
    mediator.sink = lambda role, message: records.append(message)
    try:
        mediator.start()
        made, ports = listeners((PROXY_PORT,))
        mediator.listen("a", made)
        mediator.begin("a", "e1")
        yield mediator, ports[PROXY_PORT], records
    finally:
        mediator.shutdown()
        plain.close()
        keyed.close()


@pytest.mark.parametrize("tagged", [False, True])
@pytest.mark.parametrize(
    "url", ["http://plain.test/stream", "https://key.test/v1/stream"]
)
def test_a_marked_fetch_failure_is_a_network_error_after_partial_upstream_data(
    buffered: tuple, monkeypatch: pytest.MonkeyPatch, tagged: bool, url: str
) -> None:
    _, port, records = buffered
    monkeypatch.setenv("HTTP_PROXY", f"http://127.0.0.1:{port}")
    connection = send(
        "GET",
        url,
        headers={"Authorization": "Bearer ph-k"} if url.startswith("https") else {},
        tag=("1", 1) if tagged else None,
    )
    with pytest.raises(sdk.NetworkError) as raised:
        take(connection, ("1", 2) if tagged else None)
    assert raised.value.code == "timeout"
    settled = [record for record in records if record.text("phase") == "settled"][-1]
    assert raised.value.network == settled.integer("network")
    assert not any(record.text("phase") == "segment" for record in records)


def test_debug_mediator_records_a_connection_refusal_separately_from_its_errno(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A bound, unlistening socket reserves the port and guarantees ECONNREFUSED.
    with socket.socket() as reserved:
        reserved.bind(("127.0.0.1", 0))
        table_ = RouteTable(
            (
                Route(
                    0,
                    "out.test",
                    host="out.test",
                    scheme="http",
                    port=80,
                    address=("127.0.0.1", reserved.getsockname()[1]),
                ),
            ),
            {"a": (0,)},
        )
        records: list[Message] = []
        mediator = Mediator(table_, without_landlock=True)
        mediator.sink = lambda role, message: records.append(message)
        try:
            mediator.start()
            made, ports = listeners((PROXY_PORT,))
            mediator.listen("a", made)
            mediator.begin("a", "e1")
            monkeypatch.setenv("HTTP_PROXY", f"http://127.0.0.1:{ports[PROXY_PORT]}")
            with pytest.raises(sdk.NetworkError) as raised:
                take(send("GET", "http://out.test/"))
            assert raised.value.code == "address_refused"
            settled = [r for r in records if r.text("phase") == "settled"][-1]
            payload = payload_of(settled, table_, lambda data: {}, t=0)
            assert payload["code"] == "address_refused"
            assert payload["detail"] == "ECONNREFUSED"
        finally:
            mediator.shutdown()
