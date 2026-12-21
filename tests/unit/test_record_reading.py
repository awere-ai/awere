"""Journal record readers validate header versions and payloads (S7B 7B.1)."""

from __future__ import annotations

import re
from typing import Any, cast

import pytest

from awere import __version__
from awere.attempt.payloads import NORMATIVE, check_payload
from awere.attempt.records import RecordError, record_type
from awere.storage.record_roles import require_version
from tests.support.vectors import load_vector_cases

RECORDS = [
    case
    for case in load_vector_cases("records-1.json")
    if case.input["kind"] == "record"
]


def _readable(case: Any) -> bool:
    return case.expected.get("error") != "/record_version"


PAYLOADS = [case for case in RECORDS if _readable(case)]
"""Cases whose header version the type reads; the payload decides."""

HEADERS = [case for case in RECORDS if not _readable(case)]
"""Cases whose header version the type does not read: refused before the payload."""


@pytest.mark.parametrize("case", PAYLOADS, ids=lambda case: case.name)
def test_the_strict_decoder_agrees_with_the_record_vectors(case: Any) -> None:
    record = case.input["record"]
    kind, version = record["record_type"], record["record_version"]
    assert kind in NORMATIVE
    require_version(kind, version, RecordError)
    if case.expected.get("ok"):
        check_payload(kind, version, record["payload"])
    else:
        with pytest.raises(RecordError):
            check_payload(kind, version, record["payload"])


@pytest.mark.parametrize("case", HEADERS, ids=lambda case: case.name)
def test_a_header_version_the_type_does_not_read_is_refused(case: Any) -> None:
    record = case.input["record"]
    assert case.expected == {"error": "/record_version"}
    current = record_type(record["record_type"]).version
    with pytest.raises(RecordError, match="version") as error:
        require_version(record["record_type"], record["record_version"], RecordError)
    assert getattr(error.value, "code") == "version_unsupported"
    fix = getattr(error.value, "fix")
    assert re.search(rf"\bversion {current}\b", fix), fix
    assert re.search(r"\bread\b.*\brelease\b.*\bwrote\b", fix), fix


def test_a_missing_required_member_is_refused() -> None:
    record = next(
        case.input["record"] for case in RECORDS if case.name == "called-accepted"
    )
    payload = dict(cast(dict[str, Any], record)["payload"])
    del payload["batch"]
    with pytest.raises(RecordError, match="batch"):
        check_payload("run.called", 1, payload)


def test_attempt_start_refuses_unsupported_version_and_checks_current_payload() -> None:
    payload: dict[str, Any] = {
        "run_id": "R",
        "attempt": "R:attempt-1",
        "start": {"kind": "fresh"},
        "lock_digest": "sha256:" + "0" * 64,
        "framework_version": __version__,
        "framework_digest": "sha256:" + "1" * 64,
        "sources": {"c0": "live"},
        "engineering": {"eager_advance": "never", "workers": 3},
        "recording": {"messages": "full", "fidelity": {}},
        "durability": "consistent_prefix",
        "failure_preset": "hold",
        "component_versions": {},
    }
    with pytest.raises(RecordError, match="version 0 of awere.run.attempt-started"):
        check_payload("run.attempt_started", 0, payload)
    with pytest.raises(RecordError, match="containment"):
        check_payload("run.attempt_started", 1, payload)


def test_other_types_are_not_decoded_here() -> None:
    check_payload("run.host_started", 1, {"anything": True})
