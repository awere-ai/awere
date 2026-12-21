"""Run ``awere-verify --vectors SPEC_DIR`` against the specification vectors.
The verifier reads the vector files as data and adapts the compact lock used by the
fold and trajectory vectors."""

import json
import struct
from importlib.util import find_spec
from pathlib import Path

from . import canonical, charges, derive, experiment, records, replay, trajectory
from .container import Unreadable, chain_link, chain_start
from .experiment_archive import Archive, open_archive
from .experiment_evidence import verify_checkpoint
from .fold import Fold, Refused, order_senders, shuffle_key, state_digest
from .observations import live_destination
from .report import verify


def _declaration(name, compact):
    """A Declaration (S7B 7B.8.1) from a compact vector instance; absent members
    take the defaults."""
    order = compact.get("same_instant_order")
    return {
        "name": name,
        "lookahead": compact.get("lookahead", 0),
        "duration": compact.get("duration", "declared"),
        "sampled": compact.get("sampled"),
        "run_ending": compact.get("run_ending", False),
        "routes": compact.get("routes", False),
        "ports": compact.get("ports", {}),
        "max_messages": compact.get("max_messages"),
        "same_instant_order": _order(order) if order else None,
    }


def _order(compact):
    """A same-instant Order (S4 4.7.2) from its compact vector form."""
    if "seeded_shuffle" in compact:
        return {"kind": "seeded_shuffle", "seed": compact["seeded_shuffle"]}
    return {
        "kind": "priority",
        "senders": compact["priority"],
        "seed": compact.get("seed", 0),
    }


def spec(lock):
    """The compact scheduling lock of the vectors as an awere.schedule-spec 1; absent
    members take the defaults.
    """
    groups = []
    for group in lock.get("dynamic_instances", []):
        instance = _declaration("$instance", group.get("instance", {}))
        groups.append(dict(group, instance=instance))
    groups.sort(key=lambda group: group["id"])
    declarations = sorted(lock["instances"].items())
    instances = [_declaration(name, compact) for name, compact in declarations]
    order = lock.get("same_instant_order", {"seeded_shuffle": 0})
    return {
        "format": "awere.schedule-spec",
        "version": 1,
        "instances": instances,
        "connections": [list(connection) for connection in lock.get("connections", [])],
        "dynamic_instances": groups,
        "same_instant_order": _order(order),
        "end_time": lock.get("end_time"),
        "checkpoints": lock.get("checkpoints", []),
        "injections": lock.get("injections", []),
        "max_messages": lock.get("max_messages"),
        "max_microsteps_per_instant": lock.get("max_microsteps_per_instant"),
        "start_time": 0,
    }


def fold(case_input, journal=None, start=None):
    """Fold a vector's records, or the given journal from the given start state."""
    if journal is None:
        journal = case_input["records"]
        start = case_input.get("start_state")
    folded = Fold(spec(case_input["lock"]), case_input.get("full", True), start)
    return _apply_records(folded, journal)


def _apply_records(folded, journal):
    for record in journal:
        folded.apply(record["record_type"], record["record_version"], record["payload"])
    folded.finish()
    return folded


def _value(node):
    """The value of a typed node of the canonical vectors."""
    ((kind, content),) = node.items()
    if kind == "integer":
        return int(content)
    if kind == "float":
        return struct.unpack(">d", bytes.fromhex(content))[0]
    if kind == "list":
        return [_value(element) for element in content]
    if kind == "map":
        return {key: _value(element) for key, element in content}
    return content


def _input_bytes(case):
    """The input bytes of a decoding case."""
    if "input_hex" in case:
        return bytes.fromhex(case["input_hex"])
    return case["input"].encode()


def _refusal(case, strictly=False):
    """The DecodeError reason of a decoding case, or None when it decodes."""
    decode = canonical.decode_canonical if strictly else canonical.decode
    try:
        decode(_input_bytes(case))
    except canonical.DecodeError as error:
        return error.reason
    return None


