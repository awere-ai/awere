"""Test run export determinism, bounds, pins, tampering and publication."""

from __future__ import annotations

import asyncio
import json
import os
import threading
import zipfile
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

import pytest

import awere.export.construction as portable_construction
import awere.export.publication as portable_publication
from awere.attempt.records import RESUMED, Record
from awere.attempt.store import RunStore, cited_object_from
from awere.attempt.values import AttemptEngineering
from awere.base.canonical import canonical_bytes
from awere.export.checkpoint_file import create_checkpoint_file
from awere.export.construction import create_run_export
from awere.export.protection import ExportProtection
from awere.export.run_export import RunExportError
from awere.export.verification import inspect_run_export
from awere.localrun.options import AttemptOptions
from awere.localrun.run import run_local
from awere.storage import LocalStorage
from awere.storage.repositories.journal import LocalJournalStore
from awere.values.common import FrozenMap, Sha256Digest
from awere.values.errors import ObjectNotFoundError
from awere.values.storage import JournalStreamId, MetadataKind, RunId
from tests.support.export_manifest import load_root, store_root
from tests.support.run_fixture import (
    Fixture,
    derive_run,
    lost_twice,
    members_of,
    paged_run,
    paused_run,
    real_run,
    tree_state,
    write_members,
)
from tests.support.sdk_examples import resolver as sdk_resolver
from tests.support.store_rows import delete_row

pytestmark = pytest.mark.integration

CREDENTIAL = "AWERE-EXPORT-CANARY-3f3242"
JOURNAL = "run/journals/000001.jsonl"


@pytest.fixture(scope="module")
def real(tmp_path_factory: pytest.TempPathFactory) -> Fixture:
    return real_run(tmp_path_factory.mktemp("real"), "run")


@pytest.fixture(scope="module")
def archive(real: Fixture) -> Path:
    path = real.root / "run.awere-run"
    create_run_export(real.store, path)
    return path


def _journal_documents(members: dict[str, bytes]) -> list[dict[str, Any]]:
    return [json.loads(line) for line in members[JOURNAL].splitlines()]


def _replace_jsonl(
    members: dict[str, bytes], path: str, documents: list[dict[str, Any]]
) -> dict[str, Any]:
    """Replace a member by documents and redigest the entry that lists it."""
    changed = b"".join(canonical_bytes(value) + b"\n" for value in documents)
    members[path] = changed
    root = load_root(members)
    entry = next(
        value for value in root["content"]["run"]["entries"] if value["path"] == path
    )
    entry["digest"] = Sha256Digest.from_bytes(changed).value
    entry["size"] = len(changed)
    entry["record_count"] = len(documents)
    store_root(members, root)
    return load_root(members)


def test_journal_records_carry_no_dead_0_4_fields_and_exports_are_deterministic(
    real: Fixture, archive: Path, tmp_path: Path
) -> None:
    # No logical position, stream kind or payload kind, and no per-stream cut.
    first = inspect_run_export(archive)
    assert create_run_export(real.store, tmp_path / "again.awere-run").content_root == (
        first.content_root
    )
    (plain,) = load_root(members_of(archive))["content"]["run"]["journal_streams"]
    assert set(plain) == {"stream_id", "path", "record_count", "journal_digest"}
    for document in _journal_documents(members_of(archive)):
        assert set(document) == {
            "stream_id",
            "sequence",
            "record_type",
            "record_version",
            "payload_digest",
            "payload",
            "created_at_unix_ns",
        }
    content = load_root(members_of(archive))["content"]
    assert "payload_coverage" not in content
    assert "credential_boundary" not in content
    assert "storage_schema_version" not in content["run"]
    pinned = inspect_run_export(archive, expected_content_root=first.content_root)
    assert pinned.expected_content_root_supplied is True
    assert pinned.expected_content_root_matched is True


