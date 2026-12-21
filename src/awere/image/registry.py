"""Pulling an image from a registry (Docker registry v2 / OCI distribution), by digest,
with the standard library only: anonymous access or the token flow, no login (S9 9.4.9).

Every byte is checked against the digest that named it before it is used. The bearer
token goes only to the registry host. Redirects to another host (registries send blobs
to a CDN) are followed without it. Plain http is allowed for a loopback registry alone. Token services and redirects use only public addresses, except with a loopback
registry. One deadline covers all network operations of a pull.
"""

from __future__ import annotations

import hashlib
import http.client
import ipaddress
import re
import socket
import ssl
import threading
import time
import urllib.parse
from collections.abc import Callable, Sequence
from concurrent.futures import Future
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, NoReturn

from awere.base.canonical import parse_json_bytes
from awere.image.errors import IMPORT_FIX, fail
from awere.image.oci import (
    INDEX_TYPES,
    JSON_LIMIT,
    MANIFEST_TYPES,
    Descriptor,
    Manifest,
    check_digest,
    parse_manifest,
)
from awere.image.stream import CHUNK

DOCKER_HUB = "registry-1.docker.io"
TIMEOUT = 60.0
PULL_SECONDS = 600.0
MAX_REDIRECTS = 5
_COMPONENT = r"[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*"
_REPOSITORY = re.compile(rf"{_COMPONENT}(?:/{_COMPONENT})*")
_HOST = re.compile(r"(?:[A-Za-z0-9.-]+|\[[0-9A-Fa-f:]+\])(?::[0-9]{1,5})?")
_TAG = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]{0,127}")


def _loopback(host: str | None) -> bool:
    if host is None:
        return False
    if host in ("localhost", "localhost."):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


@dataclass(frozen=True, slots=True)
class Reference:
    """`[HOST/]REPOSITORY[:TAG]@sha256:HEX`; the tag, if any, is ignored."""

    host: str
    repository: str
    digest: str

    @property
    def registry_host(self) -> str:
        """The HTTP registry authority, including its port when given."""
        return DOCKER_HUB if self.host == "docker.io" else self.host

    @property
    def loopback(self) -> bool:
        """Whether the registry is on this machine, where http is allowed."""
        return _loopback(urllib.parse.urlsplit("//" + self.host).hostname)

    def __str__(self) -> str:
        return f"{self.host}/{self.repository}@{self.digest}"


def parse_reference(text: str) -> Reference:
    """Read `text`; a name without a registry host is on Docker Hub (a name without a
    slash there is in `library/`). A reference without a digest is refused: the digest is
    the identity."""
    name, at, digest = text.partition("@")
    if not at:
        fail(
            "image_digest_invalid",
            "reading the image reference",
            f"{text[:100]!r} has no `@sha256:` digest",
            "name the image by digest: REFERENCE@sha256:<hex> of one platform's manifest",
        )
    check_digest(digest)
    first, slash, rest = name.partition("/")
    if slash and ("." in first or ":" in first or first == "localhost"):
        host, path = first, rest
    else:
        host, path = "docker.io", name
    path, colon, tag = path.partition(":")
    if (colon and _TAG.fullmatch(tag) is None) or _REPOSITORY.fullmatch(path) is None:
        fail(
            "image_digest_invalid",
            "reading the image reference",
            f"{text[:100]!r} is not a repository name",
            "write [HOST/]NAME[:TAG]@sha256:<hex> with a lowercase NAME",
        )
    if _HOST.fullmatch(host) is None:
        fail(
            "image_digest_invalid",
            "reading the image reference",
            f"{host[:100]!r} is not a registry host",
            "write [HOST/]NAME[:TAG]@sha256:<hex>",
        )
    if host in ("docker.io", "index.docker.io", "registry-1.docker.io"):
        host = "docker.io"
        if "/" not in path:
            path = "library/" + path
    return Reference(host, path, digest)


def _unavailable(reference: Reference, why: str) -> NoReturn:
    fail(
        "image_unavailable",
        f"fetching {reference}",
        why,
        IMPORT_FIX + " (registries that need a login are reached this way)",
    )


