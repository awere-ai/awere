"""An HTTP server packaged for a run (S9 9.6.9).

Ordinary server code with no AWERE code: an HTTP server on the port that `--port`
names, whose only state is the directory `data` below its working directory, which the
package keeps. A run reaches it through the mediator only, and its own requests go out
through the proxy that `HTTP_PROXY` names.

    GET /healthz              200, once it serves (the package's readiness)
    GET /visit/NAME           counts a visit of NAME in data/visits/NAME
    GET /fetch?url=URL        fetches URL and answers its status and body
    GET /background?url=URL   fetches URL in the background, after a short wait for it
                              to leave; its answer is written to data/background.log
"""

import json
import os
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DATA = "data"


def write(path: str, text: str) -> None:
    """Write a file of `data` so that a copy taken at any moment holds the old or the
    new text, never a part (a crash leaves the same)."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    temporary = path + ".new"
    with open(temporary, "w", encoding="utf-8") as stream:
        stream.write(text)
    os.replace(temporary, path)


def fetch(url: str) -> dict:
    try:
        with urllib.request.urlopen(url, timeout=30) as answer:
            return {"status": answer.status, "body": answer.read().decode("latin-1")}
    except urllib.error.HTTPError as error:
        return {"status": error.code, "body": error.read().decode("latin-1")}
    except Exception as error:
        return {"status": 0, "body": repr(error)}


class Site(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    lock = threading.Lock()

    def answer(self, status: int, document: object) -> None:
        body = json.dumps(document).encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        url = urllib.parse.urlsplit(self.path)
        query = dict(urllib.parse.parse_qsl(url.query))
        if url.path == "/healthz":
            self.answer(200, {"ok": True})
        elif url.path.startswith("/visit/"):
            name = url.path.removeprefix("/visit/")
            if not name.isalnum():
                self.answer(400, {"error": "a name is letters and digits"})
                return
            path = os.path.join(DATA, "visits", name)
            with self.lock:
                count = int(open(path).read()) + 1 if os.path.exists(path) else 1
                write(path, str(count))
            self.answer(200, {"name": name, "count": count})
        elif url.path == "/fetch":
            self.answer(200, fetch(query["url"]))
        elif url.path == "/background":

            def later() -> None:
                found = fetch(query["url"])
                with self.lock:
                    log = os.path.join(DATA, "background.log")
                    old = open(log).read() if os.path.exists(log) else ""
                    write(log, old + json.dumps(found) + "\n")

            threading.Thread(target=later, daemon=True).start()
            time.sleep(float(query.get("wait", "0.5")))
            self.answer(202, {"started": query["url"]})
        else:
            self.answer(404, {"error": "no such page"})

    def log_message(self, format: str, *args: object) -> None:
        sys.stderr.write(format % args + "\n")


def main() -> None:
    port = int(sys.argv[sys.argv.index("--port") + 1])
    os.makedirs(DATA, exist_ok=True)
    ThreadingHTTPServer(("127.0.0.1", port), Site).serve_forever()


if __name__ == "__main__":
    main()
