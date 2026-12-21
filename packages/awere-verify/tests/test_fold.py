"""S7 7.8 and S4 4.19 against fold-1-1 to fold-1-4, fold-1-6, trajectory-1 and
scheduling-1-order."""

import copy
import json
from typing import Any, cast

import pytest
from conftest import VECTORS
from mutate import Run, find
from test_mutations import FRESH, edit, failing

from awere_verify import canonical as c
from awere_verify import trajectory as t
from awere_verify import vectors
from awere_verify.fold import (
    Fold,
    Refused,
    base,
    order_senders,
    shuffle_key,
    state_digest,
)
from awere_verify.interfaces import Document

FILES = [
    "fold-1-1.json",
    "fold-1-2.json",
    "fold-1-3.json",
    "fold-1-4.json",
    "fold-1-6.json",
]
CASES = [(f, x) for f in FILES for x in json.loads((VECTORS / f).read_text())["cases"]]


def fold(inp):
    fo = Fold(vectors.spec(inp["lock"]), inp.get("full", True), inp.get("start_state"))
    for rec in inp["records"]:
        fo.apply(rec["record_type"], rec["record_version"], rec["payload"])
    fo.finish()
    return fo


@pytest.mark.parametrize(
    "case", [x for _, x in CASES], ids=[f"{f}:{x['name']}" for f, x in CASES]
)
def test_fold(case):
    if "error" in case["expected"]:
        # "An implementation only has to refuse it" (fold layout): a record that
        # differs from the fold, or a failing causality check (S7 7.8.4).
        try:
            found = fold(case["input"]).causality
        except Refused:
            return
        assert found, "neither refused nor a causality finding"
        return
    fo = fold(case["input"])
    assert fo.state == case["expected"]["state"] and c.encode(fo.state) == c.encode(
        case["expected"]["state"]
    )
    assert state_digest(fo.state) == case["expected"]["digest"]
    assert fo.causality == []  # every sound vector passes K1-K7


TRAJECTORIES = json.loads((VECTORS / "trajectory-1.json").read_text())["cases"]


@pytest.mark.parametrize("case", TRAJECTORIES, ids=[x["name"] for x in TRAJECTORIES])
def test_trajectory(case):
    inp, folds = case["input"], []
    spec, objects = vectors.spec(inp["lock"]), inp.get("objects", {})
    for records in inp["attempts"]:
        start = records[0]["payload"].get("start", {"kind": "fresh"})
        state = (
            None
            if start["kind"] == "fresh"
            else objects[objects[start["content_digest"]]["framework_state"]["digest"]]
        )
        fo = Fold(spec, inp.get("full", True), state)
        for rec in records:
            fo.apply(rec["record_type"], rec["record_version"], rec["payload"])
        fo.finish()
        folds.append((fo, start))
    cuts = [
        fo.marks[folds[k + 1][1]["content_digest"]]
        for k, (fo, _) in enumerate(folds[:-1])
    ] + [None]
    segments = [(fo.trace, cut) for (fo, _), cut in zip(folds, cuts)]
    doc = t.document(segments, folds[-1][0].run_end)
    assert (
        doc == case["expected"]["document"]
        and t.digest(doc) == case["expected"]["digest"]
    )


ORDER = json.loads((VECTORS / "scheduling-1-order.json").read_text())["cases"]


@pytest.mark.parametrize("case", ORDER, ids=[x["name"] for x in ORDER])
def test_same_instant_order(case):
    inp = case["input"]
    if inp["kind"] == "key":
        key = shuffle_key(inp["seed"], inp["receiver"], inp["position"], inp["sender"])
        assert key.hex() == case["expected"]
        return
    setting = inp["setting"]
    order = (
        {"kind": "seeded_shuffle", "seed": setting["seeded_shuffle"]}
        if "seeded_shuffle" in setting
        else {
            "kind": "priority",
            "senders": setting["priority"],
            "seed": setting["seed"],
        }
    )
    assert (
        order_senders(order, inp["receiver"], inp["position"], inp["senders"])
        == case["expected"]
    )


