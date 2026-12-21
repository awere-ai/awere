"""S7 7.11.6 and S4 4.11.3: ``change`` and the checks ``derive.identity``,
``derive.state``, ``derive.admissible``; S7 7.3.5 item 5 and S4 4.19 item 5:
``lineage.provenance``."""

import math
from fractions import Fraction

from . import canonical, records
from .container import Export
from .fold import Fold, state_digest
from .interfaces import Document, Fail, Segment, SourceVerifier, Unchecked

CHECKS = ("derive.identity", "derive.state", "derive.admissible", "lineage.provenance")


class ChangeRefused(Exception):
    """A change that ``change`` refuses; ``code`` names it (S10 10.8.1, S4 4.11.3 item
    3).
    """

    def __init__(self, code, detail=""):
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code


def _used(state, t):
    """The microsteps used at time t (S4 4.11.3 item 1): every τ, timer, pending and
    held input (effective and origin), unsettled output and pending end; not the feed,
    parked inputs, `last_event` or `latest_end`."""
    positions = [output[0] for output in state["unsettled"]] + [
        error["position"] for error in state["pending_ends"]
    ]
    for component in state["components"].values():
        positions.append(component["tau"])
        for timer in component["timers"]:
            positions.append(timer["position"])
        for item in component["pending"] + component["held"]:
            positions += [item["effective"], item["origin"]]
    used = []
    for position in positions:
        if position is not None and position[0] == t:
            used.append(position[1])
    return used


def change(
    state: Document, changes: list[Document], spec: Document, timebase: int
) -> Document:
    """The state with the change set's `inject` and `replace_pending` entries applied in
    order, then settled. The refusals apply in the order of S10 10.8.1."""
    fold = Fold(spec, True, state)
    changed, end = fold.state, spec["end_time"]
    for index, entry in enumerate(changes):
        if entry["kind"] == "inject":
            component = changed["components"].get(entry["instance"])
            if component is None:
                raise ChangeRefused("instance_unknown", entry["instance"])
            if component["status"] in ("ended", "removed"):
                raise ChangeRefused("instance_not_live", entry["instance"])
            target, input_, where = entry["instance"], None, "pending"
        elif entry["kind"] == "replace_pending":
            found = []  # (instance, "pending" or "held") holding the input
            for name, candidate in changed["components"].items():
                for list_name in ("pending", "held"):
                    ids = [item["id"] for item in candidate[list_name]]
                    if entry["input"] in ids:
                        found.append((name, list_name))
            if not found:
                raise ChangeRefused("input_unknown", entry["input"])
            target, where = found[0]
            component = changed["components"][target]
            input_ = next(i for i in component[where] if i["id"] == entry["input"])
        else:
            continue  # rebind, set_config and settings change the lock, not the state
        if input_ is not None and "at" not in entry:
            origin, effective = input_["origin"], input_["effective"]
        else:  # the replaced input's old position counts (S4 4.11.3 item 1)
            t = (
                math.ceil(Fraction(entry["at"]) * timebase)
                if "at" in entry
                else component["tau"][0]
            )
            used = _used(changed, t)
            origin = [t, max(used) + 1 if used else 0]
            effective = fold.effective(target, origin)
        if end is not None and effective[0] >= end:
            raise ChangeRefused("change_after_end", f"change {index} at {effective}")
        if effective < component["tau"]:
            raise ChangeRefused(
                "change_before_tau",
                f"change {index} at {effective}, τ of {target} is {component['tau']}",
            )
        if input_ is None:
            count = changed["changes"]
            input_ = fold.make_input(
                "awere",
                [2, count],
                origin,
                target,
                entry["port"],
                {"name": f"change-{count}", "value": entry["value"]},
            )
            if not fold.satisfies(component["wake_on"], input_):
                where = "held"
            changed["changes"] += 1
        else:
            input_["origin"], input_["effective"] = list(origin), list(effective)
            if input_ in component[where]:
                component[where].remove(input_)
        if "value" in entry:
            input_.pop("object_pointers", None)
            input_.pop("value_digest", None)
            input_["value"] = entry["value"]
        component[where].append(input_)
        fold.sort_inputs(component)
        # A value-only replacement moves nothing (S7B 7B.5 `last_event`).
        if entry["kind"] == "inject" or "at" in entry:
            changed["last_event"] = (
                max(changed["last_event"], origin)
                if changed["last_event"]
                else list(origin)
            )
    fold.settle({})
    return fold.state


