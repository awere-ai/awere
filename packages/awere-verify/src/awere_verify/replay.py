"""Check a run export against the start and fold rules of S7B 7B.5: ``start``, ``fold``,
``consequences``, ``checkpoint_state``, ``causality.*`` and ``spec_lock``, and the
trajectory digest (S4 4.19)."""

from collections import Counter, defaultdict

from . import canonical, charges, observations, records, trajectory
from .container import Export
from .fold import Fold, Refused, state_digest
from .interfaces import Document, Fail, LastCalls, Segment, StateCallback, Unchecked
from .wire import as_dict

# The folded attempts of a run: number -> (fold, attempt record).
type Folds = dict[int, tuple[Fold, Document]]
type Sequence = list[Segment] | tuple[Segment, ...]

CAUSALITY = [
    f"causality.{k}"
    for k in "placement busy batch bound framework_event removal release".split()
]
CHECKS = ["start", "fold", "consequences", "checkpoint_state", "spec_lock", *CAUSALITY]


def _order(order, seed):
    """A same-instant Order of the spec (S7B 7B.8.1)."""
    return {"kind": order["kind"], "seed": seed} | (
        {"senders": order["senders"]} if order["kind"] == "priority" else {}
    )


def _ends(conn):
    """A connection end of a lock as [instance, port] (S7B 7B.8.1)."""
    instance, _, port = conn.partition(".")
    return ["$instance" if instance == "instance" else instance, port]


def spec_of(lock: Document) -> Document:
    """Derive the scheduling spec from the lock (S7B 7B.8.1)."""
    order = lock["same_instant_order"]
    end = lock["end"]
    seed, per_instance = order["seed"], end.get("max_messages", {}).get("per_instance")

    recording_routes = {
        key
        for key, route in lock["network"].get("routes", {}).items()
        if observations.route_mode(route) == "recorded"
    }

    def decl(name, member, group):
        """A declaration from a locked instance or group."""
        acceptance = member.get("input_acceptance", {"kind": "continuous"})
        declaration = {
            "name": name,
            "lookahead": member["lookahead"]["ticks"],
            "duration": member["duration_source"]["kind"],
            "sampled": acceptance["period"]["ticks"]
            if acceptance["kind"] == "sampled"
            else None,
            "run_ending": member.get("run_ending", False),
            "routes": bool(member.get("network")),
            "ports": member["port_kinds"],
            "max_messages": per_instance,
            "same_instant_order": None
            if group or name not in order["receivers"]
            else _order(order["receivers"][name], seed),
        }
        granted = sorted(recording_routes.intersection(member.get("network", [])))
        if granted:
            declaration["recording_routes"] = granted
        if not group and "concurrency_limit" in member["duration_source"]:
            declaration["concurrency_limit"] = member["duration_source"][
                "concurrency_limit"
            ]
        return declaration

    groups = [
        {
            "id": group["id"],
            "instance": decl("$instance", group, True),
            "connections": [
                _ends(x["from"]) + _ends(x["to"]) for x in group["connections"]
            ],
            "max_instances": group["max_instances"],
            "managers": group["managers"],
        }
        for group in lock["dynamic_instances"]
    ]
    return {
        "format": "awere.schedule-spec",
        "version": 1,
        "instances": [
            decl(n, lock["instances"][n], False) for n in sorted(lock["instances"])
        ],
        "connections": [
            x["from"].split(".", 1) + x["to"].split(".", 1) for x in lock["connections"]
        ],
        "dynamic_instances": groups,
        "same_instant_order": _order(order["default"], seed),
        "end_time": end["logical_end"]["ticks"] if "logical_end" in end else None,
        "checkpoints": [x["ticks"] for x in lock["checkpoints"]],
        "injections": [
            {
                "position": [i["at"]["ticks"], 0],
                "instance": i["instance"],
                "port": i["port"],
                "value": i["value"],
            }
            for i in lock["injections"]
        ],
        "max_messages": end.get("max_messages", {}).get("total"),
        "max_microsteps_per_instant": end.get("max_microsteps_per_instant"),
        "start_time": 0,
    }