def test_two_attempt_streams_are_complete_ordered_and_bound_to_their_index(
    tmp_path: Path,
) -> None:
    """A run lost twice has two journal streams; each is listed in order with its cut."""
    fixture = lost_twice(tmp_path / "twice")
    created = create_run_export(fixture.store, tmp_path / "twice.awere-run")
    assert created.counts["journal_streams"] == 2
    root = load_root(members_of(tmp_path / "twice.awere-run"))
    run = root["content"]["run"]
    identities = [value["stream_id"] for value in run["journal_streams"]]
    assert (
        identities
        == sorted(identities)
        == [
            "journal:twice:attempt-1",
            "journal:twice:attempt-2",
        ]
    )
    # The first attempt's journal ends with the checkpoint; the second's does not.
    coverage = {
        value["stream_id"]: value
        for value in cast(tuple[Any, ...], created.completeness["current_cut_coverage"])
    }
    assert coverage[identities[0]]["checkpoint_at_current_cut"] is True
    assert coverage[identities[1]]["checkpoint_at_current_cut"] is False
    assert created.completeness["checkpoint_at_current_cut"] is False
    assert created.completeness["reproducible_at_current_cut"] is False
    missing = [
        dict(value.items())
        for value in cast(
            tuple[Any, ...], created.completeness["missing_or_nonreproducible_streams"]
        )
    ]
    assert {"run_id": "twice", "stream_id": identities[1]} in missing
    assert {"run_id": "twice", "stream_id": identities[0]} not in missing
    # The catalogued restorable checkpoint does not make the lost attempt covered.
    assert created.completeness["classification"] == "partial_capture"
    assert "restorable-checkpoint" not in cast(
        tuple[str, ...], created.completeness["absent_or_external"]
    )
    assert (
        inspect_run_export(tmp_path / "twice.awere-run").completeness
        == created.completeness
    )

    # A journal summary taken from another stream is rejected once redigested.
    members = members_of(tmp_path / "twice.awere-run")
    swapped = load_root(members)
    streams = swapped["content"]["run"]["journal_streams"]
    streams[0]["journal_digest"], streams[1]["journal_digest"] = (
        streams[1]["journal_digest"],
        streams[0]["journal_digest"],
    )
    store_root(members, swapped)
    write_members(tmp_path / "swapped.awere-run", members)
    with pytest.raises(RunExportError):
        inspect_run_export(tmp_path / "swapped.awere-run")


def test_export_is_deterministic_complete_and_bounded_for_large_journals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixture = paged_run(tmp_path / "large", "large", records=1_205, evidence=3)
    first = tmp_path / "first.awere-run"
    second = tmp_path / "second.awere-run"
    page_sizes: list[int] = []
    original = LocalJournalStore.read

    def tracked_read(
        self: LocalJournalStore,
        stream_id: JournalStreamId,
        *,
        start_sequence: int = 1,
        stop_sequence: int | None = None,
    ):
        result = original(
            self,
            stream_id,
            start_sequence=start_sequence,
            stop_sequence=stop_sequence,
        )
        page_sizes.append(len(result))
        return result

    monkeypatch.setattr(LocalJournalStore, "read", tracked_read)
    first_report = create_run_export(fixture.store, first)
    second_report = create_run_export(fixture.store, second)
    with LocalStorage(fixture.store, read_only=True) as storage:
        (stream,) = storage.journal.list_streams()
    assert first_report.content_root == second_report.content_root
    assert first_report.created_at_unix_ns != second_report.created_at_unix_ns
    assert first_report.counts["journal_records"] == stream.record_count > 1_205
    assert first_report.counts["external_objects"] == 0
    assert set(first_report.counts) == {
        "metadata",
        "journal_streams",
        "journal_records",
        "embedded_objects",
        "external_objects",
    }
    absent = first_report.completeness["absent_or_external"]
    assert isinstance(absent, tuple)
    assert "embedded-external-objects" not in absent
    assert page_sizes and max(page_sizes) <= 512
    inspected = inspect_run_export(
        first, expected_content_root=first_report.content_root
    )
    assert inspected.content_root == first_report.content_root
    members = members_of(first)
    journal = members[JOURNAL].splitlines()
    assert json.loads(journal[0])["record_type"] == "run.attempt_started"
    assert len(journal) == stream.record_count
    with zipfile.ZipFile(first) as opened:
        assert all(
            info.compress_type == zipfile.ZIP_DEFLATED for info in opened.infolist()
        )


