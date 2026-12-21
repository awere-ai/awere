"""The mediator's policy (spec S9 9.6.8, 9.8): pure code over the route table and parsed
messages, with no I/O, no clock and no state beyond its arguments.

- `admit` runs steps 2 to 6 in the parsing process: the authority, the canonical method
  and path, authentication at the grant's position, and the headers and query that pass.
  It gives the **effective request**, which holds placeholders and no real value, or a
  `Denied` with its code.
- `place` is the credential process's own check of a structured message and its
  replacement (4.2): it finds the identity at the grant's position from its own table,
  checks every list again, and puts the credential and each substitution's real value
  there, so that only those bytes change.
- `sanitise` runs steps 12 to 14 on a response: decoding, the route's
  `response_headers`, and on a credentialed route substitution and scrub in one pass.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import re
import zlib
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from urllib.parse import quote, unquote

from awere.base.canonical import JsonValue, canonical_json_bytes
from awere.base.hosts import canonical_host, route_host_problem, valid_name
from awere.network import jsonread
from awere.network.http import (
    HOP_BY_HOP,
    Headers,
    Request,
    Response,
    connection_options,
    content_codings,
    hop_by_hop,
    valid_value,
)
from awere.network.table import (
    DEFAULT_PORTS,
    PROXY_PORT,
    Grant,
    Position,
    Route,
    RouteTable,
    Substitution,
    below,
)
from awere.network.wire import FIELDS, MAX_BODY, MAX_TEXT, Message, Value

CHANNEL_HEADERS = frozenset(
    {
        "authorization",
        "proxy-authorization",
        "cookie",
        "x-api-key",
        "api-key",
        "x-goog-api-key",
    }
)
"""Authentication channels refused on a route with a credential (9.8 item 4)."""
CHANNEL_QUERY = frozenset({"key", "api_key", "apikey", "access_token", "token"})
TEXT_TYPES = frozenset(
    {"application/json", "application/xml", "application/x-www-form-urlencoded"}
)
CHECK_MESSAGE = b"awere-substitution-check"
_UNRESERVED = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~"
)
_HEX = frozenset("0123456789abcdefABCDEF")


TASK_HEADER = "awere-task"
"""The tag of a request: its task and sequence number (S9 9.6.8). It is
never forwarded and is not part of the effective request."""
MARK_HEADER = "awere-mark"
"""The header that marks a request of an AWERE-aware client: its AWERE
conditions are rendered in the framework form (S9 9.10.6). Stripped at parsing."""
TAKE_METHOD = "TAKE"
"""The method of the request that takes a tagged request's reply (S9 9.6.8)."""
MAX_SEQUENCE = 2**31 - 1
_TASK_TAG = re.compile(r"([A-Za-z0-9._:-]{1,64}) ([1-9][0-9]{0,9})", re.ASCII)


def task_tag(headers: Headers) -> tuple[str, int] | None | Denied:
    """The tag `awere-task: TASK SEQUENCE` of a request, None without one; a tag that
    is repeated or malformed is `task_tag_invalid`."""
    found = [value for name, value in headers if name == TASK_HEADER]
    if not found:
        return None
    match = _TASK_TAG.fullmatch(found[0]) if len(found) == 1 else None
    if match is None or int(match.group(2)) > MAX_SEQUENCE:
        return Denied("task_tag_invalid")
    return match.group(1), int(match.group(2))


def valid_tag(task: str, sent: int) -> bool:
    """Whether a task and sequence number form a tag of `task_tag`'s grammar."""
    return _TASK_TAG.fullmatch(f"{task} {sent}") is not None and sent <= MAX_SEQUENCE


@dataclass(frozen=True, slots=True)
class Denied:
    """A denial (403) or failure (502, 504) with its code, as the client gets it."""

    code: str
    status: int = 403
    detail: str = ""


def transient(outcome: str, status: int | None) -> bool:
    """A settlement without a delivered upstream reply, or a reply whose status
    is transient (S4 4.5.6). Measured routes charge their interval regardless."""
    return outcome != "ok" or not status or status in {408, 429, 502, 503, 504}


def request_document(
    authority: tuple[str, str, int] | None,
    method: str,
    target: str,
    headers: Headers,
    body: bytes,
) -> dict[str, JsonValue]:
    """What the digest of an effective request covers (S7 7.12.3): the canonical
    authority, method, target, forwarded headers and the body's SHA-256. The route key
    is not in it. A denied request without an authority has none."""
    return {
        "authority": None if authority is None else list(authority),
        "method": method,
        "target": target,
        "headers": [list(item) for item in headers],
        "body": hashlib.sha256(body).hexdigest(),
    }


