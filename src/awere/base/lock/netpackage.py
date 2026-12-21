"""The manifest of a network package (spec S9 9.6.9): an `awere.network-package`
document, version 1.

A network package travels in the form of a component package (S2 2.3 item 5): its
`manifest.json` is this document and its `bundle.tar` the server's files, with the same
package digest, so it is installed into the component pool and named in a run spec's
`network.packages` by that digest. It has no AWERE code: `start` is a program of the
bundle and its arguments, run from the working directory `/awere/work`, and each `keep`
is a directory below it.

A package may declare a **duration interface** (`duration`), which makes it a latency
model (S4 4.5.7 item 3): the mediator posts each exchange of a route that names it to
`path` on `port`, with the parameters, and reads a duration back. `parameters` names the
parameters and their defaults, which a route may override. A latency model may declare
no names.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from fractions import Fraction

from awere.base.canonical import JsonValue
from awere.base.duration import parse_duration
from awere.base.lock.manifest import ImageDecl, mount_problem, read_image
from awere.base.lock.reading import (
    DeclarationError,
    integer,
    join,
    members,
    read_format,
    sequence,
    text,
    unique,
)

_FORMAT = "awere.network-package"
_READ = 1
"""The version of `awere.network-package` read here (`awere.schemas.documents`)."""
PROTOCOLS_SERVED = frozenset({"http"})
"""The protocols AWERE serves on a package port (S9 9.6.9 item 10)."""
MIN_PORT = 1024


@dataclass(frozen=True, slots=True)
class PackagePort:
    port: int
    protocol: str


@dataclass(frozen=True, slots=True)
class Readiness:
    port: int
    path: str
    timeout: Fraction
    """Seconds."""


@dataclass(frozen=True, slots=True)
class DurationInterface:
    """A latency model's duration interface: where it is asked, and its parameters
    with their defaults."""

    port: int
    path: str
    parameters: Mapping[str, object]


@dataclass(frozen=True, slots=True)
class NetworkPackage:
    """A read `awere.network-package` document."""

    package: str
    image: ImageDecl
    names: tuple[str, ...]
    network: tuple[str, ...]
    """The names it reaches."""
    ports: tuple[PackagePort, ...]
    start: tuple[str, ...]
    readiness: Readiness
    keep: tuple[str, ...]
    concurrency: int
    duration: DurationInterface | None = None

    def port_for(self, route_port: int) -> PackagePort:
        """The port a route reaches: the route's own port where the package declares
        it, otherwise the package's first port."""
        for item in self.ports:
            if item.port == route_port:
                return item
        return self.ports[0]


def _port(value: object, path: str) -> int:
    return integer(value, path, minimum=MIN_PORT, maximum=65535)


def _relative(value: object, path: str, what: str) -> str:
    found = text(value, path)
    if found.startswith("/") or mount_problem(found) is not None:
        raise DeclarationError(
            path, f"{what} is a relative path without '.', '..' or empty segments"
        )
    return found


def read_network_package_header(value: object) -> dict[str, JsonValue]:
    """Read the format and version of a network package manifest."""
    return read_format(value, "", _FORMAT, _READ)


def read_network_package(value: object) -> NetworkPackage:
    """Read a network package's manifest.

    Raises:
        DeclarationError: it is not an `awere.network-package` of version 1 with the
            members of S9 9.6.9.
    """
    body = members(
        value,
        "",
        required=(
            "format",
            "version",
            "package",
            "image",
            "names",
            "ports",
            "start",
            "readiness",
            "concurrency",
        ),
        optional=("network", "keep", "duration"),
    )
    read_network_package_header(body)
    image = read_image(body["image"], "/image")
    names = tuple(
        text(item, join("/names", index)).lower().rstrip(".")
        for index, item in enumerate(sequence(body["names"], "/names"))
    )
    if not names and "duration" not in body:
        raise DeclarationError("/names", "a package serves at least one name")
    unique(names, "/names", "names")
    reached = []
    for index, item in enumerate(sequence(body.get("network", []), "/network")):
        need = members(item, join("/network", index), required=("name",))
        reached.append(text(need["name"], join(join("/network", index), "name")))
    unique(reached, "/network", "names")
    ports = []
    for index, item in enumerate(sequence(body["ports"], "/ports")):
        where = join("/ports", index)
        port = members(item, where, required=("port", "protocol"))
        ports.append(
            PackagePort(
                _port(port["port"], join(where, "port")),
                text(port["protocol"], join(where, "protocol")),
            )
        )
    if not ports:
        raise DeclarationError("/ports", "a package declares at least one port")
    unique([item.port for item in ports], "/ports", "ports")
    start = tuple(
        text(item, join("/start", index))
        for index, item in enumerate(sequence(body["start"], "/start"))
    )
    if not start:
        raise DeclarationError("/start", "start names a program of the bundle")
    _relative(start[0], "/start/0", "the program")
    ready = members(
        body["readiness"], "/readiness", required=("port", "path", "timeout")
    )
    ready_port = _port(ready["port"], "/readiness/port")
    if ready_port not in {item.port for item in ports}:
        raise DeclarationError("/readiness/port", "readiness polls a declared port")
    path = text(ready["path"], "/readiness/path")
    if not path.startswith("/"):
        raise DeclarationError("/readiness/path", "the path starts with /")
    try:
        timeout = parse_duration(text(ready["timeout"], "/readiness/timeout"))
    except ValueError as error:
        raise DeclarationError("/readiness/timeout", str(error)) from None
    if timeout <= 0:
        raise DeclarationError("/readiness/timeout", "the timeout is positive")
    keep = tuple(
        _relative(item, join("/keep", index), "a kept directory")
        for index, item in enumerate(sequence(body.get("keep", []), "/keep"))
    )
    unique(keep, "/keep", "directories")
    for inner in keep:
        for outer in keep:
            if inner != outer and inner.startswith(outer + "/"):
                raise DeclarationError("/keep", f"{inner} lies inside {outer}")
    interface = None
    if "duration" in body:
        declared = members(
            body["duration"], "/duration", required=("port", "path", "parameters")
        )
        port = _port(declared["port"], "/duration/port")
        if port not in {item.port for item in ports}:
            raise DeclarationError("/duration/port", "the interface is a declared port")
        where = text(declared["path"], "/duration/path")
        if not where.startswith("/"):
            raise DeclarationError("/duration/path", "the path starts with /")
        parameters = declared["parameters"]
        if not isinstance(parameters, Mapping) or not all(
            isinstance(name, str) and name for name in parameters
        ):
            raise DeclarationError(
                "/duration/parameters", "the parameters map names to their defaults"
            )
        interface = DurationInterface(port, where, dict(parameters))
    return NetworkPackage(
        package=text(body["package"], "/package"),
        image=image,
        names=names,
        network=tuple(reached),
        ports=tuple(ports),
        start=start,
        readiness=Readiness(ready_port, path, timeout),
        keep=keep,
        concurrency=integer(
            body["concurrency"], "/concurrency", minimum=1, maximum=1024
        ),
        duration=interface,
    )


def is_network_package(document: object) -> bool:
    return isinstance(document, Mapping) and document.get("format") == _FORMAT
