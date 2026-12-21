"""Strict decoding of the normative journal payloads (S7B 7B.1 and 7B.3–6).

A reader MUST refuse an unknown member and a missing required member of a payload of
a normative type, at the version its header names. One decoder serves every reader:
the payload is checked against its type in the built-in schema
`awere.journal-record` 1.0, which declares one payload form per record type. The
schema describes the member tables of S7B; rules it cannot state (orders, conditional
members) stay with the fold and replay verification.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from functools import cache
from typing import cast

from awere.attempt.records import (
    ATTEMPT_ENDED,
    ATTEMPT_STARTED,
    COMMIT,
    FRAMEWORK_EVENT,
    HOLD,
    NETWORK,
    RECORD_TYPES,
    RECORDING_SELECTED,
    REJECTED,
    RESUMED,
    RecordError,
    framework_event_problem,
)
from awere.base.canonical import JsonValue
from awere.base.schema import Schema, ValidationError, Version, validate
from awere.schedule.network import settled_duration
from awere.schemas.builtin import builtin_schema
from awere.schemas.documents import check_http_head
from awere.storage.record_roles import require_version

NORMATIVE = frozenset(name for name, value in RECORD_TYPES.items() if value.normative)
"""The record types with normative payload forms (S7B 7B.3–6)."""


@cache
def _schema() -> Schema:
    found = builtin_schema("awere.journal-record", Version(1, 0))
    assert found is not None, "the built-in journal-record schema is missing"
    return found


def type_name(record_type: str) -> str:
    """The schema type of a payload: the record type without `run.`, in CamelCase."""
    return "".join(part.capitalize() for part in record_type[4:].split("_"))


def check_payload(
    record_type: str, version: int, payload: Mapping[str, object]
) -> None:
    """Refuse a payload of a normative type that its version does not define: an
    unknown member, a missing required member or a member of another form.

    Raises:
        RecordError: naming the record type, version and the member's pointer.
    """
    if record_type not in NORMATIVE:
        return
    require_version(record_type, version, RecordError)
    try:
        plain = cast(dict[str, JsonValue], _plain(payload))
        validate(_schema(), plain, type_name(record_type))
        _check_members(record_type, plain)
    except ValidationError as error:
        raise RecordError(
            f"{record_type} version {version}: {error.pointer or '/'}: {error.reason}"
        ) from None


def _check_members(record_type: str, payload: Mapping[str, object]) -> None:
    """Check nullable and conditional members that the schema cannot express."""
    where = ""
    if record_type == ATTEMPT_ENDED:
        nullable = ("condition", "checkpoint")
    elif record_type == HOLD:
        nullable = ("instance", "failure")
    elif record_type == RESUMED and payload["from"] == "hold":
        where = "/hold"
        payload = cast(Mapping[str, object], payload["hold"])
        nullable = ("instance", "failure")
    else:
        nullable = ()
    for field in nullable:
        if payload[field] is not None and not isinstance(payload[field], str):
            raise ValidationError(f"{where}/{field}", "expected null or text")
    if record_type in (COMMIT, REJECTED):
        result = cast(Mapping[str, object], payload["result"])
        outputs = cast(Sequence[Mapping[str, object]], result["outputs"])
        for index, output in enumerate(outputs):
            if ("value" in output) == ("value_digest" in output):
                raise ValidationError(
                    f"/result/outputs/{index}/value",
                    "expected exactly one of value and value_digest",
                )
            receiver = output["receiver"]
            if receiver is not None and not isinstance(receiver, str):
                raise ValidationError(
                    f"/result/outputs/{index}/receiver", "expected null or text"
                )
    if record_type == COMMIT:
        for field, minimum in (("charge", 1), ("round_trip", 0)):
            value = payload[field]
            if value is not None and (type(value) is not int or value < minimum):
                raise ValidationError(
                    f"/{field}", f"expected null or an integer ≥ {minimum}"
                )
        steps = payload["task_steps"]
        if steps is not None and (
            not isinstance(steps, (list, tuple))
            or not all(isinstance(step, str) for step in steps)
        ):
            raise ValidationError("/task_steps", "expected null or a list of task ids")
    elif record_type == FRAMEWORK_EVENT:
        problem = framework_event_problem(payload)
        if problem is not None:
            raise ValidationError(*problem)
        if payload["kind"] == "checkpoint":
            try:
                validate(_schema(), cast(JsonValue, _plain(payload["cut"])), "Cut")
            except ValidationError as error:
                raise ValidationError("/cut" + error.pointer, error.reason) from None
    elif record_type == RECORDING_SELECTED:
        entry = payload["entry"]
        if type(entry) is not int or entry < 0:
            raise ValidationError("/entry", "expected a nonnegative entry index")
        if ("cursor" in payload) != ("position" in payload):
            raise ValidationError("/cursor", "a cursor and its position go together")
    elif record_type == NETWORK:
        if payload["phase"] == "segment":
            if "response" in payload:
                head = cast(Mapping[str, object], payload["response"])
                check_http_head("response", {**head, "body": None})
            return
        if payload["request"] is not None:
            check_http_head("request", payload["request"], allow_digest=True)
        if payload["phase"] == "intent":
            for field in (
                "source_execution",
                "response",
                "outcome",
                "code",
                "resolved",
                "charge",
            ):
                if payload.get(field) is not None:
                    raise ValidationError(f"/{field}", "an intent has no " + field)
            if cast(Mapping[str, int], payload["bytes"])["response"]:
                raise ValidationError(
                    "/bytes/response", "an intent has no response bytes"
                )
            return
        if type(payload["resolved"]) is not bool:
            raise ValidationError("/resolved", "expected a Boolean")
        if payload["response"] is not None:
            check_http_head("response", payload["response"], allow_digest=True)
        _check_charge(payload["charge"])
        entry = payload["recording_entry"]
        if entry is not None and (
            type(entry) is not int
            or entry < 0
            or payload["execution"] is None
            and payload["source_mode"] != "cached"
            or not isinstance(payload["route"], str)
        ):
            raise ValidationError(
                "/recording_entry", "an entry index requires an execution and a route"
            )
    elif record_type == ATTEMPT_STARTED:
        containment = cast(Mapping[str, object], payload["containment"])
        instances = cast(Mapping[str, Mapping[str, object]], containment["instances"])
        for name, entry in instances.items():
            at = "/containment/instances/" + name.replace("~", "~0").replace("/", "~1")
            if "devices" in entry and entry["level"] != "L2":
                raise ValidationError(at + "/devices", "only L2 grants devices")
            if ("devices" in entry) != ("gpu_mounts_digest" in entry):
                raise ValidationError(
                    at + "/gpu_mounts_digest",
                    "a GPU grant and its mount digest go together",
                )
        network = containment.get("network")
        if isinstance(network, Mapping):
            pointer = "/containment/network/upstream_trust"
            if "upstream_trust" not in network:
                raise ValidationError(pointer, "required member missing")
            digest = network["upstream_trust"]
            if digest is not None:
                try:
                    validate(_schema(), cast(JsonValue, digest), "Digest")
                except ValidationError as error:
                    raise ValidationError(pointer, error.reason) from None


def _check_charge(charge: object) -> None:
    if charge is None:
        return
    if not isinstance(charge, Mapping) or set(charge) not in (
        {"duration"},
        {"duration", "by"},
        {"interval"},
    ):
        raise ValidationError("/charge", "expected null, a duration or an interval")
    if "interval" in charge:
        interval = charge["interval"]
        if (
            not isinstance(interval, (list, tuple))
            or len(interval) != 2
            or any(type(tick) is not int or tick < 0 for tick in interval)
        ):
            raise ValidationError(
                "/charge/interval", "expected two nonnegative integers"
            )
        if interval[1] < interval[0]:
            raise ValidationError("/charge/interval", "end precedes start")
        return
    try:
        settled_duration(charge["duration"])
    except (TypeError, ValueError) as error:
        raise ValidationError("/charge/duration", str(error)) from None
    if "by" in charge and not isinstance(charge["by"], str):
        raise ValidationError("/charge/by", "expected text")


def _plain(value: object) -> object:
    if isinstance(value, Mapping):
        return {str(k): _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    return value
