"""Synthetic version refusals replace release-specific binary fixtures."""

from __future__ import annotations

import json
import sqlite3
import zipfile
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

import pytest

from awere.attempt.checkpoints import Checkpoint
from awere.attempt.snapshots import read_document
from awere.attempt.specdoc import spec_from_document
from awere.attempt.store import RunStore
from awere.base.canonical import JsonValue, canonical_bytes
from awere.base.launch.bootstrap import parse_bootstrap
from awere.base.lock.manifest import Manifest
from awere.base.refusal import Refused
from awere.base.schema import SchemaDocumentError, schema_from_value
from awere.base.versions import find_version_error, version_fix, version_message
from awere.component_conformance import ScenarioFault
from awere.evidence import open_evidence
from awere.export.checkpoint_file import open_checkpoint_file
from awere.lock.lock import Lock
from awere.lock.runspec import RunSpec
from awere.package.scenario import check_head as _check_head
from awere.runs.support import version_refusal
from awere.schedule.engine import Scheduler
from awere.storage import LocalStorage
from awere.storage.record_roles import require_version, validate_document

VERSIONS = (0, 2, 7, 99, True, "1", None)


@pytest.mark.parametrize(
    ("format_id", "version", "reads"),
    [
        ("awere.experiment", 0, "1"),
        ("awere.run-export", 99, "1"),
        ("awere.host-protocol", "2.0", "1.0"),
    ],
)
def test_version_message_does_not_infer_a_writer_release(
    format_id: str, version: object, reads: str
) -> None:
    assert version_message(format_id, version) == (
        f"version {version} of {format_id}; this release reads version {reads}."
    )


@pytest.mark.parametrize(
    ("format_id", "version", "section"),
    [
        ("awere.run-spec", 1, "S6A"),
        ("awere.change-set", 1, "S10"),
        ("awere.conformance-scenario", 1, "S2"),
        ("awere.manifest", 1, "S2"),
        ("awere.experiment", 1, "S7 7.4.1"),
    ],
)
def test_authored_version_fixes_name_what_to_write(
    format_id: str, version: int, section: str
) -> None:
    fix = version_fix(format_id)
    assert f"write {format_id} version {version}" in fix and section in fix


def test_release_manifest_version_refusal_retains_its_command_fix(
    tmp_path: Path,
) -> None:
    from awere.release.manifest import read_manifest

    (tmp_path / "awere-release.json").write_text(
        '{"format":"awere.release","version":99}'
    )
    with pytest.raises(Refused) as refused:
        read_manifest(tmp_path)
    assert refused.value.refusal.code == "version_unsupported"
    assert refused.value.refusal.fix == (
        "write awere-release.json as an awere.release version 1 manifest (S2 2.3.1)"
    )


READERS: tuple[tuple[str, Callable[[Any], object]], ...] = (
    ("awere.manifest", Manifest.from_document),
    ("awere.run-spec", RunSpec.from_document),
    ("awere.lock", Lock.from_document),
    ("awere.schedule-spec", spec_from_document),
    ("awere.checkpoint", Checkpoint.from_document),
    (
        "awere.framework-state",
        lambda value: Scheduler.from_state(cast(Any, None), value),
    ),
    ("awere.snapshot", lambda value: read_document(canonical_bytes(value))),
    ("awere.bootstrap", lambda value: parse_bootstrap(canonical_bytes(value))),
)


@pytest.mark.parametrize("format_id,reader", READERS)
@pytest.mark.parametrize("version", VERSIONS)
def test_document_readers_share_one_version_refusal(
    format_id: str,
    reader: Callable[[Any], object],
    version: object,
) -> None:
    value = {"format": format_id, "version": version}
    with pytest.raises(Exception) as caught:
        reader(value)
    marked = find_version_error(caught.value)
    assert marked is not None, str(caught.value)
    assert getattr(marked, "code", None) == "version_unsupported"
    refusal = version_refusal(caught.value, "reading")
    assert refusal is not None
    assert refusal.refusal.code == "version_unsupported"
    assert refusal.refusal.why == version_message(format_id, version)
    assert refusal.refusal.fix == version_fix(format_id)


