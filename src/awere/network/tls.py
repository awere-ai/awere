"""TLS termination in the parsing process (spec S9 9.7.6).

`Terminator` holds the attempt's certificate authority, generated in memory in the
parsing process: its key is never written, sent or logged, and only the certificate
leaves (the framework puts it at `/awere/net/ca.pem`). A leaf is made for a name on
first use, signed by the authority, with Subject and Authority Key Identifiers (Python
3.14 refuses a chain without them), and lives hours. All leaves share one key, which
signs nothing and is the attempt's own. `ssl` loads a certificate only from a file, so a
leaf is written to the private directory that the framework made for the process, loaded
and unlinked at once.

`cryptography` is a required dependency. `available` says whether it is installed, and
planning refuses an HTTPS route without it (`network_tls_unavailable`).
"""

from __future__ import annotations

import datetime
import ipaddress
import os
import socket
import ssl
import threading
import time
from collections import OrderedDict, deque
from importlib.util import find_spec

CA_NAME = "AWERE attempt CA"
CA_DAYS = 30
LEAF_HOURS = 24
"""A leaf lives a day: an attempt that runs longer re-mints it (`CONTEXT_SECONDS`)."""
CONTEXT_SECONDS = 12 * 3600.0
MAX_CONTEXTS = 256
"""Server contexts kept, the least recently used dropped first: every name of `*` a
sandbox asks for makes one."""
MAX_TIMES = 1024
"""Mint and handshake times kept for the measurements."""
BACKDATE = datetime.timedelta(hours=1)
"""Leaves and the authority begin an hour back, so that a skewed clock does not refuse them."""


def available() -> bool:
    """Whether the `cryptography` package, which the certificate work needs, is installed."""
    return find_spec("cryptography") is not None


class Terminator:
    def __init__(self, scratch: str) -> None:
        """Generate the authority. `scratch` is a private directory of this process."""
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.x509.oid import NameOID

        self._x509, self._hashes, self._serialization = x509, hashes, serialization
        self._oid = NameOID
        self.scratch = scratch
        now = datetime.datetime.now(datetime.UTC)
        self._key = ec.generate_private_key(ec.SECP256R1())
        public = self._key.public_key()
        name = self._name(CA_NAME)
        self._ca = (
            x509.CertificateBuilder()
            .subject_name(name)
            .issuer_name(name)
            .public_key(public)
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - BACKDATE)
            .not_valid_after(now + datetime.timedelta(days=CA_DAYS))
            .add_extension(x509.BasicConstraints(ca=True, path_length=0), True)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(public), False)
            .add_extension(
                x509.KeyUsage(
                    False, False, False, False, False, True, True, False, False
                ),
                True,
            )
            .sign(self._key, hashes.SHA256())
        )
        leaf_key = ec.generate_private_key(ec.SECP256R1())
        self._leaf_public = leaf_key.public_key()
        self._leaf_pem = leaf_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        self.pem = self._ca.public_bytes(serialization.Encoding.PEM).decode("ascii")
        self._contexts: OrderedDict[str, tuple[float, ssl.SSLContext]] = OrderedDict()
        self._lock = threading.Lock()
        self.minted = 0
        self.mint_ns: deque[int] = deque(maxlen=MAX_TIMES)
        """The time of each of the last leaves made, for the measurements of the step."""
        self.handshake_ns: deque[int] = deque(maxlen=MAX_TIMES)

    def _name(self, common: str):  # noqa: ANN202 - a cryptography type, imported late
        return self._x509.Name(
            [self._x509.NameAttribute(self._oid.COMMON_NAME, common)]
        )

    def context(self, host: str, literal: bool = False) -> ssl.SSLContext:
        """The server context of `host`, made on first use. A leaf is made once per
        name and again after `CONTEXT_SECONDS`."""
        with self._lock:
            found = self._contexts.get(host)
            if found is not None and found[0] > time.monotonic():
                self._contexts.move_to_end(host)
                return found[1]
            started = time.perf_counter_ns()
            context = self._mint(host, literal)
            self.mint_ns.append(time.perf_counter_ns() - started)
            self.minted += 1
            self._contexts[host] = (time.monotonic() + CONTEXT_SECONDS, context)
            self._contexts.move_to_end(host)
            while len(self._contexts) > MAX_CONTEXTS:  # the least recently used goes
                self._contexts.popitem(last=False)
            return context

    def _mint(self, host: str, literal: bool) -> ssl.SSLContext:
        x509 = self._x509
        now = datetime.datetime.now(datetime.UTC)
        san = (
            x509.IPAddress(ipaddress.ip_address(host))
            if literal
            else x509.DNSName(host)
        )
        leaf = (
            x509.CertificateBuilder()
            .subject_name(self._name(host))
            .issuer_name(self._ca.subject)
            .public_key(self._leaf_public)
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - BACKDATE)
            .not_valid_after(now + datetime.timedelta(hours=LEAF_HOURS))
            .add_extension(x509.SubjectAlternativeName([san]), False)
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), True)
            .add_extension(
                x509.SubjectKeyIdentifier.from_public_key(self._leaf_public), False
            )
            .add_extension(
                x509.AuthorityKeyIdentifier.from_issuer_public_key(
                    self._key.public_key()
                ),
                False,
            )
            .add_extension(
                x509.ExtendedKeyUsage([x509.ExtendedKeyUsageOID.SERVER_AUTH]), False
            )
            .sign(self._key, self._hashes.SHA256())
        )
        pem = leaf.public_bytes(self._serialization.Encoding.PEM) + self._leaf_pem
        path = os.path.join(self.scratch, f"leaf-{self.minted}.pem")
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(descriptor, "wb") as out:
                out.write(pem)
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.minimum_version = ssl.TLSVersion.TLSv1_2
            context.load_cert_chain(path)
        finally:
            os.unlink(path)
        context.set_alpn_protocols(["http/1.1"])
        context.sni_callback = _record_name
        return context

    def terminate(
        self, sock: socket.socket, host: str, literal: bool, seconds: float
    ) -> ssl.SSLSocket:
        """Complete TLS with `sock` as `host`, ALPN `http/1.1` only, and check that the
        client's SNI is `host` (none for an address literal).

        Raises:
            OSError: the handshake failed, timed out or named another server.
        """
        context = self.context(host, literal)
        sock.settimeout(seconds)
        started = time.perf_counter_ns()
        secured = context.wrap_socket(sock, server_side=True)
        self.handshake_ns.append(time.perf_counter_ns() - started)
        asked = getattr(secured, "requested_name", None)
        if asked is not None:
            asked = asked.lower().rstrip(".")
        if (not literal and asked != host) or (literal and asked is not None):
            secured.close()
            raise ssl.SSLError(f"SNI {asked!r} is not the authority {host!r}")
        if secured.selected_alpn_protocol() not in (None, "http/1.1"):
            secured.close()
            raise ssl.SSLError("ALPN other than http/1.1")
        return secured


def _record_name(sock: ssl.SSLObject, name: str | None, _: ssl.SSLContext) -> None:
    """Keep the server name that the client asked for, to compare after the handshake.
    The socket is the `SSLSocket` that wraps the connection."""
    setattr(sock, "requested_name", name)  # noqa: B010