def verify(
    exp: Export,
    fail: Fail,
    source_last_call: LastCalls | None = None,
    on_state: StateCallback | None = None,
) -> tuple[Unchecked, Folds | None]:
    """Fold every attempt of the export; returns ({check: why} not checked, the folds
    or None). ``source_last_call``: the source run's last calls at the source
    checkpoint, which a derived start continues (S7 7.8.4 item 6), when a --source
    gives them. ``on_state(content digest, state)`` receives the folded state at each
    published checkpoint."""
    if not exp.attempts:
        return {"fold": "the run has no attempt record yet"}, None
    unchecked, folds, run = {}, {}, exp.run_id
    origin = exp.content["run"]["origin"]
    origin_start = as_dict(as_dict(origin).get("start_checkpoint"))
    committed = {}
    for number in sorted(exp.attempts):
        attempt = exp.attempts[number]["payload"]
        stream_id = f"journal:{run}:attempt-{number}"
        lines = exp.journals.get(stream_id, [])
        if records.check(records.ATTEMPT_RECORD, attempt):
            _not_checked(unchecked, "fold", f"attempt {number}: invalid attempt record")
            continue
        spec, lock = attempt["spec"], exp.lock(attempt["lock"]["digest"])
        if lock is None:
            _not_checked(unchecked, "fold", f"attempt {number}: missing valid lock")
            continue
        label = f"attempt {number}: spec differs from lock {attempt['lock']['digest']}"
        try:
            if not canonical.same(spec_of(lock), spec):
                fail("spec_lock", label)
        except (KeyError, TypeError, AttributeError, IndexError) as error:
            fail("spec_lock", f"{label}: {error!r:.100}")
        full = lock["recording"]["messages"] == "full"
        if errors := spec_errors(spec):
            fail("fold", f"attempt {number}: the spec is invalid: {errors[0]}")
            _not_checked(unchecked, "fold", "an invalid spec is not folded")
            continue
        state = _start(exp, number, attempt, origin_start, full, fail, unchecked)
        if state is False:
            continue
        # Absent journal evidence prevents folding, not checking the metadata.
        if next(iter(lines), None) is None:
            _not_checked(unchecked, "fold", f"attempt {number}: no journal start")
            continue
        if stream_id in exp.malformed:
            _not_checked(unchecked, "fold", f"attempt {number}: invalid journal line")
            continue
        digest = attempt["start"].get("content_digest")
        own_start = (
            digest is not None
            and digest == origin_start.get("content_digest")
            and digest == attempt["start"]["checkpoint"]["digest"]
        )
        prior = None if own_start else _publisher(folds, digest, number)
        last_call = (
            source_last_call if own_start else last_calls_at(folds, digest, prior)
        )
        fold = Fold(spec, full, state, last_call)
        observed = observations.Observations(fold, lock, committed, fail, attempt, exp)
        fold.on_state = on_state
        if prior is not None:
            fold.history = _history(folds[prior][0], digest)
        try:
            for line in lines:
                where = f"{stream_id} sequence {line['sequence']}"
                observed.observe(line["record_type"], line["payload"], where)
                fold.apply(line["record_type"], line["record_version"], line["payload"])
                if line["record_type"] == "run.checkpoint_published":
                    document = exp.docs.get(line["payload"]["content_digest"])
                    _document(
                        exp, document, line["payload"], attempt, full, fail, where
                    )
                elif line["record_type"] == "run.called":
                    _execution(
                        line["payload"], f"{run}:attempt-{number}", fold, fail, where
                    )
            fold.finish()
        except Refused as error:
            fail(error.check, f"{where}: {error}", stream_id)
            unchecked.setdefault(
                "trajectory", f"the fold of attempt {number} stopped at {where}"
            )
        if fold.busy_unchecked:
            unchecked["causality.busy"] = (
                f"attempt {number}: {fold.busy_unchecked} input(s) whose last call is "
                "in a journal not at hand"
            )
        for check, detail in fold.causality:
            if check.startswith("causality."):
                fail(check, f"{stream_id}: {detail}", stream_id)
        timebase = lock["timebase"]
        routes = lock["network"].get("routes", {})
        for check, detail in charges.verify(lines, spec, timebase, routes):
            fail(check, f"{stream_id} {detail}", (check, stream_id))
        folds[number] = (fold, attempt)
    return unchecked, (folds if not unchecked else None)


