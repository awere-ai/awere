"""S7B 7B.2-7B.4 against vectors/records-1.json."""

import json

import pytest
from conftest import VECTORS

from awere_verify import canonical as c
from awere_verify import records as r
from awere_verify.container import chain_link, chain_start
from awere_verify.interfaces import Value

CASES = json.loads((VECTORS / "records-1.json").read_text())["cases"]
RECORDS = [x for x in CASES if x["input"]["kind"] == "record"]
CHAINS = [x for x in CASES if x["input"]["kind"] == "chain"]


@pytest.mark.parametrize("case", RECORDS, ids=lambda x: x["name"])
def test_record(case):
    rec = case["input"]["record"]
    errors = r.record(rec["record_type"], rec["record_version"], rec["payload"])
    if case["expected"].get("ok"):
        assert errors == []
    else:
        # Which fault a reader names first is not specified; the vector's must
        # be among ours.
        assert case["expected"]["error"] in errors


@pytest.mark.parametrize("case", CHAINS, ids=lambda x: x["name"])
def test_chain(case):
    sid, expected = case["input"]["stream_id"], case["expected"]
    head = chain_start(sid)
    assert head == expected["start"]
    links = []
    for i, rec in enumerate(case["input"]["records"], 1):
        payload_digest = c.digest(rec["payload"])
        record = dict(
            stream_id=sid,
            sequence=i,
            record_type=rec["record_type"],
            record_version=rec["record_version"],
        )
        head = chain_link(head, record | {"payload_digest": payload_digest})
        links.append({"payload_digest": payload_digest, "head": head})
    assert links == expected["links"] and head == expected["head"]


def test_every_normative_type_has_a_vector():
    covered = {x["input"]["record"]["record_type"] for x in RECORDS}
    normative = {record_type for record_type, _ in r.RECORDS}
    assert normative <= covered


@pytest.mark.parametrize(
    "record_type, version, expected",
    [
        ("run.unknown", 1, ["/record_type"]),
        ("run.paused", 2, ["/record_version"]),
        ("run.paused", 1, []),
    ],
)
def test_registry(record_type, version, expected):
    assert r.record(record_type, version, {}) == expected


@pytest.mark.parametrize("member", ["cursor", "position"])
def test_recording_selection_requires_both_cursor_and_position(member: str):
    payload: dict[str, Value] = {
        "network": 1,
        "route": "route",
        "execution": None,
        "entry": 0,
    }
    payload[member] = "key" if member == "cursor" else 0
    assert "/payload/cursor" in r.record("run.recording_selected", 1, payload)


def test_attempt_ended_requires_explicit_checkpoint():
    assert "/payload/checkpoint" in r.record(
        "run.attempt_ended", 1, {"state": "succeeded"}
    )


@pytest.mark.parametrize(
    ("kind", "payload", "pointer"),
    [
        ("held", {"while_held": "yes"}, "/payload/while_held"),
        (
            "resumed",
            {"from": "hold", "hold": {"operator_reissues": [], "resumable": "yes"}},
            "/payload/hold/resumable",
        ),
    ],
)
def test_retry_authority_rejects_malformed_control_payloads(kind, payload, pointer):
    assert pointer in r.record(f"run.{kind}", 1, payload)