@dataclass(frozen=True, slots=True)
class Effective:
    """The effective request of steps 2 to 6 (S9 9.6.8 step 6)."""

    route: Route
    scheme: str
    host: str
    port: int
    method: str
    path: str
    query: tuple[str, ...]
    """The canonical `name=value` items, in order."""
    headers: Headers
    body: bytes

    @property
    def target(self) -> str:
        return self.path + ("?" + "&".join(self.query) if self.query else "")

    def document(self) -> dict[str, JsonValue]:
        return request_document(
            (self.scheme, self.host, self.port),
            self.method,
            self.target,
            self.headers,
            self.body,
        )

    def digest(self) -> str:
        return hashlib.sha256(canonical_json_bytes(self.document())).hexdigest()

    def upstream(self) -> Headers:
        """The headers sent upstream: `Host` from the canonical authority first, then
        the kept ones and `accept-encoding: identity` (step 10)."""
        host = _bracket(self.host)
        if DEFAULT_PORTS[self.scheme] != self.port:
            host += f":{self.port}"
        return (
            ("host", host),
            *self.headers,
            ("accept-encoding", "identity"),
        )


def _bracket(host: str) -> str:
    return f"[{host}]" if ":" in host else host


# Step 3: method and path ----------------------------------------------------------


def _normal(part: str, *, path: bool) -> str:
    """`part` with escapes of unreserved characters decoded and the others in upper
    case; denied: bad escapes, `%00`, and in a path `%2f` and `%5c`."""
    out: list[str] = []
    at = 0
    while at < len(part):
        char = part[at]
        if char != "%":
            out.append(char)
            at += 1
            continue
        pair = part[at + 1 : at + 3]
        if len(pair) != 2 or any(c not in _HEX for c in pair):
            raise _Deny("bad_escape")
        byte = int(pair, 16)
        if byte == 0 or (path and byte in (0x2F, 0x5C)):
            raise _Deny("encoded_separator" if byte else "encoded_nul")
        decoded = chr(byte)
        out.append(decoded if decoded in _UNRESERVED else "%" + pair.upper())
        at += 3
    return "".join(out)


class _Deny(Exception):
    def __init__(self, code: str, status: int = 403) -> None:
        super().__init__(code)
        self.denied = Denied(code, status)


def canonical_target(target: str) -> tuple[str, tuple[str, ...]]:
    """The canonical path and query items of an origin-form target (step 3).

    Raises:
        _Deny: dot segments, encoded separators, `%00`, backslashes, bad escapes, a
            fragment or an empty query item.
    """
    if "\\" in target or "#" in target:
        raise _Deny("path_invalid")
    path, mark, query = target.partition("?")
    if not path.startswith("/"):
        raise _Deny("path_invalid")
    path = _normal(path, path=True)
    if any(segment in (".", "..") for segment in path.split("/")[1:]):
        raise _Deny("dot_segment")
    items: tuple[str, ...] = ()
    if mark and query:
        items = tuple(_normal(item, path=False) for item in query.split("&"))
        if any(not item or item.startswith("=") for item in items):
            raise _Deny("query_invalid")
    return path, items


def query_name(item: str) -> str:
    return unquote(item.partition("=")[0])


def query_value(item: str) -> str:
    return unquote(item.partition("=")[2])


# Step 2: authority ----------------------------------------------------------------


def host_of(text: str) -> tuple[str, bool] | None:
    """The canonical host of an authority's host part and whether it is an address
    literal; None for a host of no valid form."""
    if text.startswith("[") and text.endswith("]"):
        try:
            return ipaddress.IPv6Address(text[1:-1]).compressed, True
        except ValueError:
            return None
    try:
        return str(ipaddress.IPv4Address(text)), True
    except ValueError:
        pass
    host = canonical_host(text)
    return (host, False) if valid_name(host) else None


def split_authority(text: str, default: int) -> tuple[str, bool, int] | None:
    """Host, whether it is a literal, and port of `host[:port]`; None if malformed."""
    if text.startswith("["):
        close = text.find("]")
        if close < 0:
            return None
        host_part, rest = text[: close + 1], text[close + 1 :]
    else:
        host_part, _, port_part = text.partition(":")
        rest = ":" + port_part if ":" in text else ""
    port = default
    if rest:
        if not rest.startswith(":") or not rest[1:].isdigit() or len(rest) > 6:
            return None
        port = int(rest[1:])
        if not 0 < port < 65536:
            return None
    found = host_of(host_part)
    if found is None:
        return None
    return found[0], found[1], port


@dataclass(frozen=True, slots=True)
class Authority:
    route: Route
    scheme: str
    host: str
    port: int
    target: str
    """The origin-form target."""