def _case(f, name):
    return next(
        x for x in json.loads((VECTORS / f).read_text())["cases"] if x["name"] == name
    )


def _with_bound(case, execution, bound):
    inp = json.loads(json.dumps(case["input"]))
    for rec in inp["records"]:
        if (
            rec["record_type"] == "run.called"
            and rec["payload"]["execution"] == execution
        ):
            rec["payload"]["bound"] = bound
    return fold(inp).causality


def test_a_bound_beyond_the_next_item_fails_causality_bound():
    found = _with_bound(
        _case("fold-1-1.json", "sampled-receiver"), "R:attempt-1:exec:S1:3.0", [100, 0]
    )
    assert [k for k, _ in found] == ["causality.bound"]


def test_an_input_inside_the_bound_of_a_call_in_flight_fails_causality_placement():
    found = _with_bound(
        _case("fold-1-1.json", "reply-releases-into-reply-batch"),
        "R:attempt-1:exec:A:0.0",
        [5, 0],
    )
    assert "causality.placement" in [k for k, _ in found]


def test_after_end_includes_committed_and_unsettled_output_keys():
    """S7B 7B.4 includes every qualifying key, in order, exactly once."""
    fo = Fold(vectors.spec({"instances": {}}), True)
    fo.state = {"unsettled": [[[3, 1], "b", 0]]}
    fo.trace["outputs"] = [
        {"sender": "a", "position": [2, 1], "emission": 1},
        {"sender": "a", "position": [1, 1], "emission": 0},
    ]
    fo.history = [["c", [5, 1], 0], ["a", [2, 1], 1]]
    after = fo.after_end([1, 1])
    assert after == [["a", [2, 1], 1], ["b", [3, 1], 0], ["c", [5, 1], 0]]
    assert fo.after_end(None) == []


@pytest.mark.parametrize("kind", ["seeded_shuffle", "priority"])
def test_collapsed_sender_order_survives_membership_changes(kind):
    order: Document = {"kind": kind, "seed": 7}
    if kind == "priority":
        order["senders"] = ["agents-4"]
    spec: Document = {
        "instances": [],
        "dynamic_instances": [
            {"id": "agents", "instance": {"same_instant_order": order}}
        ],
    }
    receiver = "agents-5"
    fo = Fold(spec, state={"components": {receiver: {"group": "agents"}}})
    inputs = [
        {"origin": [t, 0], "sender": f"agents-{n}", "emission": 0}
        for t in (3, 2)
        for n in range(1, 5)
    ]
    full = fo.batch_order(receiver, inputs)
    assert [i["origin"][0] for i in full] == [2] * 4 + [3] * 4
    for absent in {i["sender"] for i in inputs}:
        rest = [i for i in reversed(inputs) if i["sender"] != absent]
        assert fo.batch_order(receiver, rest) == [
            i for i in full if i["sender"] != absent
        ]


# Quiescence needs no call in flight, no item and no framework event but the
# logical end.
def test_quiescence_with_work_still_pending_fails(tmp_path):
    r = Run(FRESH)
    rows = r.journal()
    k = find(rows, "run.called")
    end = dict(rows[find(rows, "run.ended")])
    event = dict(
        rows[k],
        record_type="run.framework_event",
        record_version=1,
        payload={
            "elapsed": {},
            "kind": "quiescence",
            "position": None,
            "cut": None,
            "removed": [],
            "released": [],
        },
    )
    r.set_journal(rows[:k] + [event, end, rows[find(rows, "run.attempt_ended")]])
    assert "fold" in failing(r, tmp_path)[0]


