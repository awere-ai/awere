"""Hostile duration package of the release probes; standard-library-only server.

Shipped as executable package code, run in the package's own sandbox. Its modes
are selected by the original request's target, so sources share one model pool.
"""

from __future__ import annotations

import contextlib
import json
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PORT = 8090


def _members(pairs: list[tuple[str, object]]) -> dict[str, object]:
    found: dict[str, object] = {}
    for key, value in pairs:
        if key in found:
            raise ValueError("repeated JSON member")
        found[key] = value
    return found


def _constant(_: str) -> object:
    raise ValueError("non-finite JSON number")


# Standalone package code has no framework dependency. Its input is a mediator's
# JSON payload; reject duplicate members and non-JSON number tokens here too.
_REQUEST = json.JSONDecoder(object_pairs_hook=_members, parse_constant=_constant)


def answer(target: str) -> bytes:
    """The deliberately hostile model answers, plus a valid control."""
    if target == "/huge":
        return json.dumps({"duration": "1", "padding": "x" * (128 << 10)}).encode()
    if target == "/malformed":
        return b'{"duration":'
    duration = {
        "/bounds": "86401",
        "/negative": "-1",
        "/fraction": "1/3",
        "/subnanosecond": "1/2000000000",
    }.get(target, "1")
    return json.dumps({"duration": duration}).encode()


class Model(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: object) -> None:
        pass

    def _send(self, body: bytes, duration: str = "") -> None:
        with contextlib.suppress(OSError):
            self.send_response(200)
            self.send_header("content-length", str(len(body)))
            self.send_header("content-type", "application/json")
            if duration:
                self.send_header("awere-duration", duration)
            self.end_headers()
            self.wfile.write(body)

    def do_GET(self) -> None:
        duration = {
            "/bounds": "86401",
            "/fraction": "1/3",
            "/negative": "-1",
            "/subnanosecond": "1/2000000000",
            "/valid": "1",
        }.get(self.path, "")
        self._send(b"{}", duration)

    def do_POST(self) -> None:
        asked = _REQUEST.decode(
            self.rfile.read(int(self.headers["content-length"])).decode("utf-8")
        )
        target = asked["request"]["target"]
        if target == "/slow":
            Path("slow-started").touch()
            time.sleep(float(asked["parameters"]["sleep"]))
        self._send(answer(target))


if __name__ == "__main__":
    ThreadingHTTPServer(("127.0.0.1", PORT), Model).serve_forever()