def _canonical(data):
    """canonical-awere-json-1.json: encoding, refusals, non-canonical texts (S1)."""
    for case in data["valid"]:
        encoded = canonical.encode(_value(case["value"]))
        yield case["id"], encoded == case["canonical"].encode()
    for case in data["invalid"]:
        yield case["id"], _refusal(case) == case["reason"]
    for case in data["noncanonical"]:
        decodes = _refusal(case) is None
        yield case["id"], decodes and _refusal(case, True) == "noncanonical"


def _records(data):
    """records-1.json: record forms and the 7B.2 chain."""
    for case in data["cases"]:
        case_input, expected = case["input"], case["expected"]
        if case_input["kind"] == "record":
            record = case_input["record"]
            errors = records.record(
                record["record_type"], record["record_version"], record["payload"]
            )
            yield (
                case["name"],
                not errors if expected.get("ok") else expected["error"] in errors,
            )
            continue
        stream_id = case_input["stream_id"]
        head, links = chain_start(stream_id), []
        for sequence, record in enumerate(case_input["records"], 1):
            payload_digest = canonical.digest(record["payload"])
            head = chain_link(
                head,
                {
                    "stream_id": stream_id,
                    "sequence": sequence,
                    "record_type": record["record_type"],
                    "record_version": record["record_version"],
                    "payload_digest": payload_digest,
                },
            )
            links.append({"payload_digest": payload_digest, "head": head})
        got = dict(head=head, links=links, start=chain_start(stream_id))
        yield case["name"], all(got[key] == expected[key] for key in got)


def _fold(data):
    """fold-1-N.json: the folded state, or a refusal or causality finding."""
    for case in data["cases"]:
        case_input, expected = case["input"], case["expected"]
        try:
            folded = fold(case_input)
        except Refused:
            yield case["name"], "error" in expected
            continue
        findings = [f for f in folded.causality if f[0].startswith("causality")]
        if case_input.get("verification"):
            rows = enumerate(case_input["records"], 1)
            lines = [{"sequence": i} | record for i, record in rows]
            timebase = case_input["lock"]["timebase"]
            findings += charges.verify(lines, folded.spec, timebase)
        same_state = not findings and canonical.same(
            folded.state, expected.get("state")
        )
        yield case["name"], bool(findings) if "error" in expected else same_state


def _trajectory(data):
    """trajectory-1.json: the trajectory digest over the attempts (S4 4.19)."""
    for case in data["cases"]:
        case_input = case["input"]
        objects = case_input.get("objects", {})
        folds = []  # (fold, start) per attempt
        for journal in case_input["attempts"]:
            start = journal[0]["payload"].get("start", {"kind": "fresh"})
            state = None
            if start["kind"] != "fresh":
                checkpoint = objects[start["content_digest"]]
                state = objects[checkpoint["framework_state"]["digest"]]
            folds.append((fold(case_input, journal, state), start))
        segments = []
        for index, (folded, _) in enumerate(folds):
            cut = None
            if index + 1 < len(folds):
                next_start = folds[index + 1][1]
                cut = folded.marks[next_start["content_digest"]]
            segments.append((folded.trace, cut))
        document = trajectory.document(segments, folds[-1][0].run_end)
        yield case["name"], trajectory.digest(document) == case["expected"]["digest"]


def _derive(data):
    """derive-1.json: the changed state's digest, or the refusal code (S4 4.11)."""
    for case in data["cases"]:
        case_input, expected = case["input"], case["expected"]
        try:
            changed = derive.change(
                case_input["state"],
                case_input["change_set"],
                case_input["spec"],
                case_input["timebase"],
            )
            yield case["name"], state_digest(changed) == expected.get("state_digest")
        except derive.ChangeRefused as refusal:
            yield case["name"], refusal.code == expected.get("error")


def _derive_replay(data):
    changed = derive.change(
        data["state"], data["change_set"], data["spec"], data["timebase"]
    )
    yield "derive", state_digest(changed) == data["changed_digest"]
    folded = _apply_records(Fold(data["spec"], True, changed), data["records"])
    yield "framework order", not folded.causality


def _invalid_specs(data):
    for name, spec_doc in data.items():
        errors = records.check(records.SCHEDULE_SPEC, spec_doc)
        yield name, bool(errors or replay.spec_errors(spec_doc))