def test_correctly_redigested_semantic_corruption_is_rejected(
    archive: Path, tmp_path: Path
) -> None:
    members = members_of(archive)
    lines = _journal_documents(members)
    lines[2]["payload"]["marker"] = 999
    changed = b"\n".join(canonical_bytes(value) for value in lines) + b"\n"
    members[JOURNAL] = changed
    root = load_root(members)
    for entry in root["content"]["run"]["entries"]:
        if entry["path"] == JOURNAL:
            entry["digest"] = Sha256Digest.from_bytes(changed).value
            entry["size"] = len(changed)
    store_root(members, root)
    corrupt = write_members(tmp_path / "corrupt.awere-run", members)
    with pytest.raises(RunExportError, match="payload digest"):
        inspect_run_export(corrupt)

    claims = members_of(archive)
    claims_root = load_root(claims)
    claims_root["content"]["completeness"]["classification"] = "checkpoint_boundary"
    store_root(claims, claims_root)
    false_claim = write_members(tmp_path / "false-claim.awere-run", claims)
    with pytest.raises(RunExportError, match="completeness"):
        inspect_run_export(false_claim)

    # A run claimed to be restorable that holds no checkpoint is rejected as well.
    denied = members_of(archive)
    denied_root = load_root(denied)
    denied_root["content"]["completeness"]["absent_or_external"].append(
        "restorable-checkpoint"
    )
    store_root(denied, denied_root)
    with pytest.raises(RunExportError, match="completeness"):
        inspect_run_export(write_members(tmp_path / "denied.awere-run", denied))


@pytest.mark.parametrize(
    ("kind", "mutate", "message"),
    (
        ("metadata", lambda value: value.update(revision=0), "metadata revision"),
        (
            "journal_record",
            lambda value: value.update(created_at_unix_ns=-1),
            "Unix time",
        ),
        (
            "journal_record",
            lambda value: value.update(record_type="run.unknown"),
            "record type|typed content|unknown",
        ),
    ),
)
def test_every_evidence_family_rejects_redigested_typed_mutation(
    archive: Path,
    tmp_path: Path,
    kind: str,
    mutate: Callable[[dict[str, Any]], None],
    message: str,
) -> None:
    members = members_of(archive)
    root = load_root(members)
    path = next(
        value["path"]
        for value in root["content"]["run"]["entries"]
        if value["kind"] == kind
    )
    documents = [json.loads(value) for value in members[path].splitlines()]
    mutate(documents[0])
    _replace_jsonl(members, path, documents)
    changed = write_members(tmp_path / f"changed-{kind}.awere-run", members)
    with pytest.raises(RunExportError, match=message):
        inspect_run_export(changed)


