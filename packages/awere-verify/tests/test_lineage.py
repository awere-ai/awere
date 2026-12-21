"""Check how a derived run is linked to its source checkpoint."""

import pytest
from conftest import EXPORTS

from awere_verify import report
from awere_verify.report import verify


def checks(report):
    return {x["id"]: (x["status"], x["detail"]) for x in report["checks"]}


@pytest.mark.parametrize(
    "source",
    [
        "run-export-turn-based-fresh.awere-run",
        "run-export-turn-based-restored.awere-run",
    ],
)
def test_the_derived_run_with_its_source(source):
    report = verify(
        EXPORTS / "run-export-turn-based-derived.awere-run", sources=[EXPORTS / source]
    )
    assert report["verdict"] == "valid" and checks(report)["lineage.provenance"] == (
        "pass",
        None,
    )
    assert report["lineage_trajectory_digest"].startswith("sha256:")
    assert report["lineage_trajectory_digest"] != report["trajectory_digest"]


def test_a_source_without_the_checkpoint_is_not_the_source():
    report = verify(
        EXPORTS / "run-export-turn-based-derived.awere-run",
        sources=[EXPORTS / "run-export-1.awere-run"],
    )
    assert (
        checks(report)["lineage.provenance"][0] == "not_checked"
        and report["verdict"] == "incomplete"
    )


def test_the_lineage_of_the_derived_run_reaches_the_fresh_run():
    rep = report.verify(
        EXPORTS / "run-export-turn-based-derived.awere-run",
        sources=[EXPORTS / "run-export-turn-based-fresh.awere-run"],
    )
    assert (
        rep["lineage_trajectory_digest"]
        == "sha256:210d7d880b9431bcfc40a01fdfdedc507ff0b00be32f1d7d5faf4d1a2587bddb"
    )
    branch = "Branch from the source run: "
    assert report.text(rep).splitlines()[1] == branch + "checked"
    alone = report.verify(EXPORTS / "run-export-turn-based-derived.awere-run")
    assert report.text(alone).splitlines()[1] == (
        branch + "not checked; pass its export with --source"
    )


# With --source, a derived run's start continues the source run at the
# source checkpoint, so its first attempt takes the source's last calls there.
@pytest.mark.parametrize("with_source", [True, False], ids=["source", "no-source"])
def test_a_derived_start_takes_the_sources_last_calls(with_source, monkeypatch):
    from awere_verify import replay, report

    seeds = []
    fold_class = replay.Fold

    def recording_fold(spec, full, state, last_call):
        seeds.append(last_call)
        return fold_class(spec, full, state, last_call)

    sources = [EXPORTS / "run-export-turn-based-fresh.awere-run"] if with_source else []
    derived = EXPORTS / "run-export-turn-based-derived.awere-run"
    origin = report._verify(derived, None, [])[2]
    expected = None
    if with_source:
        _, _, folds = report._source(sources[0], [])
        (marks,) = [
            fold.marks[origin["source_checkpoint"]]
            for fold, _ in folds.values()
            if origin["source_checkpoint"] in fold.marks
        ]
        expected = marks["last_call"]
        assert expected  # the source's instances have called by the checkpoint
    monkeypatch.setattr(replay, "Fold", recording_fold)
    result = report.verify(derived, sources=sources)
    assert seeds[-1] == expected
    status = {check["id"]: check["status"] for check in result["checks"]}
    assert status["causality.busy"] == "pass" and result["verdict"] == "valid"
