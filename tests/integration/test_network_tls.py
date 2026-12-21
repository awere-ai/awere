"""TLS termination (spec S9 9.7.6) from inside a real L2 sandbox on bubblewrap:
urllib, requests, curl and wget reach a loopback HTTPS server through the mediator's
proxy, with the attempt's CA at `/awere/net/ca.pem`; and what fails closed. The tests build
the routing table directly and inspect the mediator’s settled exchanges."""

from __future__ import annotations

import json
import shutil
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from awere.image.store import Store
from awere.launch.local import LocalProcessLauncher
from awere.network.confine import MINIMUM_ABI, landlock_abi
from awere.network.mediator import Mediator
from awere.network.table import PROXY_PORT, Route, RouteTable
from awere.sandbox.profile import ReadOnlyData
from tests.integration.test_sandbox_l2 import (
    bootstrap,
    bundle,
    launch_spec,
    wait_for,
)
from tests.support.network_servers import Authority, Destination
from tests.support.run_runs import run
from tests.support.sandbox_image import (
    install_host_image,
    needs_network_backend,
)
from tests.support.sandbox_image import (
    network_backend as network_backend,  # noqa: PLC0414
)

pytestmark = [pytest.mark.integration, needs_network_backend]
LIBRARIES = ("requests", "urllib3", "idna", "certifi", "charset_normalizer")

HOST = r"""#!/usr/bin/python3
import json, os, socket, ssl, subprocess, sys, time, urllib.request
sys.path.insert(0, "/awere/work/pylib")
URL = "https://secure.test/hello?x=1"
CA_VARIABLES = (
    "SSL_CERT_FILE", "CURL_CA_BUNDLE", "REQUESTS_CA_BUNDLE", "NODE_EXTRA_CA_CERTS",
    "PIP_CERT", "GIT_SSL_CAINFO", "AWS_CA_BUNDLE",
)
seen = {"ca_variables": {k: os.environ.get(k) for k in CA_VARIABLES}}
seen["ca"] = open("/awere/net/ca.pem").read()
seen["bundle"] = open("/etc/ssl/certs/ca-certificates.crt").read() == seen["ca"]


def answered(text):
    value = json.loads(text)
    return [value["path"], dict(value["headers"]).get("host")]


def attempt(name, function):
    try:
        seen[name] = function()
    except Exception as error:
        seen[name] = "ERR " + repr(error)[:300]


def program(argv, environment=None):
    done = subprocess.run(
        argv, capture_output=True, text=True, timeout=60,
        env=os.environ if environment is None else environment,
    )
    if done.returncode:
        return "ERR %d %s" % (done.returncode, done.stderr[-300:])
    return answered(done.stdout)


attempt("urllib", lambda: answered(urllib.request.urlopen(URL).read()))
if os.path.isdir("/awere/work/pylib/requests"):
    attempt("requests", lambda: answered(__import__("requests").get(URL).text))
bare = {k: v for k, v in os.environ.items() if k not in CA_VARIABLES}
if os.path.exists("/usr/bin/curl"):
    attempt("curl", lambda: program(["curl", "-sS", URL]))
    attempt("curl_bundle", lambda: program(["curl", "-sS", URL], bare))
if os.path.exists("/usr/bin/wget"):
    attempt("wget", lambda: program(["wget", "-q", "-O-", URL]))
    attempt("wget_bundle", lambda: program(["wget", "-q", "-O-", URL], bare))


def tunnel(target, extra=b""):
    sock = socket.create_connection(("127.0.0.1", 18080), timeout=20)
    sock.sendall(("CONNECT %s HTTP/1.1\r\nHost: %s\r\n\r\n" % (target, target)).encode() + extra)
    head = b""
    while b"\r\n\r\n" not in head:
        chunk = sock.recv(4096)
        if not chunk:
            break
        head += chunk
    return sock, head.decode("latin-1")


def code(head):
    for line in head.split("\r\n"):
        if line.lower().startswith("x-awere-network:"):
            return line.split(":", 1)[1].strip()
    return head.split("\r\n")[0]


def client(sock, name="secure.test", protocols=("http/1.1",), trusted=True):
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    if trusted:
        context.load_verify_locations("/awere/net/ca.pem")
    else:
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
    context.set_alpn_protocols(list(protocols))
    return context.wrap_socket(sock, server_hostname=name)


def talk(secured, request):
    secured.sendall(request)
    data = b""
    while True:
        try:
            chunk = secured.recv(65536)
        except (OSError, ssl.SSLError):
            break
        if not chunk:
            break
        data += chunk
        if b"\r\n\r\n" in data and b"content-length" in data.lower():
            break
    return data.decode("latin-1")


def request(host):
    return ("GET /raw HTTP/1.1\r\nHost: %s\r\n\r\n" % host).encode()


sock, head = tunnel("other.test:443")
seen["no_route"] = code(head)
sock.close()
sock, head = tunnel("secure.test:8443")
seen["wrong_port"] = code(head)
sock.close()
sock, head = tunnel("secure.test:443", b"early")
seen["early_data"] = code(head)
sock.close()

times = []
for _ in range(4):
    begin = time.perf_counter()
    sock, head = tunnel("secure.test:443")
    secured = client(sock)
    times.append((time.perf_counter() - begin) * 1000)
    seen.setdefault("alpn", secured.selected_alpn_protocol())
    seen.setdefault("version", secured.version())
    seen.setdefault("issuer", dict(x[0] for x in secured.getpeercert()["issuer"]))
    seen.setdefault("san", secured.getpeercert()["subjectAltName"])
    secured.close()
seen["connect_ms"] = times

sock, head = tunnel("secure.test:443")
secured = client(sock, protocols=("h2", "http/1.1"))
seen["alpn_offered_h2"] = secured.selected_alpn_protocol()
seen["host_mismatch"] = talk(secured, request("other.test"))[:300]
secured.close()

sock, head = tunnel("secure.test:443")
secured = client(sock)
seen["absolute_form"] = talk(secured, b"GET http://secure.test/ HTTP/1.1\r\nHost: secure.test\r\n\r\n")[:300]
secured.close()

sock, head = tunnel("secure.test:443")
try:
    secured = client(sock, name="other.test", trusted=False)
    seen["sni_mismatch"] = talk(secured, request("secure.test"))[:100] or "closed"
except (OSError, ssl.SSLError) as error:
    seen["sni_mismatch"] = "closed " + type(error).__name__

sock, head = tunnel("secure.test:443")
context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
try:
    context.wrap_socket(sock, server_hostname="secure.test")
    seen["no_ca"] = "handshake completed"
except ssl.SSLError as error:
    seen["no_ca"] = "refused: " + str(error)[:80]

sock, head = tunnel("secure.test:443")
sock.sendall(b"GET /plain HTTP/1.1\r\nHost: secure.test\r\n\r\n")
try:
    sock.settimeout(20)
    seen["not_tls"] = sock.recv(4096)[:20].hex() or "closed"
except OSError as error:
    seen["not_tls"] = "closed " + type(error).__name__
sock.close()

with open("/awere/work/seen.json", "w") as out:
    json.dump(seen, out)
open("/awere/work/ready", "w").close()
time.sleep(100)
"""


