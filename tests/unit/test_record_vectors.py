"""S7B record formats and journal chain, independently of scheduler replay."""

from __future__ import annotations

import hashlib
import json
from copy import deepcopy
from types import SimpleNamespace
from typing import Any

import pytest

from awere.attempt.controller import RunController
from awere.attempt.fold import Fold
from awere.attempt.hosts import Evidence
from awere.attempt.netrecovery import effects_after
from awere.base.canonical import canonical_bytes
from awere.base.schema import ValidationError, validate
from awere.schedule.model import ComponentDecl, Result, ScheduleSpec, TimerSet
from awere.storage.repositories.history_index import chain_link, chain_start
from awere.values.common import CitedObjectReference
from tests.support import format_schemas
from tests.support.bindings import generate_bindings
from tests.support.format_schemas import schema_of, validate_record
from tests.support.record_vectors import NORMATIVE, ROOT, render
from tests.support.vectors import VectorCase, load_vector_cases, vector_cases


def _digest(value: Any) -> str:
    return "sha256:" + hashlib.sha256(canonical_bytes(value)).hexdigest()


@pytest.mark.parametrize("case", vector_cases("records-1.json"))
def test_vector(case: VectorCase) -> None:
    data: Any = case.input
    if data["kind"] == "record":
        expected: Any = case.expected
        if "error" in expected:
            with pytest.raises(ValidationError) as caught:
                validate_record(data["record"])
            assert caught.value.pointer == expected["error"]
        else:
            validate_record(data["record"])
        return
    assert data["kind"] == "chain"
    stream = data["stream_id"]
    head = start = _digest(
        {
            "format": "awere.journal-chain",
            "version": 1,
            "stream_id": stream,
        }
    )
    assert chain_start(stream).value == start
    links = []
    for sequence, record in enumerate(data["records"], 1):
        validate_record(record)
        payload_digest = _digest(record["payload"])
        prior = head
        head = _digest(
            {
                "format": "awere.journal-chain",
                "version": 1,
                "prior": prior,
                "record": {
                    "stream_id": stream,
                    "sequence": sequence,
                    "record_type": record["record_type"],
                    "record_version": record["record_version"],
                    "payload_digest": payload_digest,
                },
            }
        )
        assert (
            chain_link(
                prior,
                stream,
                sequence,
                record["record_type"],
                record["record_version"],
                payload_digest,
            ).value
            == head
        )
        links.append({"payload_digest": payload_digest, "head": head})
    assert {"start": start, "links": links, "head": head} == case.expected


def test_vectors_cover_all_normative_types_and_refusals() -> None:
    names = {case.name for case in load_vector_cases("records-1.json")}
    assert {
        kind + suffix
        for kind in NORMATIVE
        for suffix in (
            "-accepted",
            "-unknown-member",
            "-wrong-type",
            "-unsupported-version",
        )
    } <= names


def test_vectors_are_current() -> None:
    assert (ROOT / "records-1.json").read_text(encoding="utf-8") == render()


@pytest.mark.parametrize(
    "name, version", [("journal-record", 2), ("framework-state", 4)]
)
def test_schemas_generate_bindings(name: str, version: int) -> None:
    from awere_sdk._authoring.wire_generate import generate_bindings as generate_wire
    from awere_sdk._lang.document import parse_schema

    schema = schema_of(name, version)
    source = f"{name}-{version}.0.json"
    compile(generate_bindings(schema, source), source, "exec")
    independent = parse_schema(canonical_bytes(schema.document))
    compile(generate_wire(independent, source), source, "exec")


