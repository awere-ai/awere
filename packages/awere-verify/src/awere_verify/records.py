"""S7B: strict decoding of journal payloads, states, origins, specs and the members of
7B.9. A form ``form(value, pointer, errors)`` appends the JSON pointer of every fault to
``errors``."""

import math
import re

from .interfaces import Errors, Form, Pointer, Predicate, Value

ATTEMPT_STATES = (
    "starting running paused held interrupted succeeded failed stopped".split()
)
PORT_KINDS = ("request", "reply", "dynamic_instance_request", "dynamic_instance_reply")


_AUTHORED_SECTIONS = {
    "awere.run-spec": "S6A",
    "awere.change-set": "S10 10.8.1",
    "awere.manifest": "S2 2.3",
}


def unsupported(format_id: str, found: object, version: str) -> str:
    """Shared format-version refusal and fix (S0 0.4)."""
    fix = "Read the data with the release that wrote it."
    if section := _AUTHORED_SECTIONS.get(format_id):
        fix = f"Write {format_id} version {version} as described in {section}."
    return (
        f"version_unsupported: version {found} of {format_id}; "
        f"this release reads only version {version}. {fix}"
    )


def version_problem(value: Value, pointer: Pointer) -> str | None:
    """Describe an unsupported version found by a document form."""
    if pointer != "/version" or type(value) is not dict or "version" not in value:
        return None
    format_id = value.get("format")
    known = (
        "awere.checkpoint",
        "awere.framework-state",
        "awere.origin",
        "awere.schedule-spec",
    )
    if format_id in known:
        return unsupported(format_id, value["version"], "1")
    return None


def form_problem(form: Form, value: Value) -> str | None:
    """Describe the first invalid member."""
    if errors := check(form, value):
        pointer = errors[0]
        return version_problem(value, pointer) or f"invalid at {pointer or '/'}"
    return None


def check(form: Form, value: Value, pointer: Pointer = "") -> Errors:
    """The fault pointers of a value under a form."""
    errors = []
    form(value, pointer, errors)
    return errors


def _key(member):
    """A JSON pointer token (RFC 6901 escapes)."""
    return member.replace("~", "~0").replace("/", "~1")


def pred(ok: Predicate) -> Form:
    """A form from a predicate on the value: a value that fails it is a fault."""

    def form(value, pointer, errors):
        accepted = ok(value)
        if accepted:
            return accepted
        errors.append(pointer)
        return None

    return form


def integer(least=-(2**64)):
    """An integer, at least ``least``."""
    return pred(lambda value: type(value) is int and value >= least)


def pattern(regex):
    """A text matching a regular expression in full."""
    regex = re.compile(regex)
    return pred(lambda value: type(value) is str and regex.fullmatch(value) is not None)


def enum(*values):
    """One of the given texts."""
    return pred(lambda value: type(value) is str and value in values)


text = pred(lambda value: type(value) is str)
boolean = pred(lambda value: type(value) is bool)
nothing = pred(lambda value: value is None)
anything = pred(lambda value: True)
number = pred(lambda value: type(value) in (int, float) and value >= 0)
distinct = pred(
    lambda value: (
        type(value) is list
        and all(type(item) is str for item in value)
        and len(set(value)) == len(value)
    )
)
INT, NAT, POS1 = integer(), integer(0), integer(1)


def nullable(item_form: Form) -> Form:
    """``null`` or the form."""

    def form(value, pointer, errors):
        if value is None:
            return True
        return item_form(value, pointer, errors)

    return form


def listof(
    item_form: Form,
    order: Predicate | None = None,
    nonempty: bool = False,
    strict: bool = True,
) -> Form:
    """A list of ``item_form``; with ``order``, ascending by that key (strictly unless
    ``strict`` is false).
    """

    def form(value, pointer, errors):
        if type(value) is not list:
            return errors.append(pointer)
        before = len(errors)
        for i, item in enumerate(value):
            item_form(item, f"{pointer}/{i}", errors)
        if nonempty and not value:
            errors.append(pointer)
        if order and len(errors) == before:
            keys = [order(item) for item in value]
            if any(a > b or (strict and a == b) for a, b in zip(keys, keys[1:])):
                errors.append(pointer)

    return form


