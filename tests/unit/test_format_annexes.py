"""Format examples from the annexes and the S10 10.8.1 change-set vectors.

Every block marked `<!-- fixture: KIND NAME [digest=...] -->` in the spec is read by the
strict reader of its format and validated against the schema of `spec/schema/awere/`.
A lock fixture also checks its digest, and the full examples are planned again from the
run spec of the annex. `tests/support/format_schemas.py` validates, in the same way,
every document the rest of the test suite reads or writes.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, cast

import pytest

from awere.base.canonical import JsonValue, canonical_bytes, sha256_text
from awere.base.lock.reading import DeclarationError
from awere.base.schema import ValidationError, validate
from awere.lock.lock import Lock
from awere.lock.planning import plan
from awere.lock.runspec import RunSpec
from awere.runs.changes import read_changes
from tests.support.format_schemas import schema_of
from tests.support.lock_fixtures import (
    SPEC_SUPPORT,
    manifest,
    port,
    stub_resolver,
)

SPEC = Path(__file__).resolve().parents[2] / "spec"
_FIXTURE = re.compile(
    r"<!-- fixture: (?P<kind>[a-z-]+) (?P<name>[a-z-]+)(?: digest=(?P<digest>sha256:[0-9a-f]{64}))? -->\n"
    r"```json\n(?P<body>.*?)\n```",
    re.S,
)
FILES = (
    "S6A-run-spec-format.md",
    "S6B-lock-format.md",
    "S7A-export-formats.md",
)


def fixtures() -> list[tuple[str, str, str | None, Any]]:
    found = []
    for name in FILES:
        path = SPEC / name
        if not path.exists():
            continue
        for match in _FIXTURE.finditer(path.read_text(encoding="utf-8")):
            found.append(
                (
                    match["kind"],
                    match["name"],
                    match["digest"],
                    json.loads(match["body"]),
                )
            )
    return found


FIXTURES = fixtures()


# The kinds this module reads; the export kinds of S7A are read by test_export_annexes.py.
READ_HERE = ("run-spec", "lock")
READ_ELSEWHERE = (
    "run-export",
    "export-row",
    "checkpoint-file",
    "experiment-export",
    "sealed-export",
)
HERE = [fixture for fixture in FIXTURES if fixture[0] in READ_HERE]


def _ids() -> list[str]:
    return [f"{kind}-{name}" for kind, name, _, _ in HERE]


def test_every_fixture_kind_is_read_here_or_by_the_export_tests() -> None:
    assert {kind for kind, *_ in FIXTURES} <= {*READ_HERE, *READ_ELSEWHERE}


def test_the_annexes_have_their_fixtures() -> None:
    kinds = {(kind, name) for kind, name, _, _ in FIXTURES}
    assert {
        ("run-spec", "minimal"),
        ("run-spec", "full"),
        ("lock", "minimal"),
        ("lock", "full"),
    } <= kinds


@pytest.mark.parametrize(("kind", "name", "digest", "document"), HERE, ids=_ids())
def test_fixture_is_accepted_by_its_reader_and_schema(
    kind: str, name: str, digest: str | None, document: Any
) -> None:
    if kind == "run-spec":
        RunSpec.from_document(document)
        validate(schema_of("run-spec", document["version"]), document)
    elif kind == "lock":
        lock = Lock.from_document(document)
        assert lock.to_document() == document
        assert digest == lock.digest == sha256_text(canonical_bytes(document))
        validate(schema_of("lock", document["version"]), document)
    else:
        raise AssertionError(f"no reader for the fixture kind {kind}")


@pytest.mark.parametrize("name", ["authored-example", "recorded-example"])
def test_change_set_example_is_accepted_by_reader_and_schema(name: str) -> None:
    vectors = json.loads(
        (SPEC / "vectors" / "change-set-1.json").read_text(encoding="utf-8")
    )
    case = next(case for case in vectors["cases"] if case["name"] == name)
    assert case["expected"] == "valid"
    document = case["document"]
    read_changes(document)
    validate(schema_of("change-set", document["version"]), document)


def _fixture(kind: str, name: str) -> Any:
    return next(d for k, n, _, d in FIXTURES if (k, n) == (kind, name))


def test_the_minimal_examples_are_the_resolution_vector() -> None:
    vectors = json.loads(
        (SPEC / "vectors" / "lock-1-resolution.json").read_text(encoding="utf-8")
    )
    case = next(c for c in vectors["cases"] if c["name"] == "minimal-two-instances")
    assert _fixture("run-spec", "minimal") == case["input"]["spec"]
    assert _fixture("lock", "minimal") == case["expected"]["lock"]


def test_the_full_lock_is_the_plan_of_the_full_run_spec() -> None:
    resolver = stub_resolver(
        w=manifest(
            [
                port("in", "in"),
                port(
                    "req",
                    "out",
                    schema="awere.dynamic-instances",
                    version="1.0",
                    role="request",
                ),
            ]
        ),
        m=manifest([port("out", "out")]),
    )
    result = plan(
        RunSpec.from_document(cast(JsonValue, _fixture("run-spec", "full"))),
        resolver,
        seed_source=lambda: 7,
        support=SPEC_SUPPORT,
    )
    assert result.lock is not None, [str(r) for r in result.refusals]
    assert result.lock.to_document() == _fixture("lock", "full")


def test_the_schemas_refuse_what_the_readers_refuse() -> None:
    """Check common structural refusals in the readers and schemas."""
    spec = _fixture("run-spec", "minimal")
    for broken in (
        {**spec, "surprise": 1},
        {k: v for k, v in spec.items() if k != "instances"},
    ):
        with pytest.raises(ValidationError):
            validate(schema_of("run-spec"), broken)
        with pytest.raises(ValueError):
            RunSpec.from_document(broken)
    missing_options = {k: v for k, v in spec.items() if k != "options"} | {"version": 1}
    with pytest.raises(ValidationError) as schema_error:
        validate(schema_of("run-spec", 1), missing_options)
    assert schema_error.value.pointer == "/options"
    with pytest.raises(ValueError, match="/options"):
        RunSpec.from_document(missing_options)
    lock = _fixture("lock", "minimal")
    for broken in ({**lock, "surprise": 1}, {**lock, "durability": "weak"}):
        with pytest.raises(ValidationError):
            validate(schema_of("lock"), broken)
        with pytest.raises(ValueError):
            Lock.from_document(broken)
    with pytest.raises(ValidationError):
        validate(schema_of("change-set"), [{"kind": "grant_command"}])


@pytest.mark.parametrize(
    ("member", "value", "pointer"),
    [
        pytest.param("failure_preset", "never", "/options/failure_preset", id="preset"),
        pytest.param(
            "end", {"logical_end": 10}, "/options/end/logical_end", id="duration"
        ),
        pytest.param(
            "clock",
            {"kind": "logical", "pacing": "1"},
            "/options/clock/pacing",
            id="clock",
        ),
    ],
)
def test_run_spec_options_are_refused_at_the_invalid_member(
    member: str, value: JsonValue, pointer: str
) -> None:
    spec = _fixture("run-spec", "minimal")
    broken = {**spec, "options": {**spec["options"], member: value}}
    with pytest.raises(ValidationError) as schema_error:
        validate(schema_of("run-spec", spec["version"]), broken)
    assert schema_error.value.pointer == pointer
    with pytest.raises(DeclarationError) as reader_error:
        RunSpec.from_document(broken)
    assert reader_error.value.pointer == pointer