@pytest.fixture(scope="module")
def image(tmp_path_factory: pytest.TempPathFactory) -> tuple[Store, str]:
    """The test image with an empty system bundle, for the CA to be bound over."""
    base = tmp_path_factory.mktemp("image")
    store = Store(base / "store")
    return store, install_host_image(store, base, bundle=True)


@pytest.fixture(autouse=True)
def image_store(
    image: tuple[Store, str], monkeypatch: pytest.MonkeyPatch
) -> Iterator[None]:
    monkeypatch.setenv("AWERE_IMAGE_STORE", str(image[0].root))
    yield


@pytest.fixture
def authority(tmp_path: Path) -> Authority:
    pytest.importorskip("cryptography")
    return Authority(tmp_path)


def libraries(into: Path) -> Path:
    """The pure-Python client libraries of the test environment, for a sandbox to mount."""
    into.mkdir()
    for name in LIBRARIES:
        try:
            module = __import__(name)
        except ImportError:
            continue  # the host reports `requests` as missing; urllib needs none
        source = Path(module.__file__ or "").parent
        shutil.copytree(
            source, into / name, ignore=shutil.ignore_patterns("__pycache__")
        )
    return into


@pytest.fixture
def secure(authority: Authority) -> Iterator[Destination]:
    server = Destination(tls=authority, names=("secure.test",))
    yield server
    server.close()


