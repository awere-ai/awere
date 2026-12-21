"""The network of a component (spec S2 2.3 item 11, S9 9.6).

A component declares the names it reaches as `network = (sdk.Need(...), ...)` on its
class; a declaration grants nothing, and the run spec binds each name to a route. A key
that the mediator puts into a request is an `sdk.Mediated` of its need: the position in
the request where the placeholder sits and where the program reads the placeholder.

`ctx.fetch` reaches the sandbox's proxy listener in absolute form: in a synchronous
handler it blocks and returns `Fetched` for a marked, untagged request. In a coroutine
handler it sends a marked, tagged request and returns `Fetching`, whose await takes
the reply. The task loop refuses ordinary client sockets. The httpx and httpx2
transports adapt the respective contexts.
A restore re-executes an open task, and its fetches are answered again from the
checkpoint's replay list (S7 7.12.5); the task log holds no network result.
"""

from __future__ import annotations

import http.client
import os
import re
import socket
from collections.abc import Callable, Generator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

from awere_sdk._errors import AuthorError, NetworkError
from awere_sdk.canonical import JsonValue, parse_json_bytes

PROXY_VARIABLE = "HTTP_PROXY"
"""Where the launcher names the proxy listener of a sandbox with routes (S9 9.6.4)."""
MARK_HEADER = "awere-mark"
TASK_HEADER = "awere-task"
"""The tag of a `ctx.fetch` request: its task and sequence number (S9 9.6.8)."""
TAKE_METHOD = "TAKE"
"""The request that takes the reply of a tagged request (S9 9.6.8)."""
METHODS = frozenset(
    {"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"}
)  # fmt: skip


@dataclass(frozen=True)
class Mediated:
    """A credential the mediator inserts into a request.

    The client sends the provided placeholder in the credential's position.

    Args:
        name: Credential need name.
        header: Name of the header carrying the placeholder.
        prefix: Optional text before the placeholder in the header.
        query: Name of the query parameter carrying the placeholder.
        body: JSON pointer to the placeholder in the request body.
        environment: Name of the variable that provides the placeholder.
        file: Path from which to read the placeholder.

    Raises:
        AuthorError: If there is no name, if the request position is
            invalid, or if there is no unique source for the placeholder.
            Supply exactly one position and exactly one source.
    """

    name: str
    header: str | None = field(default=None, kw_only=True)
    prefix: str | None = field(default=None, kw_only=True)
    query: str | None = field(default=None, kw_only=True)
    body: str | None = field(default=None, kw_only=True)
    environment: str | None = field(default=None, kw_only=True)
    file: str | None = field(default=None, kw_only=True)

    def __post_init__(self) -> None:
        what = f"sdk.Mediated({self.name!r})"
        if not isinstance(self.name, str) or not self.name:
            raise AuthorError(f"{what}: the need's name is a nonempty text")
        places = [p for p in (self.header, self.query, self.body) if p is not None]
        if len(places) != 1 or (self.prefix is not None and self.header is None):
            raise AuthorError(
                f"{what}: the position is one of header (with an optional prefix),"
                " query or body"
            )
        if not all(isinstance(p, str) and p for p in places) or not isinstance(
            self.prefix, str | None
        ):
            raise AuthorError(f"{what}: a position is a nonempty text")
        if self.body is not None and not self.body.startswith("/"):
            raise AuthorError(
                f"{what}: body is a JSON pointer into the request body, such as"
                " '/api_key'"
            )
        sources = [s for s in (self.environment, self.file) if s is not None]
        if len(sources) != 1 or not isinstance(sources[0], str) or not sources[0]:
            raise AuthorError(
                f"{what}: the program reads the placeholder from one environment"
                " variable or one file (environment= or file=)"
            )

    def document(self) -> dict[str, JsonValue]:
        """The need in the manifest's `network` (`{name, position, placeholder}`)."""
        position: dict[str, JsonValue] = {}
        if self.header is not None:
            position["header"] = self.header
            if self.prefix is not None:
                position["prefix"] = self.prefix
        elif self.query is not None:
            position["query"] = self.query
        else:
            position["body"] = self.body
        placeholder: dict[str, JsonValue] = (
            {"environment": self.environment}
            if self.environment is not None
            else {"file": self.file}
        )
        return {"name": self.name, "position": position, "placeholder": placeholder}


