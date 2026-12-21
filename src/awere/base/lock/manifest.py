"""The component manifest of framework contract 1.0 (spec S2 2.2-2.3, S3 3.1).

A manifest is a canonical-JSON document. `Manifest.from_document` reads it strictly
and `to_document` writes the same document back, so a manifest round-trips and has a
stable digest. The manifest digest is the SHA-256 of its canonical encoding.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from fractions import Fraction
from typing import cast

from awere.base.canonical import JsonValue, canonical_bytes
from awere.base.digest import sha256_text
from awere.base.duration import format_duration
from awere.base.lock.credentials import (
    CREDENTIAL_USES,
    CredentialNeed,
    credential_needs,
)
from awere.base.lock.reading import (
    DeclarationError,
    body_pointer,
    boolean,
    choice,
    digest,
    duration,
    extension_members,
    integer,
    join,
    members,
    name,
    names,
    read_extensions,
    read_format,
    sequence,
    text,
    unique,
)
from awere.base.schema.compat import SchemaRef
from awere.base.schema.model import parse_version

MANIFEST_FORMAT = "awere.manifest"
MANIFEST_FORMAT_VERSION = 1

CATEGORIES = ("causal", "evaluator")
DRIVING = ("advance", "real")
DURATION_SOURCES = ("declared", "measured")
"""The duration sources of the run spec and the lock (S4 4.4.2)."""
DATA_MODES = ("rw", "ro")
MIN_ISOLATION = ("L3", "L4")
"""The values of `min_isolation`: an image already says L2 (S2 2.3)."""
_OPTIONAL_MEMBERS = (
    "image",
    "min_isolation",
    "network",
    "views",
    "snapshot_directories",
    "output_directories",
)
RETRIES = ("none", "single_step")
ROLES = ("data", "control", "request", "reply")
DIRECTIONS = ("in", "out")
DATA_NAME = re.compile(r"[a-z][a-z0-9-]*")
"""The name of a data entry: the part `data/<name>.tar` of the package."""
PORT_KINDS = ("request", "reply", "dynamic_instance_request", "dynamic_instance_reply")
"""The port kinds that a lock records (S6B B.2 `port_kinds`); other ports are messages."""
DYNAMIC_INSTANCE_SCHEMA_IDS = ("awere.dynamic-instances",)
"""The schemas of dynamic-instance request and reply ports (S3 3.8)."""


@dataclass(frozen=True, slots=True)
class PortDecl:
    """A port declaration (S3 3.1)."""

    name: str
    direction: str
    schema: SchemaRef
    role: str = "data"


@dataclass(frozen=True, slots=True)
class DataDecl:
    """A data entry (S2 2.3): its mount and optional package part. A required bound
    entry has no part; an optional bound entry uses its part as the default."""

    name: str
    mount: str
    """A relative path below the instance's working directory, or an absolute path,
    presented by a sandbox or resolved through a bound data handle at debug."""
    mode: str = "rw"
    """`rw`, a fresh writable copy for each instance, or `ro`, one shared unpack."""

    bound: bool = False
    optional: bool = False

    def to_document(self) -> dict[str, JsonValue]:
        result: dict[str, JsonValue] = {"mount": self.mount}
        if self.mode != "rw":
            result["mode"] = self.mode
        if self.bound:
            result["bound"] = True
        if self.optional:
            result["optional"] = True
        return result

    @property
    def absolute(self) -> bool:
        return self.mount.startswith("/")

    @property
    def segments(self) -> tuple[str, ...]:
        return tuple(self.mount.strip("/").split("/"))


@dataclass(frozen=True, slots=True)
class ProtocolDecl:
    """The supported S5 versions and the named features of the component (S5 5.6).

    `versions` maps a major version to its supported `(minor_min, minor_max)`.
    """

    versions: Mapping[int, tuple[int, int]]
    features: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True)
class HostDecl:
    """The host program of a component (S2 2.3): an argv list whose first element is
    a path relative to the component package, followed by fixed arguments."""

    command: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ImageDecl:
    """An OCI image (S2 2.3): the digest of one platform's image manifest is its
    identity, and `reference` only says where to fetch it."""

    digest: str
    reference: str | None = None

    def to_document(self) -> dict[str, JsonValue]:
        result: dict[str, JsonValue] = {"digest": self.digest}
        if self.reference is not None:
            result["reference"] = self.reference
        return result


@dataclass(frozen=True, slots=True)
class ViewDecl:
    """A view format that the component emits (S2 2.3)."""

    format: str
    version: int

    def to_document(self) -> dict[str, JsonValue]:
        return {"format": self.format, "version": self.version}


@dataclass(frozen=True, slots=True)
class NetworkNeedDecl:
    """A network name the component reaches (S2 2.3). It grants nothing: `credentials`
    keeps each need as declared, with its `position` and `placeholder` documents."""

    name: str
    optional: bool = False
    credentials: tuple[Mapping[str, JsonValue], ...] = ()
    bound: bool = False

    def to_document(self) -> dict[str, JsonValue]:
        result: dict[str, JsonValue] = {"name": self.name}
        if self.optional:
            result["optional"] = True
        if self.bound:
            result["bound"] = True
        if self.credentials:
            result["credentials"] = [dict(item) for item in self.credentials]
        return result


@dataclass(frozen=True, slots=True)
class Manifest:
    """The declarations of a component (S2 2.3)."""

    entry: str
    ports: tuple[PortDecl, ...]
    config_schema: SchemaRef
    protocol: ProtocolDecl
    host: HostDecl
    """The component's host program (S2 2.3): there is no default host."""
    category: str = "causal"
    driving: str = "advance"
    duration_source: str = "declared"
    lookahead: Fraction = Fraction(0)
    snapshot: bool = False
    deterministic: bool = False
    """Absent means false: a component that does not declare determinism is not
    deterministic."""
    retry: str | None = None
    """The declared retry; None when absent, so that planning applies the default."""
    credentials: tuple[CredentialNeed, ...] = ()
    data: tuple[DataDecl, ...] = ()
    """The data entries, sorted by name."""
    metadata: Mapping[str, JsonValue] = field(default_factory=dict)
    annotations: Mapping[str, JsonValue] = field(default_factory=dict)
    image: ImageDecl | None = None
    min_isolation: str | None = None
    network: tuple[NetworkNeedDecl, ...] = ()
    views: tuple[ViewDecl, ...] = ()
    snapshot_directories: tuple[str, ...] = ()
    output_directories: tuple[str, ...] = ()
    version: int = MANIFEST_FORMAT_VERSION

    @property
    def duration_kind(self) -> str:
        """The duration source as the run spec and the lock name it (S4 4.4.2)."""
        return self.duration_source

    def needed_features(self) -> frozenset[str]:
        """The protocol features that a host of this component needs (S5 5.6.1)."""
        needs: set[str] = set()
        if self.driving == "real":
            needs.add("real_component")
        if self.duration_source == "measured":
            needs.add("measured")
        return frozenset(needs)

    def port(self, port_name: str) -> PortDecl | None:
        for port in self.ports:
            if port.name == port_name:
                return port
        return None

    @classmethod
    def from_document(cls, document: object) -> Manifest:
        """Read a manifest document strictly (S0 0.6).

        Raises:
            DeclarationError: The document is no such manifest. Other format versions
                are refused with the shared version message.
        """
        found = read_format(document, "", MANIFEST_FORMAT, MANIFEST_FORMAT_VERSION)
        body = members(
            found,
            "",
            required=(
                "format",
                "version",
                "entry",
                "ports",
                "config_schema",
                "protocol",
                "host",
            ),
            optional=(
                "category",
                "driving",
                "duration_source",
                "lookahead",
                "snapshot",
                "deterministic",
                "retry",
                "credentials",
                "data",
                "metadata",
                "annotations",
                *_OPTIONAL_MEMBERS,
            ),
        )
        ports = tuple(
            _port(item, join("/ports", index))
            for index, item in enumerate(sequence(body["ports"], "/ports"))
        )
        unique([port.name for port in ports], "/ports", "port names")
        metadata, annotations = read_extensions(body, "")
        credentials = credential_needs(
            body.get("credentials", []),
            "/credentials",
            CREDENTIAL_USES,
        )
        network = _network(body.get("network", []), "/network")
        unique(
            [need.name for need in credentials]
            + [str(need["name"]) for item in network for need in item.credentials],
            "/network",
            "need names across credentials and the network names",
        )
        return cls(
            entry=text(body["entry"], "/entry"),
            ports=ports,
            config_schema=_schema_ref(body["config_schema"], "/config_schema"),
            protocol=_protocol(body["protocol"], "/protocol"),
            category=choice(body.get("category", "causal"), "/category", CATEGORIES),
            driving=choice(body.get("driving", "advance"), "/driving", DRIVING),
            duration_source=choice(
                body.get("duration_source", "declared"),
                "/duration_source",
                DURATION_SOURCES,
            ),
            lookahead=duration(body.get("lookahead", "0"), "/lookahead"),
            snapshot=boolean(body.get("snapshot", False), "/snapshot"),
            deterministic=boolean(body.get("deterministic", False), "/deterministic"),
            retry=choice(body["retry"], "/retry", RETRIES) if "retry" in body else None,
            credentials=credentials,
            # Read once, here, so that its errors keep their place among the others'.
            data=(data := _data(body["data"], "/data") if "data" in body else ()),
            metadata=metadata,
            annotations=annotations,
            host=_host(body["host"], "/host"),
            image=read_image(body["image"], "/image") if "image" in body else None,
            min_isolation=choice(body["min_isolation"], "/min_isolation", MIN_ISOLATION)
            if "min_isolation" in body
            else None,
            network=network,
            views=_views(body.get("views", []), "/views"),
            snapshot_directories=_snapshot_directories(body, data),
            output_directories=_output_directories(body, data),
        )

    def to_document(self) -> dict[str, object]:
        """The manifest as a canonical-JSON document, defaults written explicitly."""
        result: dict[str, object] = {
            "format": MANIFEST_FORMAT,
            "version": MANIFEST_FORMAT_VERSION,
            "category": self.category,
            "entry": self.entry,
            "ports": [_port_document(port) for port in self.ports],
            "config_schema": _schema_document(self.config_schema),
            "driving": self.driving,
            "duration_source": self.duration_source,
            "lookahead": format_duration(self.lookahead),
            "snapshot": self.snapshot,
            "deterministic": self.deterministic,
            "credentials": [need.to_document() for need in self.credentials],
            "protocol": {
                "versions": {
                    str(major): {"minor_min": low, "minor_max": high}
                    for major, (low, high) in sorted(self.protocol.versions.items())
                },
                "features": sorted(self.protocol.features),
            },
        }
        if self.retry is not None:
            result["retry"] = self.retry
        result["host"] = {"command": list(self.host.command)}
        if self.data:
            result["data"] = {entry.name: entry.to_document() for entry in self.data}
        if self.image is not None:
            result["image"] = self.image.to_document()
        if self.min_isolation is not None:
            result["min_isolation"] = self.min_isolation
        if self.network:
            result["network"] = [need.to_document() for need in self.network]
        if self.views:
            result["views"] = [view.to_document() for view in self.views]
        if self.snapshot_directories:
            result["snapshot_directories"] = list(self.snapshot_directories)
        if self.output_directories:
            result["output_directories"] = list(self.output_directories)
        result.update(extension_members(self.metadata, self.annotations))
        return result

    def digest(self) -> str:
        """The manifest digest: SHA-256 of the canonical encoding of the document."""
        return manifest_digest(self.to_document())