def _not_checked(unchecked, check, why):
    """Note why a check is not checked; the reasons of several attempts are kept."""
    if check in unchecked:
        unchecked[check] += "; " + why
    else:
        unchecked[check] = why


def _publisher(folds, digest, before):
    return next(
        (k for k in reversed(folds) if k < before and digest in folds[k][0].marks), None
    )


def last_calls_at(folds, digest, publisher=None):
    """Last-call facts at an observed publication (S7 7.8.4 item 6)."""
    if publisher is None:
        publisher = _publisher(folds, digest, float("inf"))
    return None if publisher is None else folds[publisher][0].marks[digest]["last_call"]


def _history(fold, digest):
    """Output keys through the restored publication, following earlier attempts."""
    outputs = fold.trace["outputs"][: fold.marks[digest]["outputs"]]
    return fold.history + [[o["sender"], o["position"], o["emission"]] for o in outputs]


def _document(exp, document, published, attempt, full, fail, where):
    """S7B 7B.9: the published document's state is its state digest's, under the
    attempt's lock.
    """
    state = (
        exp.docs.get(document["framework_state"]["digest"])
        if type(document) is dict
        else None
    )
    if type(state) is dict and (
        state.get("version") != 1
        or state_digest(state, full) != published["state_digest"]
    ):
        fail(
            "checkpoint_state",
            f"{where}: the checkpoint's framework state does not have its state_digest",
        )
    if (
        type(document) is dict
        and document.get("lock_digest") != attempt["lock"]["digest"]
    ):
        fail(
            "checkpoint_state",
            f"{where}: the checkpoint names lock {document.get('lock_digest')}",
        )


def _execution(payload, attempt, fold, fail, where):
    """S7B 7B.1: ATTEMPT:exec:INSTANCE:T.M, or ATTEMPT:exec:INSTANCE:eager:T.M:N for an
    eager call.
    """
    component = fold.state["components"].get(payload["instance"], {})
    if payload["eager"] and component.get("eager_from"):
        (t, m), k = component["eager_from"]
        want = f"{attempt}:exec:{payload['instance']}:eager:{t}.{m}:{k}"
    else:
        want = (
            f"{attempt}:exec:{payload['instance']}:{payload['batch'][0]}.{payload['batch'][1]}"
            if payload["batch"]
            else None
        )
    if want is not None and payload["execution"] != want:
        fail(
            "records",
            f"{where}: execution {payload['execution']}, the id of that call is {want}",
        )


def spec_errors(spec: Document) -> list[str]:
    """S7B 7B.8, last paragraph: the scheduling spec's own validity rules."""
    ports = {d["name"]: d["ports"] for d in spec["instances"]}
    problems = []
    if len(ports) != len(spec["instances"]) or ports.keys() & {
        "awere",
        "instance",
        "$instance",
    }:
        problems.append("a declaration name repeats or is awere")
    if any(i["instance"] not in ports for i in spec["injections"]):
        problems.append("injection names an undeclared instance")
    widths = Counter()
    for group in [None, *spec["dynamic_instances"]]:
        endpoints = ports.copy()
        if group:
            if group["instance"]["name"] != "$instance":
                problems.append("invalid group template")
            managers = group["managers"]
            if len(managers) != 1 or not {
                "dynamic_instance_request",
                "dynamic_instance_reply",
            } <= set(ports.get(managers[0], {}).values()):
                problems.append(f"invalid manager of group {group['id']}")
            endpoints["$instance"] = group["instance"]["ports"]
        requests = Counter()
        replies = defaultdict(list)
        edges = (group or spec)["connections"]
        if len(set(map(tuple, edges))) != len(edges):
            problems.append("repeated connection")
        for sender, port, receiver, _ in edges:
            ends = {sender, receiver}
            if (
                len(ends) != 2
                or not ends <= endpoints.keys()
                or group
                and "$instance" not in ends
            ):
                problems.append(f"unknown endpoint in {sender}.{port} -> {receiver}")
                continue
            kind = endpoints[sender].get(port)
            if kind == "request":
                template = group["id"] if group and sender == "$instance" else None
                owner = (template, sender, port)
                width = (
                    group["max_instances"] if group and receiver == "$instance" else 1
                )
                widths[owner] += width
                if widths[owner] > 1:
                    problems.append(f"request port {sender}.{port} has fan-out")
                requests[sender, receiver] += 1
            elif kind == "reply":
                replies[receiver, sender].append(port)
        for pair in sorted(requests.keys() | replies.keys()):
            back = replies[pair]
            if len(back) != requests[pair] or len(set(back)) != len(back):
                problems.append(
                    f"requests from {pair[0]} to {pair[1]} need distinct reverse reply ports"
                )
    return problems