def mapof(item_form: Form) -> Form:
    """A map whose values have the form."""

    def form(value, pointer, errors):
        if type(value) is not dict:
            return errors.append(pointer)
        for k, item in value.items():
            item_form(item, f"{pointer}/{_key(k)}", errors)

    return form


def tup(*item_forms: Form) -> Form:
    """A list of fixed length, element by element."""

    def form(value, pointer, errors):
        if type(value) is not list or len(value) != len(item_forms):
            return errors.append(pointer)
        for i, (item_form, item) in enumerate(zip(item_forms, value)):
            item_form(item, f"{pointer}/{i}", errors)

    return form


def fields(**members: Form) -> Form:
    """A closed struct with required members."""
    return struct(members)


def struct(
    req: dict[str, Form],
    opt: dict[str, Form] | None = None,
    post: Form | None = None,
    open_: bool = False,
) -> Form:
    """A map with the members ``req`` (required) and ``opt``; others refused unless
    ``open_``. ``post(value, pointer, errors)`` checks rules across members once the
    members themselves are valid."""
    opt = opt or {}

    def form(value, pointer, errors):
        if type(value) is not dict:
            return errors.append(pointer)
        before = len(errors)
        for k, item_form in req.items():
            if k in value:
                item_form(value[k], f"{pointer}/{_key(k)}", errors)
            else:
                errors.append(f"{pointer}/{_key(k)}")  # a required member is missing
        for k, item in value.items():
            if k in opt:
                opt[k](item, f"{pointer}/{_key(k)}", errors)
            elif k not in req and not open_:
                errors.append(f"{pointer}/{_key(k)}")
        if post and len(errors) == before:
            post(value, pointer, errors)

    return form


def kinds(
    key: str,
    common: dict[str, Form],
    variants: dict[str, dict[str, Form]],
    opt: dict[str, dict[str, Form]] | None = None,
    post: dict[str, Form] | None = None,
) -> Form:
    """A map whose member ``key`` selects one of ``variants`` (extra members beside
    ``common``).
    """
    forms = {
        kind: struct(
            {key: anything, **common, **members},
            (opt or {}).get(kind),
            (post or {}).get(kind),
        )
        for kind, members in variants.items()
    }

    def form(value, pointer, errors):
        if type(value) is not dict:
            return errors.append(pointer)
        if type(value.get(key)) is not str or value[key] not in forms:
            return errors.append(f"{pointer}/{key}")
        forms[value[key]](value, pointer, errors)

    return form


def document(fmt: str, body: Form) -> Form:
    """A versioned document: header first (S0 0.4 item 6), then its version's form."""

    def form(value, pointer, errors):
        if type(value) is not dict or value.get("format") != fmt:
            return errors.append(f"{pointer}/format")
        version = value.get("version")
        if type(version) is not int or version != 1:
            return errors.append(f"{pointer}/version")
        body(value, pointer, errors)

    return form


DIGEST = pattern(r"sha256:[0-9a-f]{64}")
POSITION = tup(INT, INT)
NPOS = nullable(POSITION)
POINTERS = listof(pattern(r"(/([^~/]|~[01])*)*"), order=str, nonempty=True)
CITED = fields(
    scheme=text, locator=text, digest=DIGEST, media_type=nullable(text), size=NAT
)
TIMER = struct(dict(id=text, at=INT))
ELAPSED = mapof(NAT)
IDS = listof(text, order=str)  # distinct ids in code-point order
WAKE_ON = nullable(kinds("kind", {}, {"timers": {}, "replies": {"ids": IDS}}))
END = nullable(struct(dict(outcome=text, reason=text)))
HEADER = dict(format=anything, version=anything)  # checked by ``document``


def _message(value, pointer, errors):
    if ("value" in value) == ("value_digest" in value):
        errors.append(pointer + "/value")


def _result():
    """Result and Output of 7B.3."""
    out = struct(
        dict(port=text, receiver=nullable(text)),
        opt=dict(
            value=anything,
            value_digest=DIGEST,
            object_pointers=POINTERS,
            request_id=text,
            reply_to=text,
        ),
        post=_message,
    )
    timers = struct(dict(set=listof(TIMER), cancel=listof(text)))
    return fields(
        t_end=nullable(INT),
        outputs=listof(out),
        timers=timers,
        wake_on=WAKE_ON,
        end=END,
    )