# The removal boundary still applies while parked outputs keep the instance in the fold.
def test_removed_instance_retains_parked_outputs():
    case = _case("fold-1-2.json", "parked-outputs-released")
    fo = Fold(vectors.spec(case["input"]["lock"]))
    for rec in case["input"]["records"]:
        fo.apply(rec["record_type"], rec["record_version"], rec["payload"])
        if (
            rec["record_type"] == "run.committed"
            and rec["payload"]["instance"] == "t-1"
        ):
            break
    assert fo.state is not None
    components = cast(dict[str, dict[str, Any]], fo.state["components"])
    comp = components["t-1"]
    comp["removal_at"] = [5, 1]
    fo.settle_decisions({"removed": ["t-1"], "released": []})
    assert comp["status"] == "removed" and comp.get("parked") and "t-1" in components
    fo.put(fo.make_input("W", [0, 0], [3, 1], "t-1", "obs", {"value": "late"}), [])
    assert "causality.removal" in {k for k, _ in fo.causality}


# A failure-boundary publication marks the trajectory without its excluded calls.
def test_failure_boundary_mark():
    case = _case("fold-1-2.json", "stop-with-open-calls")
    records = case["input"]["records"]
    k = next(i for i, x in enumerate(records) if x["record_type"] == "run.stopped")
    fo = Fold(vectors.spec(case["input"]["lock"]))
    for rec in records[:k]:
        fo.apply(rec["record_type"], rec["record_version"], rec["payload"])
    excluded = records[k]["payload"]["excluded"]
    digest = state_digest(fo.rebuilt(excluded).state)
    pub = {
        "name": "fb",
        "kind": "failure_boundary",
        "content_digest": "sha256:" + "1" * 64,
    }
    fo.apply(
        "run.checkpoint_published",
        1,
        pub | {"state_digest": digest, "excluded": excluded},
    )
    mark = fo.marks[pub["content_digest"]]
    doc = t.document([(fo.trace, mark)], None)
    assert mark["excluded"] == {base(x) for x in excluded}
    inputs = cast(list[Document], doc["inputs"])
    assert inputs and "in:55.1:B:0:C:in" not in [i["id"] for i in inputs]


# A timer set inside a busy call takes the floor max(f, τ.t).
def test_timer_floor_inside_a_busy_call():
    case = _case("fold-1-2.json", "parked-outputs-released")
    fo = Fold(vectors.spec(case["input"]["lock"]))
    for rec in case["input"]["records"]:
        p = rec["payload"]
        if rec["record_type"] == "run.committed" and p["instance"] == "t-1":
            p["result"]["timers"]["set"] = [{"id": "inside", "at": 5}]
            p["result_digest"] = c.digest(p["result"])
        fo.apply(rec["record_type"], rec["record_version"], p)
        if rec["record_type"] == "run.committed" and p["instance"] == "t-1":
            break
    assert fo.state is not None
    components = cast(dict[str, dict[str, Any]], fo.state["components"])
    (timer,) = components["t-1"]["timers"]
    assert timer["position"] == [12, 1] and timer["floor"] == 12


# Outputs at or past a logical end are not in the trajectory.
def test_logical_end_clips_outputs():
    out = {
        "sender": "A",
        "position": [10, 1],
        "emission": 0,
        "port": "p",
        "value": "x",
        "request_id": None,
        "reply_to": None,
    }
    trace = {
        "outputs": [out],
        "inputs": [],
        "drops": [],
        "component_ends": [],
        "dynamic_instances": [],
    }
    end: Document = {
        "ends": [
            {
                "component": None,
                "condition": "end_time",
                "outcome": None,
                "position": [5, 0],
                "reason": None,
            }
        ]
    }
    assert (
        t.document(
            [(trace, None)], end | {"held": {}, "unanswered": {}, "violations": {}}
        )["outputs"]
        == []
    )