def _destinations(data):
    for name, row in data.items():
        key = row["key"]
        routes = {"api.test": {}, key: dict(target="real", **row["route"])}
        identity = dict(use="mediated", scope=row.get("scope"))
        lock = dict(
            network=dict(routes=routes), credential_identities={"key": identity}
        )
        source = dict(credentials={"need": "key"} if row.get("granted") else {})
        got = live_destination(lock, source, key, row["authority"], row["credential"])
        yield name, got == row["valid"]


def _network(data):
    """network-1-*.json: the charge of a call, or its refusal (S4 4.5.6)."""
    for case in data["cases"]:
        case_input = case["input"]
        try:
            if "exchanges" in case_input:
                exchanges = case_input["exchanges"]
            else:
                exchanges = charges.exchanges(case_input["settlements"])
            measured = case_input["component"] == "measured"
            charge = charges.charge(exchanges, case_input["timebase"], measured)
            got = {"charge": charge}
        except charges.ChargeRefused as refusal:
            got = {"refused": str(refusal)}
        yield case["name"], got == case["expected"]


def _order_cases(data):
    """scheduling-1-order.json: sender order and shuffle keys (S4 4.7.2)."""
    for case in data["cases"]:
        case_input = case["input"]
        if case_input["kind"] == "order":
            ordered = order_senders(
                _order(case_input["setting"]),
                case_input["receiver"],
                case_input["position"],
                case_input["senders"],
            )
            yield case["name"], ordered == case["expected"]
        else:
            key = shuffle_key(
                case_input["seed"],
                case_input["receiver"],
                case_input["position"],
                case_input["sender"],
            )
            yield case["name"], key.hex() == case["expected"]


def _sealed(data):
    """sealed-export-1.json: key id, key unwrapping, object names, chunks, HKDF."""
    from . import sealed

    for suite in data["suites"]:
        name = suite["suite"]
        master = bytes.fromhex(suite["master_key"])
        salt = bytes.fromhex(suite["salt"])
        data_key = bytes.fromhex(suite["data_key"])
        yield name + ":key_id", sealed.key_id(master) == suite["key_id"]
        unwrapped = sealed.unwrap(master, suite["option"])
        yield name + ":wrapped_key", unwrapped == data_key
        for item in suite["objects"]:
            stored_name = sealed.object_name(data_key, salt, item["path"])
            yield name + ":" + item["path"], stored_name == item["stored_name"]
        for member in suite["members"]:
            if "sealed" not in member:
                continue
            plaintext = sealed.open_member(
                name, data_key, salt, member["path"], bytes.fromhex(member["sealed"])
            )
            passed = plaintext == bytes.fromhex(member["plaintext"])
            yield name + ":" + member["path"], passed
    for case in data["hkdf"]:
        okm = sealed.hkdf(
            bytes.fromhex(case["ikm"]),
            bytes.fromhex(case["salt"]),
            bytes.fromhex(case["info"]),
            case["length"],
        )
        yield "hkdf", okm.hex() == case["okm"]


def _exports(directory, *, has_sealed):
    """The S7A run and checkpoint vectors, verified directly."""
    for path in sorted(directory.glob("*.awere-run")):
        key = bytes.fromhex("5e" * 32) if "sealed" in path.name else None
        if key is not None and not has_sealed:
            yield path.name, None
            continue
        try:
            report = verify(path, key=key)
            yield path.name, report["verdict"] == "valid"
        except Unreadable:
            yield path.name, False
    checkpoint = directory / "checkpoint-file-1.awere-ckpt"
    with open_archive(checkpoint) as z:
        archive = Archive(z, nested=True)
        archive.structure()
        verify_checkpoint(archive, checkpoint.name, None)
    yield checkpoint.name, True


def _matches_check(check, expected):
    return check["status"] == expected["status"] and expected.get("detail", "") in (
        check["detail"] or ""
    )


