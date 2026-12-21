"""S7 7.9 describes the hypotheses a run rests on, computed from its records, and
the reproducibility layers it may claim.

Each hypothesis gets one status (S7 7.9 rule 1): a computed one `holds` or `fails`; a
declared one is `claimed`, `fails` or `not_recorded`; `lock_as_planned` is
`partly_checked` or `fails`. A layer is claimable when none of the hypotheses it needs
`fails` or is `not_recorded`."""

from .observations import containment_problem
from .wire import as_dict

# (hypothesis, basis, the layers that need it), in the order of the S7 7.9 table.
ORDER = [
    ("logical_time", "computed", ("reexecution", "continuation")),
    ("deterministic_components", "declared", ("reexecution", "continuation")),
    ("complete_snapshots", "declared", ("continuation",)),
    ("recorded_inputs", "computed", ("reexecution", "continuation")),
    ("route_limits_not_reached", "computed", ("continuation",)),
    ("ordered_replies", "computed", ("reexecution", "continuation")),
    ("no_side_doors", "computed", ("reexecution", "continuation")),
    ("lock_as_planned", "partly checked", ("replay", "reexecution", "continuation")),
]
ALLOWS_A_CLAIM = ("holds", "claimed", "partly_checked")
LAYERS = ("replay", "reexecution", "continuation")
SIDE_DOOR_TAGS = ("insecure_plaintext", "code changed during a run")


def as_list(value):
    """The value when it is a list, else an empty list."""
    return value if type(value) is list else []


def outcome(problems, evidence, good_status="holds"):
    """`fails` with the problems found, or the good status with its evidence."""
    if problems:
        return "fails", sorted(set(problems))
    return good_status, evidence


class Run:
    """The parts of an export that the hypotheses read, over every attempt (rule 4)."""

    def __init__(self, exp):
        self.attempts = [as_dict(a["payload"]) for _, a in sorted(exp.attempts.items())]
        self.locks = []
        for attempt in self.attempts:
            lock = exp.lock(as_dict(attempt.get("lock")).get("digest"))
            if type(lock) is dict:
                self.locks.append(lock)
        self.records = []  # (record type, payload)
        for _, lines in sorted(exp.journals.items()):
            for line in lines:
                if type(line) is dict and type(line.get("payload")) is dict:
                    self.records.append((line["record_type"], line["payload"]))
        self.settlements = list(self.network("settled"))
        self.run_record = as_dict(exp.run_line["payload"]) if exp.run_line else {}
        self.origin = exp.content["run"]["origin"]
        self.docs = exp.docs

    def network(self, phase):
        for kind, payload in self.records:
            if kind == "run.network" and payload.get("phase") == phase:
                yield payload

    def members(self):
        """(name, declaration) of every instance and dynamic group of every lock."""
        for lock in self.locks:
            for name, instance in sorted(as_dict(lock.get("instances")).items()):
                yield f"instance {name}", as_dict(instance)
            for group in as_list(lock.get("dynamic_instances")):
                yield f"group {as_dict(group).get('id')}", as_dict(group)

    def routes(self):
        """(name, route) of every network route of every lock."""
        for lock in self.locks:
            routes = as_dict(as_dict(lock.get("network")).get("routes"))
            for key, route in sorted(routes.items()):
                yield f"route {key}", as_dict(route)


def logical_time(run):
    """The clock is logical and no instance, group or route is measured."""
    measured = []
    for lock in run.locks:
        clock = as_dict(lock.get("clock")).get("kind")
        if clock != "logical":
            measured.append(f"clock {clock}")
    for name, declaration in list(run.members()) + list(run.routes()):
        if as_dict(declaration.get("duration_source")).get("kind") == "measured":
            measured.append(name)
    # The groups of locks 2 and 3: the spec's projection, resting on lock_as_planned.
    for attempt in run.attempts:
        groups = as_list(as_dict(attempt.get("spec")).get("dynamic_instances"))
        for group in groups:
            declaration = as_dict(as_dict(group).get("instance"))
            if declaration.get("duration") == "measured":
                measured.append(f"group {as_dict(group).get('id')} (spec)")
    return outcome(measured, ["clock logical, no measured source"])