# Under full recording a digest-shaped value is a value, digested.
def test_full_recording_value_shaped_like_a_digest():
    case = _case("fold-1-1.json", "sampled-receiver")
    fo = Fold(vectors.spec(case["input"]["lock"]))
    shaped = {"awere.digest": "sha256:" + "0" * 64}
    for rec in case["input"]["records"]:
        p = rec["payload"]
        if rec["record_type"] == "run.committed":
            p["result"]["outputs"][0]["value"] = shaped
            p["result_digest"] = c.digest(p["result"])
            fo.apply(rec["record_type"], rec["record_version"], p)
            break
        fo.apply(rec["record_type"], rec["record_version"], p)
    assert fo.trace["outputs"][0]["value"] == c.digest(shaped)


# A busy call that ends its component drops pending inputs at their own
# positions, in (effective, id) order.
def test_ending_busy_call_drops_at_own_positions(monkeypatch):
    spec = vectors.spec(
        {
            "instances": {"A": {"duration": "measured"}, "B": {}},
            "connections": [["B", "out", "A", "in"]],
        }
    )
    fo = Fold(spec)
    monkeypatch.setattr(fo, "check_digest", lambda *_args: None)
    fo.apply(
        "run.initialized",
        1,
        {
            "timers": {"A": [{"id": "go", "at": 0}], "B": [{"id": "b", "at": 5}]},
            "state_digest": "sha256:" + "0" * 64,
        },
    )
    call: Document = dict(eager=False, elapsed={}, inputs=[], timers=["go"], t=0)
    fo.apply(
        "run.called",
        1,
        call | {"execution": "e:A", "instance": "A", "batch": [0, 0], "bound": None},
    )
    fo.apply(
        "run.called",
        1,
        call
        | {
            "execution": "e:B",
            "instance": "B",
            "batch": [5, 0],
            "bound": None,
            "timers": ["b"],
        },
    )
    out: Document = {
        "t_end": 5,
        "outputs": [{"port": "out", "value": 1, "receiver": None}],
        "timers": {"set": [], "cancel": []},
        "wake_on": None,
        "end": None,
    }
    commit: Document = dict(
        elapsed={},
        added=[],
        measured_duration=None,
        charge=None,
        task_steps=None,
        round_trip=None,
    )
    fo.apply(
        "run.committed",
        1,
        commit
        | {
            "execution": "e:B",
            "instance": "B",
            "result": out,
            "result_digest": c.digest(out),
            "position": [5, 1],
            "tau": [5, 1],
            "deliveries": [["in:5.1:B:0:A:in"]],
        },
    )
    end: Document = {
        "t_end": None,
        "outputs": [],
        "timers": {"set": [], "cancel": []},
        "wake_on": None,
        "end": {"outcome": "done", "reason": ""},
    }
    fo.apply(
        "run.committed",
        1,
        commit
        | {
            "execution": "e:A",
            "instance": "A",
            "result": end,
            "result_digest": c.digest(end),
            "measured_duration": 10,
            "position": [10, 1],
            "tau": [10, 0],
            "deliveries": [],
        },
    )
    assert fo.expect[0] == (
        "run.dropped",
        {
            "id": "in:5.1:B:0:A:in",
            "receiver": "A",
            "effective": [5, 1],
            "reason": "receiver_ended",
        },
    )


def test_declared_commit_with_a_measured_duration(tmp_path):
    r = edit(
        Run(FRESH),
        find(Run(FRESH).journal(), "run.committed"),
        lambda p: p.__setitem__("measured_duration", 123),
    )
    assert "fold" in failing(r, tmp_path)[0]


# An invalid spec is not folded.
def test_the_verifier_does_not_fold_an_invalid_request_port(tmp_path):
    r = Run(FRESH)
    meta = r.metadata()
    for x in meta:
        if x["kind"] == "attempt":
            spec = x["payload"]["spec"]
            next(d for d in spec["instances"] if d["name"] == "world")["ports"][
                "unused"
            ] = "request"
            spec["connections"].append(["world", "unused", "agent", "unused"])
    r.set_metadata(meta)
    assert "fold" in failing(r, tmp_path)[0]


