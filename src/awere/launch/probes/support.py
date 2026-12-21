"""Local destinations shared by the network release probes."""

from __future__ import annotations

import contextlib
import json
import threading
import time
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any


class Echo:
    """A threaded HTTP server on 127.0.0.1 that answers each request with what it
    received, as JSON, and keeps it; over TLS with `context`."""

    def __init__(
        self,
        context: Any = None,
        *,
        reply_header: Callable[[str], tuple[str, str] | None] | None = None,
    ) -> None:
        seen: list[dict[str, object]] = []
        self.seen = seen

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

            def _any(self) -> None:
                length = int(self.headers.get("content-length", "0"))
                if self.path.startswith(("/large/", "/sink")):
                    self._sized(length)
                    return
                if self.path.startswith("/drip/"):
                    self._drip(float(self.path.removeprefix("/drip/")))
                    return
                body = self.rfile.read(length) if length else b""
                received: dict[str, object] = {
                    "connection": self.client_address,
                    "method": self.command,
                    "path": self.path,
                    "headers": [[k.lower(), v] for k, v in self.headers.items()],
                    "body": body.decode("latin-1"),
                }
                seen.append(received)
                data = json.dumps(received).encode()
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(data)))
                if reply_header is not None:
                    header = reply_header(self.headers.get("authorization", ""))
                    if header is not None:
                        self.send_header(*header)
                self.end_headers()
                self.wfile.write(data)

            def _drip(self, seconds: float) -> None:
                """A chunked reply of one byte every 10 ms for `seconds`."""
                self.send_response(200)
                self.send_header("content-type", "text/event-stream")
                self.send_header("transfer-encoding", "chunked")
                self.end_headers()
                ends = time.monotonic() + seconds
                with contextlib.suppress(OSError):
                    while time.monotonic() < ends:
                        self.wfile.write(b"1\r\nx\r\n")
                        self.wfile.flush()
                        time.sleep(0.01)
                    self.wfile.write(b"0\r\n\r\n")

            def _sized(self, length: int) -> None:
                """`/sink` reads the body and answers `{}`; `/large/N` answers N
                bytes, written a MiB at a time."""
                while length > 0:
                    read = self.rfile.read(min(length, 1 << 20))
                    if not read:
                        return
                    length -= len(read)
                large = self.path.startswith("/large/")
                size = int(self.path.removeprefix("/large/")) if large else 2
                self.send_response(200)
                self.send_header("content-length", str(size))
                self.end_headers()
                if not large:
                    self.wfile.write(b"{}")
                    return
                piece = b"x" * (1 << 20)
                with contextlib.suppress(OSError):  # a refused exchange closes early
                    while size > 0:
                        self.wfile.write(piece[:size])
                        size -= len(piece)

            do_GET = do_POST = _any

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        if context is not None:
            self.server.socket = context.wrap_socket(
                self.server.socket, server_side=True
            )
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