INPUT_AT = listof(tup(text, POSITION))
COMPONENT_CUT = fields(
    status=text,
    tau=POSITION,
    busy_until=nullable(INT),
    timers=listof(tup(text, INT, POSITION, INT)),
    pending=INPUT_AT,
    held=INPUT_AT,
    wake_on=nullable(pattern(r"timers|replies:.*")),
)
CUT = struct(dict(time=INT, components=mapof(COMPONENT_CUT)))


STATUS = enum("live", "initializing", "ended", "removed")


def _cut(value, pointer, errors):
    """busy_until and time of a checkpoint cut (S7B 7B.3 Checkpoint cut)."""
    if (value["kind"] == "mixed") != (value["time"] is None):
        errors.append(f"{pointer}/time")
    for name, item in value[
        "components"
    ].items():  # busy_until: τ.t when τ lies after (T, 0), single only
        busy = (
            item["tau"][0]
            if value["time"] is not None and item["tau"] > [value["time"], 0]
            else None
        )
        if item["busy_until"] != busy:
            errors.append(f"{pointer}/components/{_key(name)}/busy_until")


def _cut_of_kind(value, pointer, errors):
    """`single` exactly for a scheduled checkpoint (S7B 7B.3)."""
    if value["kind"] != "derived_start" and (value["cut"]["kind"] == "single") != (
        value["kind"] == "scheduled"
    ):
        errors.append(f"{pointer}/cut/kind")


# 7B.3 checkpoint cut; its kind against the checkpoint's kind is checked where both
# are known.
CHECKPOINT_CUT = struct(
    dict(
        kind=enum("mixed", "single"),
        time=nullable(INT),
        components=mapof(
            struct(dict(status=STATUS, tau=POSITION, busy_until=nullable(INT)))
        ),
    ),
    post=_cut,
)
PENDING_END = fields(
    condition=text,
    position=NPOS,
    component=nullable(text),
    outcome=nullable(text),
    reason=nullable(text),
)
_CP_START = dict(checkpoint=CITED, name=text, content_digest=DIGEST)
START = kinds("kind", {}, {"fresh": {}, "restored": _CP_START, "derived": _CP_START})
ACK = struct(
    dict(
        attempt=text,
        network=POS1,
        route=text,
        execution=nullable(text),
        outcome=nullable(text),
        uncertain=boolean,
    ),
    opt=dict(package=text),
)


def _attempt_started():
    """Attempt conditions (S7B 7B.3)."""

    def post(value, pointer, errors):
        if ("state_digest" in value) == (value["start"]["kind"] == "fresh"):
            errors.append(f"{pointer}/state_digest")
        network = value["containment"].get("network")
        if type(network) is dict:
            at = f"{pointer}/containment/network/upstream_trust"
            if "upstream_trust" not in network:
                errors.append(at)
            else:
                nullable(DIGEST)(network["upstream_trust"], at, errors)

    def grant(value, pointer, errors):
        if "devices" in value and value["level"] != "L2":
            errors.append(f"{pointer}/devices")
        if ("devices" in value) != ("gpu_mounts_digest" in value):
            errors.append(f"{pointer}/gpu_mounts_digest")

    nonempty = pred(lambda value: type(value) is str and bool(value))
    device = struct(
        dict(kind=nonempty, driver=nonempty),
        opt=dict(
            model=nonempty,
            driver_version=nonempty,
            pci=pattern("[0-9a-f]{4}:[0-9a-f]{4}"),
        ),
    )
    instance = struct(
        dict(level=enum("debug", "L2", "peer")),
        opt=dict(
            backend=text,
            profile=DIGEST,
            image=DIGEST,
            preset=text,
            tags=listof(anything),
            devices=listof(device, nonempty=True),
            gpu_mounts_digest=DIGEST,
        ),
        post=grant,
    )
    containment = fields(
        instances=mapof(instance),
        backends=mapof(anything),
        probes=mapof(anything),
        resources=text,
        network=anything,
    )
    recording = fields(messages=enum("full", "digest"), fidelity=mapof(mapof(text)))
    return struct(
        dict(
            start=START,
            run_id=text,
            attempt=text,
            lock_digest=DIGEST,
            framework_version=text,
            framework_digest=DIGEST,
            sources=mapof(anything),
            engineering=mapof(anything),
            recording=recording,
            durability=enum("consistent_prefix", "strict"),
            failure_preset=text,
            component_versions=mapof(anything),
            containment=containment,
            acknowledged_effects=listof(ACK),
            substitution_checks=mapof(anything),
            views=anything,
        ),
        opt=dict(state_digest=DIGEST),
        post=post,
    )