# A release can fall exactly on a later removal position.
@pytest.mark.parametrize("origin, fails", [([4, 2], False), ([4, 3], True)])
def test_release_at_the_removal_position(origin, fails):
    case = _case("fold-1-2.json", "parked-outputs-released")
    fo = Fold(vectors.spec(case["input"]["lock"]))
    for rec in case["input"]["records"][:5]:
        fo.apply(rec["record_type"], rec["record_version"], rec["payload"])
    fo.released["t-1"] = [origin]
    fo.dynamic_request(
        "W",
        0,
        {"port": "pop", "value": {"kind": "remove", "instance": "t-1"}},
        [4, 1],
        [],
        [],
    )
    assert ("causality.release" in {k for k, _ in fo.causality}) == fails


def test_an_exclusion_naming_a_retry_leaves_out_the_original_call():
    case = _case("fold-1-2.json", "stop-with-open-calls")
    records = case["input"]["records"]
    k = next(i for i, x in enumerate(records) if x["record_type"] == "run.stopped")
    (base,) = records[k]["payload"]["excluded"]
    fo = Fold(vectors.spec(case["input"]["lock"]))
    for rec in records[:k]:
        fo.apply(rec["record_type"], rec["record_version"], rec["payload"])
    failure: Document = {
        "failure": "R:attempt-1:failure-1",
        "position": {"failed_execution": base},
    }
    fo.apply("run.failed", 1, failure)
    retry: Document = {
        "execution": base + "/retry-1",
        "failed": base,
        "retry": 1,
        "failure": "R:attempt-1:failure-1",
        "backoff": 0,
    }
    fo.apply("run.retried", 1, retry)
    fo.apply("run.stopped", 1, {"excluded": [base + "/retry-1"], "kind": "user_stop"})
    assert fo.state is not None
    components = cast(dict[str, dict[str, Any]], fo.state["components"])
    assert [i["id"] for i in components["C"]["pending"]] == ["in:55.1:B:0:C:in"]
    assert "in:55.1:B:0:C:in" not in [
        i["id"] for _, xs in fo.trace["inputs"] for i in xs
    ]


@pytest.mark.parametrize(
    "last_call, unchecked",
    [(None, 1), ({}, 0)],
    ids=["journal-not-at-hand", "no-last-call"],
)
def test_the_last_call_across_a_start(last_call, unchecked):
    case = _case("fold-1-2.json", "continue-from-a-checkpoint-state")
    state = copy.deepcopy(case["input"]["start_state"])
    name = sorted(state["components"])[0]
    state["components"][name]["tau"] = [10**6, 0]
    fo = Fold(vectors.spec(case["input"]["lock"]), True, state, last_call)
    fo.put(
        fo.make_input("awere", [0, 0], [1, 0], name, "in", {"name": "x", "value": 1}),
        [],
    )
    assert fo.busy_unchecked == unchecked and bool(fo.causality) == (not unchecked)


# S4 4.12.4 item 1 requires that every output of a result counts
# toward the message limits, whatever its port; a dynamic-instance request too.
def test_dynamic_instance_requests_count_toward_message_limits():
    case = _case("fold-1-2.json", "ended-instance-retired-before-late-inputs")
    inp = copy.deepcopy(case["input"])
    inp["lock"]["max_messages"] = 1000
    inp["lock"]["instances"]["W"]["max_messages"] = 1000
    # The publications carry digests of states without limits.
    records = [
        x for x in inp["records"] if x["record_type"] != "run.checkpoint_published"
    ]
    fo = vectors.fold(inp, records, None)
    outputs = {}
    for x in records:
        if x["record_type"] == "run.committed":
            sender = x["payload"]["instance"]
            emitted = len(x["payload"]["result"]["outputs"])
            outputs[sender] = outputs.get(sender, 0) + emitted
    ports = [
        o["port"]
        for x in records
        if x["record_type"] == "run.committed"
        for o in x["payload"]["result"]["outputs"]
    ]
    assert "pop" in ports and fo.state["unsettled"] == []
    assert fo.state["limit_counts"] == {"*": sum(outputs.values()), "W": outputs["W"]}


