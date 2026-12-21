"""Write the S7B payload and chain vectors, using committed fold/export examples.

Run ``python -m tests.support.record_vectors``. No export fixture is regenerated.
"""

from __future__ import annotations

import json
import zipfile
from copy import deepcopy
from pathlib import Path
from typing import Any

from awere.attempt.records import RECORD_TYPES
from awere.base.canonical import canonical_bytes, sha256_text
from awere.base.schema import ValidationError
from awere.storage.repositories.history_index import chain_link, chain_start
from tests.support.format_schemas import validate_record

ROOT = Path(__file__).resolve().parents[2] / "spec" / "vectors"
NORMATIVE = {
    name.removeprefix("run.") for name, kind in RECORD_TYPES.items() if kind.normative
}


def _specimens() -> dict[str, Any]:
    specimens: dict[str, Any] = {}
    for path in sorted(ROOT.glob("fold-1-*.json")):
        for case in json.loads(path.read_text())["cases"]:
            if "error" in case["expected"]:
                continue
            for record in case["input"]["records"]:
                try:
                    validate_record(record)
                except ValidationError:
                    continue  # Fold-only fixtures can omit facts the fold ignores.
                specimens.setdefault(record["record_type"], record)
    with zipfile.ZipFile(ROOT / "exports" / "run-export-1.awere-run") as archive:
        for member in archive.namelist():
            if not member.startswith("run/journals/"):
                continue
            for line in archive.read(member).splitlines():
                stored = json.loads(line)
                record = {
                    key: stored[key]
                    for key in ("record_type", "record_version", "payload")
                }
                validate_record(record)
                specimens.setdefault(record["record_type"], record)
    specimens["run.evidence"] = {
        "record_type": "run.evidence",
        "record_version": 1,
        "payload": {
            "instance": "a",
            "execution": None,
            "sequence": 1,
            "tag": None,
            "record": {
                "scheme": "awere-object",
                "locator": "sha256:" + "a" * 64,
                "digest": "sha256:" + "a" * 64,
                "media_type": "application/vnd.awere.evidence+json",
                "size": 2,
            },
            "object_pointers": [],
        },
    }
    specimens["run.violation"] = {
        "record_type": "run.violation",
        "record_version": 1,
        "payload": {
            "instance": "a",
            "execution": None,
            "kind": "protocol",
            "detail": "invalid message",
        },
    }
    # Control records that verification reads (S7B 7B.4), as the controller writes them.
    specimens["run.failed"] = {
        "record_type": "run.failed",
        "record_version": 1,
        "payload": {
            "failure": "R:attempt-1:failure-1",
            "instance": "a",
            "class": "host_lost",
            "finder": "host",
            "phase": "call",
            "validity": False,
            "uncertain": False,
            "repeats": False,
            "code": None,
            "message": "the host exited",
            "detail": None,
            "diagnosis": None,
            "inputs": [],
            "position": {
                "failed_execution": "R:attempt-1:exec:a:0.0",
                "batch": [0, 0],
                "last_commit": [0, 0],
            },
        },
    }
    specimens["run.retried"] = {
        "record_type": "run.retried",
        "record_version": 1,
        "payload": {
            "execution": "R:attempt-1:exec:a:0.0/retry-1",
            "failed": "R:attempt-1:exec:a:0.0",
            "retry": 1,
            "failure": "R:attempt-1:failure-1",
            "backoff": 0.5,
        },
    }
    specimens["run.caught_up"] = {
        "record_type": "run.caught_up",
        "record_version": 1,
        "payload": {
            "phase": "started",
            "instance": "a",
            "tag": "caught_up",
            "snapshot": None,
            "attempts": ["R:attempt-1"],
            "calls": 2,
        },
    }
    specimens["run.network"] = {
        "record_type": "run.network",
        "record_version": 1,
        "payload": {
            "network": 1,
            "phase": "settled",
            "recording_entry": None,
            "source": "a",
            "execution": "R:attempt-1:exec:a:0.0",
            "source_execution": None,
            "t": 0,
            "route": "api.test",
            "authority": "https://api.test:443",
            "source_mode": "live",
            "credential": None,
            "visibility": "full",
            "request": None,
            "response": None,
            "outcome": "denied",
            "code": "route_limit",
            "resolved": False,
            "address": None,
            "wall": [100, 110],
            "bytes": {"request": 0, "response": 0},
            "charge": None,
        },
    }
    hold = {
        "kind": "call",
        "instance": "a",
        "failure": "R:attempt-1:failure-1",
        "reason": {},
        "resumable": True,
        "log": None,
    }
    specimens["run.held"] = dict(
        record_type="run.held", record_version=1, payload={**hold, "while_held": False}
    )
    specimens["run.resumed"] = dict(
        record_type="run.resumed",
        record_version=1,
        payload={"from": "hold", "hold": {**hold, "operator_reissues": []}},
    )
    return specimens


