"""The part of a trajectory that must not depend on bounds, policy or handles.

S4 4.14: results do not depend on the bounds a component receives, on when it is
called, on the eager-advance policy or on the non-causal handles. The signature is the
trajectory's outputs, the inputs handed over (by position, not by call), the ends and
drops, the dynamic-instance records and the end of the run. Timers are the component's
own business and a host's completion timers may depend on the bounds, so they are left
out; so are the cuts of the checkpoints.
"""

from __future__ import annotations

from typing import Any

from awere.base.canonical import canonical_bytes
from awere.schedule.records import Trajectory

OWNER = {
    "outputs": "sender",
    "batches": "component",
    "drops": "receiver",
    "ends": "component",
    "dynamic_instances": "requester",
}

type Difference = tuple[str, str, Any, Any]


def signature(trajectory: Trajectory) -> dict[str, Any]:
    document: dict[str, Any] = trajectory.to_json()
    batches = []
    for batch in document["batches"]:
        if batch["inputs"]:
            batches.append(
                {
                    "component": batch["component"],
                    "position": batch["position"],
                    "inputs": batch["inputs"],
                }
            )
    return {
        "outputs": document["outputs"],
        "batches": batches,
        "drops": document["drops"],
        "ends": document["ends"],
        "dynamic_instances": document["dynamic_instances"],
        "end": document["end"],
    }


def first_difference(left: dict[str, Any], right: dict[str, Any]) -> Difference | None:
    """Where two signatures first differ: (section, instance, left item, right item).

    The instance is the one that produced the item (the sender of an output, the
    receiver of a batch), so that a difference can be put at the door of the
    component that made it. Items are compared in position order.
    """
    found: list[tuple[Any, str, str, Any, Any]] = []
    for section, key in OWNER.items():
        a, b = left[section], right[section]
        for index in range(max(len(a), len(b))):
            one = a[index] if index < len(a) else None
            two = b[index] if index < len(b) else None
            if canonical_bytes(one) != canonical_bytes(two):
                item: Any = one if one is not None else two
                position = min(
                    _order(entry) for entry in (one, two) if entry is not None
                )
                found.append((position, section, str(item.get(key)), one, two))
                break
    if canonical_bytes(left["end"]) != canonical_bytes(right["end"]):
        found.append(([float("inf")], "end", "", left["end"], right["end"]))
    if not found:
        return None
    found.sort(key=lambda entry: entry[0])
    _, section, who, one, two = found[0]
    return section, who, one, two


def instance_signatures(document: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Group the trajectory entries by the instance each one describes."""
    found: dict[str, dict[str, Any]] = {}
    for section, key in OWNER.items():
        for item in document[section]:
            name = item[key]
            if name not in found:
                found[name] = empty_signature()
            found[name][section].append(item)
    return found


def empty_signature() -> dict[str, Any]:
    return {**{section: [] for section in OWNER}, "end": None}


def deliveries(document: dict[str, Any]) -> dict[str, Any]:
    """Index the source of each input by its delivery id."""
    return {
        identifier: output
        for output in document["outputs"]
        for identifier in output["deliveries"]
    }


def changed_upstream(
    difference: Difference, left: dict[str, Any], right: dict[str, Any]
) -> bool:
    """Whether a differing batch or drop has a changed source output."""
    section, name, one, two = difference
    if section == "batches":
        ids = {
            item["id"]
            for batch in (one, two)
            if batch is not None
            for item in batch["inputs"]
            if item["sender"] != name
        }
    elif section == "drops":
        ids = {item["id"] for item in (one, two) if item is not None}
    else:
        return False
    for identifier in ids:
        before, after = left.get(identifier), right.get(identifier)
        output = before if before is not None else after
        if output is None or output["sender"] == name:
            continue
        if (
            before is None
            or after is None
            or canonical_bytes({k: v for k, v in before.items() if k != "deliveries"})
            != canonical_bytes({k: v for k, v in after.items() if k != "deliveries"})
        ):
            return True
    return False


def _order(item: Any) -> list[Any]:
    if item is None:
        return [0, 0]
    position = item.get("position") or item.get("effective") or [0, 0]
    return [position[0], position[1]]


def describe(difference: Difference) -> str:
    section, who, one, two = difference
    return (
        f"the first difference is in {section}"
        + (f" of {who}" if who else "")
        + f": {_brief(section, one)} against {_brief(section, two)}"
    )


KEEP = {
    "outputs": ("position", "port", "value"),
    "batches": ("position", "inputs"),
    "drops": ("effective", "reason"),
    "ends": ("position", "outcome"),
    "dynamic_instances": ("position", "kind", "outcome"),
}


def _brief(section: str, item: Any, limit: int = 150) -> str:
    if item is None:
        return "nothing"
    if isinstance(item, dict) and section in KEEP:
        item = {k: item[k] for k in KEEP[section] if k in item}
        if section == "batches":
            item["inputs"] = [i.get("value") for i in item["inputs"]]
    text = str(item)
    return text if len(text) <= limit else text[: limit - 3] + "..."