CALLED = fields(
    execution=text,
    instance=text,
    eager=boolean,
    bound=NPOS,
    elapsed=ELAPSED,
    t=INT,
    batch=NPOS,
    timers=IDS,
    inputs=listof(text),
)


RESULT_FIELDS = dict(
    execution=text, instance=text, result=_result(), measured_duration=nullable(INT)
)


def _committed():
    """An accepted result (S7B 7B.3)."""

    def post(value, pointer, errors):
        if len(value["deliveries"]) != len(value["result"]["outputs"]):
            errors.append(f"{pointer}/deliveries")

    return struct(
        dict(
            **RESULT_FIELDS,
            elapsed=ELAPSED,
            position=POSITION,
            tau=POSITION,
            deliveries=listof(listof(text)),
            added=listof(text),
            result_digest=DIGEST,
            charge=nullable(POS1),
            round_trip=nullable(NAT),
            task_steps=nullable(listof(text)),
        ),
        post=post,
    )


def _framework_event(value, pointer, errors):
    """Checkpoint cuts and settle decisions (S7B 7B.3)."""
    kind = value["kind"]
    if (value["cut"] is not None) != (kind == "checkpoint"):
        errors.append(f"{pointer}/cut")
    if kind == "settle":
        if value["position"] is not None:
            errors.append(f"{pointer}/position")
        if not any(value[field] for field in ("elapsed", "removed", "released")):
            errors.append(pointer)
    else:
        for field in ("removed", "released"):
            if value[field]:
                errors.append(f"{pointer}/{field}")


def _failed(value, pointer, errors):
    """`position.batch` exactly when a call failed (S7B 7B.4)."""
    if ("batch" in value["position"]) != (
        value["position"]["failed_execution"] is not None
    ):
        errors.append(f"{pointer}/position/batch")


def _retried(value, pointer, errors):
    """The retry id is the failed base id with `/retry-k` (S7B 7B.1)."""
    original = value["failed"].split("/retry-")[0]
    if value["execution"] != f"{original}/retry-{value['retry']}":
        errors.append(f"{pointer}/execution")


def _reduced(value):
    """A Duration fraction is reduced, with d >= 2 (S7B 7B.4)."""
    before, _, d = value.partition("/")
    return not d or (int(d) >= 2 and math.gcd(int(before), int(d)) == 1)


# Canonical Duration text (S7B 7B.4 charge row): n, or n/d reduced with d >= 2.
duration = pred(
    lambda value: (
        type(value) is str
        and re.fullmatch(r"(0|[1-9][0-9]*)(/[1-9][0-9]*)?", value)
        and _reduced(value)
    )
)


def _charge(value, pointer, errors):
    """The forms of a settlement's `charge` member (S7B 7B.4)."""
    if value is None:
        return
    if type(value) is not dict or set(value) not in (
        {"duration"},
        {"interval"},
        {"duration", "by"},
    ):
        return errors.append(pointer)
    duration(value.get("duration", "0"), f"{pointer}/duration", errors)
    if "interval" in value:
        _settled_wall(value["interval"], f"{pointer}/interval", errors, minimum=0)
    text(value.get("by", ""), f"{pointer}/by", errors)


def _settled_wall(value, pointer, errors, *, minimum=None):
    """A settlement's `wall`: [start_ns, end_ns], integers, end_ns >= start_ns."""
    if type(value) is not list or len(value) != 2:
        return errors.append(pointer)
    start, end = value
    if (
        type(start) is not int
        or type(end) is not int
        or end < start
        or (minimum is not None and start < minimum)
    ):
        errors.append(pointer)


# S7B 7B.4, first network table: `wall` by phase; a segment has none.
INTENT_WALL = tup(INT, nothing)  # [start_ns, null]: the request has not ended


