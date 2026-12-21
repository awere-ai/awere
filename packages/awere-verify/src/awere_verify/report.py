"""The run of the checks and the report `awere.verification-report` 1."""

from importlib.resources import files

from . import __version__, canonical, derive, hypotheses, replay, run_summary
from .container import Export, MissingExport, Unreadable
from .interfaces import Document, LastCalls, Prefix, Segment, SourceLookup, SourceReport
from .replay import Folds
from .terminal import visible_controls
from .wire import UNKNOWN_BUILTIN, EngineeringRefusal

type SourceResult = tuple[SourceReport, Prefix | None, Folds | None]

CHECKS = {
    "container": "S7A 7A.1, 7A.2; S7 7.4.4",
    "chain": "S7B 7B.2; S7 7.5.1, 7.4.4",
    "objects": "S7A 7A.2; S7 7.4.4",
    "records": "S7B 7B.1, 7B.3-7B.5, 7B.7-7B.9",
    "start": "S7 7.3.3, 7.4.7; S7B 7B.3, 7B.5",
    "fold": "S7 7.8.1, 7.8.4; S7B 7B.3-7B.5",
    "consequences": "S7B 7B.4",
    "checkpoint_state": "S7B 7B.4, 7B.5 rule 3",
    "causality.placement": "S4 4.6.4, 4.5.3 item 4",
    "causality.busy": "S4 4.5.6 item 6, 4.8 item 5; S7 7.8.4 item 6",
    "causality.batch": "S4 4.5.3 item 1, 4.7.2",
    "causality.bound": "S4 4.5.3 item 2, 4.5.2 item 3",
    "causality.framework_event": "S4 4.7.1, 4.6.1",
    "causality.removal": "S7 7.8.4 item 5",
    "causality.release": "S4 4.6.3 item 3",
    "charge": "S4 4.5.6, 4.5.7, 4.8 item 3; S7 7.8.4 item 1",
    "charge.settlement": "S7B 7B.4; S4 4.5.6 items 2 and 4",
    "fence": "S7 7.8.4 item 2, 7.7.1 item 3",
    "intent": "S7 7.7.1 item 1",
    "published_bound": "S7 7.8.4 item 3; S4 4.8 item 4",
    "retry_order": "S7 7.8.4 item 4, 7.13.2",
    "derive.identity": "S7 7.11.6 item 4; S7B 7B.7",
    "derive.state": "S4 4.11.3 item 1; S7 7.11.6 item 4",
    "derive.admissible": "S4 4.11.3 item 2.1",
    "lineage.provenance": "S7 7.3.5 item 5, 7.4.6",
    "spec_lock": "S7B 7B.8.1; S6B B.2",
}
FOLD_CHECKS = (
    "charge charge.settlement fence intent published_bound retry_order".split()
)
EXIT = {"valid": 0, "invalid": 1, "incomplete": 3}
NOT_DERIVED, NO_SOURCE = "not a derived run", "no --source given"
BRANCH = {None: "checked", NO_SOURCE: "not checked; pass its export with --source"}


class Results:
    """Failures per check: the first per key (a stream) only, at most 20 in all."""

    def __init__(self):
        self.failures, self.keys = {}, set()

    def fail(self, check, detail, key=None):
        """Record a failure of a check."""
        if key is not None and (check, key) in self.keys:
            return None
        failures = self.failures.setdefault(check, [])
        if len(failures) < 20:
            self.keys.add((check, key))
            failures.append(detail)
        return None


def source_digest():
    """The digest of the verifier's own modules: the canonical list of [path, digest],
    sorted by path.
    """
    files_by_name = sorted(files(__package__).iterdir(), key=lambda item: item.name)
    source = [f for f in files_by_name if f.name.endswith((".py", ".json"))]
    return canonical.digest(
        [[f.name, canonical.digest_bytes(f.read_bytes())] for f in source]
    )


def verify(
    path: str,
    expect_root: str | None = None,
    sources: list[str] | tuple[str, ...] = (),
    key: bytes | None = None,
    states: dict[str, bytes] | None = None,
) -> Document:
    """Verify a run export; returns the report document. Raises container.Unreadable.
    ``states``, a dict, receives the canonical bytes of the folded state at each
    published checkpoint, by content digest."""
    return _verify(path, expect_root, list(sources), key, states)[0]