type Tunnel = tuple[str, bool, int]
"""The authority a `CONNECT` named: host, whether it is an address literal, and port."""


def tunnel_authority(
    table: RouteTable, source: str, port: int, request: Request
) -> tuple[Authority, Tunnel] | Denied:
    """Step 2 for a `CONNECT`, on the proxy only: the route the name has among the routes
    `source` lists. There is no `CONNECT` for a name without a route (S9 9.7.6 item 1),
    and none to a port or scheme the route does not state."""
    if port != PROXY_PORT or request.method != "CONNECT":
        return Denied("no_route")
    found = split_authority(request.target, 443)
    if found is None:
        return Denied("authority_invalid")
    route = _select(table, source, found[0], found[1])
    if isinstance(route, Denied):
        return route
    if route.key == "*":
        if found[2] != 443:
            return Denied("authority_mismatch")
    elif (route.scheme, route.port) != ("https", found[2]):
        return Denied("authority_mismatch")
    return Authority(route, "https", found[0], found[2], ""), found


def authority(
    table: RouteTable,
    source: str,
    port: int,
    request: Request,
    tunnel: Tunnel | None = None,
) -> Authority | Denied:
    """Step 2: the canonical authority of a request on the proxy or a base route, and
    the route it selects among the routes `source` lists. Inside a tunnel the request is
    in origin form, and its `Host` must be the authority that the `CONNECT` named."""
    if tunnel is not None:
        host, literal, number = tunnel
        if not request.target.startswith("/"):
            return Denied("authority_invalid")
        stated = split_authority(request.header("host") or "", 443)
        if stated is None or stated != tunnel:
            return Denied("authority_mismatch")
        route = _select(table, source, host, literal)
        if isinstance(route, Denied):
            return route
        return Authority(route, "https", host, number, request.target)
    if port != PROXY_PORT:
        route = table.on_port(source, port)
        if route is None or not route.host:
            return Denied("no_route")
        if not request.target.startswith("/"):
            return Denied("absolute_form_on_base")
        if route_host_problem(route.key, route.private) or route.host != canonical_host(
            route.key
        ):
            return Denied("authority_invalid")
        return Authority(route, route.scheme, route.host, route.port, request.target)
    if request.method == "CONNECT":
        found = split_authority(request.target, 443)
        if found is None:
            return Denied("authority_invalid")
        return Denied("tunnel_required")
    target = request.target
    for scheme in ("http", "https"):
        if target.lower().startswith(scheme + "://"):
            rest = target[len(scheme) + 3 :]
            break
    else:
        return Denied("authority_missing")
    slash = rest.find("/")
    text, path = (rest, "/") if slash < 0 else (rest[:slash], rest[slash:])
    if "@" in text or not text:
        return Denied("authority_invalid")
    found = split_authority(text, DEFAULT_PORTS[scheme])
    host_header = request.header("host")
    stated = (
        None
        if host_header is None
        else split_authority(host_header, DEFAULT_PORTS[scheme])
    )
    if found is None:
        return Denied("authority_invalid")
    if stated is None or stated != found:
        return Denied("authority_mismatch")
    host, literal, number = found
    route = _select(table, source, host, literal)
    if isinstance(route, Denied):
        return route
    if route.key == "*":
        if (scheme, number) not in (("http", 80), ("https", 443)):
            return Denied("authority_mismatch")
    elif (scheme, number) != (route.scheme, route.port):
        return Denied("authority_mismatch")
    return Authority(route, scheme, host, number, path)


def _select(table: RouteTable, source: str, host: str, literal: bool) -> Route | Denied:
    route = table.named(host)
    if literal and (route is None or not route.private or route.host != host):
        return Denied("address_literal")
    if route is None or not table.granted(source, route.index):
        return Denied("no_route")
    if route_host_problem(route.key, route.private):
        return Denied("authority_invalid")
    return route


# Steps 2 to 6 -----------------------------------------------------------------------

_RESERVED_REQUEST_HEADERS = frozenset(
    ("accept-encoding", "proxy-authorization", MARK_HEADER, TASK_HEADER)
)


def _placement_headers(route: Route, position: Position | None) -> set[str]:
    headers = {
        name
        for rule in route.substitutions
        for kind, name, _ in rule.request
        if kind == "header"
    }
    if position is not None and position[0] == "header":
        headers.add(position[1])
    return headers