def _public_address(address: str) -> bool:
    ip = ipaddress.ip_address(address)
    if isinstance(ip, ipaddress.IPv6Address):
        embedded = ip.ipv4_mapped or ip.sixtofour
        if ip in ipaddress.IPv6Network("64:ff9b::/96"):
            embedded = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
        if embedded is not None:
            ip = embedded
    return ip.is_global and not ip.is_multicast and not ip.is_reserved


def _interrupt(sock: socket.socket) -> None:
    with suppress(OSError):
        sock.shutdown(socket.SHUT_RDWR)


class _RegistryConnection(http.client.HTTPConnection):
    def __init__(
        self,
        authority: str,
        host: str,
        https: bool,
        dial: Callable[[], socket.socket],
        context: ssl.SSLContext | None,
    ) -> None:
        self.default_port = 443 if https else 80
        super().__init__(authority)
        self._registry_dial = dial
        self._tls_host = host
        if https and context is None:
            context = ssl.create_default_context()
            # Some distributions leave the lowest version to the system's OpenSSL settings.
            context.minimum_version = ssl.TLSVersion.TLSv1_2
            context.set_alpn_protocols(["http/1.1"])
            context.post_handshake_auth = True
        self._tls_context = context if https else None

    def connect(self) -> None:
        # Every connection, including any reconnect by http.client, uses checked
        # addresses. The original host supplies the TLS identity and Host header.
        sock = self._registry_dial()
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            if self._tls_context is not None:
                sock = self._tls_context.wrap_socket(
                    sock, server_hostname=self._tls_host
                )
        except BaseException:
            sock.close()
            raise
        self.sock = sock


class _Response:
    def __init__(
        self,
        response: http.client.HTTPResponse,
        connection: http.client.HTTPConnection,
        timer: threading.Timer,
        client: Client,
    ) -> None:
        self.response = response
        self.connection = connection
        self.timer = timer
        self.client = client

    def read(self, size: int) -> bytes:
        try:
            self.client.remaining()
            data = self.response.read(size)
        except (OSError, http.client.HTTPException) as error:
            self.client.remaining()
            _unavailable(self.client.reference, f"reading the response failed: {error}")
        self.client.remaining()
        return data

    def close(self) -> None:
        self.timer.cancel()
        self.response.close()
        self.connection.close()