def _body(value, pointer, errors):
    if type(value) is dict and "awere.digest" in value:
        struct({"awere.digest": DIGEST})(value, pointer, errors)
    elif value is not None:
        DIRECT_OBJECT(value, pointer, errors)


_octets = pattern(r"[\x00-\xff]*")
_headers = listof(tup(_octets, _octets))
_head = dict(
    status=pred(lambda v: type(v) is int and 100 <= v <= 999), headers=_headers
)
_request = struct(
    dict(
        digest=DIGEST,
        method=pattern(".+"),
        target=pattern(".+"),
        headers=_headers,
        body=_body,
    ),
    dict(match=DIGEST),
)
_response = struct(dict(_head, body=_body), dict(segments=listof(NAT)))


def _exchange(*, settled):
    """The members of an intent or settlement (S7B 7B.4)."""
    return dict(
        source_execution=nullable(text),
        authority=nullable(text),
        source_mode=enum("live", "recorded", "cached"),
        credential=nullable(text),
        visibility=text,
        request=nullable(_request),
        response=nullable(_response) if settled else nothing,
        outcome=OUTCOME if settled else nullable(text),
        code=nullable(text),
        resolved=boolean if settled else nothing,
        address=nullable(text),
        wall=_settled_wall if settled else INTENT_WALL,
        bytes=struct(dict(request=NAT, response=NAT)),
    )


DIRECT_OBJECT = struct(dict(digest=DIGEST, size=NAT, media_type=text))
recording_selector = struct(
    dict(run=pattern(r".+"), route=pattern(r".+"), list=DIRECT_OBJECT),
    opt=dict(created=nullable(NAT)),
)
LOCKED_RECORDING = struct(dict(recording=recording_selector))

_TASK = struct(dict(id=text, sent=NAT, taken=nullable(INT)))
_EXCHANGE_OPT = dict(interval=anything, task=_TASK, detail=text, duration=anything)
# The charge forms are those of a settlement (S7B 7B.4, settlement table); an intent's
# `charge` has the schema's form (any).
_INTENT_OPT = _EXCHANGE_OPT | dict(charge=anything)
_NET = dict(
    network=POS1,
    source=text,
    execution=nullable(text),
    t=nullable(INT),
    route=nullable(text),
)
_SEGMENT = dict(offset=NAT, size=NAT, digest=DIGEST)
_SEGMENT_OPT = dict(response=struct(_head))


# S7B 7B.4.
OUTCOME = enum("ok", "denied", "failed", "timeout", "not_delivered", "mediator_lost")


def _network():
    """Network event phases (S7B 7B.4)."""

    fields = _exchange(settled=True)
    fields.update(charge=_charge, recording_entry=nullable(NAT))
    return kinds(
        "phase",
        _NET,
        {"intent": _exchange(settled=False), "segment": _SEGMENT, "settled": fields},
        {
            "intent": _INTENT_OPT,
            "segment": _SEGMENT_OPT,
            "settled": _EXCHANGE_OPT
            | dict(order_interval=_settled_wall, condition_resolved=boolean),
        },
    )


_AFTER_END = listof(tup(text, POSITION, NAT))
_LISTS = mapof(listof(text))
_EXECUTIONS = dict(executions=listof(text))
_FAILURE_POSITION = struct(
    dict(failed_execution=nullable(text)), opt=dict(batch=NPOS, last_commit=NPOS)
)
_PHASES = ("call", "launch", "initialize", "restore", "capture", "catch_up")

_HOLD = dict(
    kind=text, reason=mapof(anything), resumable=boolean, log=anything
) | dict.fromkeys(("instance", "failure"), nullable(text))


def _selection_pair(value, pointer, errors):
    if ("cursor" in value) != ("position" in value):
        errors.append(pointer + "/cursor")