def admit(
    table: RouteTable,
    source: str,
    port: int,
    request: Request,
    tunnel: Tunnel | None = None,
) -> Effective | Denied:
    """Steps 2 to 6 for a request that `source` sent on its listener `port`, or inside
    the tunnel that `tunnel` names."""
    found = authority(table, source, port, request, tunnel)
    if isinstance(found, Denied):
        return found
    route = found.route
    if route.target == "deny":
        return Denied("route_denied")
    try:
        path, query = canonical_target(found.target)
    except _Deny as deny:
        return deny.denied
    method = request.method
    if route.methods is not None and method not in route.methods:
        return Denied("method_not_allowed")
    if route.paths is not None and not any(below(path, p) for p in route.paths):
        return Denied("path_not_allowed")
    if len(request.body) > route.max_body:
        return Denied("body_too_large")
    excluded = hop_by_hop(request.headers)
    headers = tuple(
        (name, value) for name, value in request.headers if name not in excluded
    )
    forwardable = tuple(
        (name, value)
        for name, value in headers
        if name not in _RESERVED_REQUEST_HEADERS
    )
    grant = table.grant(source, route.index)
    position: Position | None = None
    if route.identities:
        if grant is None:
            return Denied("credential_placeholder_required")
        position = grant.position
        refused = _channels(headers, query, position)
        if refused is not None:
            return refused
        identity = _identity_at(
            table, grant, found.host, path, forwardable, query, request.body, route
        )
        if identity is None:
            return Denied("credential_placeholder_required")
    else:
        known = table.placeholders()
        for name, value in headers:
            if name in CHANNEL_HEADERS and any(p in value for p in known):
                return Denied("placeholder_out_of_scope")
        for item in query:
            if query_name(item) in CHANNEL_QUERY and any(
                p in query_value(item) for p in known
            ):
                return Denied("placeholder_out_of_scope")
    placements = _placement_headers(route, position)
    keep_headers = tuple(
        (name, value)
        for name, value in forwardable
        if route.request_headers is None
        or name in route.request_headers
        or name in placements
    )
    unlisted = unlisted_query(route, position, query)
    if unlisted is not None:
        return Denied("query_not_allowed", detail=unlisted)
    return Effective(
        route,
        found.scheme,
        found.host,
        found.port,
        method,
        path,
        query,
        keep_headers,
        request.body,
    )


def unlisted_query(
    route: Route, position: Position | None, query: tuple[str, ...]
) -> str | None:
    """The first query name outside the route's list and declared positions."""
    if route.query is None:
        return None
    allowed = set(route.query)
    if position is not None and position[0] == "query":
        allowed.add(position[1])
    allowed.update(
        name
        for rule in route.substitutions
        for kind, name, _ in rule.request
        if kind == "query"
    )
    return next(
        (name for item in query if (name := query_name(item)) not in allowed), None
    )


def _channels(
    headers: Iterable[tuple[str, str]], query: Iterable[str], position: Position
) -> Denied | None:
    """Every authentication channel but the position, on a route with a credential."""
    for name, _ in headers:
        if name in CHANNEL_HEADERS and not (
            position[0] == "header" and name == position[1]
        ):
            return Denied("credential_channel_refused")
    for item in query:
        name = query_name(item)
        if name in CHANNEL_QUERY and not (
            position[0] == "query" and name == position[1]
        ):
            return Denied("credential_channel_refused")
    return None


def _identity_at(
    table: RouteTable,
    grant: Grant,
    host: str,
    path: str,
    headers: Headers,
    query: tuple[str, ...],
    body: bytes,
    route: Route,
) -> str | None:
    """The granted identity whose placeholder, and exactly that, is at the position."""
    kind, name, prefix = grant.position
    if kind == "header":
        values = [v for k, v in headers if k == name]
        if len(values) != 1 or not values[0].startswith(prefix):
            return None
        held = values[0][len(prefix) :]
    elif kind == "query":
        values = [query_value(item) for item in query if query_name(item) == name]
        if len(values) != 1:
            return None
        held = values[0]
    else:
        found = body_string(body, name, route.max_body)
        if found is None:
            return None
        held = str(found)
    for identifier in grant.identities:
        identity = table.identities.get(identifier)
        if (
            identity is not None
            and identity.placeholder == held
            and identity.covers(host, path)
        ):
            return identifier
    return None


def body_string(body: bytes, pointer: str, max_size: int) -> jsonread.Text | None:
    """The one JSON string at `pointer` of a body the strict reader reads, or None."""
    try:
        value = jsonread.read(body, max_size)
        found = list(jsonread.resolve(value, pointer))
    except (jsonread.Unreadable, ValueError):
        return None
    if len(found) != 1 or not isinstance(found[0], jsonread.Text):
        return None
    return found[0]