def _chain(stream: str, records: list[Any]) -> dict[str, Any]:
    head = start = chain_start(stream).value
    links = []
    for sequence, record in enumerate(records, 1):
        digest = sha256_text(canonical_bytes(record["payload"]))
        head = chain_link(
            head,
            stream,
            sequence,
            record["record_type"],
            record["record_version"],
            digest,
        ).value
        links.append({"payload_digest": digest, "head": head})
    return {"start": start, "links": links, "head": head}


def document() -> dict[str, Any]:
    specimens = _specimens()
    cases = []

    def record_case(name: str, record: Any, error: str | None = None) -> None:
        cases.append(
            {
                "name": name,
                "input": {"kind": "record", "record": record},
                "expected": {"ok": True} if error is None else {"error": error},
            }
        )

    bad = deepcopy(specimens["run.network"])
    del bad["payload"]["charge"]
    record_case("network-settlement-missing-charge", bad, "/payload/charge")
    bad = deepcopy(specimens["run.network"])
    bad["payload"]["charge"] = {"by": "model"}
    record_case("network-settlement-charge-without-duration", bad, "/payload/charge")

    bad = deepcopy(specimens["run.attempt_ended"])
    del bad["payload"]["checkpoint"]
    record_case("attempt-ended-missing-checkpoint", bad, "/payload/checkpoint")
    bad = deepcopy(specimens["run.recording_selected"])
    bad["payload"].pop("position", None)
    bad["payload"]["cursor"] = "api.test"
    record_case("recording-selected-partial-cursor", bad, "/payload/cursor")

    for kind in sorted(NORMATIVE):
        good = deepcopy(specimens["run." + kind])
        validate_record(good)
        record_case(kind + "-accepted", good)
        bad = deepcopy(good)
        bad["payload"]["unknown_member"] = True
        record_case(kind + "-unknown-member", bad, "/payload/unknown_member")
        bad = deepcopy(good)
        field = next(
            (key for key, value in good["payload"].items() if isinstance(value, str)),
            next(iter(good["payload"])),
        )
        bad["payload"][field] = False
        record_case(kind + "-wrong-type", bad, "/payload/" + field)
        bad = deepcopy(good)
        version = RECORD_TYPES[good["record_type"]].version
        bad["record_version"] = version - 1 if version > 1 else 2
        record_case(kind + "-unsupported-version", bad, "/record_version")

    for fields, label, error in [
        ({"value": {"awere.digest": "sha256:" + "0" * 64}}, "ordinary-map", None),
        ({"value_digest": "sha256:" + "0" * 64}, "digest-only", None),
        ({"value": None, "value_digest": "sha256:" + "0" * 64}, "both-values", "value"),
        ({}, "missing-value", "value"),
        ({"value_digest": "bad"}, "invalid-value-digest", "value_digest"),
    ]:
        commit = deepcopy(specimens["run.committed"])
        commit["payload"]["result"]["outputs"] = [
            {"port": "out", "receiver": None, **fields}
        ]
        commit["payload"]["deliveries"] = [[]]
        record_case(
            "committed-" + label,
            commit,
            None if error is None else "/payload/result/outputs/0/" + error,
        )

    recorded = deepcopy(specimens["run.network"])
    recorded["payload"].update(source_mode="recorded", recording_entry=0)
    record_case("network-recording-entry", deepcopy(recorded))
    bad = deepcopy(recorded)
    bad["payload"]["recording_entry"] = -1
    record_case("network-negative-recording-entry", bad, "/payload/recording_entry")
    bad = deepcopy(recorded)
    del bad["payload"]["recording_entry"]
    record_case("network-missing-recording-entry", bad, "/payload/recording_entry")

    granted = deepcopy(specimens["run.attempt_started"])
    containment = granted["payload"]["containment"]
    profile = "sha256:" + "c" * 64
    report = json.loads((ROOT / "containment-report-1.json").read_bytes())["report"]
    containment.update(
        backends=report["backends"],
        probes={
            "suite": report["suite"],
            "image": report["image"],
            "profile_results": report["profiles"],
        },
        resources="rlimit",
    )
    entry = containment["instances"]["c0"]
    entry.update(
        level="L2",
        backend="apptainer",
        profile=profile,
        image="sha256:" + "d" * 64,
        preset="offline",
        devices=[
            {
                "kind": "gpu",
                "driver": "nvidia",
                "model": "Board A",
                "driver_version": "1.2",
                "pci": "abcd:0123",
            }
        ],
        gpu_mounts_digest=sha256_text(canonical_bytes(report["gpu_mounts"])),
    )
    record_case("attempt-started-granted-device", deepcopy(granted))
    entry["devices"][0]["uuid"] = "private"
    record_case(
        "attempt-started-unknown-device-member",
        granted,
        "/payload/containment/instances/c0/devices/0/uuid",
    )

    attempt = deepcopy(specimens["run.attempt_started"])
    attempt["payload"]["containment"]["network"] = {
        "route": "proxy",
        "upstream_trust": None,
    }
    record_case("attempt-started-proxy-without-trust", deepcopy(attempt))
    del attempt["payload"]["containment"]["network"]["upstream_trust"]
    record_case(
        "attempt-started-missing-upstream-trust",
        attempt,
        "/payload/containment/network/upstream_trust",
    )

    started = specimens["run.caught_up"]
    diverged = deepcopy(started)
    diverged["payload"] = {
        "phase": "diverged",
        "instance": "a",
        "tag": "caught_up",
        "execution": None,
        "differs": "initialize timers",
        "executions": [],
    }
    record_case("caught-up-diverged-at-initialization", deepcopy(diverged))
    bad = deepcopy(diverged)
    bad["payload"]["phase"] = "repeated"
    record_case("caught-up-unknown-phase", bad, "/payload/phase")
    bad = deepcopy(specimens["run.failed"])
    del bad["payload"]["position"]["failed_execution"]
    record_case(
        "failed-without-failed-execution", bad, "/payload/position/failed_execution"
    )

    retired = next(
        case
        for case in json.loads((ROOT / "fold-1-2.json").read_text())["cases"]
        if case["name"] == "ended-instance-retired-before-late-inputs"
    )
    dropped = next(
        record
        for record in retired["input"]["records"]
        if record["record_type"] == "run.dropped"
    )
    record_case("dropped-after-ended-instance-retirement", deepcopy(dropped))
    bad = deepcopy(dropped)
    bad["payload"]["reason"] = "receiver_retired"
    record_case("dropped-unknown-retirement-reason", bad, "/payload/reason")

    settle = next(
        record
        for record in retired["input"]["records"]
        if record["record_type"] == "run.framework_event"
        and record["payload"]["kind"] == "settle"
    )
    record_case("framework-event-settle", deepcopy(settle))
    empty = deepcopy(settle)
    empty["payload"].update(elapsed={}, removed=[], released=[])
    record_case("framework-event-empty-settle", empty, "/payload")
    released = deepcopy(settle)
    released["payload"].update(removed=[], released=["in:12.1:t-1:0:R:in"])
    record_case("framework-event-release", deepcopy(released))
    for member in ("removed", "released"):
        bad = deepcopy(settle)
        bad["payload"][member] = False
        record_case("framework-event-wrong-" + member, bad, "/payload/" + member)
        bad = deepcopy(settle)
        del bad["payload"][member]
        record_case("framework-event-missing-" + member, bad, "/payload/" + member)
    bad = deepcopy(settle)
    del bad["payload"]["cut"]
    record_case("framework-event-missing-cut", bad, "/payload/cut")
    bad = deepcopy(settle)
    bad["payload"]["kind"] = "injection"
    record_case("framework-event-decisions-wrong-kind", bad, "/payload/removed")

    for kind in ("initialized", "instance_initialized"):
        current = deepcopy(specimens["run." + kind])
        if kind == "initialized":
            current["payload"]["timers"] = {"a": [{"id": "go", "at": 0}]}
        else:
            current["payload"]["timers"] = [{"id": "go", "at": 0}]
        record_case(kind + "-timer-objects", deepcopy(current))
        pointer = "/payload/timers" + ("/a" if kind == "initialized" else "") + "/0"
        if kind == "initialized":
            current["payload"]["timers"] = {"a": [["go", 0]]}
        else:
            current["payload"]["timers"] = [["go", 0]]
        record_case(kind + "-timer-pairs", current, pointer)

    for kind in ("committed", "rejected"):
        good = deepcopy(specimens["run." + kind])
        if not good["payload"]["result"]["outputs"]:
            good["payload"]["result"]["outputs"] = [{"port": "out", "value": None}]
            if kind == "committed":
                good["payload"]["deliveries"] = [[]]
        output = good["payload"]["result"]["outputs"][0]
        output["receiver"] = "b"
        record_case(kind + "-directed", deepcopy(good))
        del output["receiver"]
        record_case(
            kind + "-missing-receiver", good, "/payload/result/outputs/0/receiver"
        )
    good = deepcopy(specimens["run.committed"])
    good["payload"].update(charge=1, round_trip=0, task_steps=["handler"])
    record_case("committed-timed-task", deepcopy(good))
    for member in ("charge", "round_trip", "task_steps"):
        bad = deepcopy(good)
        del bad["payload"][member]
        record_case("committed-missing-" + member, bad, "/payload/" + member)
    for field in ("elapsed", "charge"):
        bad = deepcopy(specimens["run.rejected"])
        bad["payload"][field] = {} if field == "elapsed" else 1
        record_case("rejected-forbids-" + field, bad, "/payload/" + field)

    stream = "journal:R:attempt-1"
    records = [
        deepcopy(specimens["run." + kind])
        for kind in ("attempt_started", "initialized", "called")
    ]
    for suffix, stream_id, items in (
        ("empty", stream, []),
        ("three-records", stream, records),
        ("other-stream", "journal:S:attempt-1", records),
        ("reordered", stream, [records[0], records[2], records[1]]),
    ):
        cases.append(
            {
                "name": "chain-" + suffix,
                "input": {"kind": "chain", "stream_id": stream_id, "records": items},
                "expected": _chain(stream_id, items),
            }
        )
    return {
        "description": "Journal payload vectors (S7B 7B.6; types in formats.md, "
        "Journal payloads). Accepted and refused payloads and hash-chain cases "
        "(7B.2). Format validation does not establish causal legality.",
        "layout": {
            "case": "{name, input, expected}",
            "input": "record: {kind: record, record: {record_type, record_version, "
            "payload}}; chain: {kind: chain, stream_id, records}",
            "expected": "record: {ok: true} or {error: JSON pointer}; chain: "
            "{start, links: [{payload_digest, head}], head}. Sequences are 1..N; "
            "hashes are SHA-256 of canonical awere-json-1 bytes.",
        },
        "cases": cases,
    }


def render() -> str:
    return json.dumps(document(), indent=2, ensure_ascii=False) + "\n"


if __name__ == "__main__":
    (ROOT / "records-1.json").write_text(render(), encoding="utf-8")
