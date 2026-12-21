"""Tampered exports must be refused, each by the check the mutation names,
and every check id has a mutation that only it catches. Accepted variations must keep
the verdict and the trajectory."""

import copy
import json
import zipfile

import pytest
from conftest import EXPORTS, VECTORS
from mutate import Run, find

from awere_verify import fold as F
from awere_verify import report, vectors

FRESH, RESTORED, DERIVED = (
    EXPORTS / f"run-export-turn-based-{n}.awere-run"
    for n in ("fresh", "restored", "derived")
)
NETWORK = next(
    x["input"]["record"]["payload"]
    for x in json.loads((VECTORS / "records-1.json").read_text())["cases"]
    if x["name"] == "network-accepted"
)


def failing(run, tmp_path, rebuild=True, sources=(), **kw):
    path = (run.rebuild(**kw) if rebuild else run).write(tmp_path / "m.awere-run")
    rep = report.verify(path, sources=sources)
    return {x["id"] for x in rep["checks"] if x["status"] == "fail"}, rep


def calls(run):
    return [
        (i, x) for i, x in enumerate(run.journal()) if x["record_type"] == "run.called"
    ]


def settlement(run, execution, **members):
    rows = run.journal()
    k = find(rows, "run.committed")
    p = copy.deepcopy(NETWORK) | {
        "execution": execution,
        "source": rows[k]["payload"]["instance"],
        "code": None,
        "outcome": "ok",
    }
    payload = p | members
    if payload["phase"] != "settled":
        payload.pop("recording_entry", None)
    return {
        "stream_id": rows[0]["stream_id"],
        "sequence": 0,
        "record_type": "run.network",
        "record_version": 1,
        "payload_digest": "",
        "payload": payload,
        "created_at_unix_ns": 0,
    }


def insert(run, at, line):
    rows = run.journal()
    rows.insert(at, line)
    run.set_journal(rows)
    return run


def with_routes(run, routes):
    lock = run.root["content"]["run"]["lock_digest"]
    doc = run.obj(lock)
    doc["network"] = {"routes": routes}
    run.replace_object(lock, doc)
    return run


def edit(run, index, fn):
    rows = run.journal()
    fn(rows[index]["payload"])
    run.set_journal(rows)
    return run


def unlisted(r):
    r.members["extra.txt"] = b"x"
    return r


def commit_index(r):
    return find(r.journal(), "run.committed")


ROUTED = EXPORTS / "run-export-snapshotless.awere-run"


def routed_run(run=None, duration="0"):
    run = run or Run(ROUTED)
    digest = run.root["content"]["run"]["lock_digest"]
    lock = run.obj(digest)
    lock["instances"]["n0"]["network"] = ["api.test"]
    lock["network"] = {
        "routes": {
            "api.test": {
                "target": "real",
                "scheme": "https",
                "duration_source": {"kind": "declared", "duration": duration},
                "timeout": "30",
                "max_body": 67108864,
                "limits": {"requests": "none", "bytes": "none"},
                "side_effects": False,
            }
        }
    }
    run.replace_object(digest, lock)
    meta = run.metadata()
    attempt = next(x for x in meta if x["kind"] == "attempt")["payload"]
    next(d for d in attempt["spec"]["instances"] if d["name"] == "n0")["routes"] = True
    attempt["route_sources"] = {"api.test": {"mode": "live"}}
    run.set_metadata(meta)
    rows = run.journal()
    rows[0]["payload"]["containment"]["network"] = {
        "route": "proxy",
        "upstream_trust": None,
    }
    for r in rows:
        if r["record_type"] == "run.called" and r["payload"]["instance"] == "n0":
            t, m = r["payload"]["batch"]
            r["payload"]["bound"] = [t, m + 1]
    k = find(rows, "run.committed")
    e = rows[k]["payload"]["execution"]
    rows[k:k] = [
        settlement(
            run, e, phase="intent", wall=[100, None], outcome=None, resolved=None
        ),
        settlement(
            run,
            e,
            response={"status": 200, "headers": [], "body": None},
            charge={"duration": duration},
        ),
    ]
    run.set_journal(rows)
    return run


def charge_added(r):
    return routed_run(r, duration="1")


def settled_after_commit(r):
    routed_run(r)
    rows = r.journal()
    k = commit_index(r)
    rows[k - 1], rows[k] = rows[k], rows[k - 1]
    r.set_journal(rows)
    return r


