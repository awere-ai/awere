"""``spec/vectors/lock-1-*.json`` reproduce through the reference planner."""

from __future__ import annotations

from typing import Any, cast

import pytest

from awere.attempt.specdoc import spec_document, spec_from_document
from awere.base.canonical import canonical_bytes, sha256_text
from awere.localrun.plan import scheduler_spec
from awere.lock.lock import Lock
from tests.support.lock_vectors import PATH, plan_case, render
from tests.support.vectors import (
    VectorCase,
    load_vector_cases,
    load_vector_document,
    vector_cases,
)


@pytest.mark.parametrize("case", vector_cases("lock-1-resolution.json"))
def test_resolution_vectors(case: VectorCase) -> None:
    assert case.input["kind"] == "plan"
    result = plan_case(case.input)
    expected = case.expected
    assert isinstance(expected, dict)
    refusals = [
        {"code": r.code, "class": r.refusal_class.value} for r in result.refusals
    ]
    notices = [{"code": n.code, "subjects": list(n.subjects)} for n in result.notices]
    assert refusals == expected["refusals"]
    assert notices == expected["notices"]
    lock = result.lock
    if "lock" in expected:
        assert lock is not None
        assert lock.to_document() == expected["lock"]
        assert lock.digest == expected["digest"]
        # The digest is defined over the canonical encoding of the expected document.
        assert sha256_text(canonical_bytes(expected["lock"])) == expected["digest"]
        # The scheduling spec is a function of the lock document alone (S7B 7B.8).
        read = Lock.from_document(expected["lock"])
        assert ("schedule_spec" in expected) == (read.clock == "logical")
        if read.clock != "logical":
            return
        assert spec_document(scheduler_spec(read)) == expected["schedule_spec"]
        assert (
            spec_document(spec_from_document(expected["schedule_spec"]))
            == (expected["schedule_spec"])
        )
    else:
        assert lock is None


def test_vectors_are_current() -> None:
    assert PATH.read_text(encoding="utf-8") == render()


def test_verifier_accepts_checkpoint_tick_collision() -> None:
    from awere_verify.run_lock import read_lock

    case = next(
        case
        for case in load_vector_cases("lock-1-resolution.json")
        if case.name == "checkpoints-with-distinct-seconds-at-the-same-tick"
    )
    lock = plan_case(case.input).lock
    assert lock is not None
    document = lock.to_document()
    assert document["checkpoints"] == [
        {"seconds": "1/4", "ticks": 1},
        {"seconds": "1/2", "ticks": 1},
    ]
    assert Lock.from_document(document) == lock
    assert read_lock(document, "lock") == document


_CREDENTIAL_CASES = cast(
    list[dict[str, Any]], load_vector_document("lock-1-credentials.json")["cases"]
)


@pytest.mark.parametrize("case", _CREDENTIAL_CASES, ids=lambda case: case["name"])
def test_credential_identity_vectors(case: dict[str, Any]) -> None:
    from awere_verify import wire
    from awere_verify.run_lock import read_lock

    from awere.base.lock.reading import DeclarationError

    base = load_vector_cases("lock-1-resolution.json")[0].expected
    assert isinstance(base, dict)
    document = {**base["lock"], "credential_identities": {case["id"]: case["identity"]}}
    if case["error"] is None:
        assert Lock.from_document(document).to_document() == document
        assert read_lock(document, "lock") == document
    else:
        with pytest.raises(DeclarationError) as raised:
            Lock.from_document(document)
        assert raised.value.pointer == case["error"]
        with pytest.raises(wire.Invalid, match=case["error"]):
            read_lock(document, "lock")


@pytest.mark.parametrize("format_id", ["awere.lock", "awere.run-spec"])
@pytest.mark.parametrize("case", _CREDENTIAL_CASES, ids=lambda case: case["name"])
def test_credential_identity_schema_vectors(
    format_id: str, case: dict[str, Any]
) -> None:
    from awere.base.schema import ValidationError, Version, validate
    from awere.schemas.builtin import builtin_schema

    schema = builtin_schema(format_id, Version(1, 0))
    assert schema is not None
    if case.get("schema_error"):
        with pytest.raises(ValidationError):
            validate(schema, case["identity"], "CredentialIdentity")
    else:
        assert (
            validate(schema, case["identity"], "CredentialIdentity") == case["identity"]
        )
