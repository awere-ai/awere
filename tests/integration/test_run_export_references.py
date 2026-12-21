"""The records of a run must agree with each other.

Each case tampers with a copy of a real store, so that the run's records contradict
each other without any single record being malformed. The exporter refuses the store, and
verification refuses the archive written by an exporter without the check.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

import pytest

import awere.export.construction as portable_construction
from awere.attempt.checkpoints import published_record
from awere.attempt.preparation import list_checkpoints
from awere.attempt.records import CHECKPOINT_PUBLISHED, FRAMEWORK_EVENT, Record
from awere.attempt.store import RunStore, cited_object_doc
from awere.base.canonical import canonical_bytes
from awere.evidence import EvidenceError, open_evidence
from awere.export.checkpoint_file import create_checkpoint_file
from awere.export.construction import create_run_export
from awere.export.run_export import RunExportError
from awere.export.verification import inspect_run_export
from tests.support.run_fixture import Fixture, derive_run, real_run

pytestmark = pytest.mark.integration


@pytest.fixture(scope="module")
def base(tmp_path_factory: pytest.TempPathFactory) -> Fixture:
    return real_run(tmp_path_factory.mktemp("references"), "run")


def _copy(base: Fixture, tmp_path: Path) -> Path:
    target = tmp_path / "store"
    shutil.copytree(base.store, target)
    # The schemas the run carries are beside its store, in the run directory.
    shutil.copytree(base.store.parent / "schemas", tmp_path / "schemas")
    return target


def _derived(base: Fixture, tmp_path: Path) -> Fixture:
    with RunStore(base.store, read_only=True) as opened:
        name = list_checkpoints(opened)[0].published.checkpoint.name
    checkpoint = tmp_path / "start.checkpoint"
    create_checkpoint_file(base.store, name, checkpoint)
    return derive_run(checkpoint, tmp_path / "derived", "derived")


def _attempt(store: Path) -> str:
    with RunStore(store, read_only=True) as opened:
        return opened.attempts()[0][0]


def _drop_every_journal_row(store: Path) -> None:
    """(a) A terminal attempt whose journal rows are all gone."""
    connection = sqlite3.connect(store / "metadata.sqlite")
    try:
        for trigger in (
            "journal_records_no_delete",
            "journal_integrity_no_delete",
        ):
            connection.execute(f"DROP TRIGGER {trigger}")
        connection.execute("DELETE FROM journal_records")
        connection.execute("DELETE FROM journal_integrity")
        connection.commit()
    finally:
        connection.close()


def _stream_of_nobody(store: Path) -> None:
    """(b) A journal stream that no attempt record names."""
    with RunStore(store) as opened:
        opened.append(
            "someone-else:attempt-9",
            [
                Record(
                    FRAMEWORK_EVENT,
                    {
                        "kind": "quiescence",
                        "position": [0, 0],
                        "elapsed": {},
                        "cut": None,
                        "removed": [],
                        "released": [],
                    },
                )
            ],
        )


def _start_disagrees(store: Path) -> None:
    """(c) The attempt record says restored, its first journal record says fresh."""
    attempt = _attempt(store)
    with RunStore(store) as opened:
        published = list_checkpoints(opened)[0].published
        opened.update_attempt(
            attempt,
            {
                "start": {
                    "kind": "restored",
                    "checkpoint": cited_object_doc(published.object),
                    "name": published.checkpoint.name,
                    "content_digest": published.content_digest,
                }
            },
        )


def _forged_publication(store: Path) -> None:
    """(d) A publication whose identity differs from the document it owns."""
    attempt = _attempt(store)
    with RunStore(store) as opened:
        published = list_checkpoints(opened)[0].published
        record = published_record(published)
        payload = dict(record.payload)
        payload["name"] = "forged-name"
        payload["state_digest"] = "sha256:" + "2" * 64
        opened.append(attempt, [Record(CHECKPOINT_PUBLISHED, payload)])


def _no_framework_digest(store: Path) -> None:
    """Remove the required framework digest from a run record."""
    with RunStore(store, read_only=True) as opened:
        _, payload = opened.run()
    connection = sqlite3.connect(store / "metadata.sqlite")
    try:
        payload.pop("framework_digest")
        connection.execute(
            "UPDATE metadata_records SET payload_json = ? WHERE kind = 'run'",
            (canonical_bytes(payload),),
        )
        connection.commit()
    finally:
        connection.close()


def _malformed_rerun_of(store: Path) -> None:
    """(f) `rerun_of` that is not `{run_id, lock_digest}`."""
    with RunStore(store) as opened:
        opened.update_run({"rerun_of": {"run_id": "R", "lock": "no"}})


def _rerun_with_a_bad_digest(store: Path) -> None:
    """(g) `rerun_of` whose lock digest is not a digest."""
    with RunStore(store) as opened:
        opened.update_run({"rerun_of": {"run_id": "R", "lock_digest": "sha256:1"}})


CASES: dict[str, Callable[[Path], None]] = {
    "a-no-journal-rows": _drop_every_journal_row,
    "b-stream-of-nobody": _stream_of_nobody,
    "c-start-disagrees": _start_disagrees,
    "d-forged-publication": _forged_publication,
    "e-no-core-digest": _no_framework_digest,
    "f-malformed-rerun-of": _malformed_rerun_of,
    "g-bad-rerun-digest": _rerun_with_a_bad_digest,
}


@pytest.mark.parametrize("case", CASES)
def test_the_exporter_refuses_a_store_whose_records_disagree(
    case: str, base: Fixture, tmp_path: Path
) -> None:
    store = _copy(base, tmp_path)
    CASES[case](store)
    output = tmp_path / "forged.awere-run"
    with pytest.raises(RunExportError):
        create_run_export(store, output)
    assert not output.exists()


@pytest.mark.parametrize("case", CASES)
def test_verification_refuses_an_archive_whose_records_disagree(
    case: str, base: Fixture, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _copy(base, tmp_path)
    CASES[case](store)
    # An exporter without the check writes the archive; reading it must still refuse.
    monkeypatch.setattr(portable_construction, "check_run_references", lambda *a: None)
    forged = tmp_path / "forged.awere-run"
    try:
        create_run_export(store, forged)
    except RunExportError as error:
        raise AssertionError(
            f"the exporter failed before the check: {error}"
        ) from error
    monkeypatch.undo()
    with pytest.raises(RunExportError):
        inspect_run_export(forged)
    with pytest.raises(EvidenceError):
        with open_evidence(forged):
            pass


def test_a_derived_run_with_a_forged_origin_is_refused(
    base: Fixture, tmp_path: Path
) -> None:
    derived = _derived(base, tmp_path)
    with RunStore(derived.store) as opened:
        run_id, payload = opened.run()
        origin = cast(dict[str, Any], payload["origin"])
        origin["start_checkpoint"] = {
            "content_digest": "sha256:" + "3" * 64,
            "name": "elsewhere",
        }
        opened.update_run({"origin": {"record": origin}})
    with pytest.raises(RunExportError, match="origin"):
        create_run_export(derived.store, tmp_path / "derived.awere-run")


def test_an_untampered_store_and_its_derived_run_still_export(
    base: Fixture, tmp_path: Path
) -> None:
    derived = _derived(base, tmp_path)
    for name, fixture in (("base", base), ("derived", derived)):
        create_run_export(fixture.store, tmp_path / f"{name}.awere-run")
        inspect_run_export(tmp_path / f"{name}.awere-run")


def _checkpoint_file(base: Fixture, tmp_path: Path) -> Path:
    with RunStore(base.store, read_only=True) as opened:
        name = list_checkpoints(opened)[0].published.checkpoint.name
    target = tmp_path / "start.checkpoint"
    create_checkpoint_file(base.store, name, target)
    return target


def _forge_checkpoint_file(source: Path, target: Path, change: Any) -> Path:
    """Change the content and recompute the content root, like a forger could."""
    from awere.base.canonical import canonical_bytes
    from awere.values.common import Sha256Digest
    from tests.support.run_fixture import members_of, write_members

    members = members_of(source)
    root = json.loads(members["checkpoint-file.json"])
    change(root["content"])
    root["content_root"] = Sha256Digest.from_bytes(
        canonical_bytes(root["content"])
    ).value
    members["checkpoint-file.json"] = canonical_bytes(root)
    return write_members(target, members)


@pytest.mark.parametrize(
    ("role", "change", "message"),
    [
        (
            "name",
            lambda content: content["checkpoint"].update(name="forged-name"),
            "name differs",
        ),
        (
            "source-digest",
            lambda content: content.update(source_export_root="not-a-digest"),
            "source export root",
        ),
        (
            "origin",
            lambda content: content.update(origin={"format": "awere.origin"}),
            "origin",
        ),
    ],
)
def test_a_checkpoint_file_with_forged_identity_fields_is_refused(
    role: str, change: Any, message: str, base: Fixture, tmp_path: Path
) -> None:
    """The name, the source archive digest and the origin are checked."""
    from awere.export.checkpoint_file import open_checkpoint_file

    good = _checkpoint_file(base, tmp_path)
    with open_checkpoint_file(good):
        pass
    forged = _forge_checkpoint_file(good, tmp_path / f"{role}.checkpoint", change)
    with pytest.raises(RunExportError, match=message):
        with open_checkpoint_file(forged):
            pass


def test_a_derived_start_under_a_forged_digest_is_refused(
    base: Fixture, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The attempt, its journal and the origin all name `start` by a digest
    that is not the document's; export, verification and `checkpoint()` refuse it."""
    import awere.attempt.preparation as runs_module
    from awere.attempt.checkpoints import Published
    from awere.base.refusal import Refused
    from awere.runs import open_run

    fake = "sha256:" + "4" * 64
    write = runs_module.make_checkpoint

    class Forged(Published):
        @property
        def content_digest(self) -> str:
            return fake

    def forging(*args: Any, **kwargs: Any) -> Published:
        written = write(*args, **kwargs)
        return Forged(written.checkpoint, written.object)

    monkeypatch.setattr(runs_module, "make_checkpoint", forging)
    derived = _derived(base, tmp_path)
    monkeypatch.undo()
    with pytest.raises(RunExportError, match="starting checkpoint"):
        create_run_export(derived.store, tmp_path / "refused.awere-run")
    monkeypatch.setattr(portable_construction, "check_run_references", lambda *a: None)
    forged = tmp_path / "forged.awere-run"
    create_run_export(derived.store, forged)
    monkeypatch.undo()
    with pytest.raises(RunExportError):
        inspect_run_export(forged)
    run = open_run(derived.store)
    with pytest.raises(Refused) as error:
        run.checkpoint(fake)
    assert error.value.refusal.code == "checkpoint_digest_mismatch"


