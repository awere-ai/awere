"""Rehash disagreements at the comparison points of S7B 7B.9.1."""

import zipfile
from typing import Any

import pytest
from conftest import EXPORTS
from mutate import Run, find
from test_mutations import FRESH, RESTORED, routed_run, settlement

from awere_verify import report
from awere_verify.container import Unreadable

BAD = "sha256:" + "1" * 64
# (authority, path in each copy, wrong value)
COPIES = [
    ("lock", "component_versions.agent.package_digest", BAD),
    ("lock", "component_versions.agent.manifest", BAD),
    ("lock", "recording.messages", "digest"),
    ("lock", "failure_preset", "strict"),
    ("lock", "durability", "strict"),
    ("lock", "sources.agent", "invented"),
    ("journal", "retried", 33),
    ("journal", "violations", {"agent": 1}),
]


def copies(run, authority, field, value, both, n=1):
    meta, rows = run.metadata(), run.journal(n)
    attempt = next(
        x["payload"]
        for x in meta
        if x["kind"] == "attempt" and x["payload"]["number"] == n
    )
    targets = [rows[0 if authority == "lock" else -1]["payload"]]
    if both:
        targets.append(attempt)
        if field == "retried":
            next(x for x in meta if x["kind"] == "run")["payload"][
                "retried_executions"
            ] = value
        if field == "violations":
            attempt["end"][field] = value
    for target in targets:
        *path, key = field.split(".")
        for part in path:
            target = target[part]
        target[key] = value
    run.set_journal(rows, n)
    run.set_metadata(meta)
    return run


def mutated(case):
    run = Run(FRESH)
    rows, meta = run.journal(), run.metadata()
    start, end = rows[0]["payload"], rows[-1]["payload"]
    evidence = find(rows, "run.evidence")
    item = rows[evidence]["payload"]
    if case == "framework":
        start["framework_version"] = "0.9.1"
    elif case == "engineering":
        start["engineering"]["workers"] = 99
    elif case == "views":
        start["views"] = "none"
    elif case == "substitution":
        start["substitution_checks"] = {"absent": "passed"}
    elif case == "effects":
        start["acknowledged_effects"] = ["bogus"]
    elif case == "fidelity":
        start["recording"]["fidelity"] = {"world": {"action": "approximate"}}
    elif case == "missing-level":
        start["containment"]["instances"] = {}
    elif case == "wrong-level":
        start["containment"]["instances"]["agent"]["level"] = "peer"
    elif case == "extra-level":
        start["containment"]["instances"]["ghost"] = {"level": "debug"}
    elif case == "recording-bypass":
        start["recording"]["messages"] = "digest"
        rows[find(rows, "run.committed")]["payload"]["result_digest"] = BAD
    elif case == "missing-end":
        del rows[-3:-1]
    elif case == "condition":
        end["condition"] = "quiescence"
    elif case == "early-final":
        rows.insert(-3, rows.pop())
    elif case == "double-final":
        rows.append(rows[-1])
    elif case == "extra-start":
        rows.insert(1, rows[0])
    elif case == "end-metadata":
        next(x for x in meta if x["kind"] == "attempt")["payload"]["end"]["pending"] = {
            "agent": ["x"]
        }
    elif case == "retry-total":
        next(x for x in meta if x["kind"] == "run")["payload"]["retried_executions"] = (
            33
        )
    elif case == "unknown-host":
        rows[1]["payload"]["instance"] = "unknown"
    elif case == "execution":
        item["execution"] = "R:attempt-1:exec:agent:999.0"
    elif case == "instance":
        item["instance"] = "world"
    elif case == "gap":
        item["sequence"] = 2
    elif case == "tag":
        item["tag"] = "caught_up"
    elif case == "duplicate":
        rows.insert(evidence, rows[evidence])
    elif case == "late":
        rows.insert(evidence + 1, rows.pop(evidence))
    elif case in ("intent", "settled"):
        k = find(rows, "run.committed")
        line = settlement(
            run,
            rows[k]["payload"]["execution"],
            phase=case,
            **(
                {"wall": [100, None], "outcome": None, "resolved": None}
                if case == "intent"
                else {"response": {"status": 200, "headers": [], "body": None}}
            ),
        )
        rows.insert(k, line)
    else:
        raise AssertionError(case)
    run.set_journal(rows)
    run.set_metadata(meta)
    return run


def reject(run, tmp_path):
    result: dict[str, Any] = report.verify(
        run.rebuild().write(tmp_path / "mutant.awere-run")
    )
    checks = {row["id"]: row["status"] for row in result["checks"]}
    assert all(checks[key] == "pass" for key in ("container", "chain", "objects"))
    assert result["verdict"] == "invalid"
    assert all(
        not layer["claimable"] and layer["verdict"] == result["verdict"]
        for layer in result["layers"].values()
    )


@pytest.mark.parametrize("both", [False, True])
@pytest.mark.parametrize(("authority", "field", "value"), COPIES)
def test_one_then_all_copies(tmp_path, authority, field, value, both):
    reject(copies(Run(RESTORED), authority, field, value, both, 2), tmp_path)