def manifest_digest(document: object) -> str:
    """The digest of a manifest document as the lock records it."""
    return sha256_text(canonical_bytes(document))


def host_program_problem(program: str) -> str | None:
    """Why `program` cannot be the host program of a package, or None.

    It is a relative path inside the package, spelled without `..`, empty or `.`
    segments. Whether it stays inside after symbolic links are resolved is checked
    by the launcher (S5 5.2.1), which resolves the real file."""
    if not program or "\0" in program or "\\" in program:
        return "the program is empty or holds a NUL or a backslash"
    if program.startswith("/"):
        return "the program is an absolute path; it is relative to the package"
    if any(part in ("", ".", "..") for part in program.split("/")):
        return "the program path has an empty, '.' or '..' segment"
    return None


def _host(value: object, path: str) -> HostDecl:
    body = members(value, path, required=("command",))
    return HostDecl(read_host_command(body["command"], join(path, "command")))


def read_host_command(value: object, path: str) -> tuple[str, ...]:
    """Read the bundle-relative program and its fixed argv from a manifest or lock."""
    command = []
    for index, item in enumerate(sequence(value, path)):
        if not isinstance(item, str):
            raise DeclarationError(join(path, index), "expected a string")
        if "\0" in item:
            raise DeclarationError(join(path, index), "a host argument contains NUL")
        command.append(item)
    if not command:
        raise DeclarationError(path, "a host command names at least its program")
    problem = host_program_problem(command[0])
    if problem is not None:
        raise DeclarationError(join(path, 0), problem)
    return tuple(command)