RECORDS = {
    ("run.attempt_started", 1): _attempt_started(),
    ("run.initialized", 1): fields(timers=mapof(listof(TIMER)), state_digest=DIGEST),
    ("run.called", 1): CALLED,
    ("run.committed", 1): _committed(),
    ("run.rejected", 1): struct(dict(**RESULT_FIELDS, violation=text, detail=text)),
    ("run.violation", 1): fields(
        instance=text, execution=nullable(text), kind=text, detail=text
    ),
    ("run.instance_initialized", 1): fields(
        instance=text,
        timers=listof(TIMER),
        group=text,
        name=text,
        config=anything,
        add_time=INT,
    ),
    ("run.framework_event", 1): struct(
        dict(
            kind=text,
            position=NPOS,
            elapsed=ELAPSED,
            removed=distinct,
            released=distinct,
            cut=nullable(CUT),
        ),
        post=_framework_event,
    ),
    ("run.stopped", 1): kinds(
        "kind",
        {"excluded": listof(text)},
        {"user_stop": {}, "failure": {"component": text, "outcome": text}},
    ),
    ("run.dropped", 1): fields(
        id=text,
        receiver=text,
        effective=POSITION,
        reason=enum(
            "receiver_ended", "receiver_removed", "sender_removed", "before_activation"
        ),
    ),
    ("run.dynamic_instance", 1): fields(
        requester=text,
        position=POSITION,
        emission=NAT,
        kind=enum("add", "remove"),
        group=nullable(text),
        instance=nullable(text),
        outcome=text,
        reason=nullable(text),
    ),
    ("run.pending_end", 1): PENDING_END,
    ("run.ended", 1): fields(
        ends=listof(PENDING_END, nonempty=True),
        held=_LISTS,
        unanswered=_LISTS,
        pending=_LISTS,
        violations=mapof(NAT),
        final_tau=mapof(POSITION),
        ran_past=listof(text),
        after_end=_AFTER_END,
    ),
    ("run.checkpoint_published", 1): struct(
        dict(
            name=text,
            kind=enum("scheduled", "on_demand", "failure_boundary"),
            checkpoint=CITED,
            content_digest=DIGEST,
            state_digest=DIGEST,
            cut=CHECKPOINT_CUT,
            excluded=listof(text),
        ),
        post=_cut_of_kind,
    ),
    ("run.failed", 1): struct(
        {
            "failure": pattern(r".+:failure-[1-9][0-9]*"),
            "instance": text,
            "finder": text,
            "phase": enum(*_PHASES),
            "class": text,
            **dict.fromkeys(("validity", "uncertain", "repeats"), boolean),
            "code": nullable(text),
            "message": text,
            "detail": anything,
            "diagnosis": anything,
            "inputs": listof(text),
            "position": _FAILURE_POSITION,
        },
        opt=dict(log=CITED),
        post=_failed,
    ),
    ("run.retried", 1): struct(
        dict(execution=text, failed=text, retry=POS1, failure=text, backoff=number),
        post=_retried,
    ),
    ("run.caught_up", 1): kinds(
        "phase",
        dict(instance=text, tag=enum("caught_up")),
        {
            "started": dict(snapshot=nullable(text), attempts=listof(text), calls=NAT),
            "finished": _EXECUTIONS,
            "failed": _EXECUTIONS,
            "diverged": _EXECUTIONS | dict(execution=nullable(text), differs=text),
        },
    ),
    ("run.evidence", 1): fields(
        instance=text,
        execution=nullable(text),
        sequence=POS1,
        tag=nullable(text),
        record=CITED,
        object_pointers=listof(pattern(r"(/([^~/]|~[01])*)*"), order=str),
    ),
    ("run.network", 1): _network(),
    ("run.held", 1): struct(_HOLD | dict(while_held=boolean)),
    ("run.resumed", 1): kinds(
        "from",
        {},
        {
            "pause": {},
            "hold": dict(hold=struct(_HOLD | dict(operator_reissues=listof(text)))),
        },
    ),
    ("run.attempt_ended", 1): struct(
        dict(
            state=text,
            condition=nullable(text),
            violations=mapof(NAT),
            retried=NAT,
            not_deterministic=listof(text),
            checkpoint=nullable(text),
            tags=listof(text),
        )
    ),
    ("run.recording_selected", 1): struct(
        dict(network=POS1, route=text, execution=nullable(text), entry=NAT),
        opt=dict(cursor=text, position=NAT),
        post=_selection_pair,
    ),
}
# Other version-1 control types in the journal payload registry (formats.md).
# The verifier accepts these payloads as objects.
REGISTRY = {
    f"run.{t}" for t in "hold_expired paused host_started outputs_captured".split()
}


