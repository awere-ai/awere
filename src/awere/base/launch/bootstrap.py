"""The bootstrap file (spec S5 5.2.2).

One JSON object in the encoding of S5 5.5: the format identifier and version, the
framework's protocol range, the connection, the frame limit, the instance, the entry
name, the root of the launched component's unpacked bundle and the run's timebase (so that `hello`
states the lookahead exactly in ticks). Credentials never appear in it. The launcher writes it readable only by the user; the host program takes its
path as its one argument (or `-` for standard input).
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path

from awere.base.canonical import canonical_bytes, parse_json_bytes
from awere.base.versions import version_error

BOOTSTRAP_FORMAT = "awere.bootstrap"
BOOTSTRAP_MAJOR = 1
BOOTSTRAP_MINOR = 0
BOOTSTRAP_FORMAT_VERSION = f"{BOOTSTRAP_MAJOR}.{BOOTSTRAP_MINOR}"
"""The version a launcher writes (S5 5.2.2). Hosts accept any minor of its major."""

_MEMBERS = frozenset(
    {
        "format",
        "version",
        "protocol",
        "connection",
        "frame_limit",
        "instance",
        "entry",
        "bundle",
        "timebase",
    }
)


_CONNECTION_MEMBERS = frozenset({"kind", "fd", "path", "address", "token"})


class BootstrapError(ValueError):
    """The bootstrap file breaks 5.2.2."""


@dataclass(frozen=True)
class Connection:
    """`fd` (an inherited socket) or `unix` (a socket path)."""

    kind: str
    fd: int | None = None
    path: str | None = None


@dataclass(frozen=True)
class Bootstrap:
    major: int
    minor_min: int
    minor_max: int
    connection: Connection
    frame_limit: int
    instance: str
    entry: str
    timebase: int
    """The run's timebase R in ticks per second (S4 4.2)."""
    bundle: str = ""
    """The absolute path of the launched component's bundle root, where its code is
    (S5 5.2.2). The launcher fills it in (`dataclasses.replace`); a document is not made
    while it is empty."""

    def to_document(self) -> dict[str, object]:
        """The bootstrap file's document.

        Raises:
            BootstrapError: the launcher has not set `bundle`.
        """
        if not self.bundle:
            raise BootstrapError("the launcher has not set the bundle root")
        connection: dict[str, object] = {"kind": self.connection.kind}
        if self.connection.fd is not None:
            connection["fd"] = self.connection.fd
        if self.connection.path is not None:
            connection["path"] = self.connection.path
        return {
            "format": BOOTSTRAP_FORMAT,
            "version": BOOTSTRAP_FORMAT_VERSION,
            "protocol": {
                "major": self.major,
                "minor_max": self.minor_max,
                "minor_min": self.minor_min,
            },
            "connection": connection,
            "frame_limit": self.frame_limit,
            "instance": self.instance,
            "entry": self.entry,
            "bundle": self.bundle,
            "timebase": self.timebase,
        }


def _members(
    value: object,
    where: str,
    required: set[str],
) -> dict[str, object]:
    """The object `value` with the members `required` present; other members are
    ignored, as a later minor version of the format may add them."""
    if not isinstance(value, dict):
        raise BootstrapError(f"{where} is not an object")
    missing = required - set(value)
    if missing:
        raise BootstrapError(f"{where}: missing {sorted(missing)}")
    return value


def _integer(value: object, where: str, *, minimum: int = 0) -> int:
    if type(value) is not int or value < minimum:
        raise BootstrapError(f"{where} is not an integer of at least {minimum}")
    return value


def _text(value: object, where: str) -> str:
    if not isinstance(value, str) or not value:
        raise BootstrapError(f"{where} is not a nonempty string")
    return value


def _absolute(value: object, where: str) -> str:
    text = _text(value, where)
    if not os.path.isabs(text):
        raise BootstrapError(f"{where} is not an absolute path: {text!r}")
    return text


def _check_version(document: object) -> None:
    if not isinstance(document, dict):
        return
    if document.get("format") != BOOTSTRAP_FORMAT:
        raise BootstrapError(f"not an {BOOTSTRAP_FORMAT} document")
    if "version" not in document:
        raise BootstrapError(f"{BOOTSTRAP_FORMAT}: missing required member /version")
    version = document["version"]
    if (
        not isinstance(version, str)
        or re.fullmatch(rf"{BOOTSTRAP_MAJOR}\.(0|[1-9][0-9]*)", version) is None
    ):
        raise version_error(BOOTSTRAP_FORMAT, version, BootstrapError)


def parse_bootstrap(data: bytes) -> Bootstrap:
    """Read a bootstrap file strictly."""
    try:
        document = parse_json_bytes(data)
    except ValueError as error:
        raise BootstrapError(f"not strict JSON: {error}") from None
    _check_version(document)
    body = _members(document, "bootstrap", set(_MEMBERS))
    protocol = _members(
        body["protocol"], "protocol", {"major", "minor_min", "minor_max"}
    )
    connection = _members(body["connection"], "connection", {"kind"})
    kind = connection["kind"]
    used = {"fd": {"kind", "fd"}, "unix": {"kind", "path"}}.get(str(kind))
    other = set(connection) & _CONNECTION_MEMBERS
    if used is not None and other - used:
        # A member of another kind is never silently dropped: a token or an address
        # in the file of an `fd` connection would sit there unused (5.2.2). Members
        # that no kind has are ignored, as a later minor version may add them.
        raise BootstrapError(
            f"connection of kind {kind}: unexpected {sorted(other - used)}"
        )
    if kind == "fd":
        parsed = Connection("fd", fd=_integer(connection.get("fd"), "connection.fd"))
    elif kind == "unix":
        parsed = Connection(
            "unix", path=_text(connection.get("path"), "connection.path")
        )
    else:
        raise BootstrapError(f"connection kind {kind!r} is not supported")
    result = Bootstrap(
        major=_integer(protocol["major"], "protocol.major"),
        minor_min=_integer(protocol["minor_min"], "protocol.minor_min"),
        minor_max=_integer(protocol["minor_max"], "protocol.minor_max"),
        connection=parsed,
        frame_limit=_integer(body["frame_limit"], "frame_limit", minimum=1 << 20),
        instance=_text(body["instance"], "instance"),
        entry=_text(body["entry"], "entry"),
        bundle=_absolute(body["bundle"], "bundle"),
        timebase=_integer(body["timebase"], "timebase", minimum=1),
    )
    if result.minor_min > result.minor_max:
        raise BootstrapError("protocol.minor_min exceeds protocol.minor_max")
    return result


def write_bootstrap(path: Path, bootstrap: Bootstrap) -> None:
    """Write the file readable only by the user (created exclusively, mode 0600)."""
    data = canonical_bytes(bootstrap.to_document())
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "wb") as stream:
        stream.write(data)