def mount_problem(mount: str) -> str | None:
    """Why `mount` is not a mount location, or None: a relative path without `.`,
    `..` or empty segments, or such a path after a leading `/` (absolute)."""
    if not mount or "\0" in mount or "\\" in mount:
        return "the mount is empty or holds a NUL or a backslash"
    relative = mount[1:] if mount.startswith("/") else mount
    if any(part in ("", ".", "..") for part in relative.split("/")):
        return "the mount path has an empty, '.' or '..' segment"
    return None


RESERVED_MOUNTS = ("/awere", "/proc", "/dev", "/sys", "/tmp")
"""The places that a sandbox makes itself: an absolute mount touches none (S2 2.3)."""


def reserved_mount(mount: str) -> str | None:
    """Why the absolute `mount` touches a reserved place, or None."""
    for place in RESERVED_MOUNTS:
        if mount == place or mount.startswith(place + "/"):
            return f"the mount {mount!r} touches {place}, which a sandbox makes itself"
    return None


def read_image(value: object, path: str) -> ImageDecl:
    """Validate a present package image declaration."""
    body = members(value, path, required=("digest",), optional=("reference",))
    return ImageDecl(
        digest(body["digest"], join(path, "digest")),
        text(body["reference"], join(path, "reference"))
        if "reference" in body
        else None,
    )


