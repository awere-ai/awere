"""Recompute the S7A 7A.2 run export summaries from checked records and role fields."""

from . import canonical
from .run_objects import selected
from .wire import as_dict

TERMINAL = {"stopped", "failed", "succeeded"}


def stream_summary(exp, stream, attempt):
    """Message coverage and checkpoints at the exported cut of one attempt."""
    journal = exp.journals.get(stream, ())
    cut = saved = messages = gaps = 0

    def checkpoint(row):
        doc = exp.docs.get(as_dict(row.get("checkpoint")).get("digest"))
        if doc is not None and type(row.get("name")) is str:
            return row["name"], all(
                c.get("capture") == "author" for c in doc["components"].values()
            )
        return None

    start = as_dict(attempt.get("start"))
    current = checkpoint(start) if start.get("kind") == "derived" else None
    restorable = current is not None and current[1]

    for line in journal:
        if line is None:
            continue
        cut = line["sequence"]
        current = None
        payload, kind = line["payload"], line["record_type"]
        if type(payload) is not dict:
            continue
        if kind == "run.committed":
            for outputs in selected(payload, ("result", "outputs")):
                if type(outputs) is not list:
                    continue
                saved += 1
                omitted = sum(type(o) is dict and "value_digest" in o for o in outputs)
                gaps += omitted
                messages += len(outputs) - omitted
        elif kind == "run.checkpoint_published":
            current = checkpoint(payload)
            restorable |= current is not None and current[1]
    ref = attempt.get("lock")
    lock = exp.lock(ref["digest"]) if type(ref) is dict and "digest" in ref else None
    if gaps:
        coverage = "partial" if messages else "none"
    else:
        coverage = "full" if lock else "unknown"
    identity = dict(run_id=exp.run_id, stream_id=stream)
    payload = identity | dict(
        message_level=lock["recording"]["messages"] if lock else None,
        approximate_streams=[],
        saved_causal_records=saved,
        saved_messages=messages,
        message_gaps=gaps,
        coverage=coverage,
    )
    coverage = identity | dict(
        journal_cut=cut,
        checkpoint_ids=[] if current is None else [current[0]],
        checkpoint_at_current_cut=current is not None,
        reproducible_at_current_cut=current is not None and current[1],
    )
    return payload, coverage, restorable


def derive(exp):
    """Derive the completeness, counts and warnings of an export."""
    attempts = {
        f"journal:{line['identity']}": line["payload"]
        for line in exp.attempts.values()
        if type(line["payload"]) is dict
    }
    payloads, cuts = [], []
    restorable = False
    for stream in sorted(attempts or exp.journals):
        payload, cut, author = stream_summary(exp, stream, attempts.get(stream, {}))
        payloads.append(payload)
        cuts.append(cut)
        restorable |= author

    coverage_kinds = {row["coverage"] for row in payloads}
    if coverage_kinds == {"full"}:
        coverage = "full"
    elif coverage_kinds and coverage_kinds <= {"full", "unknown"}:
        coverage = "unknown"
    else:
        coverage = (
            "partial" if any(row["saved_messages"] for row in payloads) else "none"
        )

    terminal = bool(attempts) and all(
        row.get("state") in TERMINAL for row in attempts.values()
    )
    at_cut = bool(cuts) and all(row["checkpoint_at_current_cut"] for row in cuts)
    reproducible = bool(cuts) and all(
        row["reproducible_at_current_cut"] for row in cuts
    )
    external = exp.closure.external
    absent = sorted(
        label
        for label, present in (
            ("terminal-outcome", terminal),
            ("checkpoint-at-current-cut", at_cut),
            ("restorable-checkpoint", restorable),
            ("embedded-external-objects", not external),
            ("complete-causal-payloads", coverage == "full"),
        )
        if not present
    )
    classification = "checkpoint_boundary" if at_cut else "partial_capture"
    if terminal:
        classification = "terminal_evidence"
    completeness = dict(
        classification=classification,
        causal_payloads_complete_through_exported_cut=coverage == "full",
        payload_coverage=coverage,
        payload_coverage_streams=payloads,
        terminal_outcome_present=terminal,
        checkpoint_at_current_cut=at_cut,
        reproducible_at_current_cut=reproducible,
        current_cut_coverage=cuts,
        missing_or_nonreproducible_streams=[
            dict(run_id=exp.run_id, stream_id=row["stream_id"])
            for row in cuts
            if not row["reproducible_at_current_cut"]
        ],
        absent_or_external=absent,
    )
    counts = dict(
        metadata=int(exp.run_line is not None) + len(exp.attempts),
        journal_streams=len(exp.journals),
        journal_records=sum(row["journal_cut"] for row in cuts),
        embedded_objects=exp.objects.owned_count(),
        external_objects=len(external),
    )
    warnings = [
        dict(kind="external_object_reference", object=obj, availability="not_embedded")
        for obj in external.values()
    ]
    warnings.sort(key=canonical.encode)
    return dict(completeness=completeness, counts=counts, warnings=warnings)


def verify(exp):
    """Require equality with the independently derived summaries."""
    for field, expected in derive(exp).items():
        if not canonical.same(exp.content[field], expected):
            exp.fail("records", f"run export {field} differs from the records")
