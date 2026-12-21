"""Checkable derivation, its pure vectors and the retained source closure."""

from __future__ import annotations

import copy
import shutil
from pathlib import Path
from typing import Any, cast

import pytest

from awere.attempt.changes import Inject
from awere.attempt.checkpoints import read_checkpoint
from awere.attempt.store import CHECKPOINT_MEDIA, RunStore, cited_object_from
from awere.evidence import open_evidence
from awere.export.checkpoint_file import create_checkpoint_file, open_checkpoint_file
from awere.export.construction import create_run_export
from awere.export.run_export import RunExportError
from awere.export.verification import inspect_run_export
from awere.storage.retention import collect_garbage, owned_digests
from tests.support.derive_vectors import evaluate, render
from tests.support.export_fixtures import derived_store
from tests.support.vectors import VECTOR_DIRECTORY, VectorCase, vector_cases


@pytest.mark.parametrize("case", vector_cases("derive-1.json"))
def test_vectors(case: VectorCase) -> None:
    before = copy.deepcopy(case.input)
    assert evaluate(case.input) == case.expected
    assert case.input == before


def test_vector_file_is_current() -> None:
    assert (VECTOR_DIRECTORY / "derive-1.json").read_text() == render()


@pytest.mark.parametrize("recording", ["full", "digest"])
def test_source_document_survives_collection_and_exports(
    tmp_path: Path, recording: str
) -> None:
    from awere.attempt.changes import Settings

    # Placement makes the starting state differ from the source state.
    root = derived_store(
        tmp_path, changes=(Inject("c0", "in", 7), Settings(recording=recording))
    )
    shutil.rmtree(tmp_path / "source")
    with RunStore(root) as store:
        origin = cast(dict[str, Any], store.run()[1]["origin"])
        assert origin["version"] == 1
        ref = cited_object_from(origin["source_checkpoint_object"])
        source = read_checkpoint(store, ref).checkpoint
        assert ref.digest == origin["source_checkpoint"]
        collect_garbage(store.storage, owned_digests(store.storage), delete=True)
        assert store.storage.objects.get(ref)
        assert store.storage.objects.get(source.framework_state)
        first = cast(dict[str, Any], store.attempt("D:attempt-1")["start"])
        start = read_checkpoint(
            store, cited_object_from(first["checkpoint"])
        ).checkpoint
        assert start.framework_state.digest != source.framework_state.digest
    archive = tmp_path / "derived.awere-run"
    create_run_export(root, archive)
    inspect_run_export(archive)
    with open_evidence(archive) as evidence:
        assert ref.digest in {r.digest for r in evidence.objects()}
    checkpoint = tmp_path / "start.awere-ckpt"
    create_checkpoint_file(root, "start", checkpoint)
    with open_checkpoint_file(checkpoint) as mounted:
        assert mounted.origin is not None
    import json
    import zipfile

    with zipfile.ZipFile(checkpoint) as physical:
        content = json.loads(physical.read("checkpoint-file.json"))["content"]
        assert origin["source_checkpoint_object"] in content["external_objects"]