def live_without_intent(r):
    routed_run(r)
    rows = r.journal()
    del rows[find(rows, "run.network")]
    r.set_journal(rows)
    return r


def declared_duration_changed(r):
    routed_run(r, duration="1")
    return edit(r, commit_index(r) - 1, lambda p: p.update(charge={"duration": "2"}))


def elapsed_on_a_declared_call(r):
    i, x = calls(r)[1]
    return edit(r, i, lambda p: p.__setitem__("elapsed", {p["instance"]: 1}))


def retried_without_failure(r):
    rows = r.journal()
    i, call = calls(r)[0]
    base = call["payload"]["execution"]
    line = dict(rows[i], record_type="run.retried")
    line["payload"] = {
        "execution": base + "/retry-1",
        "failed": base,
        "retry": 1,
        "failure": base.split(":exec:")[0] + ":failure-1",
        "backoff": 0,
    }
    rows.insert(i + 1, line)
    k = next(
        j
        for j, x in enumerate(rows)
        if x["record_type"] == "run.committed" and x["payload"]["execution"] == base
    )
    rows[k]["payload"]["execution"] = base + "/retry-1"
    r.set_journal(rows)
    return r


def input_left_out(r):
    i, x = next((i, x) for i, x in calls(r) if x["payload"]["inputs"])
    return edit(r, i, lambda p: p["inputs"].pop())


def tau_changed(r):
    return edit(
        r, commit_index(r), lambda p: p.__setitem__("tau", [p["tau"][0] + 1, 0])
    )


def consequence_removed(r):
    rows = r.journal()
    del rows[find(rows, "run.ended")]
    r.set_journal(rows)
    return r


def checkpoint_state_altered(r):
    pub = r.journal()[find(r.journal(), "run.checkpoint_published")]["payload"]
    state = r.obj(r.obj(pub["content_digest"])["framework_state"]["digest"])
    old = r.obj(pub["content_digest"])["framework_state"]["digest"]
    state["components"][sorted(state["components"])[0]]["violations"] += 1
    r.replace_object(old, state)
    return r


def unknown_member_in_a_control_record(r):
    return edit(
        r,
        find(r.journal(), "run.checkpoint_published"),
        lambda p: p.__setitem__("unknown_member", True),
    )


def publication_removed(r):
    rows = r.journal(1)
    del rows[find(rows, "run.checkpoint_published")]
    r.set_journal(rows, 1)
    return r


def snapshot_byte(r):
    name = next(
        n
        for n, d in r.members.items()
        if n.startswith("objects/") and b"awere.snapshot" in d
    )
    r.members[name] = r.members[name] + b" "
    return r


def spec_seed(r):
    meta = r.metadata()
    for x in meta:
        if x["kind"] == "attempt":
            x["payload"]["spec"]["same_instant_order"]["seed"] += 1
    r.set_metadata(meta)
    return r


def derived_state_altered(r):
    """A start state of its own (the derived start shares the source's state object),
    with one change counted.
    """
    d = r.root["content"]["run"]["origin"]["start_checkpoint"]["content_digest"]
    start = r.obj(d)
    state = r.obj(start["framework_state"]["digest"])
    state["changes"] += 1
    cited = r.add_object(state, "application/vnd.awere.framework-state+json")
    old = start["framework_state"]["digest"]
    rows = r.journal()
    rows[0]["payload"]["state_digest"] = cited[
        "digest"
    ]  # run.attempt_started repeats the start state's digest
    r.set_journal(rows)
    r.replace_object(
        d, start | {"framework_state": cited, "state_digest": cited["digest"]}
    )
    assert old != cited["digest"]
    return r


def source_checkpoint_swapped(r):
    d = r.root["content"]["run"]["origin"]["source_checkpoint"]
    doc = r.obj(d)
    doc["run_id"] = "another"
    r.replace_object(d, doc)
    return r


def inadmissible_change(r):
    meta = r.metadata()
    for x in meta:
        if x["kind"] == "run":
            x["payload"]["origin"]["change_set"].append(
                {
                    "kind": "inject",
                    "instance": "world",
                    "port": "action",
                    "value": 0,
                    "at": "0",
                }
            )
            r.root["content"]["run"]["origin"] = x["payload"]["origin"]
    first = next(x["payload"] for x in meta if x["kind"] == "attempt")
    first["change_set"] = r.root["content"]["run"]["origin"]["change_set"]
    r.set_metadata(meta)
    return r