def _source(path: str, others: list[str], key: bytes | None = None) -> SourceResult:
    """A --source export, verified with the other sources, which give its own lineage
    (S4 4.19 item 5). Returns (report, prefix, folds)."""
    try:
        report, folds, origin, before = _verify(path, None, others, key)
    except MissingExport:
        return f"source {path} is missing", None, None
    except Unreadable as error:
        return f"source {path} is unreadable: {error}", None, None
    if not folds:
        return report, None, None

    def prefix(digest: str) -> list[Segment] | None:
        """S's lineage up to checkpoint ``digest``: its own sources' prefixes, then its
        trajectory to that cut.
        """
        if origin is None:
            return replay.segments(folds, digest)
        if before is None:
            return None  # a level of the chain is missing: no lineage
        own = (
            []
            if digest == origin["start_checkpoint"]["content_digest"]
            else replay.segments(folds, digest)
        )
        return None if own is None else before + own

    return report, prefix, folds


def source_last_call(
    origin: Document | None, sources: list[str], source: SourceLookup
) -> LastCalls | None:
    """S7 7.8.4 item 6: the last calls at the source checkpoint, from the
    --source that holds the source run and publishes it; None when none does."""
    if type(origin) is not dict:
        return None
    checkpoint = origin.get("source_checkpoint")
    for path in sources:
        report, _, folds = source(path)
        if isinstance(report, str) or folds is None:
            continue
        if report["input"]["run_id"] != origin.get("source_run_id"):
            continue
        if (found := replay.last_calls_at(folds, checkpoint)) is not None:
            return found
    return None


def _status(failures, why):
    """A check's status: `fail`, `not_checked` with why, or `pass`."""
    if failures:
        more = f"; and {len(failures) - 5} more" if len(failures) > 5 else ""
        return "fail", "; ".join(failures[:5]) + more
    return ("not_checked", why) if why else ("pass", None)


def _verify(
    path: str,
    expect_root: str | None,
    sources: list[str],
    key: bytes | None = None,
    states: dict[str, bytes] | None = None,
) -> tuple[Document, Folds | None, Document | None, list[Segment] | None]:
    """The checks of one export, with the folds for lineage."""
    results = Results()
    with Export(path, results.fail, key) as exp:
        return verify_open(exp, results, expect_root, sources, key, states)


def report_fields(clauses, status):
    """Common report identity and check results in specification order."""
    return {
        "format": "awere.verification-report",
        "version": 1,
        "verifier": {
            "name": "awere-verify",
            "version": __version__,
            "source_digest": source_digest(),
        },
        "checks": [
            dict(id=name, status=status[name][0], clause=clause, detail=status[name][1])
            for name, clause in clauses.items()
        ],
    }


def verify_open(exp, results, expect_root, sources, key=None, states=None):
    """Check an opened run export, retaining its inventory for experiment verification."""
    out, errors = _run_stages(exp, results, expect_root, sources, key, states)
    status = {
        check: _check_status(check, exp, results, out, errors, sources)
        for check in CHECKS
    }
    origin = exp.content["run"]["origin"] if exp.content else None
    hypothesis_list, layers = [], None
    if exp.content is not None:
        try:
            hypothesis_list, layers = hypotheses.compute(
                exp, status.get("spec_lock", ("not_checked",))[0]
            )
        except Exception as error:  # malformed input that no rule anticipated
            status["records"] = ("fail", f"cannot read hypotheses: {error!r:.200}")
    verdict = _verdict(status)
    if layers:
        for layer in layers.values():
            layer["verdict"] = verdict
            if verdict != "valid":
                layer["claimable"] = False
    folds = out.get("folds")
    lineage = out["derive"][1]
    lineage_digest = replay.digest(folds, lineage) if folds and lineage else None
    report = {
        **report_fields(CHECKS, status),
        "input": {
            "kind": "sealed-run-export" if exp.sealed else "run-export",
            "content_root": exp.content and exp.root.get("content_root"),
            "run_id": exp.content and exp.content["run"]["run_id"],
        }
        | ({"key_id": exp.key_id} if exp.sealed else {}),
        "verdict": verdict,
        "trajectory_digest": replay.digest(folds) if folds else None,
        "lineage_trajectory_digest": lineage_digest,
        "hypotheses": hypothesis_list,
        **({"layers": layers} if layers else {}),
    }
    return report, folds, origin if type(origin) is dict else None, lineage