def test_quiescence_cannot_skip_a_checkpoint_at_end_time():
    fold = Fold(
        vectors.spec(_case("fold-1-2.json", "parked-outputs-released")["input"]["lock"])
    )
    fold.spec["end_time"] = 10
    fold.state = {
        "checkpoints": [10],
        "components": {},
        "injections": [],
        "pending_ends": [],
    }
    assert not fold.end_holds("quiescence")


def _timer_state(**positions):
    components = {}
    for name, position in positions.items():
        comp = Fold.component([0, 0], None, None)
        comp["timers"] = [
            dict(id="go", at=position[0], position=position, floor=position[0])
        ]
        components[name] = comp
    return dict(
        format="awere.framework-state",
        version=1,
        components=components,
        dynamic_instances=[],
        dynamic_instance_counts={},
        checkpoints=[],
        injections=[],
        changes=0,
        pending_ends=[],
        limit_counts={},
        unsettled=[],
        feed=[],
        last_event=None,
        latest_end=None,
    )


@pytest.mark.parametrize(
    "case",
    [
        "legal",
        "routed",
        "measured",
        "waiting",
        "null",
        "at_tau",
        "past_item",
        "past_end",
    ],
)
def test_eager_dispatch(case):
    instance = dict(
        routes=case == "routed",
        duration="measured" if case == "measured" else "declared",
    )
    state = _timer_state(A=[5, 0])
    if case == "waiting":
        state["components"]["A"]["wake_on"] = {"kind": "timers"}
    end_time = {"past_item": 7, "past_end": 4}.get(case, 5)
    lock = {"instances": {"A": instance}, "end_time": end_time}
    fo = Fold(vectors.spec(lock), state=state)
    bounds: Document = {"null": None, "at_tau": [0, 0], "past_item": [6, 0]}
    payload: Document = dict(
        instance="A",
        execution="R:attempt-1:exec:A:eager:0.0:0",
        t=0,
        eager=True,
        batch=None,
        timers=[],
        inputs=[],
        bound=bounds.get(case, [5, 0]),
        elapsed={},
    )
    if case == "legal":
        fo.apply("run.called", 1, payload)
        assert fo.flights["A"]["bound"] == [5, 0]
    else:
        with pytest.raises(Refused, match="run.called"):
            fo.apply("run.called", 1, payload)
        assert not fo.flights


def test_measured_flight_message_limit():
    spec = vectors.spec(
        {"instances": {"A": {"duration": "measured"}, "B": {}}, "max_messages": 1}
    )
    state = _timer_state(A=[5, 1], B=[5, 0])
    state["components"]["A"]["tau"] = [5, 1]
    fo = Fold(spec, state=state)
    for name, step in (("B", 0), ("A", 1)):
        fo.apply(
            "run.called",
            1,
            dict(
                instance=name,
                execution=f"R:attempt-1:exec:{name}:5.{step}",
                t=state["components"][name]["tau"][0],
                batch=[5, step],
                bound=None,
                eager=False,
                elapsed={},
                inputs=[],
                timers=["go"],
            ),
        )
    result: Document = dict(
        t_end=5,
        outputs=[dict(port="out", value=1, receiver=None)],
        timers=dict(cancel=[], set=[]),
        wake_on=None,
        end=None,
    )
    fo.apply(
        "run.committed",
        1,
        dict(
            execution="R:attempt-1:exec:B:5.0",
            instance="B",
            result=result,
            result_digest=c.digest(result),
            position=[5, 1],
            tau=[5, 1],
            deliveries=[[]],
            elapsed={"A": 0},
            added=[],
            measured_duration=None,
            charge=None,
            task_steps=None,
            round_trip=None,
        ),
    )
    fo.apply(
        "run.pending_end",
        1,
        dict(
            component=None,
            condition="max_messages",
            outcome=None,
            position=[5, 1],
            reason=None,
        ),
    )
    assert not fo.causality