def source_root_other(r):
    meta = r.metadata()
    for x in meta:
        if x["kind"] == "run":
            x["payload"]["origin"]["source_export_root"] = "sha256:" + "0" * 64
            r.root["content"]["run"]["origin"] = x["payload"]["origin"]
    r.set_metadata(meta)
    return r


def bounds(value):
    """One mutation per call: its bound set to ``value`` (a function of the call's
    payload).
    """
    return [
        lambda r, i=i: edit(r, i, lambda p: p.__setitem__("bound", value(p)))
        for i, _ in calls(Run(FRESH))
    ]


def _stale(r):
    rows = r.journal()
    rows[1]["payload"]["implementation"]["version"] = "modified"
    r.set_journal(rows)
    return r


def wrong_consequence(r):
    rows = r.journal()
    meta = r.metadata()
    rows[find(rows, "run.ended")]["payload"]["pending"] = {"agent": ["missing"]}
    next(x for x in meta if x["kind"] == "attempt")["payload"]["end"]["pending"] = {
        "agent": ["missing"]
    }
    r.set_journal(rows)
    r.set_metadata(meta)
    return r


def wrong_total(r):
    meta = r.metadata()
    next(x for x in meta if x["kind"] == "run")["payload"]["retried_executions"] = 1
    r.set_metadata(meta)
    return r


# check id -> candidate (base, mutation, options); the test needs one candidate that
# only that check catches.
CANDIDATES = {
    "container": [(FRESH, unlisted, {})],
    "chain": [(FRESH, _stale, {"chain": False})],
    "objects": [(FRESH, snapshot_byte, {"rebuild": False})],
    "records": [(FRESH, unknown_member_in_a_control_record, {})],
    "start": [(RESTORED, publication_removed, {})],
    "fold": [(FRESH, tau_changed, {})],
    "consequences": [(FRESH, wrong_consequence, {})],
    "checkpoint_state": [(FRESH, checkpoint_state_altered, {})],
    "causality.batch": [(FRESH, input_left_out, {})],
    "causality.framework_event": [(FRESH, m, {}) for m in bounds(lambda p: None)],
    "charge": [(ROUTED, charge_added, {})],
    "charge.settlement": [(ROUTED, declared_duration_changed, {})],
    "fence": [(ROUTED, settled_after_commit, {})],
    "intent": [(ROUTED, live_without_intent, {})],
    "published_bound": [(FRESH, elapsed_on_a_declared_call, {})],
    "retry_order": [(FRESH, wrong_total, {})],
    "derive.identity": [(DERIVED, source_checkpoint_swapped, {})],
    "derive.state": [(DERIVED, derived_state_altered, {})],
    "derive.admissible": [(DERIVED, inadmissible_change, {})],
    "lineage.provenance": [(DERIVED, source_root_other, {"sources": [FRESH]})],
    "spec_lock": [(FRESH, spec_seed, {})],
}
# S7 7.8.4 item 1 (V0f): a charge form that disagrees with its route fails `charge`;
# `charge.settlement` names the
# same fact, so its mutation fails both.
ALONE = {"charge.settlement": {"charge", "charge.settlement"}}
# Not reachable alone on the 0.7 fixtures (every bound there is F; no busy call, no
# dynamic instance): shown on fold vectors below.
FOLD_LEVEL = {
    "causality.bound",
    "causality.placement",
    "causality.busy",
    "causality.removal",
    "causality.release",
}


@pytest.mark.parametrize("check", sorted(CANDIDATES))
def test_a_mutation_only_this_check_catches(check, tmp_path):
    seen = []
    for base, mutation, options in CANDIDATES[check]:
        options = dict(options)
        sources = options.pop("sources", ())
        got, rep = failing(mutation(Run(base)), tmp_path, sources=sources, **options)
        if got == ALONE.get(check, {check}):
            return
        seen.append(sorted(got))
    pytest.fail(f"no candidate fails only {check}: {seen[:5]}")


def test_every_check_id_has_a_mutation():
    assert set(CANDIDATES) | FOLD_LEVEL == set(report.CHECKS)


def _fold_found(case_file, name, change=None):
    case = next(
        x
        for x in json.loads((VECTORS / case_file).read_text())["cases"]
        if x["name"] == name
    )
    inp = copy.deepcopy(case["input"])
    records = change(inp["records"]) if change else inp["records"]
    fo = F.Fold(
        vectors.spec(inp["lock"]), inp.get("full", True), inp.get("start_state")
    )
    for rec in records:
        fo.apply(rec["record_type"], rec["record_version"], rec["payload"])
    return {k for k, _ in fo.causality}