def deterministic_components(run):
    """Every instance and group declares `deterministic`, and no record
    contradicts it: a diverged catch-up, a request outside an execution."""
    contradictions = []
    for record_type, payload in run.records:
        if record_type == "run.caught_up" and payload.get("phase") == "diverged":
            contradictions.append(f"catch-up of {payload.get('instance')} diverged")
    for settlement in run.settlements:
        code = settlement.get("code")
        if code in ("outside_execution", "open_at_advanced"):
            contradictions.append(f"request of {settlement.get('source')}: {code}")
    undeclared = []
    for name, declaration in run.members():
        if declaration.get("deterministic") is not True:
            undeclared.append(f"{name} does not declare deterministic")
    if contradictions or undeclared:
        return "fails", contradictions + sorted(set(undeclared))
    return "claimed", ["every instance and group declares deterministic"]


def complete_snapshots(run):
    """Check starting checkpoints, or every published checkpoint of a fresh run."""
    starts = [as_dict(attempt.get("start")) for attempt in run.attempts]
    digests = [
        s.get("content_digest")
        for s in starts
        if s.get("kind") in ("restored", "derived")
    ]
    if run.origin:
        digests.append(as_dict(run.origin).get("source_checkpoint"))
    kind = "used" if digests else "published"
    if not digests:
        digests = [
            p.get("content_digest")
            for k, p in run.records
            if k == "run.checkpoint_published"
        ]
    checkpoints = set(digests)
    missing = []
    for digest in checkpoints:
        document = as_dict(run.docs.get(digest))
        if type(document.get("components")) is not dict:
            missing.append(f"missing snapshot evidence at {digest}")
        components = as_dict(document.get("components"))
        for name, component in sorted(components.items()):
            if as_dict(component).get("capture") != "author":
                missing.append(f"{name} at {document.get('name')}")
    if not checkpoints:
        return "claimed", ["no checkpoints (vacuous claim)"]
    evidence = f"author snapshots at {len(checkpoints)} {kind} checkpoint(s)"
    return outcome(missing, [evidence], "claimed")


def recorded_inputs(run):
    """Every settlement comes from a reply list."""
    live = [f"live intent on route {p.get('route')}" for p in run.network("intent")]
    for settlement in run.settlements:
        if settlement.get("source_mode") not in ("recorded", "cached"):
            live.append(f"live settlement on route {settlement.get('route')}")
    evidence = [f"{len(run.settlements)} settlement(s), all recorded"]
    return outcome(live, evidence)


def route_limits_not_reached(run):
    """No request was denied with `route_limit`."""
    denied = [
        f"network {s.get('network')} denied route_limit"
        for s in run.settlements
        if s.get("code") == "route_limit"
    ]
    return outcome(denied, [])


def ordered_replies(run):
    """Equal overlapping entries served from an ordered list agree on their reply."""
    groups, problems = {}, []
    for s in run.settlements:
        interval, request = s.get("order_interval"), as_dict(s.get("request"))
        if (
            interval
            and s.get("recording_entry") is not None
            and s.get("source_mode") == "recorded"
        ):
            key = tuple(s.get(k) for k in ("execution", "route", "source_execution"))
            reply = [s.get(k) for k in ("outcome", "code", "response")]
            reply.append(s.get("condition_resolved", True))
            groups.setdefault(
                (*key, request.get("match", request.get("digest"))), []
            ).append((*interval, reply))
    for (execution, route, _, _), entries in groups.items():
        end, reply = -1, None
        for start, finish, answer in sorted(entries, key=lambda e: e[:2]):
            if start <= end and answer != reply:
                problems.append(f"execution {execution}, route {route}")
                break
            if finish > end:
                end, reply = finish, answer
    return outcome(problems, [])


def no_side_doors(run):
    """No `debug` level, no host-path data binding, no side-door tag or notice."""
    doors = []
    starts = {
        p.get("attempt"): p
        for kind, p in run.records
        if kind == "run.attempt_started" and type(p.get("attempt")) is str
    }
    if not run.attempts or len(run.locks) != len(run.attempts):
        doors.append("missing attempt or lock")
    for attempt, lock in zip(run.attempts, run.locks):
        identity = f"{attempt.get('run_id')}:attempt-{attempt.get('number')}"
        if problem := containment_problem(
            lock, as_dict(starts.get(identity, {}).get("containment"))
        ):
            doors.append(f"{identity}: {problem}")
    for record_type, payload in run.records:
        if record_type != "run.attempt_started":
            continue
        containment = as_dict(payload.get("containment"))
        probes = as_dict(containment.get("probes"))
        if "failed" in as_dict(probes.get("profile_results")).values():
            doors.append(f"{payload.get('attempt')}: failed profile probe")
        for name, instance in sorted(as_dict(containment.get("instances")).items()):
            if as_dict(instance).get("level") == "debug":
                doors.append(f"{payload.get('attempt')}: {name} at level debug")
    for name, declaration in run.members():
        bindings = as_dict(declaration.get("data_bindings"))
        for binding, source in sorted(bindings.items()):
            if "path" in as_dict(source):
                doors.append(f"{name}: data binding {binding} is a host path")
    for tag in as_list(run.run_record.get("tags")):
        if tag in SIDE_DOOR_TAGS:
            doors.append(f"run tag {tag!r}")
    for notice in as_list(run.run_record.get("notices")):
        if as_dict(notice).get("code") == "bundle_modified":
            doors.append(f"bundle_modified in {as_dict(notice).get('attempt')}")
    return outcome(doors, [])


