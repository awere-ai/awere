"""S4 4.19: the trajectory document of a run and its digest, from the traces of its
folded attempts."""

from . import canonical
from .interfaces import Document, Segment

KINDS = ("outputs", "inputs", "drops", "component_ends", "dynamic_instances")


def _joined(segments):
    """The trace entries of the attempts joined (S4 4.19 item 4), each attempt up to
    its cut; a failure-boundary cut leaves out its excluded calls (item 3)."""
    parts = {kind: [] for kind in KINDS}
    for trace, cut in segments:
        for kind in KINDS:
            entries = trace[kind] if cut is None else trace[kind][: cut[kind]]
            if kind != "inputs":
                parts[kind] += entries
                continue
            excluded = cut.get("excluded", ()) if cut is not None else ()
            for execution, handed in entries:
                if execution.split("/retry-")[0] not in excluded:
                    parts[kind] += handed
    return parts


def _drain_position(run_end):
    """The end position p of a draining end (S4 4.12.3); None for quiescence,
    all_ended or a run without an end position."""
    if run_end is None or not run_end["ends"]:
        return None
    first = run_end["ends"][0]
    if first["condition"] in ("quiescence", "all_ended"):
        return None
    return first["position"]


def document(segments: list[Segment], run_end: Document | None) -> Document:
    """The trajectory document of S4 4.19. ``segments``: (trace, cut) per attempt,
    where cut is the trace lengths at the start cut of the next attempt, or None for
    the latest attempt."""
    parts = _joined(segments)
    end = _drain_position(run_end)

    def upto(entries, key, strict=False):
        """The entries at or before p, or before p (S4 4.19 item 2)."""
        if end is None:
            return list(entries)
        if strict:
            return [entry for entry in entries if entry[key] < end]
        return [entry for entry in entries if entry[key] <= end]

    def by(*keys):
        """The sort key of S4 4.19 item 2 for one kind of entry."""
        return lambda entry: tuple(entry[key] for key in keys)

    outputs = upto(parts["outputs"], "position")
    inputs = upto(parts["inputs"], "effective", strict=True)
    drops = upto(parts["drops"], "effective")
    if end is not None and run_end is not None:
        run_end = {"ends": run_end["ends"]}
        late_ends = {
            x["component"] for x in parts["component_ends"] if x["position"] > end
        }
        late_removals = {
            x["instance"]
            for x in parts["dynamic_instances"]
            if x["outcome"] == "removed" and x["position"] > end
        }
        drops = [
            d
            for d in drops
            if not (
                (d["reason"] == "receiver_ended" and d["receiver"] in late_ends)
                or (
                    d["reason"] == "receiver_removed" and d["receiver"] in late_removals
                )
            )
        ]
    component_ends = upto(parts["component_ends"], "position")
    dynamic_instances = upto(parts["dynamic_instances"], "position")
    return {
        "format": "awere.trajectory",
        "version": 1,
        "outputs": sorted(outputs, key=by("position", "sender", "emission")),
        "inputs": sorted(inputs, key=by("effective", "receiver")),
        "drops": sorted(drops, key=by("effective", "id")),
        "component_ends": sorted(component_ends, key=by("position", "component")),
        "dynamic_instances": sorted(
            dynamic_instances, key=by("position", "requester", "emission")
        ),
        "run_end": run_end,
    }


def digest(doc: Document) -> str:
    """The trajectory digest (S4 4.19 item 6)."""
    return canonical.digest(doc)