# The credential process ---------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Placed:
    """A request ready to send: the identity used, and target, headers and body with
    the real values in place."""

    identity: str
    target: str
    headers: Headers
    body: bytes


def place(
    table: RouteTable,
    route: Route,
    source: str,
    method: str,
    target: str,
    headers: Headers,
    body: bytes,
    values: Mapping[str, str],
) -> Placed | str:
    """The credential process's check of a structured message and its replacement, or
    why it is refused. It trusts nothing the parsing process says about the position:
    the identity is the one whose granted placeholder it finds there itself."""
    try:
        path, query = canonical_target(target)
    except _Deny:
        return "the target is not canonical"
    if path + ("?" + "&".join(query) if query else "") != target:
        return "the target is not canonical"
    if route.methods is None or method not in route.methods:
        return "the method is off the route's list"
    if route.paths is None or not any(below(path, p) for p in route.paths):
        return "the path is off the route's list"
    if len(body) > route.max_body:
        return "the body is over the route's bound"
    grant = table.grant(source, route.index)
    position = grant.position if grant is not None else None
    allowed_headers = (
        (set(route.request_headers or ()) | _placement_headers(route, position))
        - HOP_BY_HOP
        - _RESERVED_REQUEST_HEADERS
    )
    names = [name for name, _ in headers]
    if any(
        name not in allowed_headers or not valid_value(value) for name, value in headers
    ) or len(set(names)) != len(names):
        return "a header is off the route's list"
    if unlisted_query(route, position, query) is not None:
        return "a query parameter is off the route's list"
    if position is not None and _channels(headers, query, position) is not None:
        return "another authentication channel is present"
    identity = ""
    edits: list[tuple[Position, str, str]] = []
    if route.identities:
        if grant is None:
            return "the source holds no grant on the route"
        found = _identity_at(
            table, grant, route.host, path, headers, query, body, route
        )
        if found is None:
            return "no granted placeholder at the position"
        identity = found
        secret = values.get(identity)
        if secret is None:
            return "the identity's value is not held"
        held = table.identities[identity]
        edits.append((grant.position, held.placeholder, secret))
    for rule in route.substitutions:
        if rule.value and rule.placeholder:
            real = values.get(rule.value)
            if real is None:
                return "a substitution's value is not held"
            edits += [(p, rule.placeholder, real) for p in rule.request]
    try:
        placed = _apply(edits, list(query), list(headers), body, route.max_body)
    except _Deny:
        return "a position cannot take its value"
    new_query, new_headers, new_body = placed
    return Placed(
        identity,
        path + ("?" + "&".join(new_query) if new_query else ""),
        tuple(new_headers),
        new_body,
    )


def _apply(
    edits: list[tuple[Position, str, str]],
    query: list[str],
    headers: list[tuple[str, str]],
    body: bytes,
    max_body: int,
) -> tuple[list[str], list[tuple[str, str]], bytes]:
    spans: list[tuple[int, int, bytes]] = []
    for (kind, name, prefix), placeholder, real in edits:
        if kind == "header":
            for at, (key, value) in enumerate(headers):
                if key == name and value == prefix + placeholder:
                    if not valid_value(real) or "\r" in real or "\n" in real:
                        raise _Deny("unplaceable")
                    headers[at] = (key, prefix + real)
        elif kind == "query":
            for at, item in enumerate(query):
                if query_name(item) == name and query_value(item) == placeholder:
                    query[at] = item.partition("=")[0] + "=" + quote(real, safe="")
        else:
            found = body_string(body, name, max_body)
            if found is not None and str(found) == placeholder:
                spans.append((found.start, found.end, jsonread.escape(real).encode()))
    if spans:
        spans.sort()
        out = bytearray()
        last = 0
        for start, end, text in spans:
            if start < last:
                raise _Deny("unplaceable")
            out += body[last:start] + text
            last = end
        body = bytes(out + body[last:])
    return query, headers, body


# Steps 12 to 14 ---------------------------------------------------------------------


def derived(key: str, value: str, prefix: str) -> str:
    """A derived placeholder: `prefix` and 26 base32 characters of HMAC-SHA-256."""
    mac = hmac.new(key.encode(), value.encode(), hashlib.sha256).digest()
    return prefix + base64.b32encode(mac).decode("ascii")[:26]


def substitution_check(key: str) -> str:
    """The check value of a substitution key (S9 9.8)."""
    return hmac.new(key.encode(), CHECK_MESSAGE, hashlib.sha256).hexdigest()