def record(record_type: str, version: int, payload: Value) -> Errors:
    """The fault pointers of a journal record, as in records-1.json."""
    form = RECORDS.get((record_type, 1))
    if form is None and record_type not in REGISTRY:
        return ["/record_type"]
    if type(version) is not int or version != 1:
        return ["/record_version"]
    if form is not None:
        return check(form, payload, "/payload")
    return [] if type(payload) is dict else ["/payload"]


# 7B.8: the scheduling spec.
ORDER = kinds(
    "kind", {"seed": NAT}, {"seeded_shuffle": {}, "priority": {"senders": distinct}}
)
CONNECTION = tup(text, text, text, text)


def _declaration(value, pointer, errors):
    """`concurrency_limit` only for a measured Declaration (S7B 7B.8)."""
    if "concurrency_limit" in value and value["duration"] != "measured":
        errors.append(f"{pointer}/concurrency_limit")


DECLARATION = struct(
    dict(
        name=text,
        lookahead=NAT,
        duration=enum("declared", "measured"),
        sampled=nullable(POS1),
        run_ending=boolean,
        routes=boolean,
        ports=mapof(enum(*PORT_KINDS)),
        max_messages=nullable(POS1),
        same_instant_order=nullable(ORDER),
    ),
    opt=dict(concurrency_limit=POS1, recording_routes=listof(text, order=str)),
    post=_declaration,
)
GROUP = fields(
    id=text,
    instance=DECLARATION,
    connections=listof(CONNECTION),
    max_instances=POS1,
    managers=tup(text),
)
INJECTION = struct(dict(position=POSITION, instance=text, port=text, value=anything))
SCHEDULE_SPEC = document(
    "awere.schedule-spec",
    struct(
        HEADER
        | dict(
            instances=listof(DECLARATION, order=lambda d: d["name"]),
            connections=listof(CONNECTION),
            dynamic_instances=listof(GROUP, order=lambda g: g["id"]),
            same_instant_order=ORDER,
            end_time=nullable(NAT),
            checkpoints=listof(NAT, order=int, strict=False),
            injections=listof(INJECTION),
            max_messages=nullable(POS1),
            max_microsteps_per_instant=nullable(POS1),
            start_time=INT,
        )
    ),
)


# 7B.5: the framework state, version 1.
def _list_position(value, pointer, errors):
    if type(value) is list and len(value) >= 2:
        return listof(NAT, order=int)(value, pointer, errors)
    return NAT(value, pointer, errors)


def _state(check_message):
    """Use one shape for checkpoint and replay states with different value rules."""
    input_form = struct(
        dict(
            id=text,
            receiver=text,
            port=text,
            sender=text,
            emission=tup(INT, INT),
            origin=POSITION,
            stamp=INT,
            effective=POSITION,
            reply_to=nullable(text),
            request_id=nullable(text),
        ),
        opt=dict(value=anything, value_digest=DIGEST, object_pointers=POINTERS),
        post=check_message,
    )
    inputs = listof(input_form, order=lambda i: (i["effective"], i["id"]))
    timers = listof(
        struct(dict(id=text, at=INT, position=POSITION, floor=INT)),
        order=lambda t: t["id"],
    )
    component = struct(
        dict(
            status=STATUS,
            tau=POSITION,
            timers=timers,
            pending=inputs,
            held=inputs,
            wake_on=WAKE_ON,
            delivered_requests=mapof(tup(text, text)),
            outstanding=mapof(POSITION),
            group=nullable(text),
            added_at=NPOS,
            removal_at=NPOS,
            violations=NAT,
            eager_from=nullable(tup(POSITION, NAT)),
        ),
        opt=dict(parked=listof(input_form, nonempty=True)),
    )
    feed_output = struct(
        dict(
            sender=text,
            port=text,
            position=POSITION,
            emission=NAT,
            request_id=nullable(text),
        ),
        opt=dict(
            value=anything, value_digest=DIGEST, object_pointers=POINTERS, receiver=text
        ),
        post=check_message,
    )
    return document(
        "awere.framework-state",
        struct(
            HEADER
            | dict(
                components=mapof(component),
                dynamic_instances=listof(text),
                dynamic_instance_counts=mapof(NAT),
                checkpoints=listof(NAT, order=int),
                injections=listof(NAT),
                changes=NAT,
                pending_ends=listof(PENDING_END),
                limit_counts=mapof(integer(-1)),
                unsettled=listof(tup(POSITION, text, NAT), order=lambda u: u),
                last_event=NPOS,
                latest_end=NPOS,
                feed=listof(
                    feed_output,
                    order=lambda item_form: (item_form["sender"], item_form["port"]),
                    strict=False,
                ),
            ),
            opt=dict(recording_positions=mapof(_list_position)),
        ),
    )