def _start(exp, number, attempt, origin_start, full, fail, unchecked):
    """Return the start state of attempt n, or None for fresh, False when it cannot
    be had.
    """
    start = attempt["start"]
    if start["kind"] == "fresh":
        if number != 1 or exp.content["run"]["origin"] is not None:
            fail("start", f"attempt {number} starts fresh")
        return None
    derived = (
        number == 1
        and start["kind"] == "derived"
        and canonical.same(
            origin_start, {k: start[k] for k in ("content_digest", "name")}
        )
    )
    digest = start["content_digest"]
    restored = start["kind"] == "restored" and (
        digest == origin_start.get("content_digest")
        or exp.publications.get(digest, number) < number
    )
    if not (derived or restored):
        fail(
            "start",
            f"attempt {number} starts from {start['content_digest']}, which no earlier "
            "attempt published",
        )
    document = exp.docs.get(start["content_digest"])
    state = (
        exp.docs.get(document["framework_state"]["digest"])
        if type(document) is dict
        else None
    )
    if type(state) is not dict:
        why = f"attempt {number}: the start state is not an awere.framework-state 1"
        _not_checked(unchecked, "fold", why)
        return False
    if (
        start["checkpoint"]["digest"] != start["content_digest"]
        or start["name"] != document.get("name")
        or document.get("run_id") != exp.run_id
        or derived
        and (
            document.get("lock_digest") != attempt["lock"]["digest"]
            or document.get("attempt_id") != f"{exp.run_id}:attempt-1"
        )
    ):
        fail("start", f"attempt {number}: start differs from its checkpoint")
    if derived and document.get("kind") != "derived_start":
        fail(
            "start",
            f"attempt {number}: the derived start checkpoint has kind "
            f"{document.get('kind')}",
        )
    if state_digest(state, full) != document.get("state_digest"):
        fail(
            "start",
            f"attempt {number}: the start state's digest is not its checkpoint's "
            "state_digest",
        )
    return state


def segments(folds: Folds, digest: str | None = None) -> list[Segment] | None:
    """S4 4.19 item 4: the trace segments of the latest attempt after the attempts it
    continues up to their cuts; with ``digest``, those that end at the publication of
    that checkpoint (for the lineage, item 5)."""
    if digest is None:
        number, cut = max(folds), None
    else:
        number = _publisher(folds, digest, float("inf"))
        if number is None:
            return None
        cut = folds[number][0].marks[digest]
    out = [(folds[number][0].trace, cut)]
    while folds[number][1]["start"]["kind"] == "restored":
        restored_from = folds[number][1]["start"]["content_digest"]
        prior = _publisher(folds, restored_from, number)
        if prior is None:
            break  # restored from the derived start: nothing before it in this run
        number = prior
        out.insert(0, (folds[number][0].trace, folds[number][0].marks[restored_from]))
    return out


def digest(folds: Folds, before: Sequence = ()) -> str:
    """The trajectory digest of the folded run, after the lineage segments ``before``
    (S4 4.19 items 5 and 6).
    """
    run_end = folds[max(folds)][0].run_end
    return trajectory.digest(
        trajectory.document(list(before) + segments(folds), run_end)
    )