def _views(value: object, path: str) -> tuple[ViewDecl, ...]:
    found = []
    for index, item in enumerate(sequence(value, path)):
        where = join(path, index)
        body = members(item, where, required=("format", "version"))
        found.append(
            ViewDecl(
                text(body["format"], join(where, "format")),
                integer(body["version"], join(where, "version"), minimum=1),
            )
        )
    unique([view.format for view in found], path, "view formats")
    return tuple(found)


def _network_credential(value: object, path: str) -> Mapping[str, JsonValue]:
    body = members(value, path, required=("name", "position", "placeholder"))
    name(body["name"], join(path, "name"))
    position = members(
        body["position"],
        join(path, "position"),
        optional=("header", "prefix", "query", "body"),
    )
    if sum(key in position for key in ("header", "query", "body")) != 1 or (
        "prefix" in position and "header" not in position
    ):
        raise DeclarationError(
            join(path, "position"),
            "a position is {header, prefix}, {query} or {body}",
        )
    for key, item in position.items():
        where = join(join(path, "position"), key)
        if key == "body":
            body_pointer(item, where)
        elif key != "prefix":
            text(item, where)
        elif not isinstance(item, str):
            raise DeclarationError(where, "expected a string")
    placeholder = members(
        body["placeholder"], join(path, "placeholder"), optional=("environment", "file")
    )
    if len(placeholder) != 1:
        raise DeclarationError(
            join(path, "placeholder"), "a placeholder is {environment} or {file}"
        )
    ((kind, source),) = placeholder.items()
    where = join(join(path, "placeholder"), kind)
    place = text(source, where)
    if "\0" in place or (kind == "environment" and "=" in place):
        raise DeclarationError(where, "a variable has no '=' and a path no NUL")
    if kind == "file" and (problem := placeholder_file_problem(place)):
        raise DeclarationError(where, problem)
    return cast(Mapping[str, JsonValue], body)


def placeholder_file_problem(file: str) -> str | None:
    """Why `file` is not a place for a placeholder, or None: a path below the working
    directory, without `.`, `..` or empty segments (S9 9.8)."""
    if file.startswith("/"):
        return "the file is an absolute path; it lies below the working directory"
    if "\\" in file or any(part in ("", ".", "..") for part in file.split("/")):
        return "the file path has an empty, '.' or '..' segment or a backslash"
    return None


