"""The manifest of a component class, and its restatement in `hello` (S2 2.3, S5 5.6).

`awere-sdk pack` writes the manifest from the class's declarations. The host reads
the same declarations at launch so the framework can check its `hello` against
the locked manifest.
"""

from __future__ import annotations

from collections.abc import Sequence
from fractions import Fraction
from typing import Any, cast

from awere_sdk._component import Component, View, _Declaration, config_handle
from awere_sdk._declarations import declared_of
from awere_sdk._duration import DurationError, format_duration, parse_duration, to_ticks
from awere_sdk._errors import AuthorError
from awere_sdk._network import Need
from awere_sdk._protocol.constants import MAJOR, SUPPORTED_MINOR_MAX
from awere_sdk._wire import host_protocol_1 as wire
from awere_sdk.canonical import JsonValue

MANIFEST_VERSION = 1
"""The manifest version the SDK writes: see S2 2.3 item 4."""
RETIRED_USES = ("http_header", "http_query")
"""The credential uses that the manifest does not have (S5 5.9)."""
HOST_COMMAND = ("awere-host",)
"""The host of every SDK package: the launcher that pack writes in the bundle root."""
FEATURES = ("directed_delivery", "wake_on")
"""The protocol features of every SDK host; a measured one adds `measured`."""
DURATION_SOURCES = ("declared", "measured")


def duration_source_of(cls: type) -> str:
    """The class's `duration_source` (S4 4.4.2)."""
    value = getattr(cls, "duration_source", "declared")
    if value not in DURATION_SOURCES:
        raise AuthorError(
            f"{cls.__qualname__}.duration_source is declared or measured: {value!r}"
        )
    return cast(str, value)


def features_of(cls: type) -> tuple[str, ...]:
    """The protocol features that the host of the class offers (S5 5.6.1)."""
    if duration_source_of(cls) == "measured":
        return tuple(sorted({*FEATURES, "measured"}))
    return FEATURES


RETRIES = ("none", "single_step")


def lookahead_of(cls: type) -> Fraction:
    value = getattr(cls, "lookahead", 0)
    try:
        if isinstance(value, bool):
            raise TypeError("a duration is a number of seconds")
        if isinstance(value, str):
            result = parse_duration(value)
        elif isinstance(value, float):
            result = Fraction(repr(value))
        else:
            result = Fraction(value)
    except (ValueError, TypeError, DurationError, ArithmeticError) as error:
        raise AuthorError(f"{cls.__qualname__}.lookahead {value!r}: {error}") from None
    if result < 0:
        raise AuthorError(f"{cls.__qualname__}.lookahead is not negative: {value!r}")
    return result


def views_of(cls: type) -> tuple[View, ...]:
    """The view formats the class declares (`views`), each once."""
    found = getattr(cls, "views", ())
    if not isinstance(found, tuple) or not all(isinstance(v, View) for v in found):
        raise AuthorError(
            f"{cls.__qualname__}.views is a tuple of sdk.View declarations"
        )
    names = [view.format for view in found]
    if len(set(names)) != len(names):
        raise AuthorError(f"{cls.__qualname__}.views names a format twice")
    return found


def network_of(cls: type, credential_names: Sequence[str] = ()) -> tuple[Need, ...]:
    """The network needs of a class (`network`): each name once, and each credential
    need name once across the class's credentials and those of all its names."""
    found = getattr(cls, "network", ())
    if isinstance(found, _Declaration):
        return ()  # a port or timer the author named `network`
    if not isinstance(found, tuple) or not all(isinstance(n, Need) for n in found):
        raise AuthorError(
            f"{cls.__qualname__}.network is a tuple of sdk.Need declarations, such as"
            ' (sdk.Need("api.example.org"),)'
        )
    names = [need.name for need in found]
    if len(set(names)) != len(names):
        raise AuthorError(f"{cls.__qualname__}.network names a network name twice")
    needs = [*credential_names, *(c.name for n in found for c in n.credentials)]
    repeated = sorted({n for n in needs if needs.count(n) > 1})
    if repeated:
        raise AuthorError(
            f"{cls.__qualname__}: the credential need {repeated[0]!r} is declared twice"
            " (a need name is unique across credentials and network names)"
        )
    return found