def _forms(
    value: str, placeholder: str, *, wire: bool = False
) -> list[tuple[bytes, bytes]]:
    """A value and its placeholder in the forms of the scrub: literal, base64,
    base64url, percent-encoded and JSON-escaped."""
    raw, held = value.encode(), placeholder.encode()
    pairs = [
        (raw, held),
        (base64.b64encode(raw), base64.b64encode(held)),
        (
            base64.urlsafe_b64encode(raw).rstrip(b"="),
            base64.urlsafe_b64encode(held).rstrip(b"="),
        ),
        (quote(value, safe="").encode(), quote(placeholder, safe="").encode()),
        (
            jsonread.escape(value)[1:-1].encode(),
            jsonread.escape(placeholder)[1:-1].encode(),
        ),
    ]
    # Header placement writes Latin-1. A service can echo those bytes in
    # either a retained header or a text body, including a streamed body.
    if wire and not value.isascii() and valid_value(value):
        pairs.append((value.encode("latin-1"), held))
    seen: set[bytes] = set()
    result = []
    for found, replacement in pairs:
        if found and found not in seen:
            seen.add(found)
            result.append((found, replacement))
    return result


class ScrubLimit(ValueError):
    """The redacted request would exceed the mediator's bound."""


class RequestScrub:
    """Replace this source's plaintext grants in the framework's request copy."""

    def __init__(self, values: Mapping[str, str]) -> None:
        forms: dict[bytes, bytes] = {}
        latin1: dict[bytes, bytes] = {}
        for identity, value in sorted(values.items()):
            if not value:
                continue
            marker = f"~awere-credential-{identity}~".encode()
            for needle, _ in _forms(value, ""):
                forms.setdefault(needle, marker)
            if all(ord(char) <= 255 for char in value):
                latin1.setdefault(value.encode("latin-1"), marker)
        self._text = self._replacer(forms)
        self._header = self._replacer(latin1 | forms)

    @staticmethod
    def _replacer(markers: dict[bytes, bytes]) -> Callable[[bytes, int], bytes]:
        needles = sorted(markers, key=len, reverse=True)
        pattern = re.compile(b"|".join(map(re.escape, needles)))

        def replace(data: bytes, limit: int) -> bytes:
            # Charge each nonempty marker before copying. Keep no match list.
            result = bytearray()
            last = 0
            view = memoryview(data)
            if markers:
                for match in pattern.finditer(data):
                    marker = markers[match[0]]
                    if len(result) + match.start() - last + len(marker) > limit:
                        raise ScrubLimit
                    result.extend(view[last : match.start()])
                    result.extend(marker)
                    last = match.end()
            if len(result) + len(data) - last > limit:
                raise ScrubLimit
            if not last:
                return data
            result.extend(view[last:])
            return bytes(result)

        return replace

    def message(self, message: Message) -> Message:
        remaining = MAX_TEXT
        headers = []
        for name, value in message.pairs("headers"):
            name = self._header(name, remaining)
            value = self._header(value, remaining - len(name))
            remaining -= len(name) + len(value)
            headers.append((name, value))
        replacements: dict[str, Value] = {
            "headers": tuple(headers),
            "body": self._text(message.data("body"), MAX_BODY),
        }
        for field in ("target", "detail"):
            replacements[field] = self._text(
                message.text(field).encode(), MAX_TEXT
            ).decode()
        return Message(
            message.kind,
            tuple(
                replacements.get(name, value)
                for (name, _), value in zip(
                    FIELDS[message.kind], message.values, strict=True
                )
            ),
        )


# Only an unambiguous media type can exempt a body from the scrub.
_MEDIA_NAME = r"[a-zA-Z0-9][a-zA-Z0-9!#$&^_.+-]*"
_TOKEN = r"[!#$%&'*+.^_`|~0-9a-zA-Z-]+"
_CONTENT_TYPE = re.compile(
    rf"({_MEDIA_NAME}/{_MEDIA_NAME})"
    rf'(?:[ \t]*;[ \t]*{_TOKEN}=(?:{_TOKEN}|"(?:[^"\\\r\n]|\\.)*"))*'
)


def _body_type(response: Response) -> str | None:
    values = response.values("content-type")
    if len(values) != 1:
        return None
    match = _CONTENT_TYPE.fullmatch(values[0].strip(" \t"))
    return match[1].lower() if match else None


def is_text(kind: str | None) -> bool:
    return (
        kind is None
        or kind.startswith("text/")
        or kind in TEXT_TYPES
        or kind.endswith("+json")
        or kind.endswith("+xml")
    )