@dataclass(frozen=True)
class Need:
    """A network route required or optionally used by a component.

    Args:
        name: Literal host, wildcard `"*"` or symbolic name for a bound route.
        optional: Whether the component can run without a route.
        credentials: Credential needs mediated on this route.
        bound: Whether the run spec binds a symbolic name to a host route.
            Such a name begins with an ASCII letter and contains only
            ASCII letters, digits, underscores and hyphens.

    Raises:
        AuthorError: If the name or declaration options are invalid.
    """

    name: str
    optional: bool = field(default=False, kw_only=True)
    credentials: tuple[Mediated, ...] = field(default=(), kw_only=True)
    bound: bool = field(default=False, kw_only=True)

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name:
            raise AuthorError(f"sdk.Need({self.name!r}): the name is a nonempty text")
        if not isinstance(self.bound, bool):
            raise AuthorError(f"sdk.Need({self.name!r}): bound is True or False")
        if self.bound and re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*", self.name) is None:
            raise AuthorError(f"sdk.Need({self.name!r}): a bound name is a Name")
        if not isinstance(self.optional, bool):
            raise AuthorError(f"sdk.Need({self.name!r}): optional is True or False")
        if not isinstance(self.credentials, tuple) or not all(
            isinstance(c, Mediated) for c in self.credentials
        ):
            raise AuthorError(
                f"sdk.Need({self.name!r}): credentials is a tuple of sdk.Mediated"
            )

    def document(self) -> dict[str, JsonValue]:
        """The need in the manifest's `network`."""
        result: dict[str, JsonValue] = {"name": self.name}
        if self.optional:
            result["optional"] = True
        if self.bound:
            result["bound"] = True
        if self.credentials:
            result["credentials"] = [c.document() for c in self.credentials]
        return result


_KEY_HEADERS = frozenset({"authorization", "x-api-key", "api-key", "x-goog-api-key"})
_KEY_QUERY = frozenset({"key", "api_key", "apikey", "access_token", "token"})


class CredentialPlacement:
    """Place only declared placeholders, before either the Driver or proxy sees a request."""

    def __init__(self, needs: tuple[Need, ...], bindings: Mapping[str, str]) -> None:
        self.needs: dict[str, list[Mediated]] = {}
        for need in needs:
            host = bindings.get(need.name) if need.bound else need.name
            credentials = [
                credential for credential in need.credentials if credential.body is None
            ]
            if host and host != "*" and credentials:
                self.needs.setdefault(host.lower().rstrip("."), []).extend(credentials)
        self.files: dict[Mediated, str] = {}

    def _read(self, need: Mediated, scratch: Path | None) -> str | None:
        if need.environment is not None:
            return os.environ.get(need.environment) or None
        if need not in self.files:
            assert need.file is not None
            try:
                value = ((scratch or Path.cwd()) / need.file).read_bytes().decode()
            except (OSError, ValueError):
                return None
            if not value:
                return None
            self.files[need] = value
        return self.files[need]

    def place(
        self, url: str, headers: Headers | None, scratch: Path | None
    ) -> tuple[str, Headers | None]:
        if not self.needs or not isinstance(url, str):
            return url, headers
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            return url, headers
        needs = self.needs.get(parts.hostname.lower().rstrip("."))
        if not needs:
            return url, headers
        try:
            pairs = tuple(
                headers.items() if isinstance(headers, Mapping) else headers or ()
            )
        except TypeError:
            return url, headers  # request_of reports the malformed headers
        if not all(
            isinstance(pair, (tuple, list))
            and len(pair) == 2
            and all(isinstance(part, str) for part in pair)
            for pair in pairs
        ):
            return url, headers  # request_of reports the malformed headers
        # Work on the original URL so the unrelated query items retain their spelling.
        target, hash_mark, fragment = url.partition("#")
        base, _, raw = target.partition("?")
        items = raw.split("&") if raw else []
        query = [_query_item(item) for item in items]
        placed = None
        for need in needs:
            placeholder = self._read(need, scratch)
            if placeholder is None:
                continue
            moved = _move_placeholder(need, placeholder, pairs, items, query)
            if moved is not None:
                if placed is not None and placed != moved:
                    return url, headers  # more than one credential would be selected
                placed = moved
        if placed is None:
            return url, headers
        new_headers, new_items = placed
        if new_items != items:
            url = (
                base
                + ("?" + "&".join(new_items) if new_items else "")
                + hash_mark
                + fragment
            )
        return url, new_headers


def _query_item(item: str) -> tuple[str, str]:
    name, _, value = item.partition("=")
    return unquote(name), unquote(value)