def _network(value: object, path: str) -> tuple[NetworkNeedDecl, ...]:
    found = []
    for index, item in enumerate(sequence(value, path)):
        where = join(path, index)
        body = members(
            item,
            where,
            required=("name",),
            optional=("optional", "credentials", "bound"),
        )
        bound = boolean(body.get("bound", False), join(where, "bound"))
        found.append(
            NetworkNeedDecl(
                (name if bound else text)(body["name"], join(where, "name")),
                boolean(body.get("optional", False), join(where, "optional")),
                tuple(
                    _network_credential(need, join(join(where, "credentials"), number))
                    for number, need in enumerate(
                        sequence(
                            body.get("credentials", []), join(where, "credentials")
                        )
                    )
                ),
                bound,
            )
        )
    unique([need.name for need in found], path, "network names")
    unique(
        [str(need["name"]) for item in found for need in item.credentials],
        path,
        "credential need names across the network names",
    )
    return tuple(found)


def _inside(inner: str, outer: str) -> bool:
    return inner == outer or inner.startswith(outer + "/")


def _directory_problem(directory: str, data: tuple[DataDecl, ...]) -> str | None:
    """Why a snapshot directory lies where nothing can be kept, or None: it is relative
    to the working directory, or at or below an absolute `rw` mount, and it is not a
    read-only mount, which a capture would see as empty from outside."""
    for entry in data:
        if entry.mode == "ro" and (
            _inside(directory, entry.mount) or _inside(entry.mount, directory)
        ):
            return f"the snapshot directory overlaps the read-only mount {entry.mount}"
    if directory.startswith("/") and not any(
        entry.absolute and entry.mode == "rw" and _inside(directory, entry.mount)
        for entry in data
    ):
        return "an absolute snapshot directory lies at or below an absolute rw mount"
    return None


def _declared_directories(
    body: Mapping[str, object], data: tuple[DataDecl, ...], member: str, what: str
) -> list[str]:
    """The paths of a directory list, by the rules that snapshot and output directories
    share: no path twice, none inside another of the same or the other list."""
    if member not in body:
        return []
    path = f"/{member}"
    found = []
    for index, item in enumerate(sequence(body[member], path)):
        where = join(path, index)
        problem = mount_problem(text(item, where))
        if problem is None:
            problem = _directory_problem(cast(str, item), data)
        if problem is not None:
            raise DeclarationError(where, problem)
        found.append(cast(str, item))
    unique(found, path, f"{what} directories")
    other = (
        "output_directories"
        if member == "snapshot_directories"
        else "snapshot_directories"
    )
    others = _paths(body, other)
    for inner in found:
        for outer in [*found, *others]:
            if inner != outer and _inside(inner, outer):
                raise DeclarationError(
                    path, f"the {what} directory {inner} lies inside {outer}"
                )
            if inner != outer and _inside(outer, inner) and outer in others:
                raise DeclarationError(
                    path, f"the {what} directory {inner} contains {outer}"
                )
    return found


def _snapshot_directories(
    body: Mapping[str, object], data: tuple[DataDecl, ...]
) -> tuple[str, ...]:
    found = _declared_directories(body, data, "snapshot_directories", "snapshot")
    if found and body.get("snapshot") is not True:
        raise DeclarationError(
            "/snapshot_directories", "snapshot directories require `snapshot: true`"
        )
    return tuple(found)


def _output_directories(
    body: Mapping[str, object], data: tuple[DataDecl, ...]
) -> tuple[str, ...]:
    found = _declared_directories(body, data, "output_directories", "output")
    shared = sorted(set(found) & set(_paths(body, "snapshot_directories")))
    if shared:
        raise DeclarationError(
            "/output_directories",
            f"{shared[0]} is both a snapshot directory and an output directory",
        )
    return tuple(found)


def _paths(body: Mapping[str, object], member: str) -> list[str]:
    found = body.get(member, [])
    if not isinstance(found, list):
        return []
    return [item for item in found if isinstance(item, str)]


