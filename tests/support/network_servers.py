"""Destinations on loopback for the mediator's tests: an HTTP server of the standard
library that answers each request with what it received, as JSON, over plain HTTP or
over TLS with a certificate of a test CA made here."""

from __future__ import annotations

import datetime
import ipaddress
import json
import ssl
import threading
import time
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

type Part = tuple[float, bytes | Callable[[], None]]
"""A part of a streamed answer: a pause in seconds, then bytes to send, or a call."""
type Answer = Callable[
    [dict[str, object]], tuple[int, list[tuple[str, str]], bytes | list[Part]]
]


class Receipts:
    """The chunks a client has received, for a destination that sends its next part
    only once the last one has reached the client: the parts cannot be merged into
    one segment however late the mediator reads them."""

    def __init__(self) -> None:
        self.count = 0
        self.changed = threading.Condition()

    def received(self, count: int) -> None:
        with self.changed:
            self.count = count
            self.changed.notify_all()

    def wait(self, count: int) -> None:
        with self.changed:
            self.changed.wait_for(lambda: self.count >= count, 20)

    def release(self) -> None:
        """Lets every part go: for the end of a test that failed before its client
        received them."""
        self.received(1 << 30)

    def after(self, parts: list[bytes]) -> list[Part]:
        """`parts`, each after the client has received as many chunks as went before."""
        gated: list[Part] = []
        for index, part in enumerate(parts):
            if index:
                gated.append((0.0, lambda index=index: self.wait(index)))
            gated.append((0.0, part))
        return gated


def echo(seen: dict[str, object]) -> tuple[int, list[tuple[str, str]], bytes]:
    return 200, [("content-type", "application/json")], json.dumps(seen).encode()


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    answer: Answer = staticmethod(echo)  # type: ignore[assignment]

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return

    def _any(self) -> None:
        length = int(self.headers.get("content-length", "0"))
        body = self.rfile.read(length) if length else b""
        seen: dict[str, object] = {
            "method": self.command,
            "path": self.path,
            "headers": [[k.lower(), v] for k, v in self.headers.items()],
            "body": body.decode("latin-1"),
        }
        status, headers, data = type(self).answer(seen)
        self.send_response(status)
        for name, value in headers:
            self.send_header(name, value)
        if isinstance(data, list):
            self._stream(headers, data)
            return
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _stream(self, headers: list[tuple[str, str]], parts: list[Part]) -> None:
        """A body sent in parts over time: chunked, one chunk a part, or ended by the
        close of the connection when `headers` say `connection: close`."""
        closing = ("connection", "close") in [(k.lower(), v) for k, v in headers]
        if not closing:
            self.send_header("transfer-encoding", "chunked")
        self.end_headers()
        self.wfile.flush()
        for pause, part in parts:
            time.sleep(pause)
            if not isinstance(part, bytes):
                part()
                continue
            self.wfile.write(part if closing else b"%x\r\n%s\r\n" % (len(part), part))
            self.wfile.flush()
        if closing:
            self.close_connection = True
        else:
            self.wfile.write(b"0\r\n\r\n")

    do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = _any


class Destination:
    """A threaded server on 127.0.0.1; with `tls`, a certificate for `names`."""

    def __init__(
        self,
        answer: Answer = echo,
        *,
        tls: Authority | None = None,
        names: tuple[str, ...] = (),
    ) -> None:
        handler = type("Handler", (_Handler,), {"answer": staticmethod(answer)})
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.server.daemon_threads = True
        if tls is not None:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(*tls.leaf(names))
            self.server.socket = context.wrap_socket(
                self.server.socket, server_side=True
            )
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


class Authority:
    """A test CA in `directory`: its certificate as PEM, and leaves on demand."""

    def __init__(self, directory: Path) -> None:
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.x509.oid import NameOID

        self.directory = directory
        self.key = ec.generate_private_key(ec.SECP256R1())
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "awere test CA")])
        now = datetime.datetime.now(datetime.UTC)
        public = self.key.public_key()
        self.certificate = (
            x509.CertificateBuilder()
            .subject_name(name)
            .issuer_name(name)
            .public_key(public)
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(minutes=5))
            .not_valid_after(now + datetime.timedelta(hours=2))
            .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
            .add_extension(
                x509.KeyUsage(
                    False, False, False, False, False, True, True, False, False
                ),
                critical=True,
            )
            .add_extension(
                x509.SubjectKeyIdentifier.from_public_key(public), critical=False
            )
            .sign(self.key, hashes.SHA256())
        )
        from cryptography.hazmat.primitives.serialization import Encoding

        self.pem = self.certificate.public_bytes(Encoding.PEM).decode()

    def leaf(self, names: tuple[str, ...]) -> tuple[str, str]:
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

        key = ec.generate_private_key(ec.SECP256R1())
        now = datetime.datetime.now(datetime.UTC)
        alternatives: list[x509.GeneralName] = []
        for item in names:
            try:
                alternatives.append(x509.IPAddress(ipaddress.ip_address(item)))
            except ValueError:
                alternatives.append(x509.DNSName(item))
        certificate = (
            x509.CertificateBuilder()
            .subject_name(
                x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, names[0])])
            )
            .issuer_name(self.certificate.subject)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(minutes=5))
            .not_valid_after(now + datetime.timedelta(hours=1))
            .add_extension(x509.SubjectAlternativeName(alternatives), critical=False)
            .add_extension(
                x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False
            )
            .add_extension(
                x509.AuthorityKeyIdentifier.from_issuer_public_key(
                    self.key.public_key()
                ),
                critical=False,
            )
            .add_extension(
                x509.SubjectKeyIdentifier.from_public_key(key.public_key()),
                critical=False,
            )
            .sign(self.key, hashes.SHA256())
        )
        chain = self.directory / f"leaf-{names[0]}.pem"
        secret = self.directory / f"leaf-{names[0]}.key"
        chain.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
        secret.write_bytes(
            key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
        )
        return str(chain), str(secret)