def _checkpoint_with_capture(tmp_path, change, replay=None):
    """Update a fixture's owned objects and hashes along with the changed capture."""
    from awere.base.digest import sha256_text
    from awere.export.container import object_path
    from awere.storage.record_roles import REPLAY_LIST_MEDIA_TYPE
    from tests.support.run_fixture import members_of, write_members
    from tests.support.vectors import VECTOR_DIRECTORY

    members = members_of(VECTOR_DIRECTORY / "exports/checkpoint-file-1.awere-ckpt")
    root = json.loads(members["checkpoint-file.json"])
    content = root["content"]
    rows = {r["digest"]: r for r in content["objects"]}

    def remove(ref):
        return json.loads(members.pop(rows.pop(ref["digest"])["path"]))

    def put(document, media_type, role):
        raw = canonical_bytes(document)
        digest = sha256_text(raw)
        path = object_path(digest)
        members[path] = raw
        rows[digest] = dict(
            digest=digest,
            path=path,
            size=len(raw),
            media_types=[media_type],
            roles=[role],
        )
        return dict(
            digest=digest,
            locator=digest,
            scheme="awere-object",
            size=len(raw),
            media_type=media_type,
        )

    checkpoint = content["checkpoint"]
    document = remove(checkpoint["object"])
    captures = document["components"]
    capture = captures["c0"]
    if replay is not None:
        capture["network"] = put(replay, REPLAY_LIST_MEDIA_TYPE, "replay_list")
    if change in ("missing", "null", "none"):
        snapshot = remove(capture["snapshot"])
        remove(snapshot["entries"]["state"]["object"])
        capture.update(snapshot=None, entries={})
    if change == "missing":
        del captures["c0"]
    elif change == "extra":
        captures["other"] = capture
    elif change in ("none", "present"):
        capture["capture"] = "none"
    ref = put(document, checkpoint["object"]["media_type"], "checkpoint")
    checkpoint.update(object=ref, content_digest=ref["digest"])
    content["objects"] = [rows[k] for k in sorted(rows)]
    root["content_root"] = sha256_text(canonical_bytes(content))
    members["checkpoint-file.json"] = canonical_bytes(root)
    return write_members(tmp_path / "source.awere-ckpt", members)