@pytest.mark.parametrize(
    "case",
    """framework engineering views substitution effects fidelity
 missing-level wrong-level extra-level recording-bypass missing-end
 condition early-final double-final extra-start end-metadata retry-total unknown-host
 execution instance gap tag duplicate late intent settled""".split(),
)
def test_observation(tmp_path, case):
    reject(mutated(case), tmp_path)


@pytest.mark.parametrize("key", [None, bytes.fromhex("5e" * 32)])
def test_compressed_sealed_before_read(key, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("read sealed bytes before checking compression")

    monkeypatch.setattr(zipfile.ZipFile, "open", forbidden)
    with pytest.raises(Unreadable, match="compressed"):
        report.verify(str(EXPORTS / "run-export-a3/sealed-deflated.awere-run"), key=key)


def test_open_prefix_and_null_evidence(tmp_path):
    run = Run(FRESH)
    rows = run.journal()
    i = find(rows, "run.evidence")
    rows[i]["payload"]["execution"] = None
    # Keep every owned object in this prefix, ending in an open call.
    j = max(k for k, x in enumerate(rows) if x["record_type"] == "run.evidence")
    run.set_journal(rows[: j + 1])
    meta = run.metadata()
    attempt = next(x for x in meta if x["kind"] == "attempt")["payload"]
    attempt["state"] = "interrupted"
    for field in ("retried", "tags", "end", "violations"):
        del attempt[field]
    run.set_metadata(meta)
    assert (
        report.verify(run.rebuild().write(tmp_path / "prefix.awere-run"))["verdict"]
        == "valid"
    )


@pytest.mark.parametrize(
    "case",
    [
        "valid",
        "open",
        "duplicate",
        "ungranted",
        "wrong-time",
        "request",
        "segment",
        "reuse",
        "wrong-mode",
        "both-mode",
        "no-proxy",
        "wrong-source",
        "no-intent",
    ],
)
def test_network_lifetime(tmp_path, case):
    run = routed_run()
    rows = run.journal()
    k = find(rows, "run.network")
    intent, answer = [r["payload"] for r in rows[k : k + 2]]
    if case == "open":
        del rows[k + 1]
    if case == "duplicate":
        rows.insert(k, rows[k])
    if case == "reuse":
        rows.insert(k + 1, rows[k + 1])
    if case == "ungranted":
        digest = run.root["content"]["run"]["lock_digest"]
        lock = run.obj(digest)
        lock["instances"]["n0"]["network"] = ["other.test"]
        run.set_journal(rows)
        run.replace_object(digest, lock)
        rows = run.journal()
    if case == "wrong-time":
        intent["t"] = answer["t"] = 1
    if case == "no-proxy":
        rows[0]["payload"]["containment"]["network"] = None
    if case == "both-mode":
        meta = run.metadata()
        attempt = next(x["payload"] for x in meta if x["kind"] == "attempt")
        attempt["route_sources"]["api.test"] = {"mode": "recorded"}
        run.set_metadata(meta)
        del rows[k]
        answer["source_mode"] = "recorded"
    if case == "wrong-mode":
        intent["source_mode"] = answer["source_mode"] = "recorded"
    if case == "wrong-source":
        intent["source"] = answer["source"] = "agent"
    if case == "request":
        answer["authority"] = "https://other.test"
    if case == "segment":
        segment = {
            key: intent[key] for key in ("source", "t", "network", "route", "execution")
        }
        segment.update(phase="segment", execution="bogus", offset=0, size=1, digest=BAD)
        rows.insert(k + 1, dict(rows[k], payload=segment))
    if case == "no-intent":
        del rows[k]
    run.set_journal(rows)
    result: dict[str, Any] = report.verify(
        run.rebuild().write(tmp_path / "network.awere-run")
    )
    errors = {r["id"]: r["detail"] for r in result["checks"] if r["status"] == "fail"}
    assert not errors.keys() & {"container", "objects", "chain", "spec_lock"}, errors
    assert result["verdict"] == ("valid" if case == "valid" else "invalid"), errors


@pytest.mark.parametrize(
    "case", ["valid", "missing-group", "early-host", "full-ordinary", "digest-control"]
)
def test_group_and_digest_authorities(tmp_path, case):
    run = Run(EXPORTS / "run-export-dynamic-digest.awere-run")
    rows = run.journal()
    outputs = rows[find(rows, "run.committed")]["payload"]["result"]["outputs"]
    if case == "missing-group":
        del rows[0]["payload"]["containment"]["instances"]["members"]
    if case == "early-host":
        i = next(
            i
            for i, row in enumerate(rows)
            if row["record_type"] == "run.host_started"
            and row["payload"]["instance"] == "members-1"
        )
        rows.insert(1, rows.pop(i))
    if case == "full-ordinary":
        del outputs[1]["value_digest"]
        outputs[1]["value"] = 5
    if case == "digest-control":
        del outputs[0]["value"]
        outputs[0]["value_digest"] = BAD
    run.set_journal(rows)
    if case == "valid":
        assert (
            report.verify(run.rebuild().write(tmp_path / "valid.awere-run"))["verdict"]
            == "valid"
        )
    else:
        reject(run, tmp_path)


@pytest.mark.parametrize("bad", [False, True])
def test_interrupted_retries_before_restore(tmp_path, bad):
    run = Run(EXPORTS / "run-export-interrupted-retry.awere-run")
    rows = run.journal()
    i = find(rows, "run.retried")
    e = rows[i]["payload"]["execution"]
    sequence = Run(FRESH).journal()[7]["payload"]
    sequence.update(instance="s", execution=e.removesuffix("/retry-1") if bad else e)
    record = run.add_object({"test": 1}, "application/vnd.awere.evidence+json")
    objects = run.rows("manifest/objects")
    next(r for r in objects if r["digest"] == record["digest"])["roles"] = ["evidence"]
    run.set_rows("manifest/objects", objects, ())
    sequence["record"] = record
    rows.insert(i + 1, dict(rows[i], record_type="run.evidence", payload=sequence))
    run.set_journal(rows)
    if bad:
        reject(run, tmp_path)
    else:
        assert (
            report.verify(run.rebuild().write(tmp_path / "retry.awere-run"))["verdict"]
            == "valid"
        )


@pytest.mark.parametrize("bad", [False, True])
def test_catch_up_uses_original_ids_and_new_sequences(tmp_path, bad):
    run = Run(FRESH)
    rows = run.journal()
    i = find(rows, "run.evidence")
    evidence = rows[i]
    e = evidence["payload"]["execution"]
    base = dict(instance="agent", tag="caught_up")
    start = dict(
        base, phase="started", attempts=["R:attempt-1"], calls=1, snapshot=None
    )
    finish = dict(base, phase="finished", executions=[e])
    rows[i + 2 : i + 2] = [
        dict(evidence, record_type="run.caught_up", payload=start),
        dict(
            evidence,
            payload=dict(
                evidence["payload"], tag="caught_up", execution="unknown" if bad else e
            ),
        ),
        dict(evidence, record_type="run.caught_up", payload=finish),
    ]
    run.set_journal(rows)
    if bad:
        reject(run, tmp_path)
    else:
        assert (
            report.verify(run.rebuild().write(tmp_path / "caught.awere-run"))["verdict"]
            == "valid"
        )


@pytest.mark.parametrize("state", ["failed", "stopped", "succeeded"])
def test_final_before_initialization(tmp_path, state):
    run = Run(EXPORTS / "run-export-end-only.awere-run")
    rows, meta = run.journal(), run.metadata()
    rows[-1]["payload"].update(state=state, condition=None)
    next(x for x in meta if x["kind"] == "attempt")["payload"].update(
        state=state, end=None
    )
    run.set_metadata(meta)
    run.set_journal(rows[:2] + rows[-1:])
    if state == "succeeded":
        reject(run, tmp_path)
    else:
        assert (
            report.verify(run.rebuild().write(tmp_path / "start.awere-run"))["verdict"]
            == "valid"
        )


def test_snapshotless_cannot_be_upgraded_by_deleting_coverage(tmp_path):
    run = Run(EXPORTS / "run-export-snapshotless.awere-run")
    pub = next(
        x["payload"]
        for x in run.journal()
        if x["record_type"] == "run.checkpoint_published"
    )
    checkpoint = run.obj(pub["content_digest"])
    checkpoint["components"].clear()
    run.replace_object(pub["content_digest"], checkpoint)
    reject(run, tmp_path)


@pytest.mark.parametrize("outcome", [None, "passed", "failed"])
def test_l2_needs_evidence_even_when_all_levels_agree(tmp_path, outcome):
    run = Run(FRESH)
    digest = run.root["content"]["run"]["lock_digest"]
    lock = run.obj(digest)
    for row in lock["instances"].values():
        row["isolation"] = "L2"
    run.replace_object(digest, lock)
    rows = run.journal()
    for entry in rows[0]["payload"]["containment"]["instances"].values():
        entry["level"] = "L2"
    if outcome is not None:
        containment = rows[0]["payload"]["containment"]
        for entry in containment["instances"].values():
            entry.update(image=BAD, profile=BAD, backend="test")
        containment.update(
            backends={"test": {"version": "1", "kernel": "test", "lsm": []}},
            probes={"suite": BAD, "image": BAD, "profile_results": {BAD: outcome}},
        )
    run.set_journal(rows)
    if outcome is None:
        reject(run, tmp_path)
    else:
        result: dict[str, Any] = report.verify(
            run.rebuild().write(tmp_path / "isolation.awere-run")
        )
        assert result["verdict"] == "valid"
        doors = next(h for h in result["hypotheses"] if h["id"] == "no_side_doors")
        assert doors["status"] == ("holds" if outcome == "passed" else "fails")


def test_derived_change_set_must_match_origin(tmp_path):
    run = Run(EXPORTS / "run-export-turn-based-derived.awere-run")
    meta = run.metadata()
    attempt = next(x["payload"] for x in meta if x["kind"] == "attempt")
    attempt["change_set"].append(
        {"kind": "inject", "instance": "world", "port": "action", "value": 0}
    )
    run.set_metadata(meta)
    reject(run, tmp_path)


@pytest.mark.parametrize("case", ["valid", "retry-tags", "divergence", "checkpoint"])
def test_finalized_retry_summaries(tmp_path, case):
    run = Run(EXPORTS / "run-export-finalized-retry.awere-run")
    rows, meta = run.journal(), run.metadata()
    final = rows[-1]["payload"]
    assert final["retried"] == 1
    if case == "retry-tags":
        final["tags"] = []
        for row in meta:
            row["payload"]["tags"] = [
                t for t in row["payload"]["tags"] if not t.startswith("includes ")
            ]
    if case == "divergence":
        final["not_deterministic"] = ["missing"]
        next(row["payload"] for row in meta if row["kind"] == "attempt")[
            "not_deterministic"
        ] = ["missing"]
    if case == "checkpoint":
        final["checkpoint"] = "cp-1-1"
    run.set_metadata(meta)
    run.set_journal(rows)
    if case == "valid":
        assert (
            report.verify(run.rebuild().write(tmp_path / "retry.awere-run"))["verdict"]
            == "valid"
        )
    else:
        reject(run, tmp_path)


@pytest.mark.parametrize(
    "case", ["package-source", "package-stream", "catch-up", "live-catch-up"]
)
def test_network_exceptions(tmp_path, case):
    run = routed_run()
    if case.startswith("package"):
        digest = run.root["content"]["run"]["lock_digest"]
        lock = run.obj(digest)
        network = lock["network"]
        network["packages"] = {"gateway": {"package": BAD}}
        if case == "package-source":
            network["packages"]["gateway"]["network"] = ["api.test"]
        else:
            network["routes"]["api.test"]["target"] = {"package": "gateway"}
        run.replace_object(digest, lock)
    rows = run.journal()
    k = find(rows, "run.network")
    intent, answer = [r["payload"] for r in rows[k : k + 2]]
    if case == "package-source":
        for row in (intent, answer):
            row.update(source="gateway", execution=None)
        answer["charge"] = None
        # The package's own settlement can follow the component commit.
        rows.insert(k + 2, rows.pop(k + 1))
    elif case == "package-stream":
        head = {"status": 200, "headers": []}
        body = run.add_object(1, "application/octet-stream")
        objects = run.rows("manifest/objects")
        next(row for row in objects if row["digest"] == body["digest"])["roles"] = [
            "network_response"
        ]
        run.set_rows("manifest/objects", objects, ())
        segment = {
            key: intent[key] for key in ("source", "t", "network", "route", "execution")
        }
        segment.update(
            phase="segment", offset=0, size=1, digest=body["digest"], response=head
        )
        rows[k]["payload"] = segment
        answer["bytes"]["response"] = 1
        ref = {k: body[k] for k in ("digest", "size", "media_type")}
        answer["response"] = dict(head, segments=[0], body=ref)
    else:
        source = answer["source"]
        e = answer["execution"]
        base = dict(instance=source, tag="caught_up")
        start = dict(
            base,
            phase="started",
            calls=1,
            snapshot=None,
            attempts=[rows[0]["payload"]["attempt"]],
        )
        finish = dict(base, phase="finished", executions=[e])
        repeated = dict(answer, network=2, source_execution=e, source_mode="recorded")
        if case == "live-catch-up":
            repeated.update(source_execution=None, source_mode="live")
        i = find(rows, "run.committed") + 1
        rows[i:i] = [
            dict(rows[k], record_type="run.caught_up", payload=start),
            dict(rows[k], payload=repeated),
            dict(rows[k], record_type="run.caught_up", payload=finish),
        ]
    run.set_journal(rows)
    if case == "live-catch-up":
        reject(run, tmp_path)
    else:
        result: dict[str, Any] = report.verify(
            run.rebuild().write(tmp_path / f"{case}.awere-run")
        )
        assert result["verdict"] == "valid", [
            x for x in result["checks"] if x["status"] == "fail"
        ]


@pytest.mark.parametrize(
    ("count", "tagged", "verdict"),
    [
        (0, False, "incomplete"),
        (0, True, "invalid"),
        (False, False, "invalid"),
        (1, False, "invalid"),
        (2, True, "invalid"),
    ],
)
def test_run_summary_between_metadata_updates(tmp_path, count, tagged, verdict):
    run = Run(EXPORTS / "run-export-finalized-retry.awere-run")
    meta = run.metadata()
    summary = next(x["payload"] for x in meta if x["kind"] == "run")
    summary["retried_executions"] = count
    if not tagged:
        summary["tags"] = [t for t in summary["tags"] if not t.startswith("includes ")]
    run.set_metadata(meta)
    result: dict[str, Any] = report.verify(
        run.rebuild().write(tmp_path / "lag.awere-run")
    )
    assert result["verdict"] == verdict
    assert all(
        not layer["claimable"] and layer["verdict"] == result["verdict"]
        for layer in result["layers"].values()
    )
    if verdict == "incomplete":
        assert "verification is incomplete" in report.text(result)
        assert "approximately" not in report.text(result)
        retry = next(c for c in result["checks"] if c["id"] == "retry_order")
        assert retry["status"] == "not_checked" and "summary" in retry["detail"]


def test_report_distinguishes_verification_from_approximation(tmp_path):
    result: dict[str, Any] = report.verify(str(FRESH), expect_root=BAD)
    replay = result["layers"]["replay"]
    assert replay == dict(
        claimable=False, missing=[], approximate_streams=[], verdict="invalid"
    )
    text = report.text(result)
    assert "verification is invalid" in text and "approximately" not in text
    run = Run(FRESH)
    meta, rows = run.metadata(), run.journal()
    attempt = next(x["payload"] for x in meta if x["kind"] == "attempt")
    for p in (rows[0]["payload"], attempt):
        p["recording"]["fidelity"] = {"world": {"action": "approximate"}}
    run.set_metadata(meta)
    run.set_journal(rows)
    approximate: dict[str, Any] = report.verify(
        str(run.rebuild().write(tmp_path / "approximate.awere-run"))
    )
    replay = approximate["layers"]["replay"]
    assert replay["missing"] == [] and not replay["claimable"]
    assert replay["approximate_streams"] == [{"instance": "world", "port": "action"}]
    assert "recorded approximately" in report.text(approximate)
    ids = {h["id"] for h in approximate["hypotheses"]}
    assert all(
        ids.issuperset(layer["missing"]) for layer in approximate["layers"].values()
    )


def recorded_stream(
    count=6,
    offsets=(0, 2, 4),
    index=0,
    *,
    cached=False,
    corrupt=None,
    ignore=False,
    predecessor=None,
):
    """Make a locked ordered list from the stream-tail fixture."""
    from copy import deepcopy

    from awere_verify import canonical

    directory = EXPORTS / "run-export-a3"
    run = Run(directory / "stream-tail.awere-run")
    rows = [x for x in run.journal() if x["payload"].get("phase") != "segment"]
    selected = find(rows, "run.network")
    hit = rows[selected]["payload"]
    mode = "cached" if cached else "recorded"
    hit.update(source_mode=mode, source_execution="source/a", recording_entry=index)
    hit["request"] = {
        "method": "GET",
        "target": "/",
        "headers": [],
        "body": None,
        "digest": canonical.digest(
            {
                "authority": ["https", "api.test", 443],
                "method": "GET",
                "target": "/",
                "headers": [],
                "body": canonical.digest_bytes(b"")[7:],
            }
        ),
    }
    if ignore:
        hit["request"]["match"] = hit["request"]["digest"]
    entry = {
        field: deepcopy(hit[field])
        for field in (
            "source",
            "source_execution",
            "route",
            "authority",
            "request",
            "response",
            "outcome",
            "code",
        )
    } | {"network": "source:attempt-1/1", "interval": [100, 110]}
    entries = [entry]
    if predecessor is not None:
        earlier: dict[str, Any] = deepcopy(entry)
        earlier["network"] = "source:attempt-1/1"
        entry["network"] = "source:attempt-1/2"
        earlier["order_interval"] = [5, 10 if predecessor == "strict" else 20]
        if predecessor != "equal":
            earlier["request"].update(
                target="/earlier",
                digest=canonical.digest(
                    dict(
                        authority=["https", "api.test", 443],
                        method="GET",
                        target="/earlier",
                        headers=[],
                        body=canonical.digest_bytes(b"")[7:],
                    )
                ),
            )
        if predecessor == "prior execution":
            earlier["source_execution"] = "source/prior"
        entry["order_interval"] = hit["order_interval"] = [15, 25]
        entries.insert(0, earlier)
    media = "application/vnd.awere.recording-list+json"
    ref = run.add_object(entries, media)
    for field in ("scheme", "locator"):
        del ref[field]
    body = hit["response"]["body"]["digest"]
    objects = run.rows("manifest/objects")
    for row in objects:
        if row["digest"] in (ref["digest"], body):
            row["roles"] = sorted(
                {
                    "replay_list",
                    *([] if row["digest"] == ref["digest"] else row["roles"]),
                }
            )
    run.set_rows("manifest/objects", objects, ("objects",))
    hit["bytes"]["response"] = count
    hit["response"]["segments"] = list(offsets)
    selector = {"run": "source", "route": "api.test", "list": ref}
    cursor = "api.test"
    details = {}
    if cached:
        cursor += f"/{canonical.digest(selector)}/{hit['request']['digest']}"
        details = {"cursor": cursor, "position": 0}
    if corrupt == "changed-body":
        hit["request"]["body"] = deepcopy(hit["response"]["body"])
        hit["bytes"]["request"] = hit["request"]["body"]["size"]
        hit["request"]["digest"] = canonical.digest(
            {
                "authority": ["https", "api.test", 443],
                "method": "GET",
                "target": "/",
                "headers": [],
                "body": hit["request"]["body"]["digest"][7:],
            }
        )
        if ignore:
            hit["request"]["match"] = hit["request"]["digest"]
    if corrupt == "wrong-request":
        hit["request"]["digest"] = BAD
    if corrupt == "wrong-reply":
        hit["response"]["status"] = 201
    if corrupt == "claimed-live":
        hit["source_mode"] = "live"
    rows.insert(
        selected,
        {
            **rows[selected],
            "record_type": "run.recording_selected",
            "payload": {
                "network": 1,
                "execution": hit["execution"],
                "route": "api.test",
                "entry": index,
                **details,
            },
        },
    )
    run.set_journal(rows)
    meta = run.metadata()
    meta[0]["payload"]["route_sources"] = {"api.test": {"mode": mode}}
    if not cached:
        meta[0]["payload"]["spec"]["instances"][0]["recording_routes"] = ["api.test"]
    run.set_metadata(meta)
    old = rows[0]["payload"]["lock_digest"]
    lock = run.obj(old)
    route = lock["network"]["routes"]["api.test"]
    if ignore:
        route["match_ignore"] = {"headers": ["x-nonce"]}
    if cached:
        route.update(target="real", cache=selector, side_effects=False)
    else:
        for field in ("timeout", "limits", "side_effects"):
            route.pop(field, None)
        route["target"] = {"recording": selector}
    run.replace_object(old, lock)

    published = find(rows, "run.checkpoint_published")
    state = rows[published]["payload"]["state_digest"]
    position = [0, index] if index else 1
    run.replace_object(
        state, run.obj(state) | {"recording_positions": {cursor: position}}
    )
    digest = run.journal()[published]["payload"]["content_digest"]
    checkpoint = run.obj(digest)
    checkpoint["journal"]["sequence"] = 8
    run.replace_object(digest, checkpoint)
    return run.rebuild()


@pytest.mark.parametrize(
    "count, offsets, verdict",
    [
        (6, [0, 2, 4], "valid"),
        (15, [0, 2, 4], "invalid"),
        (6, [0, 2, 99], "invalid"),
        (6, [1, 2], "invalid"),
        (6, [0, 2, 2], "invalid"),
        (6, [0, 4, 2], "invalid"),
        (6, [0, 6], "invalid"),
    ],
)
def test_recorded_stream(tmp_path, count, offsets, verdict):
    path = recorded_stream(count, offsets).write(tmp_path / "hit.awere-run")
    assert report.verify(path)["verdict"] == verdict


@pytest.mark.parametrize(
    "predecessor, verdict",
    [
        ("overlap", "valid"),
        ("strict", "invalid"),
        ("equal", "invalid"),
        ("prior execution", "invalid"),
    ],
)
def test_ordered_selection_is_checked_from_the_export(tmp_path, predecessor, verdict):
    path = recorded_stream(index=1, predecessor=predecessor).write(
        tmp_path / "order.awere-run"
    )
    assert report.verify(path)["verdict"] == verdict


def test_ordered_replies_depends_on_content_and_reply_even_for_tagged_entries():
    from types import SimpleNamespace

    from awere_verify.hypotheses import ordered_replies

    first = dict(
        execution="consumer",
        source_execution="source",
        route="api.test",
        order_interval=[1, 4],
        request={"digest": "raw", "match": "equal"},
        outcome="ok",
        code=None,
        response={"status": 200},
        task={"id": "1", "sent": 1},
        recording_entry=0,
        source_mode="recorded",
    )
    second = first | dict(
        order_interval=[2, 3],
        request={"digest": "other", "match": "equal"},
        response={"status": 201},
        recording_entry=1,
        task={"id": "2", "sent": 1},
    )
    run = SimpleNamespace(settlements=[first, second])
    assert ordered_replies(run)[0] == "fails"
    for change in (
        {"source_execution": "other"},
        {"order_interval": [5, 6]},
        {"request": {"match": "distinct"}},
        {"response": first["response"]},
        {"recording_entry": None},
    ):
        run.settlements[1] = second | change
        assert ordered_replies(run)[0] == "holds"
    run.settlements[1] = second | dict(
        response=first["response"], condition_resolved=False
    )
    assert ordered_replies(run)[0] == "fails"


def test_recorded_stream_partial_and_digest():
    from awere_verify.observations import recorded_stream as matches

    reply = {"segments": [0, 2, 4], "body": {"size": 6}}
    partial = {"bytes": {"response": 4}, "outcome": "not_delivered"}
    assert matches(partial, reply, full=True)
    digest = {"segments": [0, 2, 4], "body": {"awere.digest": BAD}}
    complete = {"bytes": {"response": 6}, "outcome": "ok"}
    assert matches(complete, digest, full=False)
    assert not matches(complete, digest, full=True)


@pytest.mark.parametrize(
    "corrupt", [None, "wrong-request", "wrong-reply", "claimed-live"]
)
def test_verify_cache_from_its_own_export(tmp_path, corrupt):
    path = recorded_stream(cached=True, corrupt=corrupt).write(
        tmp_path / "cache.awere-run"
    )
    assert report.verify(path)["verdict"] == ("invalid" if corrupt else "valid")


@pytest.mark.parametrize("ignore", [False, True])
def test_ordered_selection_compares_the_effective_request(tmp_path, ignore):
    path = tmp_path / "ordered.awere-run"
    assert (
        report.verify(recorded_stream(ignore=ignore).write(path))["verdict"] == "valid"
    )
    changed = recorded_stream(ignore=ignore, corrupt="changed-body").write(path)
    result: dict[str, Any] = report.verify(changed)
    checks = {check["id"]: check for check in result["checks"]}
    assert checks["container"]["status"] == "pass"
    assert checks["chain"]["status"] == "pass"
    assert checks["intent"]["status"] == "fail"
    assert "settlement differs from the selection" in checks["intent"]["detail"]


def test_plaintext_side_door_explains_credential_delivery():
    from types import SimpleNamespace

    from awere_verify import hypotheses

    run = SimpleNamespace(
        attempts=[],
        locks=[],
        records=[],
        members=lambda: [],
        run_record={"tags": ["insecure_plaintext"]},
    )
    status, evidence = hypotheses.no_side_doors(run)
    assert status == "fails"
    layers = {
        layer: {
            "claimable": False,
            "missing": ["no_side_doors"],
            "approximate_streams": False,
            "verdict": "valid",
        }
        for layer in hypotheses.LAYERS
    }
    lines = hypotheses.text(layers, [{"id": "no_side_doors", "evidence": evidence}])
    assert "a component received a credential in plaintext" in lines[0]


@pytest.mark.parametrize("field", ["digest", "match"])
def test_cache_selection_indexes_occurrences_once_in_list_order(field):
    from types import SimpleNamespace

    from awere_verify import canonical
    from awere_verify.observations import Observations

    class Entries(list):
        visits = 0

        def __iter__(self):
            for entry in super().__iter__():
                self.visits += 1
                yield entry

    entries = Entries(
        dict(
            request={field: content},
            response={"status": 200, "headers": []},
            outcome="ok",
            code=None,
            source_execution=f"s:{index}",
        )
        for index, content in enumerate(("A", "B", "A"))
    )
    ref = {"list": {"digest": "list-digest"}}
    route: dict[str, object] = dict(target="real", cache=ref)
    if field == "match":
        route["match_ignore"] = {"headers": ["ignored"]}
    observer = Observations(
        None,
        {"dynamic_instances": []},
        {},
        None,
        {"start": {"kind": "fresh"}},
        SimpleNamespace(object_document=lambda _: entries),
    )
    for index, ordinal in ((2, 1), (0, 0), (1, 0)):
        entry = entries[index]
        actual = dict(
            entry,
            route="route",
            execution="call",
            recording_entry=index,
            source_mode="cached",
        )
        cursor = f"route/{canonical.digest(ref)}/{entry['request'][field]}"
        selected = dict(
            execution="call",
            route="route",
            entry=index,
            cursor=cursor,
            position=ordinal,
        )
        selection = selected, ordinal, None
        assert observer.recording_matches(actual, route, selection, False)
        for change in (
            dict(execution="wrong"),
            dict(entry=(index + 1) % 3),
            dict(cursor=cursor + "wrong"),
            dict(position=ordinal + 1),
        ):
            assert not observer.recording_matches(
                actual, route, (selected | change, ordinal, None), False
            )
        assert not observer.recording_matches(
            dict(actual, response={"status": 201}), route, selection, False
        )
        assert not observer.recording_matches(
            dict(actual, request={field: "wrong"}), route, selection, False
        )
    assert entries.visits == 3


def test_recorded_reply_comparison_uses_the_forwarded_head():
    from awere_verify.observations import same_reply

    expected = {
        "status": 200,
        "body": None,
        "headers": [
            ["Connection", "X-Local"],
            ["X-Local", "local"],
            ["x-awere-network", "forged"],
            ["x-keep", "value"],
        ],
    }
    actual = {**expected, "headers": [["x-keep", "value"]]}
    assert same_reply(expected, actual)
    assert not same_reply(expected, {**actual, "headers": []})
    assert expected["headers"][0] == ["Connection", "X-Local"]


@pytest.mark.parametrize("cut", [0, 1])
def test_derived_start_at_sequence_zero(tmp_path, cut):
    from awere_verify import canonical

    run = Run(EXPORTS / "derived-run-export-1.awere-run")
    meta = run.metadata()
    attempt = meta[0]["payload"]
    attempt["state"] = "interrupted"
    for field in ("retried", "tags", "end", "violations"):
        del attempt[field]
    run.set_metadata(meta)
    if cut:
        run.set_journal(run.journal()[:cut])
    else:
        run.set_rows("run/manifest/journal-streams", [], ())
        run.set_rows("run/manifest/entries", run.rows("run/manifest/entries")[1:], ())
        del run.members["run/journals/000001.jsonl"]
    run.rebuild()
    if not cut:
        del run.members["run/manifest/journal-streams/000001.jsonl"]
    content = run.root["content"]
    # S7A 7A.2. Set the expected coverage independently of the mutator.
    summary = content["completeness"]
    summary.update(
        classification="partial_capture" if cut else "checkpoint_boundary",
        absent_or_external=(["checkpoint-at-current-cut"] if cut else [])
        + ["terminal-outcome"],
        checkpoint_at_current_cut=not cut,
        reproducible_at_current_cut=not cut,
        missing_or_nonreproducible_streams=[
            dict(run_id="D", stream_id="journal:D:attempt-1")
        ]
        if cut
        else [],
    )
    summary["current_cut_coverage"][0].update(
        journal_cut=cut,
        checkpoint_ids=[] if cut else ["start"],
        checkpoint_at_current_cut=not cut,
        reproducible_at_current_cut=not cut,
    )
    run.root["content_root"] = canonical.digest(content)
    run.members["run-export.json"] = canonical.encode(run.root)
    result: dict[str, Any] = report.verify(run.write(tmp_path / "derived.awere-run"))
    errors = [r["detail"] for r in result["checks"] if r["status"] == "fail"]
    assert not errors
    assert result["verdict"] == ("valid" if cut else "incomplete")


@pytest.mark.parametrize("interval", [[100, 110], [105, 115], [100, 120]])
def test_recorded_measured_charge(tmp_path, interval):
    run = Run(EXPORTS / "run-export-a3/recorded-stream.awere-run")
    rows = run.journal()
    digest = rows[0]["payload"]["lock_digest"]
    lock = run.obj(digest)
    lock["network"]["routes"]["api.test"]["duration_source"] = {"kind": "measured"}
    rows[find(rows, "run.network")]["payload"]["charge"] = {"interval": interval}
    # All three intervals round up to one tick. Keep the commit consistent with either.
    commit = find(rows, "run.committed")
    rows[commit]["payload"].update(charge=1, position=[2, 1], tau=[2, 1])
    run.set_journal(rows[: commit + 1])
    objects = run.rows("manifest/objects")
    for row in objects[:]:
        if row["roles"] == ["checkpoint"]:
            objects.remove(row)
            del run.members[row["path"]]
    run.set_rows("manifest/objects", objects, ())
    meta = run.metadata()
    attempt = meta[0]["payload"]
    attempt["state"] = "interrupted"
    for field in ("retried", "tags", "end", "violations"):
        attempt.pop(field, None)
    run.set_metadata(meta)
    run.replace_object(digest, lock)
    result: dict[str, Any] = report.verify(
        run.rebuild().write(tmp_path / "measured.awere-run")
    )
    errors = {r["id"]: r["detail"] for r in result["checks"] if r["status"] == "fail"}
    if interval == [100, 110]:
        assert not errors
        assert result["verdict"] == "valid"
    else:
        assert set(errors) == {"intent"} and "settlement" in errors["intent"]


@pytest.mark.parametrize(
    "case", ["valid", "unknown", "count", "missing-digest", "debug"]
)
def test_granted_devices_match_the_lock(tmp_path, case):
    run = Run(FRESH)
    digest = run.root["content"]["run"]["lock_digest"]
    lock = run.obj(digest)
    row = lock["instances"]["agent"]
    row["launch"]["resources"]["gpu"] = 2
    if case != "debug":
        row["isolation"] = "L2"
    run.replace_object(digest, lock)
    rows = run.journal()
    containment = rows[0]["payload"]["containment"]
    entry = containment["instances"]["agent"]
    if case != "debug":
        entry.update(
            level="L2", image=BAD, profile=BAD, backend="test", preset="offline"
        )
        containment.update(
            backends={"test": {"version": "1", "kernel": "test", "lsm": []}},
            probes={"suite": BAD, "image": BAD, "profile_results": {BAD: "passed"}},
            resources="rlimit",
        )
    entry["devices"] = [
        {
            "kind": "gpu",
            "driver": "example",
            "model": "Board A",
            "driver_version": "1.2",
            "pci": "abcd:0123",
        },
        {"kind": "gpu", "driver": "example"},
    ]
    entry["gpu_mounts_digest"] = BAD
    if case == "unknown":
        entry["devices"][0]["serial"] = "forbidden"
    if case == "count":
        entry["devices"].pop()
    if case == "missing-digest":
        del entry["gpu_mounts_digest"]
    run.set_journal(rows)
    if case == "valid":
        result = report.verify(run.rebuild().write(tmp_path / "devices.awere-run"))
        assert result["verdict"] == "valid", result
    else:
        reject(run, tmp_path)
