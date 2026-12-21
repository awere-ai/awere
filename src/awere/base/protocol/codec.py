"""Envelope and message codec (spec S5 5.4, 5.5, 5.14).

`MessageCodec` turns the payload of a message frame into a typed message and back.
It enforces, in this order, for every received message:

1. strict UTF-8 JSON (S1 decoding rules; non-canonical bytes are accepted);
2. the envelope: exactly `id`, `instance`, `kind`, `body`, and optionally `re`;
3. the kind is in the schema of the negotiated minor version;
4. `id` is greater than every earlier `id` of that direction;
5. the sender may send the kind (direction);
6. the whole message conforms to the schema of the negotiated minor version, so an
   unknown field, enum value or variant, and a field of a later minor version, are
   refused;
7. the `objects` of every input and output value and of an evidence record are
   sorted by pointer without repeats, and each names a member of the value that is
   a well-formed object reference (5.7.2);
8. the kind's `instance` scope and `re` policy;
9. features: the kind, and every gated field, belongs to a negotiated feature.

Before `welcome` the newest schema validates, and no feature is in use.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import cast

from awere.base.canonical import JsonValue, canonical_bytes, parse_json_bytes
from awere.base.generated import host_protocol_1 as generated
from awere.base.protocol.catalogue import (
    Catalogue,
    KindInfo,
    build_catalogue,
    used_features,
)
from awere.base.protocol.errors import MessageError
from awere.base.protocol.objects import listed_objects
from awere.base.schema.model import Schema
from awere.base.schema.validate import ValidationError, validate

type Message = generated.Message

_ENVELOPE = frozenset({"id", "instance", "kind", "body"})


def default_schemas() -> dict[int, Schema]:
    """The schemas this implementation holds, by minor version."""
    schema = generated.BINDING.schema
    return {schema.version.minor: schema}


class MessageCodec:
    """Encoder and decoder of one end of one connection.

    `role` is the role of the end that owns this codec: ``"framework"`` or
    ``"host"``. It receives the kinds that the other role (or ``both``) sends.
    """

    def __init__(self, role: str, schemas: Mapping[int, Schema] | None = None) -> None:
        if role not in ("framework", "host"):
            raise ValueError(f"unknown role {role!r}")
        self.role = role
        self.peer = "host" if role == "framework" else "framework"
        self._schemas = dict(schemas if schemas is not None else default_schemas())
        self._catalogues = {
            minor: build_catalogue(schema) for minor, schema in self._schemas.items()
        }
        self.minor: int | None = None
        self.features: frozenset[str] = frozenset()
        self._last_received = 0
        self._last_sent = 0

    # Negotiation -------------------------------------------------------------------

    @property
    def newest_minor(self) -> int:
        return max(self._schemas)

    def negotiated(self, minor: int, features: frozenset[str]) -> None:
        """Fix the schema minor version and the features in use (after welcome)."""
        if minor not in self._schemas:
            raise ValueError(f"no schema for minor version {minor}")
        self.minor = minor
        self.features = features

    @property
    def catalogue(self) -> Catalogue:
        return self._catalogues[
            self.minor if self.minor is not None else self.newest_minor
        ]

    def info(self, kind: str) -> KindInfo | None:
        return self.catalogue.kinds.get(kind)

    # Sending -----------------------------------------------------------------------

    def next_id(self) -> int:
        """Reserve the next id of the sending direction."""
        self._last_sent += 1
        return self._last_sent

    def encode(self, message: Message) -> bytes:
        """Canonical bytes of an outgoing message, after the sender's own checks.

        A sender MUST NOT send a kind, field or variant of a later minor version
        than the negotiated one, or of a feature that was not negotiated (5.5.2).
        The message is validated against the schema of the negotiated minor version,
        as a receiver validates it: the bindings are of the newest one and would
        otherwise let a field of a later minor version through.
        """
        value = generated.BINDING.to_value(message)
        kind = value["kind"]
        assert isinstance(kind, str)
        schema = self._schemas[
            self.minor if self.minor is not None else self.newest_minor
        ]
        try:
            validate(schema, value, "Message")
        except ValidationError as error:
            raise MessageError(
                "schema_invalid", f"{error.pointer or '/'}: {error.reason}"
            ) from None
        info = self.catalogue.kinds[kind]
        if not info.sent_by(self.role):
            raise ValueError(f"a {self.role} does not send {kind!r}")
        self._check_routing(info, value, outgoing=True)
        self._check_features(info, value)
        return canonical_bytes(value)

    # Receiving ---------------------------------------------------------------------

    def decode(self, payload: bytes) -> Message:
        """Decode and check one received message frame."""
        value = self.decode_value(payload)
        return cast(Message, generated.BINDING.build("Message", value))

    def seen(self, identifier: int) -> None:
        """Declare that ids up to `identifier` were received (for vectors and resumption)."""
        self._last_received = identifier

    def decode_value(self, payload: bytes) -> dict[str, JsonValue]:
        """The checked message as a validated value (defaults applied)."""
        try:
            raw = parse_json_bytes(payload)
        except ValueError as error:
            raise MessageError("json_invalid", str(error)) from None
        if not isinstance(raw, dict):
            raise MessageError("envelope_invalid", "the message is not a JSON object")
        members = set(raw)
        if not _ENVELOPE <= members or not members <= _ENVELOPE | {"re"}:
            problems = sorted(_ENVELOPE - members) + sorted(
                members - _ENVELOPE - {"re"}
            )
            raise MessageError(
                "envelope_invalid", f"missing or extra members: {problems}"
            )
        kind = raw["kind"]
        info = self.catalogue.kinds.get(kind) if isinstance(kind, str) else None
        if info is None:
            raise MessageError("message_kind_unknown", f"unknown message kind {kind!r}")
        identifier = raw["id"]
        if type(identifier) is not int or identifier < 1:
            raise MessageError("id_order_invalid", "id is not a positive integer")
        if identifier <= self._last_received:
            raise MessageError(
                "id_order_invalid",
                f"id {identifier} does not exceed the previous id {self._last_received}",
            )
        self._last_received = identifier
        if not info.sent_by(self.peer):
            raise MessageError(
                "message_direction_invalid", f"a {self.peer} does not send {kind!r}"
            )
        schema = self._schemas[
            self.minor if self.minor is not None else self.newest_minor
        ]
        try:
            value = validate(schema, raw, "Message")
        except ValidationError as error:
            raise MessageError(
                "schema_invalid", f"{error.pointer or '/'}: {error.reason}"
            ) from None
        assert isinstance(value, dict)
        _check_objects(kind, value["body"])
        self._check_routing(info, raw, outgoing=False)
        self._check_features(info, raw)
        return value

    # Shared checks -----------------------------------------------------------------

    def _check_routing(
        self, info: KindInfo, value: Mapping[str, object], *, outgoing: bool
    ) -> None:
        instance = value["instance"]
        has_re = value.get("re") is not None
        if info.scope == "connection" and instance != "":
            raise MessageError(
                "message_scope_invalid",
                f"{info.kind} is connection-level: instance must be empty",
            )
        if info.scope == "instance" and instance == "":
            raise MessageError(
                "message_scope_invalid", f"{info.kind} needs a component instance"
            )
        if info.scope == "either" and has_re != (instance != ""):
            raise MessageError(
                "message_scope_invalid",
                f"{info.kind}: an instance goes with re, and only then",
            )
        if info.re == "none" and has_re:
            raise MessageError(
                "correlation_invalid", f"{info.kind} does not answer anything"
            )
        if info.re == "required" and not has_re:
            raise MessageError(
                "correlation_invalid", f"{info.kind} must name the message it answers"
            )

    def _check_features(self, info: KindInfo, value: object) -> None:
        if info.feature is not None and info.feature not in self.features:
            raise MessageError(
                "feature_unsupported", f"{info.kind} needs feature {info.feature!r}"
            )
        for feature in sorted(used_features(self.catalogue, value, "Message")):
            if feature not in self.features:
                raise MessageError(
                    "feature_unsupported",
                    f"a field of {info.kind} needs feature {feature!r}",
                )


def _check_objects(kind: str, body: object) -> None:
    """The `objects` of the values of a validated body (5.7.2); see the module."""
    assert isinstance(body, dict)
    if kind == "evidence":
        _check_listed(body["record"], body["object_pointers"], "the evidence record")
        return
    for member in ("inputs", "outputs"):
        for item in body.get(member, []) if kind in _VALUE_KINDS else []:
            _check_listed(
                item["value"],
                item["object_pointers"],
                f"{member[:-1]} {item.get('id', item.get('port'))!r}",
            )


_VALUE_KINDS = frozenset({"advance", "advanced", "deliver", "emit"})
"""The kinds whose `inputs` or `outputs` carry values."""


def _check_listed(value: object, objects: list[str], what: str) -> None:
    try:
        listed_objects(value, objects, what)
    except ValueError as error:
        raise MessageError("object_pointers_invalid", str(error)) from None
