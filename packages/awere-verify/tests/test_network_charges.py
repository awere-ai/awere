"""Check network time, settlement charges, and network record forms."""

import copy
import json

import pytest
from conftest import VECTORS
from mutate import Run, find
from test_mutations import FRESH, failing, insert, settlement, with_routes
from test_mutations import NETWORK as SETTLEMENT_PAYLOAD

from awere_verify import canonical as c
from awere_verify import charges, records, vectors
from awere_verify.fold import Fold, Refused

NETWORK = [
    (f, x)
    for f in ("network-1-time.json", "network-1-clock.json")
    for x in json.loads((VECTORS / f).read_text())["cases"]
]


@pytest.mark.parametrize(
    "case", [x for _, x in NETWORK], ids=[f"{f}:{x['name']}" for f, x in NETWORK]
)
def test_network_time(case):
    inp = case["input"]
    xs = (
        inp["exchanges"]
        if "exchanges" in inp
        else charges.exchanges(inp["settlements"])
    )
    try:
        got = {
            "charge": charges.charge(
                xs, inp["timebase"], inp["component"] == "measured"
            )
        }
    except charges.ChargeRefused as e:
        got = {"refused": str(e)}
    assert got == case["expected"]


FOLD5 = json.loads((VECTORS / "fold-1-5.json").read_text())["cases"]


@pytest.mark.parametrize("case", FOLD5, ids=[x["name"] for x in FOLD5])
def test_replay_verification(case):
    inp = case["input"]
    spec = vectors.spec(inp["lock"])
    fo, refused = Fold(spec, inp.get("full", True), inp.get("start_state")), None
    try:
        for rec in inp["records"]:
            fo.apply(rec["record_type"], rec["record_version"], rec["payload"])
        fo.finish()
    except Refused as e:
        refused = e
    lines = [{"sequence": k + 1} | rec for k, rec in enumerate(inp["records"])]
    found = charges.verify(lines, spec, inp["lock"]["timebase"]) + [
        x for x in fo.causality if x[0].startswith("causality")
    ]
    if "error" in case["expected"]:
        assert refused is not None or found  # "an implementation only has to refuse it"
    else:
        assert (
            refused is None
            and found == []
            and c.encode(fo.state) == c.encode(case["expected"]["state"])
        )


# A settlement's charge has the form its route, outcome and execution give (S7B
# 7B.4 "Charge forms").
@pytest.mark.parametrize("charge", [{}, {"charge": {"by": "model"}}])
def test_network_payload_requires_a_current_charge(charge):
    r = Run(FRESH)
    payload = settlement(r, "R:attempt-1:exec:none:0.0")["payload"]
    payload.pop("charge", None)
    assert records.record("run.network", 1, payload | charge) == ["/payload/charge"]


@pytest.mark.parametrize(
    "charge",
    [None, {"duration": "0", "by": "invented-model"}],
    ids=["null", "invented-by"],
)
def test_charge_form_on_a_constant_route(charge, tmp_path):
    r = Run(FRESH)
    with_routes(
        r,
        {
            "api.test": {
                "target": "real",
                "duration_source": {"kind": "declared", "duration": "1"},
            }
        },
    )
    p = dict(
        route="api.test",
        charge=charge,
        source_mode="recorded",
        response={"status": 200, "headers": [], "body": None},
    )
    insert(
        r,
        find(r.journal(), "run.committed"),
        settlement(r, "R:attempt-1:exec:none:0.0", **p),
    )
    assert "charge.settlement" in failing(r, tmp_path)[0]


def test_a_settlement_refuses_an_unknown_outcome(tmp_path):
    r = Run(FRESH)
    insert(
        r,
        find(r.journal(), "run.committed"),
        settlement(r, "R:attempt-1:exec:none:0.0", outcome="forged", charge=None),
    )
    assert "records" in failing(r, tmp_path)[0]


# S7B 7B.4, first network table: `wall` by phase. An intent has
# [start_ns, null]; a settlement [start_ns, end_ns] with end_ns >= start_ns; a segment
# none. The charge forms are a settlement's, not an intent's.
def _settlement():
    return copy.deepcopy(SETTLEMENT_PAYLOAD)


def _intent():
    intent = _settlement() | {
        "phase": "intent",
        "wall": [100, None],
        "outcome": None,
        "resolved": None,
    }
    del intent["charge"]
    del intent["recording_entry"]
    return intent


_SEGMENT_RECORD = {
    "network": 1,
    "phase": "segment",
    "source": "a",
    "execution": "R:attempt-1:exec:a:0.0",
    "t": 0,
    "route": "api.test",
    "offset": 0,
    "size": 3,
    "digest": "sha256:" + "0" * 64,
}


@pytest.mark.parametrize(
    "payload, accepted",
    [
        (_intent(), True),
        (_intent() | {"wall": [100, 110]}, False),
        (_intent() | {"wall": [None, None]}, False),
        (_intent() | {"charge": {"anything": 1}}, True),
        (_settlement(), True),
        (_settlement() | {"wall": [100, None]}, False),
        (_settlement() | {"wall": [110, 100]}, False),
        (_settlement() | {"wall": [100, 100]}, True),
        (_SEGMENT_RECORD, True),
        (_SEGMENT_RECORD | {"wall": [100, 110]}, False),
        (_SEGMENT_RECORD | {"wall": [100, None]}, False),
    ],
    ids=[
        "intent-null-end",
        "intent-with-end",
        "intent-null-start",
        "intent-charge-any",
        "settlement",
        "settlement-null-end",
        "settlement-end-before-start",
        "settlement-empty-interval",
        "segment",
        "segment-with-wall",
        "segment-with-open-wall",
    ],
)
def test_network_wall_by_phase(payload, accepted):
    assert (records.record("run.network", 1, payload) == []) == accepted


def test_tagged_charge_requires_ordered_endpoints():
    payload = _settlement() | dict(
        task=dict(id="1", sent=1, taken=2), charge=dict(interval=[110, 100])
    )
    assert records.record("run.network", 1, payload) == ["/payload/charge/interval"]


@pytest.mark.parametrize(
    ("field", "value", "pointer"),
    [
        (
            "response",
            dict(status=200, headers=[], body=None, extra=0),
            "response/extra",
        ),
        ("response", dict(status="200", headers=[], body=None), "response/status"),
        (
            "response",
            dict(status=200, headers=[["a", "Ω"]], body=None),
            "response/headers/0/1",
        ),
        (
            "request",
            dict(
                digest="sha256:" + "0" * 64,
                method="GET",
                target="/",
                headers=[["a"]],
                body=None,
            ),
            "request/headers/0",
        ),
        ("resolved", "true", "resolved"),
    ],
)
def test_live_exchange_members(field, value, pointer):
    payload = (
        _settlement() | dict(outcome="ok", code=None, resolved=True) | {field: value}
    )
    assert records.record("run.network", 1, payload) == ["/payload/" + pointer]


@pytest.mark.parametrize(
    "field, value",
    [("resolved", False), ("response", dict(status=200, headers=[], body=None))],
)
def test_intent_has_no_resolution_or_response(field, value):
    assert records.record("run.network", 1, _intent() | {field: value}) == [
        "/payload/" + field
    ]


def test_live_exchange_accepts_match_and_digest_body():
    digest = "sha256:" + "0" * 64
    request = dict(
        digest=digest,
        match=digest,
        method="POST",
        target="/",
        headers=[["key", "ÿ"]],
        body={"awere.digest": digest},
    )
    assert records.record("run.network", 1, _settlement() | dict(request=request)) == []