EARLIER_HEADERS = json.loads(
    (Path(__file__).parents[2] / "spec/vectors/a3-reader-refusals.json").read_bytes()
)["earlier_document_headers"]


@pytest.mark.parametrize(
    "case", EARLIER_HEADERS, ids=lambda case: case["document"]["format"]
)
def test_removed_document_versions_are_refused(case: dict[str, Any]) -> None:
    from awere.experiment.directory import check_descriptor
    from awere.export.references import check_origin_shape

    document = case["document"]
    format_id = document["format"]
    readers = dict(READERS) | {
        "awere.conformance-scenario": _check_head,
        "awere.origin": check_origin_shape,
        "awere.experiment": lambda value: check_descriptor(
            Path("experiment.json"), value
        ),
    }
    with pytest.raises(Exception) as caught:
        readers[format_id](document)
    error = caught.value
    if isinstance(error, Refused):
        code, fix = error.refusal.code, error.refusal.fix
    else:
        marked = find_version_error(error) or error
        code, fix = getattr(marked, "code"), getattr(marked, "fix")
    assert code == case["expected"]
    if "fix" in case:
        assert fix == case["fix"]
        return
    reads = case["reads"]
    assert f"this release reads only version {reads}" in fix
    assert "read the data with the release that wrote it" in fix


@pytest.mark.parametrize("version", VERSIONS)
def test_schema_language_identity_and_version_are_checked_first(
    version: object,
) -> None:
    with pytest.raises(SchemaDocumentError) as caught:
        schema_from_value(
            cast(JsonValue, {"format": "awere.schema", "format_version": version})
        )  # type: ignore[dict-item]
    assert find_version_error(caught.value) is not None
    assert caught.value.reason == version_message("awere.schema", version)  # type: ignore[attr-defined]


@pytest.mark.parametrize(
    "format_id", ["awere-schema-1", "awere-schema-2", "awere-schema-3", "elsewhere"]
)
def test_schema_readers_refuse_every_other_language(format_id: str) -> None:
    with pytest.raises(SchemaDocumentError) as caught:
        schema_from_value({"format": format_id, "format_version": 1})
    assert find_version_error(caught.value) is None
    assert caught.value.pointer == "/format"
    assert "not an awere.schema document" in caught.value.reason


@pytest.mark.parametrize("version", VERSIONS)
def test_scenarios_share_the_version_refusal(version: object) -> None:
    with pytest.raises(ScenarioFault) as caught:
        _check_head(
            cast(
                dict[str, JsonValue],
                {"format": "awere.conformance-scenario", "version": version},
            )
        )  # type: ignore[dict-item]
    assert caught.value.code == "version_unsupported"  # type: ignore[attr-defined]
    assert caught.value.why == version_message("awere.conformance-scenario", version)  # type: ignore[attr-defined]


@pytest.mark.parametrize("version", (2, 13, 14, 99))
def test_working_store_versions_share_the_refusal(tmp_path: Path, version: int) -> None:
    with LocalStorage(tmp_path):
        pass
    with sqlite3.connect(tmp_path / "metadata.sqlite") as database:
        database.execute("UPDATE store_layout SET version = ?", (version,))
    with pytest.raises(Refused) as caught:
        RunStore(tmp_path, read_only=True)
    assert caught.value.refusal.code == "version_unsupported"  # type: ignore[attr-defined]
    assert caught.value.refusal.why == version_message("awere.store-layout", version)  # type: ignore[attr-defined]


@pytest.mark.parametrize(
    "record_type",
    [
        "run.attempt_started",
        "run.committed",
        "run.rejected",
        "run.framework_event",
        "run.network",
    ],
)
def test_a_journal_record_reads_only_its_current_version(record_type: str) -> None:
    current = 1
    require_version(record_type, current)
    for version in (current - 1, current + 1):
        with pytest.raises(ValueError, match=f"reads version {current}"):
            require_version(record_type, version)