def manifest_document(
    cls: type[Component[Any, Any]], entry: str
) -> dict[str, JsonValue]:
    """The manifest (`awere.manifest` version 1) of the component class `cls`, whose
    entry name is `entry` (`MODULE:CLASS`).

    Raises:
        AuthorError: A declaration has no manifest form.
    """
    declared = declared_of(cls)
    config = config_handle(cls)
    if config is None:
        raise AuthorError(
            f"{cls.__qualname__} has no configuration schema: type the class"
            " Component[Config, State] with a schema class Config, or set"
            " config_schema = sdk.alias(...)"
        )
    deterministic = getattr(cls, "deterministic", False)
    if not isinstance(deterministic, bool):
        raise AuthorError(f"{cls.__qualname__}.deterministic is True or False")
    retry = getattr(cls, "retry", None)
    if retry is not None and retry not in RETRIES:
        raise AuthorError(f"{cls.__qualname__}.retry is none or single_step")
    document: dict[str, JsonValue] = {
        "format": "awere.manifest",
        "version": MANIFEST_VERSION,
        "entry": entry,
        "host": {"command": list(HOST_COMMAND)},
        "ports": [
            {
                "direction": port.direction,
                "name": port.name,
                "role": port.role,
                "schema": {"id": port.schema.id, "version": port.schema.version},
            }
            for port in sorted(declared.ports.values(), key=lambda p: p.name)
        ],
        "config_schema": {"id": config.id, "version": config.version},
        "lookahead": format_duration(lookahead_of(cls)),
        "duration_source": duration_source_of(cls),
        "deterministic": deterministic,
        "snapshot": cls.restorable,
        "protocol": {
            "versions": {
                str(MAJOR): {
                    "minor_min": 0,
                    "minor_max": SUPPORTED_MINOR_MAX,
                }
            },
            "features": list(features_of(cls)),
        },
    }
    views = views_of(cls)
    if views:
        document["views"] = [
            {"format": view.format, "version": view.version} for view in views
        ]
    network = network_of(cls, [need.name for need in declared.credentials.values()])
    if network:
        document["network"] = [need.document() for need in network]
    if retry is not None:
        document["retry"] = retry
    for name, need in sorted(declared.credentials.items()):
        if need.use in RETIRED_USES:
            raise AuthorError(
                f"{cls.__qualname__}.{name}: the use {need.use} is not in manifest"
                f" version 1. Declare the network name with sdk.Need and the key with"
                ' sdk.Mediated, such as network = (sdk.Need("api.example.org",'
                ' credentials=(sdk.Mediated("key", header="authorization",'
                ' prefix="Bearer ", environment="API_KEY"),)),); the mediator'
                " puts the key in the request"
            )
    if declared.credentials:
        document["credentials"] = [
            need.document() for _, need in sorted(declared.credentials.items())
        ]
    if declared.data:
        document["data"] = {
            name: entry.document() for name, entry in sorted(declared.data.items())
        }
    if declared.image is not None:
        document["image"] = declared.image.document()
    if declared.snapshot_directories:
        document["snapshot_directories"] = list(declared.snapshot_directories)
    if declared.output_directories:
        document["output_directories"] = list(declared.output_directories)
    return document


def resolve_retry(*, deterministic: bool, declared: str | None) -> str:
    """The retry that applies (S2 2.3): `none` for a component that is not
    deterministic, else the declared value, else `single_step`."""
    if not deterministic:
        return "none"
    return declared or "single_step"


def declarations(cls: type[Component[Any, Any]], timebase: int) -> wire.Declarations:
    """What the host restates in `hello` for the class, with the lookahead in ticks at
    the run's `timebase` (rounded up, S4 4.2)."""
    declared = declared_of(cls)
    deterministic = bool(getattr(cls, "deterministic", False))
    return wire.Declarations(
        category="causal",
        driving="advance",
        # Host protocol 1.x spells `declared` as `model` (S4 4.4.2).
        duration_source="measured"
        if duration_source_of(cls) == "measured"
        else "model",
        lookahead=to_ticks(lookahead_of(cls), timebase).ticks,
        ports=tuple(
            wire.PortDeclaration(
                direction=port.direction,
                name=port.name,
                role=cast(wire.PortRole, port.role),
                schema=wire.SchemaReference(
                    id=port.schema.id, version=port.schema.version
                ),
            )
            for port in sorted(declared.ports.values(), key=lambda p: p.name)
        ),
        deterministic=deterministic,
        retry=cast(
            wire.Retry,
            resolve_retry(
                deterministic=deterministic,
                declared=getattr(cls, "retry", None),
            ),
        ),
        snapshot=cls.restorable,
    )