class Client:
    """A registry client for one repository."""

    def __init__(
        self, reference: Reference, context: ssl.SSLContext | None = None
    ) -> None:
        self.reference = reference
        self._context = context
        self._token: str | None = None
        self._deadline = time.monotonic() + PULL_SECONDS
        self._base = (
            "http" if reference.loopback else "https",
            reference.registry_host,
        )

    # -- requests ---------------------------------------------------------------------

    def remaining(self) -> float:
        seconds = self._deadline - time.monotonic()
        if seconds <= 0:
            _unavailable(self.reference, "the image pull exceeded its overall deadline")
        return seconds

    def _dial(
        self, host: str, port: int, *, public_only: bool, loopback_only: bool
    ) -> socket.socket:
        # getaddrinfo has no timeout. The resolver can finish on its own if the
        # pull times out, without opening any connection after the deadline.
        found: Future[
            Sequence[
                tuple[
                    int,
                    int,
                    int,
                    str,
                    tuple[str, int] | tuple[str, int, int, int] | tuple[int, bytes],
                ]
            ]
        ] = Future()

        def resolve() -> None:
            try:
                found.set_result(
                    socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
                )
            except Exception as error:
                found.set_exception(error)

        threading.Thread(target=resolve, daemon=True).start()
        try:
            addresses = found.result(timeout=self.remaining())
        except TimeoutError:
            _unavailable(self.reference, "the image pull exceeded its overall deadline")
        if public_only and any(
            not _public_address(str(addr[4][0])) for addr in addresses
        ):
            _unavailable(
                self.reference,
                f"the token or redirect host {host!r} resolves to a non-public address",
            )
        if loopback_only and any(
            not ipaddress.ip_address(addr[4][0]).is_loopback for addr in addresses
        ):
            _unavailable(
                self.reference, f"the HTTP host {host!r} resolves outside loopback"
            )

        # Connect to the checked addresses. TLS and HTTP still use the original
        # host name for certificate verification, SNI and the Host header.
        failure = OSError(f"no addresses for {host}")
        for family, kind, protocol, _, address in addresses:
            sock = socket.socket(family, kind, protocol)
            connected = False
            try:
                sock.settimeout(min(TIMEOUT, self.remaining()))
                sock.connect(address)
                sock.settimeout(min(TIMEOUT, self.remaining()))
                connected = True
                return sock
            except OSError as error:
                failure = error
            finally:
                if not connected:
                    sock.close()
        raise failure

    def _connect(
        self, parts: urllib.parse.SplitResult, *, public_only: bool
    ) -> http.client.HTTPConnection:
        host = parts.hostname
        assert host is not None
        https = parts.scheme == "https"
        port = parts.port
        if port is None:
            port = 443 if https else 80
        return _RegistryConnection(
            parts.netloc,
            host,
            https,
            lambda: self._dial(
                host, port, public_only=public_only, loopback_only=not https
            ),
            self._context,
        )

    def _get(self, url: str, headers: dict[str, str], *, registry: bool) -> _Response:
        """GET a registry, token or redirect URL under the pull's deadline."""
        for hop in range(MAX_REDIRECTS + 1):
            try:
                parts = urllib.parse.urlsplit(url)
                port = parts.port
            except ValueError:
                _unavailable(
                    self.reference, f"the URL {url[:100]!r} has an invalid authority"
                )
            if (
                parts.scheme not in ("http", "https")
                or not parts.hostname
                or parts.username is not None
                or port == 0
            ):
                _unavailable(
                    self.reference, f"the URL {url[:100]!r} is not a valid http(s) URL"
                )
            if parts.scheme == "http" and (
                not self.reference.loopback or not _loopback(parts.hostname)
            ):
                _unavailable(self.reference, "a redirect or token URL is not https")
            direct = registry and hop == 0
            sent = dict(headers)
            if registry and parts.netloc == self._base[1] and self._token is not None:
                sent["Authorization"] = "Bearer " + self._token
            connection = self._connect(
                parts, public_only=not direct and not self.reference.loopback
            )
            target = parts.path + ("?" + parts.query if parts.query else "")
            timer = None
            try:
                connection.connect()
                sock = connection.sock
                assert sock is not None
                # A socket timeout alone allows a server to keep the request
                # alive by trickling bytes. Interrupt even an in-progress read.
                timer = threading.Timer(self.remaining(), _interrupt, (sock,))
                timer.daemon = True
                timer.start()
                connection.request("GET", target or "/", headers=sent)
                response = connection.getresponse()
                self.remaining()
            except BaseException as error:
                if timer is not None:
                    timer.cancel()
                connection.close()
                if isinstance(error, (OSError, http.client.HTTPException)):
                    self.remaining()
                    _unavailable(
                        self.reference, f"the registry cannot be reached: {error}"
                    )
                raise
            result = _Response(response, connection, timer, self)
            if response.status in (301, 302, 303, 307, 308):
                location = response.getheader("Location")
                result.close()
                if not location:
                    _unavailable(self.reference, "a redirect has no location")
                try:
                    url = urllib.parse.urljoin(url, location)
                    registry = (
                        registry and parts.netloc == urllib.parse.urlsplit(url).netloc
                    )
                except ValueError:
                    _unavailable(self.reference, "a redirect has an invalid location")
                continue
            return result
        _unavailable(self.reference, "too many redirects")

    def _request(self, path: str, headers: dict[str, str]) -> _Response:
        url = f"{self._base[0]}://{self._base[1]}/v2/{self.reference.repository}/{path}"
        result = self._get(url, headers, registry=True)
        if result.response.status == 401 and self._token is None:
            challenge = result.response.getheader("WWW-Authenticate", "")
            result.close()
            self._authenticate(challenge)
            result = self._get(url, headers, registry=True)
        if result.response.status != 200:
            status = result.response.status
            result.close()
            if status in (401, 403):
                _unavailable(
                    self.reference,
                    "the registry wants a login or refuses anonymous pulls",
                )
            _unavailable(
                self.reference, f"the registry answered {status} for {path[:90]}"
            )
        return result

    def _authenticate(self, challenge: str) -> None:
        scheme, _, rest = challenge.partition(" ")
        if scheme.lower() != "bearer":
            _unavailable(
                self.reference,
                "the registry wants a login (only anonymous and token access are tried)",
            )
        fields = dict(re.findall(r'(\w+)="([^"]*)"', rest))
        realm = fields.get("realm")
        if not realm:
            _unavailable(self.reference, "the token challenge has no realm")
        query = {"scope": f"repository:{self.reference.repository}:pull"}
        if "service" in fields:
            query["service"] = fields["service"]
        url = realm + ("&" if "?" in realm else "?") + urllib.parse.urlencode(query)
        result = self._get(url, {"Accept": "application/json"}, registry=False)
        try:
            if result.response.status != 200:
                _unavailable(
                    self.reference,
                    f"the token service answered {result.response.status}",
                )
            body = result.read(JSON_LIMIT + 1)
        finally:
            result.close()
        try:
            document = parse_json_bytes(body)
            if not isinstance(document, dict):
                raise ValueError("not an object")
            token = document.get("token") or document.get("access_token")
        except ValueError:
            token = None
        if not isinstance(token, str) or not token:
            _unavailable(self.reference, "the token service gave no token")
        self._token = token

    # -- content ----------------------------------------------------------------------

    def manifest(self) -> Manifest:
        """The manifest of the reference's digest, checked against it. An index is
        refused."""
        accept = ", ".join((*MANIFEST_TYPES, *INDEX_TYPES))
        result = self._request(f"manifests/{self.reference.digest}", {"Accept": accept})
        try:
            raw = result.read(JSON_LIMIT + 1)
        finally:
            result.close()
        return parse_manifest(raw, self.reference.digest)

    def download(
        self,
        descriptor: Descriptor,
        target: Path,
        on_bytes: Callable[[int], None] | None = None,
    ) -> None:
        """Write the blob to `target`, refusing more bytes than the descriptor states."""
        result = self._request(f"blobs/{descriptor.digest}", {})
        digest = hashlib.sha256()
        total = 0
        try:
            with target.open("wb") as out:
                while chunk := result.read(CHUNK):
                    total += len(chunk)
                    if total > descriptor.size:
                        fail(
                            "image_digest_mismatch",
                            f"fetching {descriptor.digest}",
                            f"the blob is longer than the {descriptor.size} bytes the"
                            " manifest states",
                            "do not use this registry's answer",
                        )
                    digest.update(chunk)
                    out.write(chunk)
                    if on_bytes is not None:
                        on_bytes(len(chunk))
        except (OSError, http.client.HTTPException) as error:
            _unavailable(self.reference, f"downloading a blob failed: {error}")
        finally:
            result.close()
        if (
            total != descriptor.size
            or "sha256:" + digest.hexdigest() != descriptor.digest
        ):
            fail(
                "image_digest_mismatch",
                f"fetching {descriptor.digest}",
                f"the blob has {total} bytes hashing to sha256:{digest.hexdigest()}",
                "try again; if it persists the registry's content is not the image",
            )


class DownloadedBlobs:
    """The blobs of a pulled image, in files of a scratch directory."""

    def __init__(self, directory: Path, client: Client, manifest: Manifest) -> None:
        self._directory = directory
        self._client = client
        self._manifest = manifest

    def fetch_all(self, on_bytes: Callable[[int], None] | None = None) -> None:
        """Download the configuration and every layer."""
        for descriptor in (self._manifest.config, *self._manifest.layers):
            target = self._directory / descriptor.digest.replace(":", "-")
            if not target.exists():
                self._client.download(descriptor, target, on_bytes)
            elif on_bytes is not None:
                # The declared total includes each reference to an already fetched blob.
                on_bytes(descriptor.size)

    def open(self, descriptor: Descriptor) -> BinaryIO:
        """The downloaded blob."""
        return (self._directory / descriptor.digest.replace(":", "-")).open("rb")