def _move_placeholder(
    need: Mediated,
    placeholder: str,
    headers: tuple[tuple[str, str], ...],
    items: list[str],
    query: list[tuple[str, str]],
) -> tuple[list[tuple[str, str]], list[str]] | None:
    header = need.header.lower() if need.header is not None else None
    wanted = (need.prefix or "") + placeholder
    at_header = [value for name, value in headers if name.lower() == header]
    at_query = [value for name, value in query if name == need.query]
    if any(value != wanted for value in at_header) or any(
        value != placeholder for value in at_query
    ):
        return None

    def movable(name: str, value: str) -> bool:
        name = name.lower()
        return (
            name != header
            and name in _KEY_HEADERS
            and (
                value == placeholder
                or (
                    name == "authorization"
                    and value[:7].lower() == "bearer "
                    and value[7:] == placeholder
                )
            )
        )

    new_headers = [(name, value) for name, value in headers if not movable(name, value)]
    new_items = [
        raw
        for raw, (name, value) in zip(items, query, strict=True)
        if name == need.query or name not in _KEY_QUERY or value != placeholder
    ]
    if len(new_headers) == len(headers) and len(new_items) == len(items):
        return None
    if need.header is not None and not at_header:
        new_headers.append((need.header, wanted))
    if need.query is not None and not at_query:
        new_items.append(f"{quote(need.query, safe='')}={quote(placeholder, safe='')}")
    return new_headers, new_items


# ctx.fetch -----------------------------------------------------------------------------


@dataclass(frozen=True)
class FetchRequest:
    """A request passed to a test driver's network handler.

    `route` is the URL's host. `path` includes the query string when present.
    `headers` are the supplied pairs, in order, and `body` is bytes.
    """

    route: str
    method: str
    path: str
    headers: tuple[tuple[str, str], ...]
    body: bytes


@dataclass(frozen=True)
class Fetched:
    """The response of `ctx.fetch`: the status, the headers in order and the body."""

    status: int
    headers: tuple[tuple[str, str], ...]
    body: bytes

    def header(self, name: str) -> str | None:
        """Find a header by name, ignoring case.

        Returns:
            The first matching value, or `None` if the header is absent.
        """
        lowered = name.lower()
        return next((v for k, v in self.headers if k.lower() == lowered), None)


type Headers = Mapping[str, str] | Sequence[tuple[str, str]]
type NetworkHandler = Callable[[FetchRequest], Fetched]


def _proxy() -> tuple[str, int]:
    found = os.environ.get(PROXY_VARIABLE) or os.environ.get(PROXY_VARIABLE.lower())
    if not found:
        raise ConnectionError(
            "ctx.fetch: this instance has no network route (the sandbox has no proxy"
            " listener, HTTP_PROXY is not set); give it a route in the run spec and run"
            " it at L2"
        )
    parts = urlsplit(found)
    if parts.scheme != "http" or parts.hostname is None:
        raise ConnectionError(f"ctx.fetch: the proxy {found!r} is no http:// address")
    return parts.hostname, parts.port or 80


def request_of(
    method: str,
    url: str,
    headers: Headers | None,
    body: bytes | str | None,
) -> FetchRequest:
    """Validate and normalise the component's request for either network path."""
    if not isinstance(method, str) or method.upper() not in METHODS:
        raise AuthorError(
            f"ctx.fetch: the method is one of {', '.join(sorted(METHODS))}, not"
            f" {method!r}"
        )
    parts = urlsplit(url) if isinstance(url, str) else None
    if parts is None or parts.scheme not in ("http", "https") or not parts.hostname:
        raise AuthorError(
            f"ctx.fetch: the URL is absolute, http:// or https://, not {url!r}"
        )
    if isinstance(body, str):
        body = body.encode()
    if body is not None and not isinstance(body, bytes | bytearray):
        raise AuthorError("ctx.fetch: the body is bytes, a text or None")
    pairs = tuple(headers.items() if isinstance(headers, Mapping) else headers or ())
    if sum(name.lower() == "host" for name, _ in pairs) > 1:
        raise AuthorError("ctx.fetch takes at most one Host header")
    for name, _ in pairs:
        if name.lower() in (TASK_HEADER, MARK_HEADER):
            raise AuthorError(f"ctx.fetch: the header {name.lower()} is the SDK's own")
    path = parts.path or "/"
    if parts.query:
        path += "?" + parts.query
    return FetchRequest(parts.hostname, method.upper(), path, pairs, bytes(body or b""))


class _ProxyResponse(http.client.HTTPResponse):
    def __init__(
        self, sock: socket.socket, debuglevel: int = 0, method: str | None = None
    ) -> None:
        self._was_head = method == "HEAD"
        # A marked refusal can carry a body even for a HEAD request. Let the
        # HTTP reader parse its framing, then suppress the body of ordinary HEAD.
        super().__init__(sock, debuglevel, method=None if self._was_head else method)

    def begin(self) -> None:
        if self.headers is not None:
            return
        super().begin()
        if self._was_head and self.getheader("x-awere-network") is None:
            self.chunked = False
            self.length = 0


class _ProxyConnection(http.client.HTTPConnection):
    """The connection used by `send`. Wire tests replace it to capture requests."""

    response_class = _ProxyResponse