@pytest.mark.parametrize(
    "record_type", ["run.committed", "run.evidence", "run.attempt_started"]
)
@pytest.mark.parametrize("version", VERSIONS)
def test_journal_versions_are_checked_before_payload(
    record_type: str, version: Any
) -> None:
    with pytest.raises(ValueError) as caught:
        require_version(record_type, version)
    assert find_version_error(caught.value) is not None


@pytest.mark.parametrize(
    "kind,format_id",
    [
        ("checkpoint", "awere.checkpoint"),
        ("snapshot", "awere.snapshot"),
        ("framework-state", "awere.framework-state"),
    ],
)
@pytest.mark.parametrize("version", VERSIONS)
def test_owned_document_versions_are_checked_before_object_closure(
    kind: str, format_id: str, version: object
) -> None:
    with pytest.raises(ValueError) as caught:
        validate_document(kind, {"format": format_id, "version": version})
    assert find_version_error(caught.value) is not None
    assert str(caught.value) == version_message(format_id, version)


@pytest.mark.parametrize(
    "format_id,root",
    [
        ("awere.run-export", "run-export.json"),
        ("awere.checkpoint-file", "checkpoint-file.json"),
    ],
)
@pytest.mark.parametrize("version", VERSIONS)
def test_container_versions_are_refused_before_content_is_interpreted(
    tmp_path: Path, format_id: str, root: str, version: object
) -> None:
    path = tmp_path / "other-version.zip"
    with zipfile.ZipFile(path, "w") as container:
        info = zipfile.ZipInfo(root)
        info.external_attr = 0o100600 << 16
        container.writestr(
            info,
            canonical_bytes(
                {
                    "format": format_id,
                    "version": version,
                    "creation": {},
                    "content": {},
                    "content_root": "unused",
                }
            ),
        )
    with pytest.raises(ValueError) as caught:
        if format_id == "awere.run-export":
            open_evidence(path)
        else:
            with open_checkpoint_file(path):
                pass
    assert find_version_error(caught.value) is not None
    refusal = version_refusal(caught.value, "reading")
    assert refusal is not None and refusal.refusal.why == version_message(
        format_id, version
    )


@pytest.mark.parametrize("version", VERSIONS)
def test_sdk_state_versions_are_refused(version: object) -> None:
    """The SDK state reader refuses versions outside its registry."""
    from awere_sdk._engine import _State
    from awere_sdk._versions import version_message as sdk_version_message

    with pytest.raises(ValueError) as caught:
        _State.from_document(
            {"format": "awere.sdk-state", "version": version}, cast(Any, None)
        )
    assert find_version_error(caught.value) is not None
    assert str(caught.value) == sdk_version_message("awere.sdk-state", version)
    assert "reads version 1" in str(caught.value)
    assert "rerun" in getattr(caught.value, "fix")


@pytest.mark.parametrize("version", VERSIONS)
def test_origin_versions_are_refused(version: object) -> None:
    from awere.export.references import check_origin_shape

    with pytest.raises(ValueError) as caught:
        check_origin_shape({"format": "awere.origin", "version": version})
    assert find_version_error(caught.value) is not None


@pytest.mark.parametrize("version", VERSIONS)
def test_experiment_export_versions_are_refused(
    tmp_path: Path, version: object
) -> None:
    from awere.export.experiment_export import ExperimentExport

    path = tmp_path / "experiment.awere-exp"
    with zipfile.ZipFile(path, "w") as container:
        info = zipfile.ZipInfo("experiment-export.json")
        info.external_attr = 0o100600 << 16
        container.writestr(
            info,
            canonical_bytes({"format": "awere.experiment-export", "version": version}),
        )
    with pytest.raises(ValueError) as caught:
        ExperimentExport(path)
    assert find_version_error(caught.value) is not None
    refusal = version_refusal(caught.value, "reading")
    assert refusal is not None and refusal.refusal.why == version_message(
        "awere.experiment-export", version
    )


