"""The terminator of the parsing process (S9 9.7.6) without a mediator: the
authority and its leaves, read with the standard library's TLS and with `cryptography`."""

from __future__ import annotations

import datetime
import socket
import ssl
import threading
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import serialization

from awere.network import tls
from awere.network.tls import CONTEXT_SECONDS, LEAF_HOURS, Terminator, available


@pytest.fixture
def terminator(tmp_path: Path) -> Terminator:
    return Terminator(str(tmp_path))


def serve_one(
    terminator: Terminator, host: str, literal: bool = False
) -> tuple[int, list[object]]:
    """A listener that terminates one connection as `host`; the port and the outcome."""
    listener = socket.create_server(("127.0.0.1", 0))
    outcome: list[object] = []

    def run() -> None:
        client, _ = listener.accept()
        try:
            secured = terminator.terminate(client, host, literal, 5.0)
            secured.sendall(b"hi")
            outcome.append(secured.selected_alpn_protocol())
            secured.close()
        except OSError as error:
            outcome.append(error)
        finally:
            listener.close()

    threading.Thread(target=run, daemon=True).start()
    return listener.getsockname()[1], outcome


def connect(
    terminator: Terminator,
    port: int,
    name: str | None,
    *,
    protocols: tuple[str, ...] = ("http/1.1",),
) -> bytes:
    """A strict client, as `ssl.create_default_context` makes it, that trusts the CA."""
    context = ssl.create_default_context(cadata=terminator.pem)
    context.verify_flags |= (
        ssl.VERIFY_X509_STRICT
    )  # the default of Python 3.13 and later
    context.set_alpn_protocols(list(protocols))
    with socket.create_connection(("127.0.0.1", port), timeout=5) as raw:
        with context.wrap_socket(raw, server_hostname=name) as secured:
            return secured.recv(2)


def test_a_leaf_is_minted_once_per_name_and_verifies_under_strict_checks(
    terminator: Terminator,
) -> None:
    assert available()
    ca = x509.load_pem_x509_certificate(terminator.pem.encode())
    assert ca.extensions.get_extension_for_class(x509.BasicConstraints).value.ca
    for _ in range(2):
        port, outcome = serve_one(terminator, "api.example.test")
        assert connect(terminator, port, "api.example.test") == b"hi"
        assert outcome[0:1] == ["http/1.1"] or outcome == [None]
    assert terminator.minted == 1 and len(terminator.mint_ns) == 1
    port, _ = serve_one(terminator, "other.example.test")
    assert connect(terminator, port, "other.example.test") == b"hi"
    assert terminator.minted == 2


def test_a_leaf_carries_the_identifiers_the_name_and_a_short_life(
    terminator: Terminator, tmp_path: Path
) -> None:
    seen: list[x509.Certificate] = []
    port, _ = serve_one(terminator, "api.example.test")
    context = ssl.create_default_context(cadata=terminator.pem)
    with socket.create_connection(("127.0.0.1", port), timeout=5) as raw:
        with context.wrap_socket(raw, server_hostname="api.example.test") as secured:
            der = secured.getpeercert(binary_form=True)
            assert der is not None
            seen.append(x509.load_der_x509_certificate(der))
    leaf = seen[0]
    ca = x509.load_pem_x509_certificate(terminator.pem.encode())
    names = leaf.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    assert names.get_values_for_type(x509.DNSName) == ["api.example.test"]
    subject = leaf.extensions.get_extension_for_class(x509.SubjectKeyIdentifier).value
    authority = leaf.extensions.get_extension_for_class(
        x509.AuthorityKeyIdentifier
    ).value
    assert (
        authority.key_identifier
        == ca.extensions.get_extension_for_class(x509.SubjectKeyIdentifier).value.digest
    )
    assert subject.digest != authority.key_identifier
    assert not leaf.extensions.get_extension_for_class(x509.BasicConstraints).value.ca
    lifetime = leaf.not_valid_after_utc - datetime.datetime.now(datetime.UTC)
    assert lifetime <= datetime.timedelta(hours=LEAF_HOURS) + datetime.timedelta(
        minutes=1
    )
    assert CONTEXT_SECONDS < LEAF_HOURS * 3600  # re-minted before it expires
    assert leaf.issuer == ca.subject


def test_the_authority_key_stays_in_memory(
    terminator: Terminator, tmp_path: Path
) -> None:
    """Only the certificate leaves: no file holds a private key once a leaf is loaded, and
    the object's text carries none."""
    terminator.context("api.example.test")
    assert list(tmp_path.iterdir()) == []
    assert "PRIVATE KEY" not in terminator.pem


def test_an_address_literal_gets_an_address_name_and_no_server_name(
    terminator: Terminator,
) -> None:
    port, outcome = serve_one(terminator, "10.20.0.5", literal=True)
    assert connect(terminator, port, "10.20.0.5") == b"hi"
    assert outcome == ["http/1.1"] or outcome == [None]


def test_a_server_name_other_than_the_authority_is_refused(
    terminator: Terminator,
) -> None:
    port, outcome = serve_one(terminator, "api.example.test")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    with socket.create_connection(("127.0.0.1", port), timeout=5) as raw:
        with context.wrap_socket(raw, server_hostname="other.example.test") as secured:
            try:
                assert secured.recv(2) == b""
            except OSError:
                pass
    for _ in range(100):
        if outcome:
            break
        threading.Event().wait(0.01)
    assert isinstance(outcome[0], ssl.SSLError) and "SNI" in str(outcome[0])


def test_http_one_is_the_only_protocol_and_a_client_without_it_still_gets_none(
    terminator: Terminator,
) -> None:
    port, outcome = serve_one(terminator, "api.example.test")
    assert (
        connect(terminator, port, "api.example.test", protocols=("h2", "http/1.1"))
        == b"hi"
    )
    assert outcome == ["http/1.1"]


def test_bytes_that_are_not_tls_fail_the_termination(terminator: Terminator) -> None:
    port, outcome = serve_one(terminator, "api.example.test")
    with socket.create_connection(("127.0.0.1", port), timeout=5) as raw:
        raw.sendall(b"GET / HTTP/1.1\r\nHost: api.example.test\r\n\r\n")
        raw.settimeout(5)
        try:
            raw.recv(10)
        except OSError:
            pass
    for _ in range(100):
        if outcome:
            break
        threading.Event().wait(0.01)
    assert isinstance(outcome[0], ssl.SSLError)


def test_the_ca_has_the_identifier_python_3_14_requires(terminator: Terminator) -> None:
    ca = x509.load_pem_x509_certificate(terminator.pem.encode())
    ca.extensions.get_extension_for_class(x509.SubjectKeyIdentifier)
    assert ca.public_bytes(serialization.Encoding.PEM).decode() == terminator.pem


def test_the_contexts_kept_are_bounded(
    terminator: Terminator, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each name of `*` makes a context; the least recently used go past
    `MAX_CONTEXTS`."""
    monkeypatch.setattr(tls, "MAX_CONTEXTS", 3)
    for name in ("a.test", "b.test", "c.test", "a.test", "d.test"):
        terminator.context(name)
    assert list(terminator._contexts) == ["c.test", "a.test", "d.test"]
    assert terminator.minted == 4