def _audit_runs(vectors, *, has_sealed):
    cases = json.loads((vectors / "run-export-a3.json").read_bytes())["cases"]
    for name, want in cases.items():
        key = want.get("key")
        if key and not has_sealed:
            yield name, None
            continue
        path = vectors / "exports/run-export-a3" / (name + ".awere-run")
        try:
            doc = verify(path, key=bytes.fromhex(key) if key else None)
        except Unreadable as error:
            yield name, "refusal" in want and want["refusal"] in str(error)
            continue
        if "refusal" in want:
            yield name, False
            continue
        check = next(row for row in doc["checks"] if row["id"] == want["check"])
        core = ("container", "chain", "objects")
        core_passed = all(
            row["status"] == "pass" for row in doc["checks"] if row["id"] in core
        )
        verdict_ok = (
            doc["verdict"] == "invalid" if want["status"] == "fail" else core_passed
        )
        yield name, _matches_check(check, want) and verdict_ok


def _experiments(vectors, *, has_sealed):
    """Require both experiment fixtures and the stated diagnosis of every refusal."""
    spec = json.loads((vectors / "experiment-export-1.json").read_bytes())
    directory = vectors / "exports"
    for name, want in spec["archives"].items():
        key = want.get("source_key")
        if key and not has_sealed:
            yield name, None
            continue
        doc = experiment.verify(
            directory / name, source_key=bytes.fromhex(key) if key else None
        )
        members = {row["path"]: row for row in doc["members"]}
        checks = {row["id"]: row for row in doc["checks"]}
        passed = (
            doc["input"] == want["input"]
            and doc["verdict"] == want["verdict"]
            and {p: row["status"] for p, row in members.items()} == want["members"]
            and not any(row["status"] == "fail" for row in checks.values())
            and all(
                detail in (members[p]["detail"] or "")
                for p, detail in want.get("member_details", {}).items()
            )
            and all(
                _matches_check(checks[k], value)
                for k, value in want.get("checks", {}).items()
            )
        )
        yield name, passed

    def invalid_archive(name):
        return directory / "experiment-export-1-invalid" / (name + ".awere-exp")

    for name, detail in spec["refusals"].items():
        try:
            experiment.verify(invalid_archive(name))
        except Unreadable as error:
            yield name, detail in str(error)
        else:
            yield name, False
    for name, detail in spec["member_cases"].items():
        doc = experiment.verify(invalid_archive(name))
        failed = (row["detail"] for row in doc["members"] if row["status"] == "fail")
        yield name, doc["verdict"] == "invalid" and any(detail in why for why in failed)
    for name, want in spec["cases"].items():
        doc = experiment.verify(invalid_archive(name))
        outcome = next(row for row in doc["checks"] if row["id"] == want["check"])
        expected = {"status": "fail", "detail": want["detail"]}
        yield name, doc["verdict"] == "invalid" and _matches_check(outcome, expected)


FILES = {
    "canonical-awere-json-1.json": _canonical,
    "records-1.json": _records,
    **dict.fromkeys((f"fold-1-{i}.json" for i in range(1, 7)), _fold),
    "trajectory-1.json": _trajectory,
    "derive-1.json": _derive,
    "derive-replay-1.json": _derive_replay,
    "live-destination-1.json": _destinations,
    "schedule-spec-invalid-1.json": _invalid_specs,
    "network-1-time.json": _network,
    "network-1-clock.json": _network,
    "scheduling-1-order.json": _order_cases,
    "sealed-export-1.json": _sealed,
}


def run(spec_dir):
    """Yield (file, case, passed) for each vector, with None for a skipped case."""
    vectors = Path(spec_dir) / "vectors"
    has_sealed = find_spec("cryptography") is not None
    for name, check in FILES.items():
        if check is _sealed and not has_sealed:
            yield name, "all", None
            continue
        try:
            cases = list(check(json.loads((vectors / name).read_text())))
        except Exception as error:
            # A vector the verifier cannot read fails the run; it is not a crash.
            cases = [(f"internal error {error!r:.100}", False)]
        for case, passed in cases:
            yield name, case, passed
    for label, cases in (
        ("exports/", _exports(vectors / "exports", has_sealed=has_sealed)),
        ("run-export-a3.json", _audit_runs(vectors, has_sealed=has_sealed)),
        ("experiment-export-1.json", _experiments(vectors, has_sealed=has_sealed)),
    ):
        try:
            for case, passed in cases:
                yield label, case, passed
        except Exception as error:
            yield label, f"unreadable vector: {error!r:.150}", False
