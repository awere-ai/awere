"""Compute and verify an archive's payload coverage and checkpoint claims.

The journal retains the messages that determine payload coverage. Its
`run.checkpoint_published` records own the checkpoints (S7 7.4.4, 7.11).
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, cast

import pytest

from awere.attempt.values import AttemptEngineering
from awere.base.canonical import canonical_bytes
from awere.evidence import EvidenceError, open_evidence
from awere.export.checkpoint_file import create_checkpoint_file
from awere.export.completeness import PayloadTally, RunFacts, completeness_of
from awere.export.construction import create_run_export
from awere.export.run_export import RUN_EXPORT_VERSION, RunExportError
from awere.export.verification import inspect_run_export
from awere.localrun.run import run_local
from awere.values.common import CitedObjectReference, FrozenMap
from awere.values.storage import cited_object_document
from tests.support.export_manifest import load_root, store_root
from tests.support.run_fixture import (
    Fixture,
    derive_run,
    members_of,
    paused_run,
    real_run,
    write_members,
)
from tests.support.sdk_examples import resolver as sdk_resolver
from tests.support.sdk_examples import turn_based_spec

pytestmark = pytest.mark.integration


def _root(path: Path) -> dict[str, Any]:
    return load_root(members_of(path))


def _rewrite(source: Path, target: Path, change: Any) -> Path:
    """Apply a claim change and recompute the content root, like a forger could."""
    members = members_of(source)
    root = load_root(members)
    change(root)
    store_root(members, root)
    return write_members(target, members)


def _digest_run(root: Path) -> Fixture:
    """A turn-based run whose journal records message values as digests only."""
    spec = turn_based_spec()
    spec["options"]["recording"] = {"messages": "digest"}
    result = asyncio.run(
        run_local(
            spec,
            sdk_resolver(),
            root,
            run_id="digest-run",
            seed=1,
            engineering=AttemptEngineering(backoff_base=0.0),
        )
    )
    assert result.state == "succeeded"
    return Fixture(root, "digest-run", result)


@pytest.fixture(scope="module")
def full(tmp_path_factory: pytest.TempPathFactory) -> tuple[Fixture, Path]:
    fixture = real_run(tmp_path_factory.mktemp("full"))
    archive = fixture.root / "full.awere-run"
    create_run_export(fixture.store, archive)
    return fixture, archive


@pytest.fixture(scope="module")
def digest(tmp_path_factory: pytest.TempPathFactory) -> tuple[Fixture, Path]:
    fixture = _digest_run(tmp_path_factory.mktemp("digest"))
    archive = fixture.root / "digest.awere-run"
    create_run_export(fixture.store, archive)
    return fixture, archive


def test_a_full_recording_claims_full_coverage_and_a_restorable_checkpoint(
    full: tuple[Fixture, Path],
) -> None:
    fixture, archive = full
    root = _root(archive)
    content = root["content"]
    completeness = content["completeness"]
    (stream,) = completeness["payload_coverage_streams"]
    assert root["version"] == RUN_EXPORT_VERSION == 1
    assert "payload_coverage" not in content
    assert completeness["payload_coverage"] == "full"
    assert completeness["causal_payloads_complete_through_exported_cut"] is True
    assert "complete-causal-payloads" not in completeness["absent_or_external"]
    assert stream["stream_id"] == "journal:run:attempt-1"
    assert stream["message_level"] == "full" and stream["coverage"] == "full"
    assert stream["approximate_streams"] == []
    # Every run journals every causal record; the failed and retried call is one.
    assert stream["saved_causal_records"] > 0 and stream["saved_messages"] > 0
    assert stream["message_gaps"] == 0
    # The run ended and published two checkpoints: it is terminal evidence from
    # which a restore can start, although no checkpoint is at its final cut.
    assert completeness["classification"] == "terminal_evidence"
    assert completeness["terminal_outcome_present"] is True
    assert "restorable-checkpoint" not in completeness["absent_or_external"]
    assert completeness["absent_or_external"] == ["checkpoint-at-current-cut"]
    assert completeness["checkpoint_at_current_cut"] is False
    # The report, the standalone verifier and the evidence reader agree.
    report = inspect_run_export(archive)
    assert report.source_version == RUN_EXPORT_VERSION
    assert report.document()["version"] == RUN_EXPORT_VERSION
    with open_evidence(archive) as evidence:
        assert evidence.completeness == report.completeness
        assert evidence.completeness["classification"] == "terminal_evidence"


def test_a_checkpoint_at_the_cut_makes_a_checkpoint_boundary(tmp_path: Path) -> None:
    fixture = paused_run(tmp_path)
    archive = tmp_path / "boundary.awere-run"
    created = create_run_export(fixture.store, archive)
    completeness = created.completeness
    assert completeness["classification"] == "checkpoint_boundary"
    assert completeness["terminal_outcome_present"] is False
    assert completeness["checkpoint_at_current_cut"] is True
    assert completeness["reproducible_at_current_cut"] is True
    assert completeness["absent_or_external"] == ("terminal-outcome",)
    assert completeness["missing_or_nonreproducible_streams"] == ()
    (cut,) = cast(tuple[Any, ...], completeness["current_cut_coverage"])
    assert cut["checkpoint_at_current_cut"] and cut["reproducible_at_current_cut"]
    assert len(cut["checkpoint_ids"]) == 1
    verified = inspect_run_export(archive)
    assert verified.completeness == completeness
    with open_evidence(archive) as evidence:
        assert evidence.completeness == completeness
        assert evidence.completeness["classification"] == "checkpoint_boundary"


def test_a_checkpoint_without_component_snapshots_is_not_restorable(
    tmp_path: Path,
) -> None:
    """Components without the `snapshot` capability are recovered by catch-up
    only, so a checkpoint of them does not count as a restorable one."""
    fixture = paused_run(tmp_path, snapshot=False)
    created = create_run_export(fixture.store, tmp_path / "bare.awere-run")
    completeness = created.completeness
    assert completeness["classification"] == "checkpoint_boundary"
    assert completeness["checkpoint_at_current_cut"] is True
    assert completeness["reproducible_at_current_cut"] is False
    assert "restorable-checkpoint" in cast(
        tuple[str, ...], completeness["absent_or_external"]
    )
    assert inspect_run_export(tmp_path / "bare.awere-run").completeness == completeness


def test_a_derived_runs_starting_checkpoint_counts_as_restorable(
    tmp_path: Path,
) -> None:
    """A derived run without a checkpoint of its own can still be restored from
    the checkpoint it started at, which its attempt metadata owns."""
    source = real_run(tmp_path / "source")
    cp_file = tmp_path / "start.checkpoint"
    create_checkpoint_file(source.store, "cp-1-1", cp_file)
    derived = derive_run(cp_file, tmp_path / "derived", "derived")
    created = create_run_export(derived.store, tmp_path / "derived.awere-run")
    completeness = created.completeness
    assert "restorable-checkpoint" not in cast(
        tuple[str, ...], completeness["absent_or_external"]
    )
    assert (
        inspect_run_export(tmp_path / "derived.awere-run").completeness == completeness
    )


@pytest.mark.parametrize("cut", [0, 1])
def test_the_starting_checkpoint_is_listed_at_sequence_zero_and_judged_by_its_captures(
    cut,
):
    start = CitedObjectReference(
        "awere-object", "sha256:" + "a" * 64, "sha256:" + "a" * 64
    )
    identity = "r:attempt-1"
    stream = "journal:" + identity
    document = FrozenMap(
        {"kind": "derived", "name": "start", "checkpoint": cited_object_document(start)}
    )
    metadata = FrozenMap({"state": "starting", "start": document})
    tally = PayloadTally()
    if cut:
        tally.add(
            "run.attempt_started",
            FrozenMap(
                {
                    "attempt": identity,
                    "start": document,
                    "recording": FrozenMap({"messages": "full"}),
                }
            ),
            1,
        )
    for capture in ("author", "none"):
        data = canonical_bytes({"components": {"c0": {"capture": capture}}})
        facts = RunFacts.of(
            "r",
            (("attempt", identity, metadata),),
            {stream: cut} if cut else {},
            {stream: tally} if cut else {},
            {},
            lambda ref: data,
        )
        assert facts.checkpoints == (("start", stream, 0, capture == "author"),)
        summary = completeness_of((facts,), False)
        assert summary["checkpoint_at_current_cut"] is (cut == 0)
        assert summary["reproducible_at_current_cut"] is (
            cut == 0 and capture == "author"
        )
        assert (
            "restorable-checkpoint" in cast(tuple, summary["absent_or_external"])
        ) is (capture == "none")


def test_a_lost_run_without_a_checkpoint_is_a_partial_capture(tmp_path: Path) -> None:
    fixture = paused_run(tmp_path, checkpoint=False)
    created = create_run_export(fixture.store, tmp_path / "lost.awere-run")
    completeness = created.completeness
    assert completeness["classification"] == "partial_capture"
    assert completeness["checkpoint_at_current_cut"] is False
    assert completeness["absent_or_external"] == (
        "checkpoint-at-current-cut",
        "restorable-checkpoint",
        "terminal-outcome",
    )
    assert inspect_run_export(tmp_path / "lost.awere-run").completeness == completeness


@pytest.mark.parametrize("name", ["full", "digest"])
def test_forged_payload_claims_are_rejected(
    name: str, full: tuple[Fixture, Path], digest: tuple[Fixture, Path], tmp_path: Path
) -> None:
    archive = {"full": full, "digest": digest}[name][1]
    coverage = "full" if name == "full" else "none"

    def forge_full(value: dict[str, Any]) -> None:
        claims = value["content"]["completeness"]
        claims["payload_coverage"] = "full"
        claims["causal_payloads_complete_through_exported_cut"] = True
        claims["absent_or_external"] = [
            item
            for item in claims["absent_or_external"]
            if item != "complete-causal-payloads"
        ]
        claims["payload_coverage_streams"][0]["coverage"] = "full"

    def forge_counts(value: dict[str, Any]) -> None:
        value["content"]["completeness"]["payload_coverage_streams"][0][
            "message_gaps"
        ] += 1

    for role, change in (("full", forge_full), ("counts", forge_counts)):
        forged = _rewrite(archive, tmp_path / f"forged-{role}.awere-run", change)
        if coverage == "full" and role == "full":
            inspect_run_export(forged)  # the same claim over the same records
            continue
        with pytest.raises(RunExportError, match="payload coverage|completeness"):
            inspect_run_export(forged)


def test_digest_recording_claims_no_payloads_and_every_record(
    digest: tuple[Fixture, Path],
) -> None:
    fixture, archive = digest
    content = _root(archive)["content"]
    completeness = content["completeness"]
    (stream,) = completeness["payload_coverage_streams"]
    assert content["run"]["journal_streams"] != []
    assert "payload_coverage" not in content
    assert completeness["payload_coverage"] == "none"
    assert completeness["causal_payloads_complete_through_exported_cut"] is False
    assert "complete-causal-payloads" in completeness["absent_or_external"]
    assert set(stream) == {
        "run_id",
        "stream_id",
        "message_level",
        "approximate_streams",
        "saved_causal_records",
        "saved_messages",
        "message_gaps",
        "coverage",
    }
    assert stream["message_level"] == "digest"
    assert stream["saved_causal_records"] > 0
    assert stream["saved_messages"] == 0
    assert stream["coverage"] == "none"
    # The gaps are the messages the run produced: one per output of its trajectory.
    assert fixture.result is not None
    assert stream["message_gaps"] == len(fixture.result.trajectory.outputs) > 0
    inspect_run_export(archive)


@pytest.mark.parametrize("version", [0, 2])
def test_unsupported_archive_version_is_refused_with_the_release_that_reads_it(
    tmp_path: Path, version: int
) -> None:
    source = Path(__file__).parents[2] / "spec/vectors/exports/run-export-1.awere-run"
    archive = _rewrite(
        source, tmp_path / "unsupported.awere-run", lambda r: r.update(version=version)
    )
    refusal = f"version {version} of awere.run-export; this release reads version 1"
    with pytest.raises(RunExportError, match=refusal):
        inspect_run_export(archive)
    with pytest.raises(EvidenceError, match=refusal):
        with open_evidence(archive):
            pass