def test_current_format_refuses_previous_version_and_separates_structure_from_pin(
    real: Fixture, tmp_path: Path
) -> None:
    source = tmp_path / "source.awere-run"
    created = create_run_export(real.store, source)
    assert created.document()["structurally_verified"] is True
    assert created.document()["source_storage_verified"] is True
    assert created.document()["expected_content_root"] == FrozenMap(
        {"supplied": False, "matched": None}
    )
    unpinned = inspect_run_export(source)
    assert unpinned.document()["structurally_verified"] is True
    assert unpinned.document()["source_storage_verified"] is None
    assert unpinned.document()["expected_content_root"] == FrozenMap(
        {"supplied": False, "matched": None}
    )
    pinned = inspect_run_export(source, expected_content_root=created.content_root)
    assert pinned.document()["expected_content_root"] == FrozenMap(
        {"supplied": True, "matched": True}
    )
    for malformed in ("", "SHA256:" + "0" * 64, "sha256:not-a-digest"):
        with pytest.raises(RunExportError, match="canonical SHA-256"):
            inspect_run_export(source, expected_content_root=malformed)
    with pytest.raises(RunExportError, match="expected root"):
        inspect_run_export(source, expected_content_root="sha256:" + "0" * 64)

    members = members_of(source)
    root = json.loads(members["run-export.json"])
    root["version"] = 2
    members["run-export.json"] = canonical_bytes(root)
    old = write_members(tmp_path / "previous-version.awere-run", members)
    with pytest.raises(
        RunExportError,
        match="version 2 of awere.run-export; this release reads version 1",
    ):
        inspect_run_export(old)


def test_export_is_read_only_and_failure_atomic(real: Fixture, tmp_path: Path) -> None:
    before = tree_state(real.store)
    output = tmp_path / "study.awere-run"
    report = create_run_export(real.store, output)
    assert report.source_storage_verified is True
    assert tree_state(real.store) == before

    # A store that lost an object is refused, and nothing is left behind.
    broken = real_run(tmp_path / "broken", "broken")
    with RunStore(broken.store, read_only=True) as store:
        lock = cited_object_from(store.run()[1]["lock"])
    delete_row(broken.store, lock.locator)
    failed = tmp_path / "must-not-exist.awere-run"
    with pytest.raises(
        ObjectNotFoundError, match="content-addressed object is missing"
    ):
        create_run_export(broken.store, failed)
    assert not failed.exists()
    assert not tuple(tmp_path.glob(".awere-export-*"))


def test_export_rejects_source_or_shared_destinations_through_aliases(
    real: Fixture, tmp_path: Path
) -> None:
    source_before = tree_state(real.store)
    inside = real.store / "inside.awere-run"
    with pytest.raises(RunExportError, match="outside the source"):
        create_run_export(real.store, inside)
    assert not inside.exists()
    alias = tmp_path / "store-alias"
    alias.symlink_to(real.store, target_is_directory=True)
    with pytest.raises(RunExportError, match="outside the source"):
        create_run_export(real.store, alias / "through-symlink.awere-run")
    relative = Path(real.store.name) / "objects" / ".." / "relative.awere-run"
    with pytest.raises(RunExportError, match="outside the source"):
        create_run_export(real.store, real.store.parent / relative)
    assert tree_state(real.store) == source_before


