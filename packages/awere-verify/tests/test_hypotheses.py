from types import SimpleNamespace
from typing import Any, cast

import pytest
from conftest import EXPORTS

from awere_verify import report
from awere_verify.hypotheses import complete_snapshots
from awere_verify.interfaces import Document


@pytest.mark.parametrize("start_kind", [None, "restored", "derived"])
def test_published_checkpoints_are_the_fallback(start_kind):
    run = SimpleNamespace(
        attempts=[{"start": {"kind": "fresh"}}],
        origin=None,
        records=[
            ("run.checkpoint_published", {"content_digest": "first"}),
            ("run.checkpoint_published", {"content_digest": "second"}),
        ],
        docs={
            "first": {"name": "first", "components": {"c": {"capture": "author"}}},
            "second": {"name": "second", "components": {"c": {"capture": "none"}}},
        },
    )
    if start_kind == "restored":
        run.attempts.append({"start": {"kind": start_kind, "content_digest": "first"}})
    if start_kind == "derived":
        run.origin = {"source_checkpoint": "first"}
    assert complete_snapshots(run) == (
        ("claimed", ["author snapshots at 1 used checkpoint(s)"])
        if start_kind
        else ("fails", ["c at second"])
    )


def test_no_checkpoint_is_a_vacuous_claim():
    run = SimpleNamespace(
        attempts=[{"start": {"kind": "fresh"}}], origin=None, records=[], docs={}
    )
    assert complete_snapshots(run) == ("claimed", ["no checkpoints (vacuous claim)"])


def hyps(name, **kw):
    rep = report.verify(str(EXPORTS / name), **kw)
    hypotheses = cast(list[dict[str, Any]], rep["hypotheses"])
    layers = cast(dict[str, dict[str, Any]], rep["layers"])
    return {h["id"]: h["status"] for h in hypotheses}, layers


@pytest.mark.parametrize("name", ["fresh", "restored", "derived"])
def test_hypotheses_of_the_turn_based_runs(name):
    got, layers = hyps(f"run-export-turn-based-{name}.awere-run")
    assert list(got) == [h for h, _, _ in report.hypotheses.ORDER]
    assert (
        got["logical_time"] == "holds" and got["deterministic_components"] == "claimed"
    )
    assert got["no_side_doors"] == "fails"  # the fixtures ran in debug mode
    assert (
        got["lock_as_planned"] == "partly_checked" and got["recorded_inputs"] == "holds"
    )
    assert layers["replay"] == {
        "claimable": True,
        "missing": [],
        "verdict": "valid",
        "approximate_streams": [],
    }
    assert layers["reexecution"] == {
        "claimable": False,
        "missing": ["no_side_doors"],
        "verdict": "valid",
        "approximate_streams": [],
    }


def test_hypotheses_of_a_run_without_a_deterministic_declaration():
    got, layers = hyps("derived-run-export-1.awere-run")
    assert got["deterministic_components"] == "fails"
    assert got["lock_as_planned"] == "partly_checked"
    assert layers["replay"]["claimable"] is True


@pytest.mark.parametrize(
    ("export", "status", "evidence"),
    [
        (
            "run-export-turn-based-fresh.awere-run",
            "claimed",
            "author snapshots at 1 published checkpoint(s)",
        ),
        (
            "run-export-turn-based-restored.awere-run",
            "claimed",
            "author snapshots at 1 used checkpoint(s)",
        ),
        ("run-export-snapshotless.awere-run", "fails", "n0 at cp-1-1"),
    ],
)
def test_complete_snapshots_on_run_exports(export, status, evidence):
    rep = report.verify(str(EXPORTS / export))
    assert rep["verdict"] == "valid"
    hypotheses = cast(list[Document], rep["hypotheses"])
    (h,) = [h for h in hypotheses if h["id"] == "complete_snapshots"]
    assert (h["status"], h["evidence"]) == (status, [evidence])
    layers = cast(dict[str, dict[str, Any]], rep["layers"])
    assert ("complete_snapshots" in layers["continuation"]["missing"]) == (
        status == "fails"
    )


def test_layer_support_for_a_debug_run():
    result = report.verify(str(EXPORTS / "run-export-turn-based-fresh.awere-run"))
    assert result["verdict"] == "valid"
    layers = cast(dict[str, dict[str, Any]], result["layers"])
    assert layers["replay"]["claimable"] is True
    for layer in ("reexecution", "continuation"):
        assert layers[layer]["claimable"] is False
        assert layers[layer]["missing"] == ["no_side_doors"]