def _run_stages(exp, results, expect_root, sources, key, states=None):
    """Run the verification stages in order; returns (their outcome, {stage: internal
    error}). A stage after the container runs only when the root content reads."""
    out = {"unchecked": {}, "derive": ({}, None)}
    verified_sources = {}

    def source(path):
        """A --source export verified once, with the other sources."""
        if path not in verified_sources:
            others = [other for other in sources if other != path]
            verified_sources[path] = _source(path, others, key)
        return verified_sources[path]

    def fold():
        """Check the attempts, with a derived start seeded with the source's last
        calls (S7 7.8.4 item 6)."""
        origin = exp.content["run"]["origin"]
        last_call = source_last_call(origin, sources, source)

        def on_state(content_digest, state):
            states[content_digest] = canonical.encode(state)

        out["unchecked"], out["folds"] = replay.verify(
            exp, results.fail, last_call, on_state if states is not None else None
        )

    def derived():
        out["derive"] = derive.verify(
            exp, results.fail, sources, lambda path: source(path)[:2]
        )

    def summary():
        if not results.failures.keys() & {"container", "chain", "objects", "records"}:
            run_summary.verify(exp)

    stages = [
        ("container", lambda: exp.container(expect_root)),
        ("chain", exp.chain),
        ("objects", exp.objects_check),
        ("records", exp.records_check),
        ("summary", summary),
        ("fold", fold),
        ("derive", derived),
    ]
    errors = {}
    for stage_name, stage in stages:
        try:
            if stage_name == "container" or exp.content is not None:
                stage()
        except EngineeringRefusal:
            raise
        except Exception as error:
            # Malformed input that no rule anticipated, or a verifier defect.
            errors[stage_name] = f"internal error: {error!r:.200}"
    return out, errors


def _check_status(check, exp, results, out, errors, sources):
    """The status of one check: not applicable, not checked and why, fail or pass."""
    if check in replay.CHECKS or check in FOLD_CHECKS:
        stage = "fold"
    elif check in derive.CHECKS:
        stage = "derive"
    else:
        stage = check
    why = errors.get(stage) or (errors.get("summary") if check == "records" else None)
    if why is None and exp.content is None:
        why = "the root content is unreadable"
    origin = exp.content["run"]["origin"] if exp.content else None
    derive_unchecked = out["derive"][0]
    if check in derive.CHECKS and origin is None and exp.content is not None:
        return "not_applicable", NOT_DERIVED
    if check == "lineage.provenance":
        if not sources or derive_unchecked.get(check, "") is None:
            return "not_applicable", NO_SOURCE
    folded = check in replay.CHECKS[1:] + FOLD_CHECKS and check != "spec_lock"
    if why is None and not exp.attempts and check in ("start", "spec_lock"):
        why = "the run has no attempt record yet"
    if why is None and folded:
        # An attempt that is not folded leaves every fold check unchecked; inputs
        # whose last call is not at hand leave only causality.busy unchecked.
        unchecked = out["unchecked"]
        unfolded = [v for k, v in unchecked.items() if k != "causality.busy"]
        why = " ".join(unfolded) or unchecked.get(check) or None
    if why is None and check == "retry_order" and exp.pending_retry_total is not None:
        why = f"run summary has not recorded the final total of {exp.pending_retry_total} retries"
    if why is None and check in derive.CHECKS:
        why = derive_unchecked.get(check)
    if why is None and check == "container" and exp.unknown_schemas:
        why = f"{UNKNOWN_BUILTIN} ({', '.join(sorted(exp.unknown_schemas))})"
    return _status(results.failures.get(check), why)


def _verdict(status):
    """invalid when a check fails, else incomplete when one is not checked, else
    valid."""
    statuses = {check_status for check_status, _ in status.values()}
    if "fail" in statuses:
        return "invalid"
    if "not_checked" in statuses:
        return "incomplete"
    return "valid"


def text(report):
    """Keep the detailed evidence for each check in the JSON report."""
    lines = [f"Run export: {report['verdict']}"]
    for check in report["checks"]:
        if check["status"] in ("fail", "not_checked"):
            lines.append(f"  {check['id']}: {check['detail'] or check['status']}")
        elif check["id"] == "lineage.provenance" and check["detail"] in BRANCH:
            lines.append("Branch from the source run: " + BRANCH[check["detail"]])
    if report.get("layers"):
        lines += hypotheses.text(report["layers"], report["hypotheses"])
    return "\n".join(map(visible_controls, lines))


def exit_status(report: Document) -> int:
    """0 valid, 1 invalid, 3 incomplete."""
    return EXIT[report["verdict"]]