def _bound(execution, bound):
    def change(records):
        for x in records:
            if (
                x["record_type"] == "run.called"
                and x["payload"]["execution"] == execution
            ):
                x["payload"]["bound"] = bound
        return records

    return change


def test_bound_at_fold_level():
    assert _fold_found(
        "fold-1-1.json", "sampled-receiver", _bound("R:attempt-1:exec:S1:3.0", [100, 0])
    ) == {"causality.bound"}


def test_placement_at_fold_level():
    found = _fold_found(
        "fold-1-1.json",
        "reply-releases-into-reply-batch",
        _bound("R:attempt-1:exec:A:0.0", [5, 0]),
    )
    assert found == {"causality.placement"}


def test_removal_at_fold_level():
    assert _fold_found(
        "fold-1-5.json", "input-before-removal-position-arrives-after-settle"
    ) == {"causality.removal"}


def test_release_at_fold_level():
    """A released parked output at (12, 1), then the manager removes its sender at (4,
    2) <= (12, 1).
    """

    def change(records):
        k = next(
            i
            for i, x in enumerate(records)
            if x["record_type"] == "run.framework_event"
        )
        w = next(
            i
            for i, x in enumerate(records)
            if x["record_type"] == "run.called" and x["payload"]["batch"] == [4, 0]
        )
        call, commit = records[w], copy.deepcopy(records[w + 1])
        commit["payload"] |= {
            "position": [4, 1],
            "tau": [4, 1],
            "deliveries": [["in:4.2:awere:dynamic-instance-0:W:pop-reply"]],
        }
        commit["payload"]["result"] |= {
            "t_end": 4,
            "outputs": [
                {
                    "port": "pop",
                    "value": {"kind": "remove", "instance": "t-1"},
                    "receiver": None,
                }
            ],
        }
        commit["payload"]["result_digest"] = F.canonical.digest(
            commit["payload"]["result"]
        )
        removed = {
            "record_type": "run.dynamic_instance",
            "record_version": 1,
            "payload": {
                "requester": "W",
                "position": [4, 1],
                "emission": 0,
                "kind": "remove",
                "group": "t",
                "instance": "t-1",
                "outcome": "removed",
                "reason": None,
            },
        }
        rest = [x for i, x in enumerate(records[: k + 1]) if i not in (w, w + 1)]
        return rest + [call, commit, removed]

    assert _fold_found("fold-1-2.json", "parked-outputs-released", change) == {
        "causality.release"
    }


def _early_input(records):
    """S commits at (3, 1) instead of (7, 1): its output reaches J before the batch
    (5, 0) of J's busy call, so the busy rule cannot move it (S7 7.8.4 item 6)."""
    for x in records:
        if x["record_type"] == "run.committed" and x["payload"]["instance"] == "S":
            x["payload"] |= {
                "measured_duration": 0,
                "position": [3, 1],
                "tau": [3, 1],
                "deliveries": [["in:3.1:S:0:J:in"]],
            }
    return records


def test_busy_at_fold_level():
    name = "busy-call-moves-a-late-input"
    assert _fold_found("fold-1-1.json", name) == set()
    assert _fold_found("fold-1-1.json", name, _early_input) == {"causality.busy"}
    assert _fold_found("fold-1-3.json", "busy-call-with-an-input-at-its-batch") == {
        "causality.busy"
    }


# Each mutation must fail its named check. Other checks may also fail.
ROWS = [
    (
        "a journal byte, not rebuilt",
        FRESH,
        lambda r: _byte(r),
        {"rebuild": False},
        "chain",
    ),
    (
        "an embedded object, not rebuilt",
        FRESH,
        snapshot_byte,
        {"rebuild": False},
        "objects",
    ),
    ("settlement without charge", ROUTED, charge_added, {}, "charge"),
    (
        "a declared duration changed",
        ROUTED,
        declared_duration_changed,
        {},
        "charge.settlement",
    ),
    ("a settlement after its commit", ROUTED, settled_after_commit, {}, "fence"),
    (
        "a run.failed missing before its run.retried",
        FRESH,
        retried_without_failure,
        {},
        "retry_order",
    ),
    ("a batch input left out", FRESH, input_left_out, {}, "causality.batch"),
    ("a consequence removed", FRESH, consequence_removed, {}, "consequences"),
    (
        "a checkpoint state altered, rebuilt",
        FRESH,
        checkpoint_state_altered,
        {},
        "checkpoint_state",
    ),
    (
        "a derived starting state altered",
        DERIVED,
        derived_state_altered,
        {},
        "derive.state",
    ),
    (
        "the source checkpoint document swapped",
        DERIVED,
        source_checkpoint_swapped,
        {},
        "derive.identity",
    ),
    ("a spec member that disagrees with the lock", FRESH, spec_seed, {}, "spec_lock"),
    (
        "a restore from a checkpoint no earlier attempt published",
        RESTORED,
        publication_removed,
        {},
        "start",
    ),
]