@pytest.mark.parametrize("version", VERSIONS)
def test_sealed_envelope_versions_are_refused_without_a_key(
    tmp_path: Path, version: object
) -> None:
    from awere.export.sealing import _ENVELOPE_FIELDS, read_envelope

    path = tmp_path / "sealed.awere-run"
    document = dict.fromkeys(_ENVELOPE_FIELDS)
    document.update(format="awere.sealed-export", version=version)
    with zipfile.ZipFile(path, "w") as container:
        info = zipfile.ZipInfo("envelope.json")
        info.external_attr = 0o100600 << 16
        container.writestr(info, canonical_bytes(document))
    with zipfile.ZipFile(path) as container, pytest.raises(ValueError) as caught:
        read_envelope(
            container,
            {info.filename: info for info in container.infolist()},
            "awere.run-export",
            1,
            ValueError,
        )
    assert find_version_error(caught.value) is not None
    assert str(caught.value) == version_message("awere.sealed-export", version)


@pytest.mark.parametrize(
    "root,format_id",
    [
        ("manifest.json", "awere.run-export"),
        ("checkpoint.json", "awere.checkpoint-file"),
    ],
)
def test_unsupported_root_names_are_unknown_files(
    tmp_path: Path, root: str, format_id: str
) -> None:
    from awere.runs.support import source_kind

    path = tmp_path / "old.zip"
    with zipfile.ZipFile(path, "w") as container:
        info = zipfile.ZipInfo(root)
        info.external_attr = 0o100600 << 16
        container.writestr(info, canonical_bytes({"format": format_id, "version": 7}))
    with pytest.raises(Refused) as caught:
        source_kind(path)
    assert caught.value.refusal.code == "file_unknown"


@pytest.mark.parametrize("version", VERSIONS)
def test_workspace_marker_versions_are_refused_without_changing_scratch(
    tmp_path: Path, version: object
) -> None:
    from awere.workspace import OwnedWorkspace

    scratch = tmp_path / ".awere-scratch-other-version"
    scratch.mkdir()
    marker = scratch / ".awere-owner.json"
    document = canonical_bytes({"format": "awere.workspace-owner", "version": version})
    marker.write_bytes(document)
    with pytest.raises(Refused) as caught:
        OwnedWorkspace.reclaim(tmp_path)
    assert caught.value.refusal.code == "version_unsupported"
    assert caught.value.refusal.why == version_message("awere.workspace-owner", version)
    assert find_version_error(caught.value) is not None
    assert marker.read_bytes() == document
    assert list(tmp_path.iterdir()) == [scratch]


@pytest.mark.parametrize("format_id,reader", READERS)
@pytest.mark.parametrize(
    "header",
    [
        {},
        {"format": "elsewhere", "version": 7},
        {"version": 7},
        {"format": None, "version": 7},
    ],
)
def test_format_errors_are_not_version_refusals(format_id, reader, header):
    with pytest.raises(Exception) as caught:
        reader(header)
    assert find_version_error(caught.value) is None
    assert "version" not in str(caught.value).lower()


@pytest.mark.parametrize("format_id,reader", READERS)
def test_missing_version_is_a_member_error(format_id, reader):
    with pytest.raises(Exception) as caught:
        reader({"format": format_id})
    assert find_version_error(caught.value) is None
    assert "missing" in str(caught.value).lower()


def test_current_origin_fields_are_exact():
    version = 1
    from awere.export.references import check_origin_shape
    from awere.runs.views import Origin

    record = {
        "format": "awere.origin",
        "version": version,
        "source_checkpoint": "sha256:" + "a" * 64,
        "source_run_id": "20261025T001545-ne3cz60z-six",
        "source_lock_digest": "sha256:" + "b" * 64,
        "cut": {},
        "change_set": [],
        "source_export_root": None,
        "start_checkpoint": {"content_digest": "sha256:" + "c" * 64, "name": "start"},
    }
    record["source_checkpoint_object"] = {
        "scheme": "awere-object",
        "locator": record["source_checkpoint"],
        "digest": record["source_checkpoint"],
        "media_type": "application/vnd.awere.checkpoint+json",
        "size": 100,
    }
    assert check_origin_shape(record)["version"] == version
    origin = Origin._of(record)
    assert origin.version == version and "randomness" not in origin.to_document()
    with pytest.raises(ValueError, match="fields are not exact") as caught:
        check_origin_shape({**record, "randomness": "inherited"})
    assert find_version_error(caught.value) is None


