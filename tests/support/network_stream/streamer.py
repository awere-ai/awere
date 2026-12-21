"""Reads streamed replies through the mediator's proxy with a raw socket, so that what
arrives when is seen as it is (S9 9.6.8). The config's `name` is a JSON list of
calls, each `[mode, url]`: `stream` reads the reply and reports its head, each chunk
with the seconds after the request when it was whole, and whether the body ended;
`websocket` asks for a WebSocket upgrade and reports the answer's head. A call to
`https` goes through `CONNECT`, trusting the attempt's CA; `API_KEY`, when set, is sent
as a bearer token."""

import json
import os
import socket
import ssl
import time
from dataclasses import dataclass, field
from urllib.parse import urlsplit

import awere_sdk as sdk


@sdk.schema(id="example.config", version="1.0")
class Config(sdk.Struct):
    name: str = ""
    """The calls, as JSON."""


@dataclass
class State:
    calls: list = field(default_factory=list)


IMAGE = "sha256:" + "0" * 64
"""Replaced by the digest of the test's image before the component is packed."""


def connect(url: str) -> tuple[socket.socket, str]:
    """A connection for `url` through the proxy, and the request target to use."""
    proxy = urlsplit(os.environ["http_proxy"])
    parts = urlsplit(url)
    # A guard against a hang, not a measure: through the mediator, which journals each
    # segment before it releases it, a reply under load can take tens of seconds.
    sock = socket.create_connection((proxy.hostname, proxy.port), timeout=300)
    if parts.scheme == "http":
        return sock, url
    sock.sendall(f"CONNECT {parts.hostname}:443 HTTP/1.1\r\nHost: x\r\n\r\n".encode())
    answer = b""
    while b"\r\n\r\n" not in answer:
        answer += sock.recv(4096)
    context = ssl.create_default_context(cafile=os.environ["SSL_CERT_FILE"])
    target = parts.path + (f"?{parts.query}" if parts.query else "")
    return context.wrap_socket(sock, server_hostname=parts.hostname), target


def read(sock: socket.socket, began: float) -> dict:
    data = b""
    head = b""
    chunks = []
    while True:
        try:
            piece = sock.recv(65536)
        except OSError:
            piece = b""
        now = round(time.monotonic() - began, 3)
        data += piece
        if not head and b"\r\n\r\n" in data:
            head, _, data = data.partition(b"\r\n\r\n")
            lowered = head.lower()
            if b"content-length:" in lowered:
                length = int(lowered.split(b"content-length:")[1].split()[0])
                while len(data) < length:
                    more = sock.recv(65536)
                    if not more:
                        break
                    data += more
                now = round(time.monotonic() - began, 3)
                return reply(head, [[now, data[:length].decode("latin-1")]], True)
        while head:
            size, crlf, rest = data.partition(b"\r\n")
            if not crlf:
                break
            length = int(size, 16)
            if len(rest) < length + 2:
                break
            if length == 0:
                return reply(head, chunks, True)
            chunks.append([now, rest[:length].decode("latin-1")])
            data = rest[length + 2 :]
        if not piece:
            return reply(head, chunks, False)


def reply(head: bytes, chunks: list, complete: bool) -> dict:
    return {"head": head.decode("latin-1"), "chunks": chunks, "complete": complete}


def call(mode: str, url: str) -> dict:
    sock, target = connect(url)
    host = urlsplit(url).hostname
    lines = [f"GET {target} HTTP/1.1", f"Host: {host}"]
    if os.environ.get("API_KEY"):
        lines.append(f"Authorization: Bearer {os.environ['API_KEY']}")
    if mode == "websocket":
        lines += [
            "Upgrade: websocket",
            "Connection: Upgrade",
            "Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==",
            "Sec-WebSocket-Version: 13",
        ]
    try:
        began = time.monotonic()
        sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode())
        return read(sock, began)
    finally:
        sock.close()


class Streamer(sdk.Component[Config, State]):
    deterministic = True
    image = sdk.Image(IMAGE)

    tick = sdk.Timer()

    def initialize(self, ctx: sdk.Context, config: Config) -> State:
        ctx.set_timer(self.tick, after=1)
        return State(calls=json.loads(config.name))

    @tick.handler
    def on_tick(self, ctx, event) -> None:
        answers = []
        for mode, url in self.state.calls:
            try:
                answers.append(call(mode, url))
            except Exception as error:
                answers.append({"error": repr(error)})
        ctx.evidence({"answers": json.dumps(answers)})