@pytest.mark.parametrize("change", ["missing", "extra", "null", "present", "none"])
def test_checkpoint_source_capture_coverage(tmp_path, change):
    from awere.export.checkpoint_file import open_checkpoint_file

    path = _checkpoint_with_capture(tmp_path, change)
    if change == "none":
        with open_checkpoint_file(path):
            pass
    else:
        with pytest.raises(RunExportError, match="snapshot coverage"):
            with open_checkpoint_file(path):
                pass
        _check_source_refusal(path, "checkpoint_file_unreadable")


def _check_source_refusal(path: Path, code: str) -> None:
    from awere.base.refusal import Refused
    from awere.experiment.directory import Experiment
    from awere.runs.history import inspect

    experiment = Experiment.create(path.parent / "experiment")
    for read in (inspect, experiment.import_path):
        with pytest.raises(Refused) as refused:
            read(path)
        assert refused.value.refusal.code == code


@pytest.mark.parametrize("change", ["format", "version", "status", "extra", "valid"])
def test_checkpoint_unused_replay_list(tmp_path, change):
    from awere.export.checkpoint_file import open_checkpoint_file
    from awere.network.replay import entries
    from tests.unit.test_network_recovery import settled

    payload = settled(1, "e1")
    payload["response"]["body"] = None
    (entry,) = entries([("1", payload)], lambda ref: b"")
    exchange: dict[str, Any] = entry.exchange()
    replay = dict(
        format="awere.replay-list",
        version=1,
        tasks=[dict(task="1", exchanges=[exchange])],
    )
    if change == "format":
        replay["format"] = "other"
    elif change == "version":
        replay["version"] = 2
    elif change == "status":
        exchange["response"]["status"] = "200"
    elif change == "extra":
        exchange["response"]["extra"] = True
    path = _checkpoint_with_capture(tmp_path, None, replay)
    if change == "valid":
        with open_checkpoint_file(path):
            pass
    else:
        with pytest.raises(RunExportError, match="awere.replay-list") as caught:
            with open_checkpoint_file(path):
                pass
        if change in ("status", "extra"):
            assert f"/tasks/0/exchanges/0/response/{change}" in str(caught.value)
        _check_source_refusal(
            path,
            "version_unsupported"
            if change == "version"
            else "checkpoint_file_unreadable",
        )


def test_working_checkpoint_covers_initializing_instances(base):
    from awere.attempt.checkpoints import Checkpoint

    with RunStore(base.store, read_only=True) as opened:
        doc: dict[str, Any] = list_checkpoints(opened)[
            0
        ].published.checkpoint.document()
    name = next(iter(doc["components"]))
    doc["cut"]["components"][name]["status"] = "initializing"
    Checkpoint.from_document(doc)
    del doc["components"][name]
    with pytest.raises(ValueError, match="snapshot coverage"):
        Checkpoint.from_document(doc)
    del doc["cut"]["components"][name]["status"]
    with pytest.raises(ValueError, match="status"):
        Checkpoint.from_document(doc)