def test_publication_faults_leave_no_destination_or_source_mutation(
    real: Fixture, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source_before = tree_state(real.store)

    def exercise(name: str, inject: Callable[[pytest.MonkeyPatch], None]) -> None:
        output = tmp_path / f"{name}.awere-run"
        with monkeypatch.context() as scoped:
            inject(scoped)
            with pytest.raises((OSError, RunExportError), match="injected"):
                create_run_export(real.store, output)
        assert not output.exists()
        assert not tuple(tmp_path.glob(f".{output.name}.*.partial"))
        assert tree_state(real.store) == source_before

    def fail_creation(scoped: pytest.MonkeyPatch) -> None:
        def failed_mkstemp(*args: object, **kwargs: object) -> str:
            raise OSError("injected temporary creation failure")

        import awere.workspace as workspace

        scoped.setattr(workspace.tempfile, "mkdtemp", failed_mkstemp)

    def fail_write(scoped: pytest.MonkeyPatch) -> None:
        original = portable_construction._Exporter.write

        def failed_write(self: Any, path: Path) -> None:
            original(self, path)
            raise OSError("injected archive write failure")

        scoped.setattr(portable_construction._Exporter, "write", failed_write)

    def fail_close(scoped: pytest.MonkeyPatch) -> None:
        original = zipfile.ZipFile.close
        failed = False

        def failed_close(self: zipfile.ZipFile) -> None:
            nonlocal failed
            original(self)
            if not failed and self.mode == "w":
                failed = True
                raise OSError("injected archive close failure")

        scoped.setattr(zipfile.ZipFile, "close", failed_close)

    def link_then_fail(scoped: pytest.MonkeyPatch) -> None:
        original = os.link

        def failed_link(source: Any, destination: Any, *args: Any, **kwargs: Any):
            original(source, destination, *args, **kwargs)
            raise OSError("injected post-link failure")

        scoped.setattr(portable_publication.os, "link", failed_link)

    def fail_post_link_fsync(scoped: pytest.MonkeyPatch) -> None:
        original = portable_publication._fsync_directory
        failed = False

        def failed_fsync(models: Any, path: Path) -> None:
            nonlocal failed
            if not failed:
                failed = True
                raise OSError("injected directory fsync failure")
            original(models, path)

        scoped.setattr(portable_publication, "_fsync_directory", failed_fsync)

    def fail_temporary_unlink(scoped: pytest.MonkeyPatch) -> None:
        original = os.unlink
        failed = False

        def failed_unlink(path: Any, *args: Any, **kwargs: Any):
            nonlocal failed
            if not failed and str(path).endswith(".partial"):
                failed = True
                raise OSError("injected temporary unlink failure")
            return original(path, *args, **kwargs)

        scoped.setattr(portable_publication.os, "unlink", failed_unlink)

    for name, inject in (
        ("create-failure", fail_creation),
        ("write-failure", fail_write),
        ("close-failure", fail_close),
        ("link-failure", link_then_fail),
        ("fsync-failure", fail_post_link_fsync),
        ("unlink-failure", fail_temporary_unlink),
    ):
        exercise(name, inject)

    success = tmp_path / "success.awere-run"
    create_run_export(real.store, success)
    assert success.is_file()
    inspect_run_export(success)
    assert tree_state(real.store) == source_before


def test_publication_never_removes_preexisting_or_racing_destination(
    real: Fixture, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    existing = tmp_path / "existing.awere-run"
    existing.write_bytes(b"caller-owned-before-export")
    with pytest.raises(RunExportError, match="already exists"):
        create_run_export(real.store, existing)
    assert existing.read_bytes() == b"caller-owned-before-export"
    with pytest.raises(RunExportError, match="already exists"):
        create_checkpoint_file(real.store, "cp-1-1", existing)

    racing = tmp_path / "racing.awere-run"

    def caller_wins_link(source: Any, destination: Any, *args: Any, **kwargs: Any):
        Path(destination).write_bytes(b"caller-owned-race")
        raise FileExistsError("injected racing destination")

    monkeypatch.setattr(portable_publication.os, "link", caller_wins_link)
    with pytest.raises(RunExportError, match="cleanup could not be proven"):
        create_run_export(real.store, racing)
    assert racing.read_bytes() == b"caller-owned-race"
    assert not tuple(tmp_path.glob(f".{racing.name}.*.partial"))


def test_export_uses_one_consistent_sqlite_read_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixture = paused_run(tmp_path / "consistent", "consistent")
    with LocalStorage(fixture.store, read_only=True) as storage:
        (stream,) = storage.journal.list_streams()
        cut = stream.record_count
        stream_id = stream.stream_id
    writer_started = threading.Event()
    writer_finished = threading.Event()
    original = LocalJournalStore.list_streams

    def interleaved_list(self: LocalJournalStore):
        summaries = original(self)
        writer_started.set()
        assert writer_finished.wait(5)
        return summaries

    monkeypatch.setattr(LocalJournalStore, "list_streams", interleaved_list)

    def writer() -> None:
        assert writer_started.wait(5)
        with RunStore(fixture.store) as store:
            store.update_run({"generation": "after-export-cut"})
            store.append(
                stream_id.value.removeprefix("journal:"),
                [Record(RESUMED, {"from": "pause"})],
            )
        writer_finished.set()

    thread = threading.Thread(target=writer)
    thread.start()
    archive = tmp_path / "consistent.awere-run"
    create_run_export(fixture.store, archive)
    thread.join(5)
    assert not thread.is_alive()

    members = members_of(archive)
    run_record = next(
        json.loads(line)
        for line in members["run/metadata.jsonl"].splitlines()
        if json.loads(line)["kind"] == "run"
    )
    assert "generation" not in run_record["payload"]
    assert load_root(members)["content"]["counts"]["journal_records"] == cut
    with LocalStorage(fixture.store, read_only=True) as storage:
        current = storage.metadata.get(MetadataKind.RUN, RunId("consistent"))
        assert current is not None
        assert current.payload["generation"] == "after-export-cut"
        assert storage.journal.list_streams()[0].record_count == cut + 1


def test_truncation_substitution_missing_objects_and_unsafe_members_fail(
    real: Fixture, archive: Path, tmp_path: Path
) -> None:
    other = paged_run(tmp_path / "other", "other")
    second = tmp_path / "second.awere-run"
    create_run_export(other.store, second)
    truncated = tmp_path / "truncated.awere-run"
    truncated.write_bytes(archive.read_bytes()[: archive.stat().st_size // 2])
    with pytest.raises(RunExportError, match="truncated|malformed"):
        inspect_run_export(truncated)

    first_members = members_of(archive)
    metadata_path = "run/metadata.jsonl"
    first_members[metadata_path] = members_of(second)[metadata_path]
    substituted = write_members(tmp_path / "substituted.awere-run", first_members)
    with pytest.raises(RunExportError, match="size differs|digest differs"):
        inspect_run_export(substituted)

    missing_members = members_of(archive)
    object_path = next(name for name in missing_members if name.startswith("objects/"))
    del missing_members[object_path]
    missing = write_members(tmp_path / "missing.awere-run", missing_members)
    with pytest.raises(RunExportError, match="member is absent"):
        inspect_run_export(missing)

    unsafe_members = members_of(archive)
    unsafe_members["../escape"] = b"not allowed"
    unsafe = write_members(tmp_path / "unsafe.awere-run", unsafe_members)
    with pytest.raises(RunExportError, match="unsafe"):
        inspect_run_export(unsafe)
    assert "runs" not in inspect_run_export(archive).counts


def test_credentials_never_reach_the_archive_and_branches_share_objects(
    real: Fixture, tmp_path: Path
) -> None:
    # A failing component leaks its granted credential into its message and stderr;
    # the journal and the archive hold the redacted text and never the value.
    spec: dict[str, Any] = {
        "format": "awere.run-spec",
        "version": 1,
        "components": {"fault": {"path": "fault"}},
        "instances": {
            "fault": {
                "component": "fault",
                "config": {},
                "launch": {"launcher": "local"},
                "credentials": {"token": "token"},
                "allow_insecure_credentials": True,
            }
        },
        "options": {"isolation": "debug", "end": {"logical_end": "5"}},
    }
    spec["credential_identities"] = {
        "token": {"use": "insecure_plaintext", "scope": "external-resource"}
    }
    result = asyncio.run(
        run_local(
            spec,
            sdk_resolver(),
            tmp_path / "credential",
            run_id="credential-run",
            seed=1,
            engineering=AttemptEngineering(backoff_base=0.0),
            options=AttemptOptions(credentials={"token": CREDENTIAL}),
        )
    )
    assert result.hold is not None and result.state == "stopped"
    archive = tmp_path / "credential.awere-run"
    # Exporting stored stderr requires an explicit plaintext override.
    with pytest.raises(
        RunExportError, match="host log requires an encrypted run export"
    ):
        create_run_export(tmp_path / "credential" / "store", archive)
    with pytest.warns(Warning, match="host log, unprotected export"):
        create_run_export(
            tmp_path / "credential" / "store",
            archive,
            protection=ExportProtection(accept_unprotected=True),
        )
    raw = b"\n".join(members_of(archive).values())
    assert b"about to fail with" in raw
    assert CREDENTIAL.encode() not in raw
    assert b"token" in raw and b"<redacted>" in raw

    # A derived run's export carries the objects of its starting checkpoint, so it is
    # self-contained: the run it was derived from is not needed to verify or read it.
    cp_file = tmp_path / "mid.checkpoint"
    create_checkpoint_file(real.store, "cp-1-1", cp_file)
    child = derive_run(cp_file, tmp_path / "child", "child")
    child_only = create_run_export(child.store, tmp_path / "child.awere-run")
    assert "runs" not in child_only.counts
    assert cast(int, child_only.counts["embedded_objects"]) > 0
    assert inspect_run_export(tmp_path / "child.awere-run").content_root == (
        child_only.content_root
    )


def test_a_correctly_redigested_lineage_substitution_is_rejected(
    real: Fixture, tmp_path: Path
) -> None:
    cp_file = tmp_path / "mid.checkpoint"
    create_checkpoint_file(real.store, "cp-1-1", cp_file)
    child = derive_run(cp_file, tmp_path / "child", "child")
    child_archive = tmp_path / "child.awere-run"
    create_run_export(child.store, child_archive)
    members = members_of(child_archive)
    root = load_root(members)
    run = root["content"]["run"]
    assert run["run_id"] == "child" and run["origin"]["source_run_id"] == "run"
    run["origin"]["source_run_id"] = "substituted-run"
    store_root(members, root)
    changed = write_members(tmp_path / "changed.awere-run", members)
    with pytest.raises(RunExportError, match="origin"):
        inspect_run_export(changed)
    # A run claimed to be derived that its record says is not.
    parent_archive = tmp_path / "parent.awere-run"
    create_run_export(real.store, parent_archive)
    members = members_of(parent_archive)
    root = load_root(members)
    root["content"]["run"]["origin"] = run["origin"]
    store_root(members, root)
    with pytest.raises(RunExportError, match="origin"):
        inspect_run_export(write_members(tmp_path / "claimed.awere-run", members))


def test_export_keeps_the_sidecars_of_a_concurrent_writer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Export leaves the concurrent writer's sidecars intact.

    A fresh reader sees the commit the writer makes after export finishes.
    """
    import sqlite3

    fixture = real_run(tmp_path / "h6", "run")
    database = fixture.store / "metadata.sqlite"
    # The last connection to close removes the sidecars: a store at rest has none.
    settled = sqlite3.connect(database)
    settled.execute("SELECT count(*) FROM sqlite_master").fetchall()
    settled.close()
    assert not database.with_name("metadata.sqlite-wal").exists()
    assert not database.with_name("metadata.sqlite-shm").exists()
    writer: list[sqlite3.Connection] = []
    original = portable_construction._Exporter.write

    def write_then_open_a_writer(self: Any, path: Path) -> Any:
        report = original(self, path)
        connection = sqlite3.connect(database, isolation_level=None)
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("SELECT count(*) FROM sqlite_master").fetchall()
        writer.append(connection)
        return report

    monkeypatch.setattr(
        portable_construction._Exporter, "write", write_then_open_a_writer
    )
    try:
        create_run_export(fixture.store, tmp_path / "h6.awere-run")
        connection = writer[0]
        connection.execute("CREATE TABLE concurrent_commit(x)")
        connection.execute("INSERT INTO concurrent_commit VALUES (1)")
        reader = sqlite3.connect(database)
        try:
            assert reader.execute(
                "SELECT count(*) FROM concurrent_commit"
            ).fetchone() == (1,)
        finally:
            reader.close()
        assert database.with_name("metadata.sqlite-wal").stat().st_size > 0
    finally:
        for connection in writer:
            connection.close()