def test_attempt_schema_accepts_effect_writer_documents() -> None:
    intent = {
        "network": 1,
        "phase": "intent",
        "route": "api.test",
        "execution": "R:attempt-1:exec:a:0.0",
        "outcome": None,
        "resolved": False,
    }
    lock: Any = SimpleNamespace(
        network={"routes": {"api.test": {"side_effects": True}}}
    )
    effects = effects_after(
        [
            ("R:attempt-1", intent),
            (
                "R:attempt-1",
                {**intent, "phase": "settled", "resolved": True, "outcome": "ok"},
            ),
            ("R:attempt-1", {**intent, "network": 2}),
        ],
        lock,
    ).with_packages(
        {
            "package-1": {
                member: [{"network": number, "route": "api.test", "side_effects": True}]
                for member, number in (("open_requests", 3), ("unconsumed_requests", 4))
            }
        },
        "R:attempt-1",
    )
    record: Any = deepcopy(
        next(
            case.input["record"]
            for case in load_vector_cases("records-1.json")
            if case.name == "attempt_started-accepted"
        )
    )
    record["payload"]["acknowledged_effects"] = effects.document(True)["acknowledged"]
    validate_record(record)
    assert len(record["payload"]["acknowledged_effects"]) == 4
    for member, value in (
        ("route", False),
        ("uncertain", "yes"),
        ("network", 0),
        ("unknown", None),
    ):
        bad = deepcopy(record)
        bad["payload"]["acknowledged_effects"][0][member] = value
        with pytest.raises(ValidationError) as caught:
            validate_record(bad)
        assert caught.value.pointer == f"/payload/acknowledged_effects/0/{member}"
    record["payload"]["acknowledged_effects"] = ["api.test"]
    with pytest.raises(ValidationError) as caught:
        validate_record(record)
    assert caught.value.pointer == "/payload/acknowledged_effects/0"


@pytest.mark.parametrize("tag", [None, "caught_up"])
def test_evidence_writer_tag_matches_schema(tag: str | None) -> None:
    records: list[Any] = []
    reference = CitedObjectReference(
        "awere-object", "evidence", _digest({}), "application/json", 2
    )
    controller: Any = SimpleNamespace(
        store=SimpleNamespace(put_json=lambda record, media: reference),
        _journal=records.extend,
    )
    RunController._evidence(controller, Evidence("a", "e1", 1, {}, tag=tag))
    (record,) = records
    document: Any = format_schemas.record_document(record)
    validate_record(document)
    assert record.payload["tag"] == tag
    del document["payload"]["tag"]
    with pytest.raises(ValidationError) as caught:
        validate_record(document)
    assert caught.value.pointer == "/payload/tag"


def test_hook_checks_emitted_records_and_diagnostic_states(monkeypatch) -> None:
    records: list[Any] = []
    states: list[Any] = []
    original_record = format_schemas.check_record
    original_state = format_schemas.check_state

    def record_checked(document, where) -> None:
        original_record(document, where)
        records.append(document)

    def state_checked(document, where) -> None:
        original_state(document, where)
        states.append(document)

    monkeypatch.setattr(format_schemas, "check_record", record_checked)
    monkeypatch.setattr(format_schemas, "check_state", state_checked)
    fold = Fold.fresh(ScheduleSpec((ComponentDecl("a"),)), {"a": (TimerSet("go", 0),)})
    made = fold.call("a", attempt="R:attempt-1")
    fold.scheduler.state(include_flights=True)
    fold.offer("a", Result(made.request.t), execution=made.request.execution)
    fold.state()
    assert {record["record_type"] for record in records} >= {
        "run.called",
        "run.committed",
    }
    assert any(state.get("flights") for state in states)
    assert any("flights" not in state for state in states)


def test_invalid_state_is_reported_each_time() -> None:
    bad = {"format": "awere.framework-state", "version": 1}
    before = len(format_schemas.VIOLATIONS)
    try:
        format_schemas.check_state(bad, "first write")
        format_schemas.check_state(bad, "second write")
        assert len(format_schemas.VIOLATIONS) == before + 2
    finally:
        del format_schemas.VIOLATIONS[before:]


def test_current_state_schema_refuses_unknown_members_and_version_zero() -> None:
    # Keep this independent of a writer hook: the committed fold states are
    # accepted, then a nested and a top-level unknown member must be refused.
    schema = schema_of("framework-state", 1)
    state: Any = json.loads((ROOT / "fold-1-1.json").read_text())["cases"][0][
        "expected"
    ]["state"]
    name = "FrameworkState"
    validate(schema, state, name)
    with pytest.raises(ValidationError, match="/version"):
        validate(schema, {**state, "version": 0}, name)
    bad = deepcopy(state)
    bad["unknown_member"] = None
    with pytest.raises(ValidationError, match="unknown_member"):
        validate(schema, bad, name)
    bad = deepcopy(state)
    next(iter(bad["components"].values()))["unknown_member"] = None
    with pytest.raises(ValidationError, match="unknown_member"):
        validate(schema, bad, name)