def send(
    method: str,
    url: str,
    headers: Headers | None = None,
    body: bytes | str | None = None,
    tag: tuple[str, int] | None = None,
) -> http.client.HTTPConnection:
    """Send one request to the sandbox's proxy listener, in absolute form, tagged
    `awere-task: TASK SEQUENCE` when `tag` is given (S9 9.6.8). Return the connection
    with its response still unread."""
    request = request_of(method, url, headers, body)
    host, port = _proxy()
    connection = _ProxyConnection(host, port)
    try:
        connection.putrequest(
            request.method,
            url,
            skip_accept_encoding=True,
            skip_host=any(name.lower() == "host" for name, _ in request.headers),
        )
        connection.putheader(MARK_HEADER, "1")
        for name, value in request.headers:
            connection.putheader(name, value)
        if tag is not None:
            connection.putheader(TASK_HEADER, f"{tag[0]} {tag[1]}")
        sized = any(name.lower() == "content-length" for name, _ in request.headers)
        if not sized and (
            body is not None or request.method in ("POST", "PUT", "PATCH")
        ):
            connection.putheader("Content-Length", str(len(request.body)))
        connection.endheaders(request.body or None)
    except BaseException:
        connection.close()
        raise
    return connection


def take(
    connection: http.client.HTTPConnection, tag: tuple[str, int] | None = None
) -> Fetched:
    """Read the response of the request sent on `connection`; for a tagged request,
    take it first with `TAKE * HTTP/1.1` and the take's tag, which the mediator waits
    for before it releases the reply (S9 9.6.8). The connection is closed."""
    try:
        if tag is not None:
            sock = connection.sock
            if sock is None:
                raise ConnectionError("ctx.fetch: the connection is closed")
            sock.sendall(
                f"{TAKE_METHOD} * HTTP/1.1\r\nhost: awere\r\n"
                f"{MARK_HEADER}: 1\r\n{TASK_HEADER}: {tag[0]} {tag[1]}\r\n\r\n".encode(
                    "ascii"
                )
            )
        answer = connection.getresponse()
        code = answer.getheader("x-awere-network")
        if code is not None:
            # Only the mediator sets this header: it drops a destination's own.
            try:
                document = parse_json_bytes(answer.read())
            except (ValueError, http.client.IncompleteRead):
                document = None
            fields = document if isinstance(document, dict) else {}
            network, resolved = fields.get("network"), fields.get("resolved")
            error = NetworkError(
                code,
                answer.status,
                network if isinstance(network, int) else None,
                resolved=resolved if isinstance(resolved, bool) else None,
            )
            if isinstance(detail := fields.get("detail"), str):
                error.add_note(detail)
            raise error
        return Fetched(answer.status, tuple(answer.getheaders()), answer.read())
    finally:
        connection.close()


def fetch(
    method: str,
    url: str,
    headers: Headers | None = None,
    body: bytes | str | None = None,
) -> Fetched:
    """One untagged exchange with the sandbox's proxy listener, blocking."""
    return take(send(method, url, headers, body))


class Fetching:
    """An awaitable response to a request already sent by a task.

    Awaiting gives sibling coroutines a turn to send their requests before
    taking the reply. Once received, the response is cached on this object.
    The task normally obtains the awaitable through `TaskContext.fetch`.
    """

    _close: Callable[[], None] | None = None

    def __init__(
        self,
        connection: http.client.HTTPConnection,
        tag: tuple[str, int],
        number: Callable[[], int],
    ) -> None:
        self._prepare(lambda: take(connection, (tag[0], number())), connection.close)

    def _prepare(
        self, reply: Callable[[], Fetched], close: Callable[[], None] | None = None
    ) -> None:
        self._reply: Callable[[], Fetched] | None = reply
        self._close = close
        self._got: Fetched | None = None

    @classmethod
    def _from_handler(cls, handler: NetworkHandler, request: FetchRequest) -> Fetching:
        try:
            got = handler(request)
        except NetworkError as error:

            def reply(condition: NetworkError = error) -> Fetched:
                raise condition
        else:

            def reply() -> Fetched:
                return got

        pending = cls.__new__(cls)
        pending._prepare(reply)
        return pending

    def __await__(self) -> Generator[None, None, Fetched]:
        if self._got is None:
            yield  # one turn of the loop: siblings send their requests now
            reply = self._reply
            if reply is None:
                raise AuthorError("ctx.fetch: a reply is taken once")
            self._reply = None
            self._close = None
            self._got = reply()
        return self._got

    def close(self) -> None:
        """Discard any unread reply and close its connection."""
        self._reply = None
        close, self._close = self._close, None
        if close is not None:
            close()

    def __del__(self) -> None:
        self.close()