def _data(value: object, path: str) -> tuple[DataDecl, ...]:
    if not isinstance(value, dict):
        raise DeclarationError(path, "expected an object of data entries by name")
    entries: list[DataDecl] = []
    for key in sorted(value):
        where = join(path, key)
        if not DATA_NAME.fullmatch(key):
            raise DeclarationError(
                where, "a data entry's name is [a-z][a-z0-9-]*, the name of its part"
            )
        body = members(
            value[key],
            where,
            required=("mount",),
            optional=(
                "mode",
                "bound",
                "optional",
            ),
        )
        mount = text(body["mount"], join(where, "mount"))
        problem = mount_problem(mount) or reserved_mount(mount)
        if problem is not None:
            raise DeclarationError(join(where, "mount"), problem)
        entry = DataDecl(
            key,
            mount,
            choice(body.get("mode", "rw"), join(where, "mode"), DATA_MODES),
            boolean(body.get("bound", False), join(where, "bound")),
            boolean(body.get("optional", False), join(where, "optional")),
        )
        if entry.bound and entry.mode != "ro":
            raise DeclarationError(
                join(where, "mode"), "a bound data entry states mode ro"
            )
        if entry.optional and not entry.bound:
            raise DeclarationError(
                join(where, "optional"), "optional requires a bound data entry"
            )
        for other in entries:
            if other.absolute != entry.absolute:
                continue
            shorter = min(len(other.segments), len(entry.segments))
            if other.segments[:shorter] == entry.segments[:shorter]:
                raise DeclarationError(
                    join(where, "mount"),
                    f"the mount {mount!r} overlaps the mount {other.mount!r} of the"
                    f" data entry {other.name}: two mounts are apart, and neither"
                    " contains the other",
                )
        entries.append(entry)
    return tuple(entries)


def _schema_ref(value: object, path: str) -> SchemaRef:
    body = members(value, path, required=("id", "version"))
    schema_id = text(body["id"], join(path, "id"))
    try:
        return SchemaRef(schema_id, parse_version(text(body["version"], path)))
    except ValueError as error:
        raise DeclarationError(join(path, "version"), str(error)) from None


def _schema_document(ref: SchemaRef) -> dict[str, object]:
    return {"id": ref.id, "version": str(ref.version)}


def _port(value: object, path: str) -> PortDecl:
    body = members(
        value,
        path,
        required=("name", "direction", "schema"),
        optional=("role",),
    )
    port = PortDecl(
        name=name(body["name"], join(path, "name")),
        direction=choice(body["direction"], join(path, "direction"), DIRECTIONS),
        schema=_schema_ref(body["schema"], join(path, "schema")),
        role=choice(body.get("role", "data"), join(path, "role"), ROLES),
    )
    if port.role == "control" and port.direction != "in":
        raise DeclarationError(
            join(path, "role"), "a control port is an input port (S2 2.9)"
        )
    return port


def _port_document(port: PortDecl) -> dict[str, object]:
    return {
        "name": port.name,
        "direction": port.direction,
        "schema": _schema_document(port.schema),
        "role": port.role,
    }


def _protocol(value: object, path: str) -> ProtocolDecl:
    body = members(value, path, required=("versions",), optional=("features",))
    raw = _versions(body["versions"], join(path, "versions"))
    if not raw:
        raise DeclarationError(
            join(path, "versions"), "a component supports at least one version"
        )
    return ProtocolDecl(
        versions=raw,
        features=frozenset(names(body.get("features", []), join(path, "features"))),
    )


def _versions(value: object, path: str) -> dict[int, tuple[int, int]]:
    if not isinstance(value, dict):
        raise DeclarationError(path, "expected an object")
    result: dict[int, tuple[int, int]] = {}
    for key, item in value.items():
        where = join(path, key)
        if not key.isascii() or not key.isdecimal() or (len(key) > 1 and key[0] == "0"):
            raise DeclarationError(where, "a major version is a decimal key")
        body = members(item, where, required=("minor_min", "minor_max"))
        low = integer(body["minor_min"], join(where, "minor_min"), minimum=0)
        high = integer(body["minor_max"], join(where, "minor_max"), minimum=0)
        if low > high:
            raise DeclarationError(where, "minor_min exceeds minor_max")
        result[int(key)] = (low, high)
    return result


def port_kinds(manifest: Manifest) -> dict[str, str]:
    """The kinds of the ports that are not plain message ports (S3 3.4, 3.8, S6B B.2).

    An output port of role `request` or `reply` has that kind. A port of schema
    `awere.dynamic-instances` is `dynamic_instance_request` as
    an output and `dynamic_instance_reply` as an input, whatever its role.
    """
    kinds: dict[str, str] = {}
    for port in manifest.ports:
        if port.schema.id in DYNAMIC_INSTANCE_SCHEMA_IDS:
            kinds[port.name] = (
                "dynamic_instance_request"
                if port.direction == "out"
                else "dynamic_instance_reply"
            )
        elif port.direction == "out" and port.role in ("request", "reply"):
            kinds[port.name] = port.role
    return dict(sorted(kinds.items()))