@pytest.mark.parametrize(
    "format_id,member",
    [
        ("awere.run-export", "run-export.json"),
        ("awere.checkpoint-file", "checkpoint-file.json"),
    ],
)
def test_export_format_reads_current_roots_and_rejects_missing_format(
    tmp_path, format_id, member
):
    from awere.export.identify import export_format

    path = tmp_path / "export.zip"

    def write(root, value):
        with zipfile.ZipFile(path, "w") as container:
            container.writestr(root, canonical_bytes(value))

    write(member, {"format": format_id, "version": 1})
    assert export_format(path) == format_id
    if member == "checkpoint-file.json":
        for value in ({"version": 1}, {"format": 4}):
            write(member, value)
            with pytest.raises(ValueError, match="declares no format"):
                export_format(path)
    write("other.json", {})
    with pytest.raises(ValueError, match="pass a file written by"):
        export_format(path)


@pytest.mark.parametrize(
    "format_id,reader",
    [
        ("awere.run-export", open_evidence),
        ("awere.checkpoint-file", open_checkpoint_file),
    ],
)
@pytest.mark.parametrize("keyed", [False, True])
def test_sealed_container_header_is_checked_with_or_without_key(
    tmp_path, format_id, reader, keyed
):
    from awere.export.sealing import _ENVELOPE_FIELDS
    from awere.values.keys import ExportKey, LocalKeyBindings

    path = tmp_path / "sealed.zip"
    cases: list[tuple[int, Any]] = [(1, version) for version in (0, 2, 7, "1", None)]
    for envelope, refused in cases:
        document = dict.fromkeys(_ENVELOPE_FIELDS)
        document.update(
            format="awere.sealed-export",
            version=envelope,
            container={"format": format_id, "version": refused},
        )
        with zipfile.ZipFile(path, "w") as container:
            info = zipfile.ZipInfo("envelope.json")
            info.external_attr = 0o100600 << 16
            container.writestr(info, canonical_bytes(document))
        key = (
            ExportKey("k", LocalKeyBindings({"k": lambda: "5e" * 32}))
            if keyed
            else None
        )
        with pytest.raises(ValueError) as caught:
            with reader(
                path,
                key=("5e" * 32 if keyed else None)
                if format_id == "awere.run-export"
                else key,
            ):
                pass
        assert str(find_version_error(caught.value)) == version_message(
            format_id, refused
        )


@pytest.mark.parametrize(
    "root,format_id",
    [
        ("manifest.json", "awere.run-export"),
        ("checkpoint.json", "awere.checkpoint-file"),
    ],
)
@pytest.mark.parametrize(
    "header",
    [
        {"format": "elsewhere", "version": 7},
        {"format": "elsewhere", "version": 1},
        {"version": 7},
        {"format": None, "version": 7},
        {},
    ],
)
def test_legacy_root_names_do_not_make_foreign_formats_version_errors(
    tmp_path, root, format_id, header
):
    from awere.export.identify import export_format

    path = tmp_path / "foreign.zip"
    with zipfile.ZipFile(path, "w") as container:
        info = zipfile.ZipInfo(root)
        info.external_attr = 0o100600 << 16
        container.writestr(info, canonical_bytes(header))
    for read in (
        export_format,
        open_evidence if format_id == "awere.run-export" else open_checkpoint_file,
    ):
        with pytest.raises(ValueError) as caught:
            result = read(path)
            if read is not export_format:
                with cast(Any, result):
                    pass
        assert find_version_error(caught.value) is None
        assert "version" not in str(caught.value)
        if read is export_format:
            assert "file is neither a run export nor a checkpoint file" in str(
                caught.value
            )
        else:
            assert f"not an {format_id} document" in str(caught.value)