def lock_as_planned(run, spec_lock):
    """The spec is compared with its lock (`spec_lock`); planning is not repeated."""
    if spec_lock == "fail":
        return "fails", ["spec_lock fails"]
    evidence = [f"spec ⊆ lock compared (spec_lock {spec_lock})"]
    if run.origin:
        evidence.append("planning of the derived lock not repeated")
    return "partly_checked", evidence


def approximate_streams(run):
    """S7 7.9 rule 2: the streams (instance, port) whose recording fidelity is
    `approximate`; each removes layer ①."""
    streams = []
    for attempt in run.attempts:
        fidelity = as_dict(as_dict(attempt.get("recording")).get("fidelity"))
        for instance, ports in fidelity.items():
            for port, value in as_dict(ports).items():
                if value == "approximate":
                    streams.append({"instance": instance, "port": port})
    return streams


def compute(exp, spec_lock):
    """The `hypotheses` and `layers` of the report, given the `spec_lock` status."""
    run = Run(exp)
    statuses = {
        "logical_time": logical_time(run),
        "deterministic_components": deterministic_components(run),
        "complete_snapshots": complete_snapshots(run),
        "recorded_inputs": recorded_inputs(run),
        "route_limits_not_reached": route_limits_not_reached(run),
        "ordered_replies": ordered_replies(run),
        "no_side_doors": no_side_doors(run),
        "lock_as_planned": lock_as_planned(run, spec_lock),
    }
    hypotheses = [
        dict(id=name, basis=basis, status=statuses[name][0], evidence=statuses[name][1])
        for name, basis, _ in ORDER
    ]
    layers = {}
    for layer in LAYERS:
        missing = [
            name
            for name, _, needed_by in ORDER
            if layer in needed_by and statuses[name][0] not in ALLOWS_A_CLAIM
        ]
        streams = approximate_streams(run) if layer == "replay" else []
        layers[layer] = {
            "claimable": not missing and not streams,
            "missing": missing,
            "approximate_streams": streams,
        }
    return hypotheses, layers


REASONS = {
    "logical_time": "timing may depend on the computer",
    "deterministic_components": "a component may make different decisions",
    "complete_snapshots": "a checkpoint may lack part of a component's state",
    "recorded_inputs": "a service answered a live request",
    "route_limits_not_reached": "a request hit a service limit",
    "ordered_replies": "equal concurrent requests can receive different recorded replies",
    "no_side_doors": "the programs may have used inputs outside the study",
    "lock_as_planned": "the recorded setup differs from the plan",
}


def text(layers, hypotheses):
    """Explain each limit once per layer, even for several approximate ports."""
    reasons_by_name = REASONS.copy()
    doors = next(h for h in hypotheses if h["id"] == "no_side_doors")
    evidence = " ".join(doors["evidence"])
    for clue, reason in (
        ("at level debug", "the programs ran without a sandbox"),
        ("failed profile probe", "a sandbox check failed"),
        ("is a host path", "a program read data directly from the host"),
        ("bundle_modified", "a component package changed during the run"),
        ("insecure_plaintext", "a component received a credential in plaintext"),
    ):
        if clue in evidence:
            reasons_by_name["no_side_doors"] = reason
            break
    lines = []
    titles = ("Replay", "Re-execution", "Continuation")
    for layer, title in zip(LAYERS, titles):
        claim = layers[layer]
        if claim["claimable"]:
            lines.append(f"{title}: supported")
        else:
            reasons = [reasons_by_name[name] for name in claim["missing"]]
            if claim["approximate_streams"]:
                reasons.append("some messages were recorded approximately")
            if claim["verdict"] != "valid":
                reasons.append(f"verification is {claim['verdict']}")
            lines.append(f"{title}: unsupported because {', and '.join(reasons)}.")
    return lines