def verify(
    exp: Export, fail: Fail, sources: list[str], verify_source: SourceVerifier
) -> tuple[Unchecked, list[Segment] | None]:
    """Check derivation and its source lineage (S7 7.11.6, S7B 7B.7).

    Returns the unchecked checks with reasons and the source lineage, if available."""
    origin = exp.content["run"]["origin"]
    if origin is None:
        return {}, None
    if records.check(records.ORIGIN, origin):
        fail("derive.identity", "the origin does not decode (records)")
        return {}, None
    source = exp.docs.get(origin["source_checkpoint"])
    if records.check(records.CHECKPOINT, source):
        fail("derive.identity", "the source checkpoint does not decode (records)")
        return {}, None
    want = dict(
        run_id=origin["source_run_id"],
        lock_digest=origin["source_lock_digest"],
        cut=origin["cut"],
    )
    for member, value in want.items():
        if not canonical.same(source.get(member), value):
            fail(
                "derive.identity",
                f"the source checkpoint's {member} is not the origin's",
            )
    start = exp.docs.get(origin["start_checkpoint"]["content_digest"])
    attempt = exp.attempts.get(1, {}).get("payload")
    if records.check(records.ATTEMPT_RECORD, attempt) or records.check(
        records.CHECKPOINT, start
    ):
        why = (
            "the run has no attempt record yet"
            if not exp.attempts
            else "the first attempt or starting checkpoint does not decode (records)"
        )
        return {member: why for member in CHECKS}, None
    for member in ("cut", "components", "packages", "excluded"):
        if not canonical.same(start.get(member), source.get(member)):
            fail(
                "derive.identity",
                f"the start checkpoint's {member} differs from the source checkpoint's",
            )
    if start.get("kind") != "derived_start":
        fail("derive.identity", f"the start checkpoint has kind {start.get('kind')}")
    unchecked = {}
    states = [exp.docs.get(d["framework_state"]["digest"]) for d in (source, start)]
    lock = exp.lock(attempt["lock"]["digest"])
    undated = [
        x
        for x in origin["change_set"]
        if type(x) is dict and x.get("kind") == "inject" and "at" not in x
    ]
    if (
        any(type(x) is not dict or x.get("version") != 1 for x in states)
        or type(lock) is not dict
    ):
        unchecked["derive.state"] = "the source state is not an awere.framework-state 1"
    # a change set written before times were recorded: placing it needs path terms
    # (S4 4.11.3 item 4)
    elif undated:
        unchecked["derive.state"] = unchecked["derive.admissible"] = (
            "an inject without a recorded time"
        )
    else:
        try:
            full = lock["recording"]["messages"] == "full"
            got = change(
                states[0], origin["change_set"], attempt["spec"], lock["timebase"]
            )
            if state_digest(got, full) != start.get("state_digest"):
                fail(
                    "derive.state",
                    "the start state is not change(source state, change set)",
                )
        except ChangeRefused as error:
            fail(
                "derive.admissible"
                if error.code in ("change_before_tau", "change_after_end")
                else "derive.state",
                str(error),
            )
        except (
            KeyError,
            TypeError,
            ValueError,
            AttributeError,
            ZeroDivisionError,
        ) as error:
            fail("derive.state", f"the change set does not apply: {error!r:.100}")
    return unchecked, _provenance(exp, origin, sources, verify_source, fail, unchecked)


def _provenance(exp, origin, sources, verify_source, fail, unchecked):
    """``lineage.provenance``: the source export, verified; its trajectory up to the
    source checkpoint.
    """
    if not sources:
        unchecked["lineage.provenance"] = None  # not applicable
        return None
    # a candidate holds the run and publishes the source checkpoint (S7 7.3.5 item
    # 5)
    problems = []
    for path in sources:
        report, segments = verify_source(path)
        if isinstance(report, str):
            problems.append(report)
            continue
        cut = segments(origin["source_checkpoint"]) if segments else None
        if report["input"]["run_id"] != origin["source_run_id"] or cut is None:
            continue
        root = origin["source_export_root"]
        if root is not None and report["input"]["content_root"] != root:
            fail(
                "lineage.provenance",
                f"source {path}: content root is not the origin's source_export_root",
            )
        if report["verdict"] == "invalid":
            fail("lineage.provenance", f"source {path} does not verify")
        elif report["verdict"] != "valid":
            unchecked["lineage.provenance"] = f"source {path} is {report['verdict']}"
        return cut
    unchecked["lineage.provenance"] = (
        f"no --source holds run {origin['source_run_id']} and its checkpoint"
    )
    if problems:
        unchecked["lineage.provenance"] += ". " + ". ".join(problems)
    return None
