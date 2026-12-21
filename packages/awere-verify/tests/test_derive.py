"""Check changes applied to the source state of a derived run."""

import copy
import json

import pytest
from conftest import EXPORTS, VECTORS
from mutate import Run
from test_mutations import DERIVED, failing

from awere_verify import canonical as c
from awere_verify import derive, report, vectors
from awere_verify.derive import ChangeRefused, change
from awere_verify.fold import state_digest


def _case(f, name):
    return copy.deepcopy(
        next(
            x
            for x in json.loads((VECTORS / f).read_text())["cases"]
            if x["name"] == name
        )
    )


DERIVE = json.loads((VECTORS / "derive-1.json").read_text())["cases"]


@pytest.mark.parametrize("case", DERIVE, ids=[x["name"] for x in DERIVE])
def test_change(case):
    inp = case["input"]
    if "error" in case["expected"]:
        with pytest.raises(ChangeRefused) as refused:
            change(inp["state"], inp["change_set"], inp["spec"], inp["timebase"])
        assert refused.value.code == case["expected"]["error"]
        return
    got = change(inp["state"], inp["change_set"], inp["spec"], inp["timebase"])
    assert (
        c.encode(got) == c.encode(case["expected"]["state"])
        and state_digest(got) == case["expected"]["state_digest"]
    )
    assert (
        inp["state"]
        == json.loads((VECTORS / "derive-1.json").read_text())["cases"][
            DERIVE.index(case)
        ]["input"]["state"]
    )


# A value-only replacement does not move last_event.
def test_value_only_replacement_keeps_last_event():
    case = _case("derive-1.json", "replace-value")
    state = case["input"]["state"] | {"last_event": None}
    got = derive.change(
        state,
        case["input"]["change_set"],
        case["input"]["spec"],
        case["input"]["timebase"],
    )
    assert got["last_event"] is None


def _origin(r, fn):
    meta = r.metadata()
    for x in meta:
        if x["kind"] == "run":
            fn(x["payload"]["origin"])
            r.root["content"]["run"]["origin"] = x["payload"]["origin"]
    r.set_metadata(meta)
    return r


# An unknown change kind is refused.
def test_a_derive_refuses_an_unknown_change_kind(tmp_path):
    r = _origin(
        Run(DERIVED), lambda o: o["change_set"].append({"kind": "bogus", "extra": True})
    )
    assert "records" in failing(r, tmp_path)[0]


def test_the_replaced_inputs_old_position_counts():
    case = _case("derive-1.json", "replace-position")
    i = case["input"]
    (inp,) = i["state"]["components"]["world"]["pending"]  # alone at [30, 0]
    got = derive.change(
        i["state"],
        [{"kind": "replace_pending", "input": inp["id"], "at": "3"}],
        i["spec"],
        i["timebase"],
    )
    (moved,) = got["components"]["world"]["pending"]
    assert moved["origin"] == moved["effective"] == [30, 1]


def _state(status, pending=(), held=()):
    comp = {
        "status": status,
        "tau": [0, 0],
        "timers": [],
        "pending": list(pending),
        "held": list(held),
    }
    comp |= {
        "wake_on": None,
        "delivered_requests": {},
        "outstanding": {},
        "group": None,
        "added_at": None,
    }
    comp |= {"removal_at": None, "violations": 0, "eager_from": None}
    return {
        "format": "awere.framework-state",
        "version": 1,
        "components": {"w": comp},
        "dynamic_instances": [],
    } | {
        "dynamic_instance_counts": {},
        "checkpoints": [],
        "injections": [],
        "changes": 0,
        "pending_ends": [],
        "limit_counts": {},
        "unsettled": [],
        "feed": [],
        "last_event": None,
        "latest_end": None,
    }


SPEC1 = vectors.spec({"instances": {"w": {}}, "end_time": 100})


def test_an_inject_into_an_ended_instance_is_not_live():
    with pytest.raises(derive.ChangeRefused) as refused:
        derive.change(
            _state("ended"),
            [{"kind": "inject", "instance": "w", "port": "in", "value": 1, "at": "1"}],
            SPEC1,
            10,
        )
    assert refused.value.code == "instance_not_live"


def test_a_held_input_is_replaced_and_stays_held():
    held = {
        "id": "in:5.0:x:0:w:in",
        "receiver": "w",
        "port": "in",
        "sender": "x",
        "emission": [0, 0],
        "origin": [5, 0],
    }
    held |= {
        "stamp": 5,
        "effective": [5, 0],
        "value": 1,
        "reply_to": None,
        "request_id": None,
    }
    got = derive.change(
        _state("live", held=[held]),
        [{"kind": "replace_pending", "input": held["id"], "at": "2"}],
        SPEC1,
        10,
    )
    (x,) = got["components"]["w"]["held"]
    assert x["origin"] == x["effective"] == [20, 0] and x["stamp"] == 5


def test_the_order_of_change_refusals():
    with pytest.raises(
        derive.ChangeRefused
    ) as refused:  # change_after_end before change_before_tau
        derive.change(
            _state("live"),
            [{"kind": "inject", "instance": "w", "port": "in", "value": 1, "at": "20"}],
            SPEC1,
            10,
        )
    assert refused.value.code == "change_after_end"


def test_an_inject_without_a_recorded_time_is_not_checked(tmp_path):
    r = Run(EXPORTS / "run-export-turn-based-derived.awere-run")
    meta = r.metadata()
    for x in meta:
        if x["kind"] == "run":
            x["payload"]["origin"]["change_set"].append(
                {"kind": "inject", "instance": "world", "port": "action", "value": 0}
            )
            r.root["content"]["run"]["origin"] = x["payload"]["origin"]
    first = next(x["payload"] for x in meta if x["kind"] == "attempt")
    first["change_set"] = r.root["content"]["run"]["origin"]["change_set"]
    r.set_metadata(meta)
    rep = report.verify(r.rebuild().write(tmp_path / "u.awere-run"))
    got = {x["id"]: x["status"] for x in rep["checks"]}
    assert (
        got["derive.state"] == got["derive.admissible"] == "not_checked"
        and rep["verdict"] == "incomplete"
    )