def test_clients_reach_an_https_server_through_the_terminated_tunnel(
    tmp_path: Path, image: tuple[Store, str], secure: Destination, authority: Authority
) -> None:
    if landlock_abi() < MINIMUM_ABI:
        pytest.skip(f"the mediator needs Landlock ABI {MINIMUM_ABI}")
    table = RouteTable(
        (
            Route(
                0,
                "secure.test",
                "https",
                "secure.test",
                443,
                address=("127.0.0.1", secure.port),
            ),
        ),
        {"a": (0,)},
    )
    mediator = Mediator(table, trust=authority.pem)
    mediator.start()
    assert "BEGIN CERTIFICATE" in mediator.ca

    async def main() -> tuple[dict[str, Any], list[str]]:
        launcher = LocalProcessLauncher(tmp_path / "attempts")
        spec = launch_spec(
            bundle(tmp_path, HOST),
            image,
            tmp_path,
            listeners=table.listeners("a"),
            trust=mediator.ca,
            read_only=(ReadOnlyData(str(libraries(tmp_path / "pylib")), "pylib"),),
        )
        handle = await launcher.start(spec, bootstrap())
        try:
            mediator.begin("a", "e1")
            mediator.listen("a", handle.listeners)
            await wait_for(handle.scratch / "ready", handle)
            settled = mediator.end("e1", "advanced")
            return json.loads((handle.scratch / "seen.json").read_text()), [
                item.outcome for item in settled
            ]
        finally:
            await handle.terminate()
            await handle.collect()

    try:
        seen, outcomes = run(main())
    finally:
        mediator.shutdown()
    print(json.dumps({k: v for k, v in seen.items() if k != "ca"}, indent=1))
    good = ["/hello?x=1", "secure.test"]
    clients = [
        k
        for k in ("urllib", "requests", "curl", "curl_bundle", "wget", "wget_bundle")
        if k in seen
    ]
    assert {k: seen[k] for k in clients} == {k: good for k in clients}
    assert "urllib" in clients
    assert seen["ca"] == mediator.ca
    assert seen["bundle"] is True
    assert set(seen["ca_variables"].values()) == {"/awere/net/ca.pem"}
    assert seen["no_route"] == ""
    assert seen["wrong_port"] == ""
    assert seen["early_data"] == ""
    assert seen["alpn"] == "http/1.1" == seen["alpn_offered_h2"]
    assert seen["version"] in ("TLSv1.3", "TLSv1.2")
    assert seen["issuer"] == {"commonName": "AWERE attempt CA"}
    assert seen["san"] == [["DNS", "secure.test"]] or seen["san"] == [
        ("DNS", "secure.test")
    ]
    assert seen["host_mismatch"] == ""
    assert seen["absolute_form"] == ""
    assert seen["sni_mismatch"].startswith("closed")
    assert seen["no_ca"].startswith("refused")
    assert seen["not_tls"].startswith(("closed", "1503"))  # reset, EOF or an alert
    assert outcomes.count("ok") == len(clients)
    missing = [k for k in ("requests", "curl", "wget") if k not in seen]
    if missing:  # every client that was there has been checked above
        pytest.skip(f"checked {clients}; not available here: {missing}")


def test_a_launch_in_debug_gets_the_ca_in_a_file_of_the_attempt(tmp_path: Path) -> None:
    import asyncio

    from awere.launch.interface import LaunchSpec

    code = tmp_path / "code"
    code.mkdir()
    host = code / "host"
    host.write_text('#!/bin/sh\nenv > "$PWD/environment"\ntouch ready\nsleep 100\n')
    host.chmod(0o755)

    async def main() -> tuple[str, str]:
        launcher = LocalProcessLauncher(tmp_path / "attempts")
        handle = await launcher.start(
            LaunchSpec(
                launcher="local",
                package_digest="sha256:" + "0" * 64,
                bundle_path=code,
                host=("host",),
                listeners=(PROXY_PORT,),
                trust="-----BEGIN CERTIFICATE-----\nca\n-----END CERTIFICATE-----\n",
            ),
            bootstrap(),
        )
        try:
            await wait_for(handle.scratch / "ready", handle)
            environment = (handle.scratch / "environment").read_text()
            path = [
                line.split("=", 1)[1]
                for line in environment.splitlines()
                if line.startswith("SSL_CERT_FILE=")
            ][0]
            return environment, Path(path).read_text()
        finally:
            await handle.terminate()
            await handle.collect()
            for sock in handle.listeners.values():
                sock.close()

    environment, pem = asyncio.run(main())
    assert "REQUESTS_CA_BUNDLE=" in environment and "CURL_CA_BUNDLE=" in environment
    assert pem.startswith("-----BEGIN CERTIFICATE-----")