@pytest.mark.parametrize(
    "root,format_id",
    [
        ("manifest.json", "awere.run-export"),
        ("checkpoint.json", "awere.checkpoint-file"),
    ],
)
@pytest.mark.parametrize("present", [False, True])
def test_legacy_root_names_do_not_make_missing_or_current_versions_unsupported(
    tmp_path, root, format_id, present
):
    from awere.export.identify import export_format

    path = tmp_path / "legacy.zip"
    header = {"format": format_id}
    if present:
        header["version"] = 1
    with zipfile.ZipFile(path, "w") as container:
        info = zipfile.ZipInfo(root)
        info.external_attr = 0o100600 << 16
        container.writestr(info, canonical_bytes(header))
    for read in (
        export_format,
        open_evidence if format_id == "awere.run-export" else open_checkpoint_file,
    ):
        with pytest.raises(ValueError) as caught:
            result = read(path)
            if read is not export_format:
                with cast(Any, result):
                    pass
        assert find_version_error(caught.value) is None
        if read is export_format:
            assert "file is neither a run export nor a checkpoint file" in str(
                caught.value
            )
        elif not present:
            assert "missing required member /version" in str(caught.value)
        else:
            assert "this release reads" not in str(caught.value)


def test_missing_workspace_marker_version_is_unclaimed_and_unchanged(tmp_path):
    from awere.workspace import OwnedWorkspace

    scratch = tmp_path / ".awere-scratch-unclaimed"
    scratch.mkdir()
    marker = scratch / ".awere-owner.json"
    data = canonical_bytes({"format": "awere.workspace-owner"})
    marker.write_bytes(data)
    reclaimed, residuals = OwnedWorkspace.reclaim(tmp_path)
    assert not reclaimed and not residuals
    assert marker.read_bytes() == data


@pytest.mark.parametrize("keyed", [False, True])
@pytest.mark.parametrize("format_id", ["awere.run-export", "awere.checkpoint-file"])
def test_retired_sealed_shape_reports_its_version(tmp_path, format_id, keyed):
    from awere.export.sealing import _ENVELOPE_FIELDS
    from awere.values.keys import ExportKey, LocalKeyBindings

    path = tmp_path / "old-shape.zip"
    header = dict.fromkeys(_ENVELOPE_FIELDS)
    header.pop("tags")
    header.update(
        format="awere.sealed-export",
        version=0,
        labels=[],
        container={"format": format_id, "version": 7},
    )
    with zipfile.ZipFile(path, "w") as container:
        info = zipfile.ZipInfo("envelope.json")
        info.external_attr = 0o100600 << 16
        container.writestr(info, canonical_bytes(header))
    with pytest.raises(ValueError, match="version 0 of awere.sealed-export") as caught:
        if format_id == "awere.run-export":
            opened = open_evidence(path, key="5e" * 32 if keyed else None)
        else:
            key = (
                ExportKey("k", LocalKeyBindings({"k": lambda: "5e" * 32}))
                if keyed
                else None
            )
            opened = open_checkpoint_file(path, key)
        with opened:
            pass
    assert find_version_error(caught.value) is not None


@pytest.mark.parametrize("version", [1, 2])
def test_working_store_identity_is_checked_before_version(tmp_path, version):
    from awere.values.errors import StoreLayoutError

    with LocalStorage(tmp_path):
        pass
    with sqlite3.connect(tmp_path / "metadata.sqlite") as database:
        database.execute(
            "UPDATE store_layout SET layout_id = ?, version = ?", ("elsewhere", version)
        )
    database.close()
    with pytest.raises(
        StoreLayoutError, match="not an awere.store-layout document"
    ) as caught:
        LocalStorage(tmp_path)
    assert find_version_error(caught.value) is None
    assert "version" not in str(caught.value)


@pytest.mark.parametrize("version", [1, 12])
def test_a_legacy_migration_table_does_not_declare_the_current_store_format(
    tmp_path, version
):
    from awere.values.errors import StoreLayoutError

    with sqlite3.connect(tmp_path / "metadata.sqlite") as database:
        database.execute("CREATE TABLE schema_migrations (version INTEGER)")
        database.execute("INSERT INTO schema_migrations VALUES (?)", (version,))
    database.close()
    before = (tmp_path / "metadata.sqlite").read_bytes()
    with pytest.raises(
        StoreLayoutError, match="not an awere.store-layout document"
    ) as caught:
        LocalStorage(tmp_path)
    assert find_version_error(caught.value) is None
    assert (tmp_path / "metadata.sqlite").read_bytes() == before