def _byte(r):
    name = "run/journals/000001.jsonl"
    r.members[name] = r.members[name].replace(b'"t":0', b'"t":1', 1)
    return r


@pytest.mark.parametrize("row", ROWS, ids=[x[0] for x in ROWS])
def test_design_rows(row, tmp_path):
    _, base, mutation, options, check = row
    got, rep = failing(mutation(Run(base)), tmp_path, **options)
    assert check in got and rep["verdict"] == "invalid"


# Accepted variations (grade by spec): the verdict and the trajectory stay.
def _stored(tmp_path, r):
    return r.rebuild().write(tmp_path / "v.awere-run", zipfile.ZIP_STORED)


def _created(tmp_path, r):
    rows = r.journal()
    for x in rows:
        x["created_at_unix_ns"] += 7
    r.set_journal(rows)
    r.root["creation"]["created_at_unix_ns"] = 1
    return r.rebuild().write(tmp_path / "v.awere-run")


@pytest.mark.parametrize(
    "variation", [_stored, _created], ids=["stored-members", "created-at"]
)
@pytest.mark.parametrize(
    "base", [FRESH, RESTORED, DERIVED], ids=["fresh", "restored", "derived"]
)
def test_accepted_variations(variation, base, tmp_path):
    want = report.verify(base)
    got = report.verify(variation(tmp_path, Run(base)))
    assert (
        got["verdict"] == want["verdict"] == "valid"
        and got["trajectory_digest"] == want["trajectory_digest"]
    )


def test_another_legal_bound(tmp_path):
    """Some call takes the tightest legal bound (t_b, m_b + 1) or its own t_end instead:
    same verdict and trajectory.
    """
    want = report.verify(FRESH)
    for i, x in calls(Run(FRESH)):
        p = x["payload"]
        commit = next(
            y["payload"]
            for y in Run(FRESH).journal()
            if y["record_type"] == "run.committed"
            and y["payload"]["execution"] == p["execution"]
        )
        bound = (
            [commit["result"]["t_end"], 0]
            if commit["result"]["t_end"] > p["batch"][0]
            else [p["batch"][0], p["batch"][1] + 1]
        )
        if (
            p["bound"] in (None, bound)
            or commit["result"]["outputs"]
            and bound[0] == commit["result"]["t_end"] != p["batch"][0]
        ):
            continue
        got = report.verify(
            edit(Run(FRESH), i, lambda q, b=bound: q.__setitem__("bound", b))
            .rebuild()
            .write(tmp_path / "b.awere-run")
        )
        if got["verdict"] == "valid":
            assert got["trajectory_digest"] == want["trajectory_digest"]
            return
    pytest.fail("no call accepts another legal bound")


def test_bad_failed_attempt_checkpoint_is_a_payload_error(tmp_path):
    run = Run(FRESH)
    ended = find(run.journal(), "run.ended")
    edit(run, ended, lambda p: p["ends"][0].update(condition="failure"))
    index = find(run.journal(), "run.attempt_ended")
    edit(
        run,
        index,
        lambda p: p.update(state="failed", condition="failure", checkpoint={}),
    )
    failed, result = failing(run, tmp_path)
    assert "records" in failed
    check = next(c for c in result["checks"] if c["id"] == "records")
    assert "/payload/checkpoint" in str(check)


def test_an_object_row_cannot_list_a_run_member(tmp_path):
    run = Run(FRESH)
    rows = run.rows("manifest/objects")
    path = "run/extra"
    run.members[path] = run.members.pop(rows[0]["path"])
    rows[0]["path"] = path
    run.set_rows("manifest/objects", rows, ("objects",))
    failed, result = failing(run, tmp_path)
    assert "container" in failed
    check = next(c for c in result["checks"] if c["id"] == "container")
    assert path in str(check)