def _spans(
    data: bytes, chosen: list[tuple[int, int, bytes]], pairs: list[tuple[bytes, bytes]]
) -> list[tuple[int, int, bytes]]:
    """The spans of every pair, longest first, apart from those chosen, in order."""
    spans = list(chosen)
    for found, replacement in sorted(pairs, key=lambda p: -len(p[0])):
        at = data.find(found)
        while at >= 0:
            end = at + len(found)
            if all(end <= s or at >= e for s, e, _ in spans):
                spans.append((at, end, replacement))
                at = data.find(found, end)
            else:
                at = data.find(found, at + 1)
    return sorted(spans)


def _replaced(data: bytes, spans: list[tuple[int, int, bytes]]) -> bytes:
    """`data` with each span, in order, replaced."""
    if not spans:
        return data
    out = bytearray()
    last = 0
    for start, end, text in spans:
        out += data[last:start] + text
        last = end
    return bytes(out + data[last:])


def _replace(
    data: bytes, chosen: list[tuple[int, int, bytes]], pairs: list[tuple[bytes, bytes]]
) -> bytes:
    """Choose the spans of every pair, longest first, apart from those chosen, then
    replace them all together."""
    return _replaced(data, _spans(data, chosen, pairs))


class Scrubber:
    """The scrub of step 14 over a body that arrives in parts, a streamed reply
    (S9 9.6.8). The bytes that might begin a value's form are held back
    until the next part or the end (`flush`): one part shorter than the longest form,
    and from the start of any chosen span that reaches into them, so that a value
    split across two segments is replaced whole and never released in pieces, and
    the replacement does not depend on where the segments were cut."""

    def __init__(self, pairs: list[tuple[bytes, bytes]]) -> None:
        self.pairs = pairs
        self.hold = max((len(found) for found, _ in pairs), default=1) - 1
        self.carry = b""

    def push(self, data: bytes) -> bytes:
        """The scrubbed bytes that may be released, `data` and what was held back
        before, but for a new held part."""
        text = self.carry + data
        cut = len(text) - self.hold
        if cut <= 0:
            self.carry = text
            return b""
        # A form that begins before the cut ends within `text`, so it is found whole;
        # a chosen span that the cut straddles may lose to a longer form not yet
        # visible, so move the cut back until it straddles no span. This matches
        # the whole-body pass regardless of segmentation.
        spans = _spans(text, [], self.pairs)
        moved = True
        while moved:
            moved = False
            for start, end, _ in spans:
                if start < cut < end:
                    cut, moved = start, True
        self.carry = text[cut:]
        return _replaced(text[:cut], [span for span in spans if span[1] <= cut])

    def flush(self) -> bytes:
        """What is held back, scrubbed, at the end of the body."""
        text, self.carry = self.carry, b""
        return _replace(text, [], self.pairs)


def decode(response: Response, max_body: int, strict: bool) -> Response | Denied:
    """Step 12: `gzip` and `deflate` decoded up to `max_body`; with `strict`, any other
    coding is `failed`, else it passes as it came."""
    codings = content_codings(response.headers)
    if not codings:
        return response
    body = response.body
    for coding in reversed(codings):
        if coding not in ("gzip", "x-gzip", "deflate"):
            if strict:
                return Denied("encoding_unsupported", 502)
            return response
        wbits = 31
        if coding == "deflate":
            # RFC 1950 CMF encodes deflate and a window from 256 to 32768
            # bytes. FCHECK makes the two-byte header a multiple of 31.
            wrapped = (
                len(body) >= 2
                and body[0] & 0x0F == 8
                and body[0] >> 4 <= 7
                and int.from_bytes(body[:2], "big") % 31 == 0
            )
            wbits = 15 if wrapped else -15
        # Bound each input too. zlib copies unused_data after a short member.
        output = bytearray()
        engine = zlib.decompressobj(wbits)
        for start in range(0, len(body), 65536):
            block = body[start : start + 65536]
            while block:
                if engine.eof:
                    if coding == "deflate":
                        return Denied("decoding_failed", 502)
                    engine = zlib.decompressobj(wbits)
                try:
                    output += engine.decompress(block, max_body + 1 - len(output))
                except zlib.error:
                    return Denied("decoding_failed", 502)
                if len(output) > max_body:
                    return Denied("body_too_large", 502)
                block = engine.unused_data
        if not engine.eof:
            return Denied("decoding_failed", 502)
        body = bytes(output)
    headers = tuple(h for h in response.headers if h[0] != "content-encoding")
    return Response(response.status, response.reason, headers, body)


CONDITION_HEADER = "x-awere-network"
"""The header in which AWERE names its own condition to a marked request (S9 9.10.6).
An upstream's own is dropped at step 13, so that no reply can pass for the
framework's."""