def _exact(value, pointer, errors):
    if "value_digest" in value or "value" not in value:
        errors.append(pointer + "/value")


FRAMEWORK_STATE = _state(_exact)
FOLDED_STATE = _state(_message)


# S10 10.8.1: a recorded change; unknown kinds and members are refused.
_TIME = pattern(r"(0|[1-9][0-9]*)(/[1-9][0-9]*)?")
_SETTINGS = dict(
    failure_preset=text, recording=text, durability=text, hold_timeout=number
)
CHANGE = kinds(
    "kind",
    {},
    {
        "rebind": {"instance": text, "component": anything},
        "set_config": {"instance": text, "config": anything},
        "inject": {"instance": text, "port": text, "value": anything},
        "replace_pending": {"input": text},
        "settings": {},
    },
    {"inject": {"at": _TIME}, "replace_pending": {"at": _TIME, "value": anything}}
    | {"settings": _SETTINGS | {"watchdog": mapof(anything), "retry": mapof(text)}},
)


# 7B.7: the origin.
def _origin():
    """`awere.origin` 1 (S7B 7B.7)."""

    def post(value, pointer, errors):
        if value["source_checkpoint_object"]["digest"] != value["source_checkpoint"]:
            errors.append(f"{pointer}/source_checkpoint_object/digest")

    start = struct(dict(content_digest=DIGEST, name=text))
    return struct(
        HEADER
        | dict(
            source_checkpoint=DIGEST,
            source_run_id=text,
            source_lock_digest=DIGEST,
            cut=CHECKPOINT_CUT,
        )
        | dict(
            change_set=listof(CHANGE),
            source_export_root=nullable(DIGEST),
            start_checkpoint=start,
        )
        | dict(source_checkpoint_object=CITED),
        post=post,
    )


ORIGIN = document("awere.origin", _origin())


# 7B.9: the members verification reads; other members are descriptive and accepted.
def _notice(value, pointer, errors):
    """A `bundle_modified` notice of the run record (S7B 7B.9)."""
    if type(value) is not dict:
        return errors.append(pointer)
    if value.get("code") == "bundle_modified":
        fields(code=text, attempt=text, package_digest=DIGEST, paths=listof(text))(
            value, pointer, errors
        )


RUN_RECORD = struct(
    dict(
        lock=CITED,
        origin=nullable(ORIGIN),
        tags=distinct,
        notices=listof(_notice),
        protect_data=boolean,
    ),
    open_=True,
)
_FIDELITY = mapof(mapof(enum("delivered_as_recorded", "approximate")))
_RECORDING = struct(dict(messages=enum("full", "digest"), fidelity=_FIDELITY))
ATTEMPT_RECORD = struct(
    dict(
        run_id=text,
        number=POS1,
        journal_stream_id=text,
        lock=CITED,
        start=START,
        change_set=listof(CHANGE),
        spec=SCHEDULE_SPEC,
        state=enum(*ATTEMPT_STATES),
        recording=_RECORDING,
    ),
    open_=True,
)
_SNAPSHOT = fields(
    capture=enum("author", "none"),
    snapshot=nullable(CITED),
    entries=anything,
    directories=anything,
    network=anything,
)
_CHECKPOINT_KINDS = ("scheduled", "on_demand", "failure_boundary", "derived_start")
CHECKPOINT = document(
    "awere.checkpoint",
    struct(
        HEADER
        | dict(
            run_id=text,
            attempt_id=text,
            name=text,
            kind=enum(*_CHECKPOINT_KINDS),
            lock_digest=DIGEST,
        )
        | dict(
            cut=CHECKPOINT_CUT,
            framework_state=CITED,
            state_digest=DIGEST,
            components=mapof(_SNAPSHOT),
        )
        | dict(excluded=listof(CALLED)),
        post=_cut_of_kind,
        open_=True,
    ),
)