@pytest.mark.parametrize(
    "change",
    [
        "state",
        "source",
        "source-lock",
        "cut",
        "components",
        "missing-captures",
        "packages",
        "excluded",
        "changes",
    ],
)
def test_forged_derived_exports_are_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    import awere.attempt.preparation as preparation
    import awere.export.construction as construction

    write = preparation.make_checkpoint

    def forged(*args: Any, **kwargs: Any) -> Any:
        if change == "state":
            kwargs["state"] = {**kwargs["state"], "changes": 999}
        return write(*args, **kwargs)

    if change == "state":
        monkeypatch.setattr(preparation, "make_checkpoint", forged)
    root = derived_store(tmp_path)
    monkeypatch.undo()
    if change != "state":
        with RunStore(root) as store:
            origin = cast(dict[str, Any], store.run()[1]["origin"])
            if change != "changes":
                source = cast(
                    dict[str, Any],
                    store.get_json(
                        cited_object_from(origin["source_checkpoint_object"])
                    ),
                )
                if change == "source":
                    source["run_id"] = "forged"
                elif change == "cut":
                    source["cut"]["time"] = 123
                elif change == "source-lock":
                    source["lock_digest"] = "sha256:" + "a" * 64
                elif change == "packages":
                    source["packages"] = {"pkg": {"directories": {}}}
                elif change == "excluded":
                    source["excluded"] = [{"execution": "forged"}]
                elif change == "missing-captures":
                    source["components"] = {}
                else:
                    # Keep coverage valid to reach the comparison with the derived start.
                    capture = next(iter(source["components"].values()))
                    capture.update(capture="none", snapshot=None, entries={})
                ref = store.put_json(source, CHECKPOINT_MEDIA)
                from awere.attempt.store import cited_object_doc

                origin["source_checkpoint_object"] = cited_object_doc(ref)
                origin["source_checkpoint"] = ref.digest
            else:
                origin["change_set"] = [
                    {"kind": "inject", "instance": "c0", "port": "in", "value": 77}
                ]
                store.update_attempt(
                    "D:attempt-1", {"change_set": origin["change_set"]}
                )
            store.update_run({"origin": origin})
    problem = {
        "state": "derived starting state differs",
        "source": "source checkpoint run_id differs",
        "source-lock": "source checkpoint lock_digest differs",
        "cut": "source checkpoint cut differs",
        "components": "derived starting checkpoint components differs",
        "missing-captures": "incomplete checkpoint snapshot coverage",
        "packages": "derived starting checkpoint packages differs",
        "excluded": "derived starting checkpoint excluded differs",
        "changes": "derived starting state differs",
    }[change]
    with pytest.raises(RunExportError, match=problem):
        create_run_export(root, tmp_path / "refused.awere-run")
    if change == "missing-captures":
        return  # The ownership walk already refused the source document.
    # Bypass the writer's semantic check, keeping every object and archive digest valid.
    monkeypatch.setattr(construction, "check_run_references", lambda *args: None)
    archive = tmp_path / "forged.awere-run"
    create_run_export(root, archive)
    with pytest.raises(RunExportError, match=problem):
        inspect_run_export(archive)


def test_derive_of_derive_keeps_exactly_one_source_level(tmp_path: Path) -> None:
    first = derived_store(tmp_path, run_id="D1")
    second = derived_store(tmp_path, run_id="D2", source=first, checkpoint="start")
    with RunStore(first, read_only=True) as store:
        ancestor = cast(dict[str, Any], store.run()[1]["origin"])["source_checkpoint"]
    shutil.rmtree(first)
    shutil.rmtree(tmp_path / "source")
    with RunStore(second) as store:
        origin = cast(dict[str, Any], store.run()[1]["origin"])
        assert origin["source_run_id"] == "D1"
        source = read_checkpoint(
            store, cited_object_from(origin["source_checkpoint_object"])
        )
        assert source.checkpoint.run_id == "D1"
        assert source.checkpoint.kind == "derived_start"
        owned = owned_digests(store.storage)
        assert ancestor not in owned
        collect_garbage(store.storage, owned, delete=True)
    create_run_export(second, tmp_path / "second.awere-run")
    inspect_run_export(tmp_path / "second.awere-run")


def test_derived_input_precedes_dynamic_reply_on_replay() -> None:
    import json

    from awere.attempt.fold import Fold
    from awere.attempt.records import Record
    from awere.attempt.specdoc import spec_from_document

    vector = json.loads((VECTOR_DIRECTORY / "derive-replay-1.json").read_bytes())
    changed = evaluate(vector)
    assert changed["state_digest"] == vector["changed_digest"]
    fold = Fold.from_state(spec_from_document(vector["spec"]), changed["state"])
    for row in vector["records"]:
        fold.apply(Record(row["record_type"], row["payload"]))
    assert [i.id for i in fold.last_request["W"].inputs] == vector["records"][-1][
        "payload"
    ]["inputs"]


def test_invalid_scheduling_specs_refused_before_replay() -> None:
    import json

    from awere.attempt.records import RecordError
    from awere.attempt.specdoc import spec_from_document

    for spec in json.loads(
        (VECTOR_DIRECTORY / "schedule-spec-invalid-1.json").read_bytes()
    ).values():
        with pytest.raises(RecordError):
            spec_from_document(spec)
