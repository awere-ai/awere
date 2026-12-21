"""The run layer against the real `awere`, in one experiment (every command is a
process of about half a second, so the module shares its experiment)."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest
from release_support import scratch_with_release

from awere_sdk import runs, testing

pytestmark = pytest.mark.integration

EXAMPLE = (
    Path(__file__).resolve().parents[1] / "src/awere_sdk/_authoring/examples/turn-based"
)
ENTRIES = ("turn_based.world:TurnBasedWorld", "turn_based.agent:TurnBasedAgent")


class Study:
    """The packed example, its experiment and its run spec."""

    def __init__(self, root: Path, experiment: runs.Experiment, spec: dict) -> None:
        self.root = root
        self.experiment = experiment
        self.spec = spec
        self.base = root / "example"


@pytest.fixture(scope="module")
def study(tmp_path_factory: pytest.TempPathFactory) -> Study:
    root = tmp_path_factory.mktemp("runs-real")
    base = root / "example"
    packed = testing.pack(EXAMPLE, *ENTRIES, out=base / "build")
    spec = json.loads((EXAMPLE / "run-spec.json").read_text())
    spec["options"]["checkpoints"] = ["1"]
    (base / "run-spec.json").write_text(json.dumps(spec))
    experiment = scratch_with_release(root, packed)
    return Study(root, experiment, spec)


@pytest.fixture(scope="module")
def first(study: Study) -> runs.RunResult:
    return study.experiment.run(study.spec, base=study.base, name="first")


def test_init_install_and_list(study: Study) -> None:
    exp = study.experiment
    assert isinstance(exp.initialized, runs.InitializedCreated)
    assert exp.initialized.path == str(exp.path)
    schemas = exp.list_schemas()
    assert {s.id for s in schemas.schemas} == {
        "turn-based.action",
        "turn-based.config",
        "turn-based.observation",
    }
    assert isinstance(exp.list_runs(), runs.Listing)
    again = exp.install(study.base / "build/components/turn-based-agent")
    assert isinstance(again, runs.InstalledComponent) and not again.added


def test_plan_and_run_agree_on_the_lock(study: Study, first: runs.RunResult) -> None:
    exp = study.experiment
    planned = exp.plan(study.spec, base=study.base)
    assert isinstance(planned, runs.Plan)
    assert planned.lock["format"] == "awere.lock"
    assert first.state == "succeeded" and first.failures == {}
    assert first.lock_digest == planned.lock_digest
    assert first.counts.outputs > 0 and first.run_id.endswith("-first")
    assert first.format == "awere.cli.run" and first.version == 1
    testing.assert_succeeded(first)


def test_a_spec_may_be_a_path_or_a_mapping(study: Study, first: runs.RunResult) -> None:
    exp = study.experiment
    by_path = exp.run(study.base / "run-spec.json")
    assert by_path.state == "succeeded"
    assert by_path.lock_digest == first.lock_digest
    assert not [p for p in study.base.iterdir() if p.name.startswith(".awere-sdk-")]


def test_running_from_a_read_only_project_leaves_it_untouched(study: Study) -> None:
    before = set(study.base.rglob("*"))
    study.base.chmod(0o555)
    try:
        result = study.experiment.run(study.spec, base=study.base)
    finally:
        study.base.chmod(0o755)
    assert result.state == "succeeded"
    assert set(study.base.rglob("*")) == before


def test_readers(study: Study) -> None:
    exp = study.experiment
    # Restoring the shared run adds attempts and checkpoints to its history.
    first = exp.run(study.spec, base=study.base, name="readers")
    summary = exp.read_summary(first)
    assert isinstance(summary, runs.Summary) and summary.run_id == first.run_id
    assert summary.state == "succeeded"
    checkpoints = exp.read_checkpoints(first.run_id)
    (info,) = checkpoints.checkpoints
    view = exp.read_checkpoint(first, info.name)
    assert isinstance(view, runs.CheckpointView) and view.run_id == first.run_id
    lines = list(exp.read_trajectory(first))
    assert lines and all(isinstance(line, runs.TrajectoryLine) for line in lines)
    assert sum(line.part == "outputs" for line in lines) == first.counts.outputs
    batches = list(exp.read_trajectory(first, batches=True))
    assert len(batches) > len(lines)
    records = list(exp.read_records(first))
    assert records and all(isinstance(r, runs.RecordLine) for r in records)
    evidence = list(exp.read_evidence(first))
    assert len(evidence) == first.counts.evidence
    assert all(isinstance(e, runs.EvidenceLine) for e in evidence)


def test_a_run_path_reads_what_the_experiment_reads(
    study: Study, first: runs.RunResult
) -> None:
    exp = study.experiment
    assert first.path is not None
    path = runs.RunPath(first.path, awere=exp.awere)
    assert path.read_summary() == exp.read_summary(first)
    assert path.read_checkpoints() == exp.read_checkpoints(first)
    name = exp.read_checkpoints(first).checkpoints[0].name
    assert path.read_checkpoint(name) == exp.read_checkpoint(first, name)
    assert list(path.read_trajectory()) == list(exp.read_trajectory(first))
    assert list(path.read_records()) == list(exp.read_records(first))
    assert list(path.read_evidence()) == list(exp.read_evidence(first))


@pytest.mark.parametrize("kind", ["store", "export", "lineage"])
def test_trajectory_digest_agrees_with_the_cli(
    study: Study, first: runs.RunResult, tmp_path: Path, kind: str
) -> None:
    exp = study.experiment
    testing.assert_succeeded(first)
    assert first.path is not None
    path = Path(first.path)
    target = [first.run_id, "--experiment", str(exp.path)]
    key = None
    expect_root = None
    if kind == "lineage":
        checkpoint = exp.read_checkpoints(first).checkpoints[0].name
        run = exp.derive(first, checkpoint, changes=[])
        testing.assert_succeeded(run)
        assert run.path is not None
        path = Path(run.path)
        target = [run.run_id, "--experiment", str(exp.path), "--lineage"]
        got = exp.read_trajectory_digest(run, lineage=True)
    elif kind == "export":
        path = tmp_path / "digest.awere-run"
        key = "ab" * 32
        exported = exp.export_run(first, path, key=key)
        expect_root = exported.content_root
        target = ["--path", str(path), "--expect-root", expect_root]
        got = runs.RunPath(path, awere=exp.awere).read_trajectory_digest(
            key=key, expect_root=expect_root
        )
    else:
        got = exp.read_trajectory_digest(first)
        assert runs.RunPath(path, awere=exp.awere).read_trajectory_digest() == got

    # Invoke the CLI directly too, independently of the reader's argument builder.
    completed = subprocess.run(
        [
            *exp.awere,
            "read",
            "trajectory",
            *target,
            "--digest",
            "--jsonl",
            *(["--key", "AWERE_TEST_DIGEST_KEY"] if key else []),
        ],
        capture_output=True,
        text=True,
        check=False,
        env={**os.environ, **({"AWERE_TEST_DIGEST_KEY": key} if key else {})},
    )
    assert completed.returncode == 0, completed.stderr
    assert json.loads(completed.stdout) == json.loads(got.encode())
    assert got.lineage is (kind == "lineage") and got.ended
    assert got.digest == exp.read_trajectory_digest(first).digest

    if kind == "lineage":
        # A child export alone cannot supply its ancestor's journal prefix.
        archive = tmp_path / "child.awere-run"
        with pytest.warns(runs.AwereNotice, match="lineage_source_needed") as caught:
            exp.export_run(got.run_id, archive, allow_unencrypted=True)
        (notice,) = [
            w.message for w in caught if isinstance(w.message, runs.AwereNotice)
        ]
        assert notice.subjects == (first.run_id,)
        isolated = runs.Experiment.init(tmp_path / "isolated", awere=exp.awere)
        isolated.import_file(archive)
        with pytest.raises(runs.Refused) as caught:
            isolated.read_trajectory_digest(got.run_id, lineage=True)
        assert caught.value.refusals[0].code == "source_not_found"
    elif kind == "export":
        checkpoint_file = tmp_path / "only.awere-ckpt"
        checkpoint = exp.read_checkpoints(first).checkpoints[0].name
        exp.export_checkpoint(
            first, checkpoint, checkpoint_file, allow_unencrypted=True
        )
        with pytest.raises(runs.Refused) as caught:
            runs.RunPath(checkpoint_file, awere=exp.awere).read_trajectory_digest()
        assert caught.value.refusals[0].code == "history_unavailable"


def test_restore_rerun_and_derive(study: Study, first: runs.RunResult) -> None:
    exp = study.experiment
    name = exp.read_checkpoints(first).checkpoints[0].name
    restored = exp.restore(first, name)
    assert restored.state == "succeeded" and restored.run_id == first.run_id
    rerun = exp.rerun(first, name="again")
    assert rerun.state == "succeeded" and rerun.run_id != first.run_id
    assert rerun.lock_digest == first.lock_digest
    derived = exp.derive(first, name, name="derived")
    assert derived.state == "succeeded" and derived.run_id.endswith("-derived")
    lineage = exp.read_lineage(derived)
    assert isinstance(lineage, runs.Lineage) and not lineage.partial
    joined = list(exp.read_trajectory(derived, lineage=True))
    assert joined


def test_a_derive_takes_its_changes_as_a_list_or_a_file(
    study: Study, first: runs.RunResult
) -> None:
    exp = study.experiment
    name = exp.read_checkpoints(first).checkpoints[0].name
    change = {"kind": "set_config", "instance": "agent", "config": {"agent_id": "bob"}}
    by_list = exp.derive(first, name, changes=[change], base=study.base, name="bob")
    assert by_list.state == "succeeded"
    seen = [e.record for e in exp.read_evidence(by_list)]
    assert seen and by_list.run_id != first.run_id
    path = study.root / "changes.json"
    path.write_text(
        json.dumps({"format": "awere.change-set", "version": 1, "changes": [change]})
    )
    by_file = exp.derive(first, name, changes=path)
    assert by_file.state == "succeeded"
    assert not [p for p in study.base.iterdir() if p.name.startswith(".awere-sdk-")]
    with pytest.raises(runs.Refused):
        exp.derive(first, name, changes=[{"kind": "no_such_change"}], base=study.base)


def test_a_live_restore_and_derive_take_a_list_of_changes(
    study: Study, first: runs.RunResult
) -> None:
    exp = study.experiment
    name = exp.read_checkpoints(first).checkpoints[0].name
    change = {"kind": "set_config", "instance": "agent", "config": {"agent_id": "bob"}}
    with exp.start_derive(
        first, name, changes=[change], base=study.base, name="live-bob"
    ) as attempt:
        derived = attempt.wait()
    assert derived.state == "succeeded" and derived.run_id.endswith("-live-bob")
    setting = {"kind": "settings", "hold_timeout": 30}
    with exp.start_restore(first, name, changes=[setting], base=study.base) as attempt:
        restored = attempt.wait()
    assert restored.state == "succeeded"
    assert not [p for p in study.base.iterdir() if p.name.startswith(".awere-sdk-")]


def test_export_import_and_gc(study: Study, first: runs.RunResult) -> None:
    exp = study.experiment
    out = study.root / "out"
    out.mkdir()
    exported = exp.export_run(first, out / "first.awere-run", allow_unencrypted=True)
    assert isinstance(exported, runs.ExportedRunExport)
    name = exp.read_checkpoints(first).checkpoints[0].name
    checkpoint = exp.export_checkpoint(
        first, name, out / "first.awere-ckpt", allow_unencrypted=True
    )
    assert isinstance(checkpoint, runs.ExportedCheckpointFile)
    whole = exp.export_experiment(out / "all.awere-exp", allow_unencrypted=True)
    assert isinstance(whole, runs.ExportedExperimentExport)
    other = runs.Experiment.init(study.root / "other", awere=exp.awere)
    imported = other.import_file(out / "first.awere-run")
    assert isinstance(imported, runs.ImportedRunExport)
    assert imported.run_id == first.run_id
    assert runs.RunPath(
        out / "first.awere-run", awere=exp.awere
    ).read_summary().run_id == (first.run_id)
    copy = runs.Experiment.init(
        study.root / "copy", from_export=out / "all.awere-exp", awere=exp.awere
    )
    assert isinstance(copy.initialized, runs.InitializedLoaded)
    assert {r.run_id for r in copy.list_runs().runs} >= {first.run_id}
    report = exp.gc()
    assert isinstance(report, runs.Garbage) and not report.deleted


def test_object_bytes_of_a_run_without_objects_is_refused(
    study: Study, first: runs.RunResult
) -> None:
    with pytest.raises(runs.Refused) as caught:
        study.experiment.object_bytes(first, "sha256:" + "0" * 64)
    assert caught.value.refusals[0].code == "object_unknown"
    assert caught.value.exit_status == 2


def test_a_refusal_is_a_refused_with_the_commands_codes(study: Study) -> None:
    exp = study.experiment
    with pytest.raises(runs.Refused) as caught:
        exp.read_summary("no-such-run")
    refusal = caught.value.refusals[0]
    assert refusal.code == "run_unknown" and refusal.why and refusal.fix
    with pytest.raises(runs.Refused) as caught:
        runs.Experiment(study.root / "not-an-experiment", awere=exp.awere).list_runs()
    assert caught.value.refusals[0].code == "experiment_not_found"


def test_a_name_that_is_also_an_id_prefix_is_a_notice_warning(
    study: Study, first: runs.RunResult
) -> None:
    exp = study.experiment
    shadow = exp.run(study.spec, base=study.base, name=first.run_id[:8].lower())
    assert shadow.state == "succeeded"
    with pytest.warns(runs.AwereNotice) as caught:
        exp.read_summary(first.run_id[:8].lower())
    assert caught[0].message.code == "run_name_shadows_id_prefix"  # type: ignore[union-attr]


def test_a_live_attempt_takes_a_checkpoint_and_ends(study: Study) -> None:
    exp = study.experiment
    with exp.start_run(study.spec, base=study.base) as attempt:
        kinds = []
        for event in attempt.events():
            kinds.append(type(event))
            if isinstance(event, runs.EventStarted):
                attempt.checkpoint()
        result = attempt.wait()
    assert kinds[0] is runs.EventStarted and kinds[-1] is runs.EventEnded
    assert result.state == "succeeded"
    assert exp.read_summary(result).run_id == result.run_id


def test_a_live_attempt_can_be_restored_and_derived_too(
    study: Study, first: runs.RunResult
) -> None:
    exp = study.experiment
    name = exp.read_checkpoints(first).checkpoints[0].name
    with exp.start_restore(first, name) as attempt:
        assert attempt.wait().state == "succeeded"
    with exp.start_derive(first, name, name="live-derived") as attempt:
        assert attempt.wait().run_id.endswith("-live-derived")
    with exp.start_rerun(first) as attempt:
        assert attempt.wait().state == "succeeded"


def test_leaving_a_live_attempt_after_closing_its_console_cleans_up(
    study: Study,
) -> None:
    exp = study.experiment
    with exp.start_run(study.spec, base=study.base) as attempt:
        next(attempt.events())
        attempt.close_console()
    assert attempt._child.process.poll() is not None
    assert exp.list_runs().runs


def test_leaving_a_live_attempt_early_ends_the_command(study: Study) -> None:
    exp = study.experiment
    with exp.start_run(study.spec, base=study.base) as attempt:
        next(attempt.events())
    # The attempt was stopped or had ended; either way the run is in the experiment.
    assert exp.list_runs().runs