def sanitise(
    route: Route,
    response: Response,
    *,
    values: Mapping[str, str] | None = None,
    identities: Mapping[str, str] | None = None,
) -> Response | Denied:
    """Steps 12 to 14. `values` holds the real values of the credential process, by
    identity, and `identities` each credential identity's placeholder: both only on a
    credentialed route."""
    strict = (
        route.credentialed
        or route.response_headers is not None
        or "content-encoding" in connection_options(response.headers)
    )
    decoded = decode(response, route.max_body, strict)
    if isinstance(decoded, Denied):
        return decoded
    result = _clean(route, decoded, values, identities)
    return result if isinstance(result, Denied) else result[0]


def _clean(
    route: Route,
    decoded: Response,
    values: Mapping[str, str] | None,
    identities: Mapping[str, str] | None,
) -> tuple[Response, list[tuple[bytes, bytes]]] | Denied:
    """Sanitise once and carry the same body rules into any subsequent segments."""
    content_type = _body_type(decoded)
    excluded = hop_by_hop(decoded.headers)
    headers = tuple(
        (name, value)
        for name, value in decoded.headers
        if name not in excluded
        and name != CONDITION_HEADER
        and (route.response_headers is None or name in route.response_headers)
    )
    body = decoded.body
    if not route.credentialed:
        return Response(decoded.status, decoded.reason, headers, body), []
    held = values or {}
    pairs = _scrubbed(route, held, identities)
    body_pairs = pairs if is_text(content_type) else []
    chosen: list[tuple[int, int, bytes]] = []
    fields = [rule for rule in route.substitutions if rule.field]
    if fields and body:
        if content_type == "text/event-stream":
            return Denied("substitution_not_json", 502)
        try:
            document = jsonread.read(body, route.max_body)
        except jsonread.Unreadable:
            return Denied("substitution_not_json", 502)
        for rule in fields:
            spans = _field_spans(document, rule, held)
            if spans is None:
                return Denied("substitution_type", 502)
            chosen += spans
    if body_pairs or chosen:
        body = _replace(body, chosen, body_pairs)
    kept = tuple(
        (name, _replace(value.encode("latin-1"), [], pairs).decode("latin-1"))
        for name, value in headers
    )
    if any(not valid_value(value) for _, value in kept):
        return Denied("substitution_failed", 502)
    return Response(decoded.status, decoded.reason, kept, body), body_pairs


def _scrubbed(
    route: Route, held: Mapping[str, str], identities: Mapping[str, str] | None
) -> list[tuple[bytes, bytes]]:
    """Each credential and substitution value of `route` in every form of the scrub,
    with its placeholder in the same form."""
    pairs: list[tuple[bytes, bytes]] = []
    for identity, placeholder in (identities or {}).items():
        if identity in held:
            pairs += _forms(held[identity], placeholder, wire=True)
    for rule in route.substitutions:
        if rule.value and rule.value in held:
            pairs += _forms(held[rule.value], rule.placeholder, wire=True)
    return pairs


def streaming(
    route: Route,
    head: Response,
    *,
    values: Mapping[str, str] | None = None,
    identities: Mapping[str, str] | None = None,
) -> tuple[Response, Scrubber | None] | None:
    """Whether a reply whose body has no length is released in segments (S9 9.6.8).
    Its head goes through steps 12 to 14, and its body is scrubbed on a
    credentialed route with a text body. None buffers it whole, as before: a body
    with a content coding, a route with field rules, which read a whole JSON
    document, and a head that steps 12 to 14 refuse, which then fails whole."""
    if content_codings(head.headers):
        return None
    if route.credentialed and any(rule.field for rule in route.substitutions):
        return None
    bare = Response(head.status, head.reason, head.headers, b"")
    result = _clean(route, bare, values, identities)
    if isinstance(result, Denied):
        return None
    clean, pairs = result
    return clean, Scrubber(pairs) if pairs else None


def _field_spans(
    document: jsonread.Value, rule: Substitution, held: Mapping[str, str]
) -> list[tuple[int, int, bytes]] | None:
    key = held.get(rule.key)
    if key is None:
        return None
    spans = []
    for found in jsonread.resolve(document, rule.field, wildcard=True):
        if not isinstance(found, jsonread.Text):
            return None
        placeholder = derived(key, str(found), rule.prefix)
        spans.append((found.start, found.end, jsonread.escape(placeholder).encode()))
    return spans


# Limits -----------------------------------------------------------------------------


@dataclass
class Counts:
    """The process that owns a route counts each source's use of it across attempts
    (S9 9.6.2)."""

    requests: int = 0
    bytes: int = 0

    def admits(self, route: Route) -> bool:
        if route.requests is not None and self.requests >= route.requests:
            return False
        return route.bytes is None or self.bytes < route.bytes
