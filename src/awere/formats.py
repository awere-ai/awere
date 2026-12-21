"""Registry of the serialized formats and wire protocols of the reference implementation.

The registry is internal. It names every format that AWERE writes or reads, its
current version, the version at the last release tag, its format class
(specification S0 section 0.3), its encoding (S1 section 1.6), the versions
the in-tree readers accept and the owning module. `spec/formats.md` is generated from it,
without the module, because the specification does not cite internal paths. The
format-to-module table in `notes/ARCHITECTURE.md` is generated from the same registry:

    python -m awere.formats spec/formats.md
    python -m awere.formats --modules notes/ARCHITECTURE.md

Current versions are never written here. Each entry references the constant that
the owning module uses, and the constant is imported only while rendering, so this
module adds no import edge to the production module graph.
"""

from __future__ import annotations

import importlib
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path


class FormatClass(StrEnum):
    """Format class of a format (specification S0 section 0.3)."""

    EVIDENCE = "evidence"
    OPERATIONAL = "operational"


class Group(StrEnum):
    """Table in which a format is listed."""

    FORMAT = "format"
    RECORD = "record"


NEW = "new"
"""`released` value of a format that did not exist at the last release tag."""


@dataclass(frozen=True, slots=True)
class Constant:
    """Reference to a module-level value, resolved only when rendering.

    Attributes:
        module: Importable module that owns the value.
        name: Attribute name, optionally dotted (for example `TEXT_CODEC.version`).
        role: Optional qualifier rendered after the value.
    """

    module: str
    name: str
    role: str = ""

    @property
    def path(self) -> str:
        """Reference in `module:name` form."""
        return f"{self.module}:{self.name}"

    def value(self) -> object:
        """Import the owning module and return the referenced value."""
        value: object = importlib.import_module(self.module)
        for part in self.name.split("."):
            value = getattr(value, part)
        return value

    def plain(self) -> str:
        """Value without qualifier; protocol versions render as `major.minor`."""
        value = self.value()
        return str(getattr(value, "text", value))

    def text(self) -> str:
        """Rendered value, followed by the qualifier when there is one."""
        rendered = self.plain()
        return f"{rendered} ({self.role})" if self.role else rendered


_FAR = 99
"""Distance reported for versions that are not comparable or far apart."""


def _version_parts(version: str) -> tuple[int, ...]:
    return tuple(map(int, version.split(".")))


def _steps(released: str, current: str) -> int:
    """Number of version steps from `released` to `current` (see `release_gaps`)."""
    try:
        old = _version_parts(released)
        new = _version_parts(current)
    except ValueError:
        return _FAR
    if len(old) == 1 and len(new) == 1:
        return abs(new[0] - old[0])
    if len(old) != 2 or len(new) != 2:
        return _FAR
    if new[0] == old[0]:
        return abs(new[1] - old[1])
    if new[0] == old[0] + 1 and new[1] == 0:
        return 1
    return _FAR


@dataclass(frozen=True, slots=True)
class Format:
    """One serialized format or wire protocol.

    Attributes:
        title: Human-readable name.
        identifier: Format identifier written into the object, or a reference
            to the constant holding it.
        versions: Constants holding the version(s) current writers produce.
            Empty when the format has no single version; `version_text` then
            explains how versions are carried.
        format_class: Evidence or operational (S0 section 0.3).
        encoding: Encoding for this format (S1 section 1.6), or `n/a`.
        reads: Versions the in-tree readers accept. Text items state verified
            reader behavior; constants render their current value.
        owner: Module that writes and reads the format.
        group: Table in which the format is listed.
        version_text: Version cell used when `versions` is empty.
        released: Version of each constant in `versions` at the last release tag
            (S0 section 0.2), as text (`13`, `10.11`), or `new` for a format
            that did not exist then. Updated at each release tag. Empty before the
            first public release or when `versions` is empty.
        new_start: Version a `new` format starts at: 1, or higher only where an
            earlier maintenance release already used the lower versions.
        retired_from: Last published version of a retired format.
        released_text: Previous-release cell for a format owned outside the runtime.
    """

    title: str
    identifier: str | Constant
    versions: tuple[Constant, ...]
    format_class: FormatClass
    encoding: str
    reads: tuple[str | Constant, ...]
    owner: str
    group: Group
    version_text: str = ""
    released: tuple[str, ...] = ()
    new_start: int = 1
    retired_from: str = ""
    released_text: str = ""

    def identifier_text(self) -> str:
        """Rendered format identifier."""
        if isinstance(self.identifier, Constant):
            return str(self.identifier.value())
        return self.identifier

    def version_cell(self) -> str:
        """Rendered current version(s)."""
        if not self.versions:
            return self.version_text
        ordered = sorted(
            self.versions,
            key=lambda item: _version_parts(item.plain()),
        )
        return ", ".join(dict.fromkeys(item.text() for item in ordered))

    def released_cell(self) -> str:
        """Rendered version(s) at the last release tag."""
        if not self.released:
            return self.retired_from or self.released_text or "none"
        rendered: list[str] = []
        for released, constant in zip(self.released, self.versions, strict=True):
            if released == NEW and self.new_start != 1:
                released = f"{NEW} (starts at {self.new_start})"
            text = f"{released} ({constant.role})" if constant.role else released
            if text not in rendered:
                rendered.append(text)
        return ", ".join(rendered)

    def release_gaps(self) -> tuple[int, ...]:
        """Distance of each current version from its released one, in steps.

        A format new since the release must be at `new_start` (distance 0).
        Otherwise one step is one integer, one protocol minor, or the move to the
        next protocol major at minor 0; anything further apart is many steps.
        """
        if self.versions and not self.released:
            return tuple(
                0 if item.plain() in ("1", "1.0") else _FAR for item in self.versions
            )
        gaps = []
        for released, constant in zip(self.released, self.versions, strict=True):
            current = constant.plain()
            if released == NEW:
                gaps.append(0 if current == str(self.new_start) else _FAR)
            else:
                gaps.append(_steps(released, current))
        return tuple(gaps)

    def changed_since_release(self) -> bool:
        """Whether a version differs from the release or the format is new."""
        if self.retired_from or self.released_text:
            return self.released_cell() != self.version_cell()
        if not self.released:
            return True
        return any(
            released == NEW or released != constant.plain()
            for released, constant in zip(self.released, self.versions, strict=True)
        )

    def reads_cell(self) -> str:
        """Rendered reader versions."""
        cells = [
            item.text() if isinstance(item, Constant) else item for item in self.reads
        ]
        try:
            cells = sorted(cells, key=_version_parts)
        except ValueError:
            # Some reader entries describe accepted versions in prose.
            pass
        return "; ".join(dict.fromkeys(cells))

    def constants(self) -> tuple[Constant, ...]:
        """Every constant this entry references."""
        found = list(self.versions)
        if isinstance(self.identifier, Constant):
            found.append(self.identifier)
        found.extend(item for item in self.reads if isinstance(item, Constant))
        return tuple(found)


FORMATS: tuple[Format, ...] = (
    Format(
        "Run lock (contract 1.0)",
        Constant("awere.lock.lock", "LOCK_FORMAT"),
        (Constant("awere.lock.lock", "LOCK_FORMAT_VERSION"),),
        FormatClass.OPERATIONAL,
        "awere-json-1",
        (Constant("awere.lock.lock", "LOCK_FORMAT_VERSION"),),
        "awere.lock.lock",
        Group.FORMAT,
        version_text="",
    ),
    Format(
        "Component manifest (contract 1.0)",
        Constant("awere.base.lock.manifest", "MANIFEST_FORMAT"),
        (Constant("awere.base.lock.manifest", "MANIFEST_FORMAT_VERSION"),),
        FormatClass.OPERATIONAL,
        "awere-json-1",
        (Constant("awere.base.lock.manifest", "MANIFEST_FORMAT_VERSION"),),
        "awere.base.lock.manifest",
        Group.FORMAT,
        version_text="",
    ),
    Format(
        "Run spec (contract 1.0)",
        Constant("awere.base.versions", "RUN_SPEC_FORMAT"),
        (Constant("awere.base.versions", "RUN_SPEC_FORMAT_VERSION"),),
        FormatClass.OPERATIONAL,
        "awere-json-1",
        (Constant("awere.base.versions", "RUN_SPEC_FORMAT_VERSION"),),
        "awere.lock.runspec",
        Group.FORMAT,
        version_text="",
    ),
    Format(
        "Change set (contract 1.0)",
        Constant("awere.attempt.changes", "CHANGE_SET_FORMAT"),
        (Constant("awere.attempt.change_values", "CHANGE_SET_VERSION"),),
        FormatClass.OPERATIONAL,
        "awere-json-1",
        (Constant("awere.attempt.change_values", "CHANGE_SET_VERSION"),),
        "awere.runs.changes",
        Group.FORMAT,
        version_text="",
    ),
    Format(
        "Experiment descriptor",
        Constant("awere.experiment.directory", "EXPERIMENT_FORMAT"),
        (Constant("awere.experiment.directory", "EXPERIMENT_FORMAT_VERSION"),),
        FormatClass.OPERATIONAL,
        "awere-json-1",
        (Constant("awere.experiment.directory", "EXPERIMENT_FORMAT_VERSION"),),
        "awere.experiment.directory",
        Group.FORMAT,
        version_text="",
    ),
    Format(
        "Experiment index",
        Constant("awere.experiment.index", "INDEX_FORMAT"),
        (Constant("awere.experiment.index", "INDEX_VERSION"),),
        FormatClass.OPERATIONAL,
        "awere-json-1",
        (Constant("awere.experiment.index", "INDEX_VERSION"),),
        "awere.experiment.index",
        Group.FORMAT,
        version_text="",
    ),
    Format(
        "Install journal",
        Constant("awere.experiment.transaction", "JOURNAL_FORMAT"),
        (Constant("awere.experiment.transaction", "JOURNAL_VERSION"),),
        FormatClass.OPERATIONAL,
        "awere-json-1",
        (Constant("awere.experiment.transaction", "JOURNAL_VERSION"),),
        "awere.experiment.transaction",
        Group.FORMAT,
        version_text="",
    ),
    Format(
        "Command-line documents",
        "`awere.cli.<document>`",
        (Constant("awere.cli.output", "DOCUMENT_VERSION"),),
        FormatClass.OPERATIONAL,
        "JSON (not canonical)",
        ("1 (client)",),
        "awere.cli.output",
        Group.FORMAT,
        version_text="",
    ),
    Format(
        "Host bootstrap file (contract 1.0)",
        Constant("awere.base.launch.bootstrap", "BOOTSTRAP_FORMAT"),
        (Constant("awere.base.launch.bootstrap", "BOOTSTRAP_FORMAT_VERSION"),),
        FormatClass.OPERATIONAL,
        "awere-json-1",
        ("1.x",),
        "awere.base.launch.bootstrap",
        Group.FORMAT,
        version_text="",
    ),
    Format(
        "Conformance scenario",
        Constant("awere.package.scenario", "SCENARIO_FORMAT"),
        (Constant("awere.package.scenario", "SCENARIO_FORMAT_VERSION"),),
        FormatClass.OPERATIONAL,
        "awere-json-1",
        (Constant("awere.package.scenario", "SCENARIO_FORMAT_VERSION"),),
        "awere.component_conformance",
        Group.FORMAT,
        version_text="",
    ),
    Format(
        "SQLite store layout",
        "awere.store-layout",
        (Constant("awere.storage.backend.sqlite", "LAYOUT_VERSION"),),
        FormatClass.OPERATIONAL,
        "n/a",
        (Constant("awere.storage.backend.sqlite", "LAYOUT_VERSION"),),
        "awere.storage.backend.sqlite",
        Group.FORMAT,
        version_text="",
    ),
    Format(
        "Run export",
        Constant("awere.export.run_export", "RUN_EXPORT_FORMAT"),
        (Constant("awere.export.run_export", "RUN_EXPORT_VERSION"),),
        FormatClass.EVIDENCE,
        "awere-json-1",
        (Constant("awere.export.run_export", "RUN_EXPORT_VERSION"),),
        "awere.export.run_export",
        Group.FORMAT,
        version_text="",
    ),
    Format(
        "Experiment export",
        Constant("awere.export.experiment_export", "EXPERIMENT_EXPORT_FORMAT"),
        (Constant("awere.export.experiment_export", "EXPERIMENT_EXPORT_VERSION"),),
        FormatClass.EVIDENCE,
        "awere-json-1",
        (Constant("awere.export.experiment_export", "EXPERIMENT_EXPORT_VERSION"),),
        "awere.export.experiment_export",
        Group.FORMAT,
        version_text="",
    ),
    Format(
        "Verification report",
        "awere.verification-report",
        (),
        FormatClass.EVIDENCE,
        "JSON (not canonical)",
        ("1 (consumer)",),
        "awere_verify.report, awere_verify.experiment",
        Group.FORMAT,
        version_text="1",
    ),
    Format(
        "Sealed export (envelope encryption)",
        Constant("awere.export.sealing", "SEALED_EXPORT_FORMAT"),
        (Constant("awere.export.sealing", "SEALED_EXPORT_VERSION"),),
        FormatClass.EVIDENCE,
        "awere-json-1",
        (Constant("awere.export.sealing", "SEALED_EXPORT_VERSION"),),
        "awere.export.sealing",
        Group.FORMAT,
        version_text="",
    ),
    Format(
        "Run metadata record",
        "awere.run-metadata",
        (Constant("awere.values.storage", "RUN_METADATA_VERSION"),),
        FormatClass.EVIDENCE,
        "awere-json-1",
        (Constant("awere.values.storage", "RUN_METADATA_VERSION"),),
        "awere.attempt.store",
        Group.RECORD,
        version_text="",
    ),
    Format(
        "Journal record",
        "journal record, field `record_type`",
        (),
        FormatClass.EVIDENCE,
        "awere-json-1",
        ("1",),
        "awere.storage.repositories.journal",
        Group.RECORD,
        version_text="1",
    ),
    Format(
        "Journal integrity chain",
        "awere.journal-chain",
        (
            Constant(
                "awere.storage.repositories.history_index", "JOURNAL_CHAIN_VERSION"
            ),
        ),
        FormatClass.EVIDENCE,
        "awere-json-1",
        (
            Constant(
                "awere.storage.repositories.history_index", "JOURNAL_CHAIN_VERSION"
            ),
        ),
        "awere.storage.repositories.history_index",
        Group.RECORD,
        version_text="",
    ),
    Format(
        "Directory tree",
        Constant("awere.schemas.documents", "DIRECTORY_TREE_FORMAT"),
        (Constant("awere.schemas.documents", "DIRECTORY_TREE_VERSION"),),
        FormatClass.EVIDENCE,
        "awere-json-1",
        (Constant("awere.schemas.documents", "DIRECTORY_TREE_VERSION"),),
        "awere.schemas.documents",
        Group.FORMAT,
        version_text="",
    ),
    Format(
        "Replay list",
        Constant("awere.schemas.documents", "REPLAY_LIST_FORMAT"),
        (Constant("awere.schemas.documents", "REPLAY_LIST_VERSION"),),
        FormatClass.EVIDENCE,
        "awere-json-1",
        (Constant("awere.schemas.documents", "REPLAY_LIST_VERSION"),),
        "awere.schemas.documents",
        Group.FORMAT,
        version_text="",
    ),
    Format(
        "Network package",
        Constant("awere.schemas.documents", "NETWORK_PACKAGE_FORMAT"),
        (Constant("awere.schemas.documents", "NETWORK_PACKAGE_VERSION"),),
        FormatClass.OPERATIONAL,
        "awere-json-1",
        (Constant("awere.schemas.documents", "NETWORK_PACKAGE_VERSION"),),
        "awere.schemas.documents",
        Group.FORMAT,
        version_text="",
    ),
    Format(
        "Containment report",
        Constant("awere.schemas.documents", "CONTAINMENT_REPORT_FORMAT"),
        (Constant("awere.schemas.documents", "CONTAINMENT_REPORT_VERSION"),),
        FormatClass.EVIDENCE,
        "awere-json-1",
        (Constant("awere.schemas.documents", "CONTAINMENT_REPORT_VERSION"),),
        "awere.schemas.documents",
        Group.FORMAT,
        version_text="",
    ),
    Format(
        "Journal record `run.network`",
        "awere.run.network",
        (Constant("awere.attempt.records", "NETWORK_RECORD_VERSION"),),
        FormatClass.EVIDENCE,
        "awere-json-1",
        (Constant("awere.attempt.records", "NETWORK_RECORD_VERSION"),),
        "awere.attempt.records",
        Group.RECORD,
        version_text="",
    ),
    Format(
        "Journal record `run.outputs_captured`",
        "awere.run.outputs-captured",
        (Constant("awere.attempt.records", "RECORD_VERSION"),),
        FormatClass.EVIDENCE,
        "awere-json-1",
        (Constant("awere.attempt.records", "RECORD_VERSION"),),
        "awere.attempt.records",
        Group.RECORD,
        version_text="",
    ),
    Format(
        "Journal record `run.attempt_started` (contract 1.0)",
        "awere.run.attempt-started",
        (Constant("awere.attempt.records", "ATTEMPT_STARTED_RECORD_VERSION"),),
        FormatClass.EVIDENCE,
        "awere-json-1",
        (Constant("awere.attempt.records", "ATTEMPT_STARTED_RECORD_VERSION"),),
        "awere.attempt.records",
        Group.RECORD,
        version_text="",
    ),
    Format(
        "Journal record `run.initialized` (contract 1.0)",
        "awere.run.initialized",
        (Constant("awere.attempt.records", "INITIALIZED_RECORD_VERSION"),),
        FormatClass.EVIDENCE,
        "awere-json-1",
        (Constant("awere.attempt.records", "INITIALIZED_RECORD_VERSION"),),
        "awere.attempt.records",
        Group.RECORD,
        version_text="",
    ),
    Format(
        "Journal record `run.called` (contract 1.0)",
        "awere.run.called",
        (Constant("awere.attempt.records", "RECORD_VERSION"),),
        FormatClass.EVIDENCE,
        "awere-json-1",
        (Constant("awere.attempt.records", "RECORD_VERSION"),),
        "awere.attempt.records",
        Group.RECORD,
        version_text="",
    ),
    Format(
        "Journal record `run.committed` (contract 1.0)",
        "awere.run.committed",
        (Constant("awere.attempt.records", "COMMIT_RECORD_VERSION"),),
        FormatClass.EVIDENCE,
        "awere-json-1",
        (Constant("awere.attempt.records", "COMMIT_RECORD_VERSION"),),
        "awere.attempt.records",
        Group.RECORD,
        version_text="",
    ),
    Format(
        "Journal record `run.rejected` (contract 1.0)",
        "awere.run.rejected",
        (Constant("awere.attempt.records", "REJECTED_RECORD_VERSION"),),
        FormatClass.EVIDENCE,
        "awere-json-1",
        (Constant("awere.attempt.records", "REJECTED_RECORD_VERSION"),),
        "awere.attempt.records",
        Group.RECORD,
        version_text="",
    ),
    Format(
        "Journal record `run.violation` (contract 1.0)",
        "awere.run.violation",
        (Constant("awere.attempt.records", "RECORD_VERSION"),),
        FormatClass.EVIDENCE,
        "awere-json-1",
        (Constant("awere.attempt.records", "RECORD_VERSION"),),
        "awere.attempt.records",
        Group.RECORD,
        version_text="",
    ),
    Format(
        "Journal record `run.instance_initialized` (contract 1.0)",
        "awere.run.instance-initialized",
        (Constant("awere.attempt.records", "INITIALIZED_RECORD_VERSION"),),
        FormatClass.EVIDENCE,
        "awere-json-1",
        (Constant("awere.attempt.records", "INITIALIZED_RECORD_VERSION"),),
        "awere.attempt.records",
        Group.RECORD,
        version_text="",
    ),
    Format(
        "Journal record `run.framework_event` (contract 1.0)",
        "awere.run.framework-event",
        (Constant("awere.attempt.records", "FRAMEWORK_EVENT_RECORD_VERSION"),),
        FormatClass.EVIDENCE,
        "awere-json-1",
        (Constant("awere.attempt.records", "FRAMEWORK_EVENT_RECORD_VERSION"),),
        "awere.attempt.records",
        Group.RECORD,
        version_text="",
    ),
    Format(
        "Journal record `run.stopped` (contract 1.0)",
        "awere.run.stopped",
        (Constant("awere.attempt.records", "RECORD_VERSION"),),
        FormatClass.EVIDENCE,
        "awere-json-1",
        (Constant("awere.attempt.records", "RECORD_VERSION"),),
        "awere.attempt.records",
        Group.RECORD,
        version_text="",
    ),
    Format(
        "Journal record `run.dropped` (contract 1.0)",
        "awere.run.dropped",
        (Constant("awere.attempt.records", "RECORD_VERSION"),),
        FormatClass.EVIDENCE,
        "awere-json-1",
        (Constant("awere.attempt.records", "RECORD_VERSION"),),
        "awere.attempt.records",
        Group.RECORD,
        version_text="",
    ),
    Format(
        "Journal record `run.pending_end` (contract 1.0)",
        "awere.run.pending-end",
        (Constant("awere.attempt.records", "RECORD_VERSION"),),
        FormatClass.EVIDENCE,
        "awere-json-1",
        (Constant("awere.attempt.records", "RECORD_VERSION"),),
        "awere.attempt.records",
        Group.RECORD,
        version_text="",
    ),
    Format(
        "Journal record `run.dynamic_instance` (contract 1.0)",
        "awere.run.dynamic-instance",
        (Constant("awere.attempt.records", "RECORD_VERSION"),),
        FormatClass.EVIDENCE,
        "awere-json-1",
        (Constant("awere.attempt.records", "RECORD_VERSION"),),
        "awere.attempt.records",
        Group.RECORD,
        version_text="",
    ),
    Format(
        "Journal record `run.ended` (contract 1.0)",
        "awere.run.ended",
        (Constant("awere.attempt.records", "RECORD_VERSION"),),
        FormatClass.EVIDENCE,
        "awere-json-1",
        (Constant("awere.attempt.records", "RECORD_VERSION"),),
        "awere.attempt.records",
        Group.RECORD,
        version_text="",
    ),
    Format(
        "Journal record `run.failed` (contract 1.0)",
        "awere.run.failed",
        (Constant("awere.attempt.records", "RECORD_VERSION"),),
        FormatClass.EVIDENCE,
        "awere-json-1",
        (Constant("awere.attempt.records", "RECORD_VERSION"),),
        "awere.attempt.records",
        Group.RECORD,
        version_text="",
    ),
    Format(
        "Journal record `run.retried` (contract 1.0)",
        "awere.run.retried",
        (Constant("awere.attempt.records", "RECORD_VERSION"),),
        FormatClass.EVIDENCE,
        "awere-json-1",
        (Constant("awere.attempt.records", "RECORD_VERSION"),),
        "awere.attempt.records",
        Group.RECORD,
        version_text="",
    ),
    Format(
        "Journal record `run.held` (contract 1.0)",
        "awere.run.held",
        (Constant("awere.attempt.records", "RECORD_VERSION"),),
        FormatClass.EVIDENCE,
        "awere-json-1",
        (Constant("awere.attempt.records", "RECORD_VERSION"),),
        "awere.attempt.records",
        Group.RECORD,
        version_text="",
    ),
    Format(
        "Journal record `run.hold_expired` (contract 1.0)",
        "awere.run.hold-expired",
        (Constant("awere.attempt.records", "RECORD_VERSION"),),
        FormatClass.EVIDENCE,
        "awere-json-1",
        (Constant("awere.attempt.records", "RECORD_VERSION"),),
        "awere.attempt.records",
        Group.RECORD,
        version_text="",
    ),
    Format(
        "Journal record `run.paused` (contract 1.0)",
        "awere.run.paused",
        (Constant("awere.attempt.records", "RECORD_VERSION"),),
        FormatClass.EVIDENCE,
        "awere-json-1",
        (Constant("awere.attempt.records", "RECORD_VERSION"),),
        "awere.attempt.records",
        Group.RECORD,
        version_text="",
    ),
    Format(
        "Journal record `run.resumed` (contract 1.0)",
        "awere.run.resumed",
        (Constant("awere.attempt.records", "RECORD_VERSION"),),
        FormatClass.EVIDENCE,
        "awere-json-1",
        (Constant("awere.attempt.records", "RECORD_VERSION"),),
        "awere.attempt.records",
        Group.RECORD,
        version_text="",
    ),
    Format(
        "Journal record `run.recording_selected` (contract 1.0)",
        "awere.run.recording-selected",
        (Constant("awere.attempt.records", "RECORD_VERSION"),),
        FormatClass.EVIDENCE,
        "awere-json-1",
        (Constant("awere.attempt.records", "RECORD_VERSION"),),
        "awere.attempt.records",
        Group.RECORD,
        version_text="",
    ),
    Format(
        "Journal record `run.caught_up` (contract 1.0)",
        "awere.run.caught-up",
        (Constant("awere.attempt.records", "RECORD_VERSION"),),
        FormatClass.EVIDENCE,
        "awere-json-1",
        (Constant("awere.attempt.records", "RECORD_VERSION"),),
        "awere.attempt.records",
        Group.RECORD,
        version_text="",
    ),
    Format(
        "Journal record `run.checkpoint_published` (contract 1.0)",
        "awere.run.checkpoint-published",
        (Constant("awere.attempt.records", "RECORD_VERSION"),),
        FormatClass.EVIDENCE,
        "awere-json-1",
        (Constant("awere.attempt.records", "RECORD_VERSION"),),
        "awere.attempt.records",
        Group.RECORD,
        version_text="",
    ),
    Format(
        "Journal record `run.attempt_ended` (contract 1.0)",
        "awere.run.attempt-ended",
        (Constant("awere.attempt.records", "RECORD_VERSION"),),
        FormatClass.EVIDENCE,
        "awere-json-1",
        (Constant("awere.attempt.records", "RECORD_VERSION"),),
        "awere.attempt.records",
        Group.RECORD,
        version_text="",
    ),
    Format(
        "Journal record `run.host_started` (contract 1.0)",
        "awere.run.host-started",
        (Constant("awere.attempt.records", "RECORD_VERSION"),),
        FormatClass.EVIDENCE,
        "awere-json-1",
        (Constant("awere.attempt.records", "RECORD_VERSION"),),
        "awere.attempt.records",
        Group.RECORD,
        version_text="",
    ),
    Format(
        "Journal record `run.evidence` (contract 1.0)",
        "awere.run.evidence",
        (Constant("awere.attempt.records", "EVIDENCE_RECORD_VERSION"),),
        FormatClass.EVIDENCE,
        "awere-json-1",
        (Constant("awere.attempt.records", "EVIDENCE_RECORD_VERSION"),),
        "awere.attempt.records",
        Group.RECORD,
        version_text="",
    ),
    Format(
        "Scheduling spec (contract 1.0)",
        Constant("awere.attempt.specdoc", "SPEC_FORMAT"),
        (Constant("awere.attempt.specdoc", "SPEC_FORMAT_VERSION"),),
        FormatClass.EVIDENCE,
        "awere-json-1",
        (Constant("awere.attempt.specdoc", "SPEC_FORMAT_VERSION"),),
        "awere.attempt.specdoc",
        Group.RECORD,
        version_text="",
    ),
    Format(
        "Checkpoint (contract 1.0)",
        Constant("awere.attempt.checkpoints", "CHECKPOINT_FORMAT"),
        (Constant("awere.attempt.checkpoints", "CHECKPOINT_FORMAT_VERSION"),),
        FormatClass.EVIDENCE,
        "awere-json-1",
        (Constant("awere.attempt.checkpoints", "CHECKPOINT_FORMAT_VERSION"),),
        "awere.attempt.checkpoints",
        Group.RECORD,
        version_text="",
    ),
    Format(
        "Component snapshot (contract 1.0)",
        Constant("awere.attempt.snapshots", "SNAPSHOT_FORMAT_NAME"),
        (Constant("awere.attempt.snapshots", "SNAPSHOT_FORMAT_VERSION"),),
        FormatClass.EVIDENCE,
        "awere-json-1",
        (Constant("awere.attempt.snapshots", "SNAPSHOT_FORMAT_VERSION"),),
        "awere.attempt.snapshots",
        Group.RECORD,
        version_text="",
    ),
    Format(
        "Origin (contract 1.0)",
        Constant("awere.attempt.preparation", "ORIGIN_FORMAT"),
        (Constant("awere.attempt.preparation", "ORIGIN_FORMAT_VERSION"),),
        FormatClass.EVIDENCE,
        "awere-json-1",
        (Constant("awere.attempt.preparation", "ORIGIN_FORMAT_VERSION"),),
        "awere.attempt.preparation",
        Group.RECORD,
        version_text="",
    ),
    Format(
        "Checkpoint file (contract 1.0)",
        Constant("awere.export.checkpoint_file", "CHECKPOINT_FILE_FORMAT"),
        (Constant("awere.export.checkpoint_file", "CHECKPOINT_FILE_VERSION"),),
        FormatClass.EVIDENCE,
        "awere-json-1",
        (Constant("awere.export.checkpoint_file", "CHECKPOINT_FILE_VERSION"),),
        "awere.export.checkpoint_file",
        Group.FORMAT,
        version_text="",
    ),
    Format(
        "Host protocol (contract 1.0)",
        Constant("awere.base.protocol.constants", "PROTOCOL_ID"),
        (Constant("awere.base.protocol.constants", "PROTOCOL_VERSION"),),
        FormatClass.OPERATIONAL,
        "awere-json-1",
        (Constant("awere.base.protocol.constants", "PROTOCOL_VERSION"),),
        "awere.protocol",
        Group.FORMAT,
        version_text="",
    ),
    Format(
        "Schema document (schema language)",
        "awere.schema",
        (Constant("awere.base.schema.document", "SCHEMA_FORMAT_VERSION"),),
        FormatClass.OPERATIONAL,
        "awere-json-1",
        (Constant("awere.base.schema.document", "SCHEMA_FORMAT_VERSION"),),
        "awere.base.schema",
        Group.FORMAT,
        version_text="",
    ),
    Format(
        "Release manifest",
        Constant("awere.release.manifest", "FORMAT"),
        (Constant("awere.release.manifest", "VERSION"),),
        FormatClass.OPERATIONAL,
        "awere-json-1",
        (Constant("awere.release.manifest", "VERSION"),),
        "awere.release.manifest",
        Group.FORMAT,
    ),
    Format(
        "Schema vectors",
        Constant("awere.base.schema_package", "VECTORS_FORMAT"),
        (Constant("awere.base.schema_package", "VECTORS_VERSION"),),
        FormatClass.OPERATIONAL,
        "awere-json-1",
        (Constant("awere.base.schema_package", "VECTORS_VERSION"),),
        "awere.schemas.package",
        Group.FORMAT,
        version_text="",
    ),
    Format(
        "Trajectory",
        Constant("awere.schedule.records", "TRAJECTORY_FORMAT"),
        (Constant("awere.schedule.records", "TRAJECTORY_VERSION"),),
        FormatClass.EVIDENCE,
        "awere-json-1",
        (Constant("awere.schedule.records", "TRAJECTORY_VERSION"),),
        "awere.schedule.records",
        Group.FORMAT,
    ),
    Format(
        "Framework state",
        "awere.framework-state",
        (Constant("awere.schedule.state", "STATE_VERSION"),),
        FormatClass.EVIDENCE,
        "awere-json-1",
        (Constant("awere.schedule.state", "STATE_VERSION"),),
        "awere.schedule.state",
        Group.RECORD,
        version_text="",
    ),
    Format(
        "Component conformance report",
        "awere.component-conformance-report",
        (),
        FormatClass.OPERATIONAL,
        "awere-json-1",
        ("1",),
        "awere.component_conformance.report",
        Group.FORMAT,
        version_text="1",
    ),
    Format(
        "Protocol conformance report",
        "awere.protocol-conformance-report",
        (),
        FormatClass.OPERATIONAL,
        "awere-json-1",
        ("1",),
        "awere.protocol_conformance.runner",
        Group.FORMAT,
        version_text="1",
    ),
)

_HEADER = """\
# Format table

<!-- Generated from the format registry of the reference implementation; do not edit. -->

This index links formats and protocols to their specifications, schemas and
vectors. **Version** gives the writer version, **Released** the release baseline
(`none` before the first release), and **Reads** the supported reader versions.
**Encoding** gives the representation. The owning chapter specifies when
canonical bytes are required and which bytes a digest covers.
[S0](S0-versioning.md) defines the format classes and reader policy.
**Encoding** selects the encoding for the format version under [S1 §1.6](S1-data-model.md#16-decoding-and-encodings-per-format).
"""

_FOOTER = """\
## Scope

Journal payloads carry their version in `record_version`. Schema documents
version the described schema independently of the schema language.
"""

_TABLE_HEADER = (
    "| Format | Identifier | Version | Released | Class | Encoding | Reads "
    "| Chapter | Schema | Vectors |\n"
    "|---|---|---|---|---|---|---|---|---|---|\n"
)

_CHAPTERS = {
    "Architecture": "https://github.com/awere-ai/awere/blob/main/notes/ARCHITECTURE.md",
    "S2": "S2-component-model.md",
    "S4": "S4-time-and-scheduling.md",
    "S5": "S5-host-protocol.md",
    "S6A": "S6A-run-spec-format.md",
    "S6B": "S6B-lock-format.md",
    "S7": "S7-persistence.md",
    "S7A": "S7A-export-formats.md",
    "S7B": "S7B-record-formats.md",
    "S9": "S9-containment.md",
    "S10": "S10-run-control.md",
    "S11": "S11-command-line.md",
}
"""Files of the chapters that define formats, by chapter label."""

_FOLD = "fold-1-*.json"
_HOST_PROTOCOL = "host-protocol-1-*.json"

_REFERENCES: dict[str, tuple[str, str]] = {
    "awere.lock": ("S6B", "lock-1-resolution.json"),
    "awere.manifest": ("S2 2.3", "package-1.json lock-1-resolution.json"),
    "awere.run-spec": ("S6A", "lock-1-resolution.json run-spec-1.json"),
    "awere.change-set": ("S10 10.8.1", "change-set-1.json"),
    "awere.experiment": ("S7 7.4.1", "experiment-1.json"),
    "awere.install-journal": ("S7 7.4.1", "install-journal-1.json"),
    "awere.experiment-index": ("S7 7.4.1", "experiment-index-1.json"),
    "`awere.cli.<document>`": ("S11 11.4", "named-inputs.json"),
    "awere.bootstrap": ("S5 5.2.2", ""),
    "awere.conformance-scenario": ("S2 2.13", "package-1.json"),
    "awere.store-layout": ("Architecture §9", ""),
    "awere.run-export": ("S7A 7A.2", "exports/"),
    "awere.experiment-export": ("S7A 7A.4", "exports/"),
    "awere.verification-report": ("S7A 7A.4", "a3-reader-refusals.json"),
    "awere.sealed-export": ("S7A 7A.5", "sealed-export-1.json exports/"),
    "awere.directory-tree": ("S7 7.11.1", ""),
    "awere.replay-list": ("S7 7.12.5", ""),
    "awere.network-package": ("S9 9.6.9", ""),
    "awere.containment-report": ("S9 9.16.1", ""),
    "awere.checkpoint-file": ("S7A 7A.3", "exports/"),
    "awere.host-protocol": ("S5", _HOST_PROTOCOL),
    "awere.schema": ("schema/README.md", "schema-1.json"),
    "awere.release": ("S2 2.3.1", "release-1.json"),
    "awere.schema-vectors": ("schema/README.md", ""),
    "awere.trajectory": ("S4 4.19", "trajectory-1.json"),
    "awere.component-conformance-report": ("S2 2.13", ""),
    "awere.protocol-conformance-report": ("S5 5.16", ""),
    "awere.run-metadata": ("S7B 7B.9", ""),
    "journal record, field `record_type`": ("S7B 7B.1", "records-1.json"),
    "awere.journal-chain": ("S7B 7B.2", "records-1.json exports/"),
    "awere.schedule-spec": ("S7B 7B.8", "lock-1-resolution.json"),
    "awere.checkpoint": ("S7 7.11", "exports/"),
    "awere.snapshot": ("S7 7.11.1", ""),
    "awere.origin": ("S7B 7B.7", "derive-1.json exports/"),
    "awere.framework-state": ("S7B 7B.5", f"{_FOLD} derive-1.json"),
}
"""Where each format is defined and tested: chapter and vector files, by identifier."""


_CHAPTER_ANCHORS = {
    "awere.store-layout": "#9-reference-persistence-implementation",
    "awere.run-export": "#7a2-run-export-awererun-export-1",
    "awere.checkpoint-file": "#7a3-checkpoint-file-awerecheckpoint-file-1",
    "awere.experiment-export": "#7a4-experiment-export-awereexperiment-export",
    "awere.sealed-export": "#7a5-sealed-export-aweresealed-export-1",
    "awere.verification-report": "#independent-verification-and-report",
    "awere.run-metadata": "#7b9-run-record-attempt-record-and-checkpoint-document",
    "journal record, field `record_type`": "#7b1-common-forms-and-registry",
    "awere.journal-chain": "#7b2-the-chain-awerejournal-chain-1",
    "awere.schedule-spec": "#7b8-the-scheduling-spec-awereschedule-spec-1",
    "awere.origin": "#7b7-origin-awereorigin-1",
    "awere.framework-state": "#7b5-the-framework-state-awereframework-state-1",
}


def _reference(value: Format) -> tuple[str, str]:
    return _REFERENCES.get(value.identifier_text(), ("", ""))


def _chapter_cell(value: Format) -> str:
    chapter = _reference(value)[0]
    if not chapter:
        return "—"
    label = chapter.split(" ")[0]
    target = _CHAPTERS.get(label, label)
    target += _CHAPTER_ANCHORS.get(value.identifier_text(), "")
    return f"[{chapter}]({target})"


def _schema_id(value: Format) -> str:
    """The built-in schema id that describes the format: the CLI documents share
    `awere.cli`, and the journal record types `awere.journal-record`."""
    identifier = value.identifier_text()
    if "awere.cli." in identifier:
        return "awere.cli"
    if identifier.startswith("awere.run.") or identifier.startswith("journal record"):
        return "awere.journal-record"
    return identifier


def _schema_cell(value: Format) -> str:
    builtin = importlib.import_module("awere.schemas.builtin")
    schema_id = _schema_id(value)
    versions = sorted(
        (schema.version.major, schema.version.minor)
        for schema in builtin.builtin_schemas()
        if schema.id == schema_id
    )
    local = schema_id.removeprefix("awere.")
    return (
        ", ".join(
            f"[{major}.{minor}](schema/awere/schemas/{local}-{major}.{minor}.json)"
            for major, minor in versions
        )
        or "—"
    )


def _vectors_cell(value: Format) -> str:
    names = _reference(value)[1].split()
    return (
        ", ".join(
            f"[{name}](vectors/README.md)"
            if "*" in name
            else "[exports/](vectors/README.md#export-fixtures)"
            if name == "exports/"
            else f"[{name.removesuffix('.json')}](vectors/{name})"
            for name in names
        )
        or "—"
    )


_SECTIONS = (
    (Group.FORMAT, "Formats and protocols"),
    (Group.RECORD, "Records inside stores, checkpoints and exports"),
)


def _cell(text: str) -> str:
    return text.replace("|", "\\|")


def _identifier_cell(value: Format) -> str:
    # Identifiers are code; descriptive identifiers carry their own markup.
    text = _cell(value.identifier_text())
    if isinstance(value.identifier, Constant) or " " not in text:
        return f"`{text}`"
    return text


def render(formats: Sequence[Format] = FORMATS) -> str:
    """Render the Markdown format table for `spec/formats.md`."""
    parts = [_HEADER]
    for group, heading in _SECTIONS:
        selected = [
            value
            for value in formats
            if value.group is group
            and not value.identifier_text().startswith("awere.run.")
        ]
        rows = "".join(
            "| "
            + " | ".join(
                (
                    _cell(value.title),
                    _identifier_cell(value),
                    _cell(value.version_cell()),
                    _cell(value.released_cell()),
                    value.format_class.value,
                    value.encoding,
                    _cell(value.reads_cell()),
                    _chapter_cell(value),
                    _schema_cell(value),
                    _vectors_cell(value),
                )
            )
            + " |\n"
            for value in selected
        )
        parts.append(f"## {heading}\n\n{_TABLE_HEADER}{rows}")
    parts.extend((_journal_payloads(), _tags()))
    parts.append(_FOOTER)
    return "\n".join(parts)


def _journal_payloads() -> str:
    """Group journal payloads using the journal writer's registry."""
    records = importlib.import_module("awere.attempt.records")
    groups: dict[tuple[str, int], list[str]] = {}
    for record in records.RECORD_TYPES.values():
        groups.setdefault((record.kind.value, record.version), []).append(record.name)
    rows = "".join(
        f"| {kind} | {version} | "
        + ", ".join(f"`{name}`" for name in sorted(names))
        + " |\n"
        for (kind, version), names in groups.items()
    )
    return (
        "## Journal payloads\n\n"
        "The header selects the payload by `record_type` and `record_version`. "
        "See [S7B 7B.1](S7B-record-formats.md#7b1-common-forms-and-registry) "
        "for dispatch and identifier spelling, the "
        "[journal schema](schema/awere/schemas/journal-record-1.0.json), "
        "[payload vectors](vectors/records-1.json), "
        "[fold vectors](S7B-record-formats.md#7b6-vectors) and "
        "[network vectors](vectors/network-1-records.json).\n\n"
        "| Kind | Version | Record types |\n|---|---|---|\n" + rows
    )


def _tags() -> str:
    """Index the tag identifiers and their parameters."""
    tags = importlib.import_module("awere.lock.tags").TAGS
    rows = "".join(
        f"| `{tag.identifier}` | "
        + (", ".join(f"`{p}`" for p in tag.parameters) or "none")
        + f" | {tag.defined} |\n"
        for tag in tags
    )
    return (
        "## Tags\n\n"
        "[S9 9.16.3](S9-containment.md#9163-run-tags) defines tag conditions. "
        "Parameters are sibling members, except that `ID` in the probe-failure "
        "text is replaced by the exact probe id.\n\n"
        "| Tag | Parameters | Defined in |\n|---|---|---|\n" + rows
    )


MODULES_BEGIN = (
    "<!-- format-modules:begin (generated by `python -m awere.formats --modules`) -->"
)
MODULES_END = "<!-- format-modules:end -->"


def render_modules(formats: Sequence[Format] = FORMATS) -> str:
    """Render the format-to-module table that `notes/ARCHITECTURE.md` carries."""
    rows = "".join(
        f"| {_cell(value.title)} | {_identifier_cell(value)} | `{_cell(value.owner)}` |\n"
        for value in formats
    )
    return f"| Format | Identifier | Module |\n|---|---|---|\n{rows}"


def update_modules(document: str, formats: Sequence[Format] = FORMATS) -> str:
    """Return `document` with the text between the module markers regenerated.

    Raises:
        ValueError: If the document lacks the begin and end markers, in that order.
    """
    begin = document.find(MODULES_BEGIN)
    end = document.find(MODULES_END)
    if begin < 0 or end < begin:
        raise ValueError("the document lacks the format-modules markers")
    head = document[: begin + len(MODULES_BEGIN)]
    return f"{head}\n\n{render_modules(formats)}\n{document[end:]}"


def render_release_summary(
    formats: Sequence[Format] = FORMATS,
    *,
    last: str = "Previous",
    this: str = "Current",
) -> str:
    """Render the changelog table of formats that changed since the last release.

    Args:
        formats: Registry to summarize.
        last: Heading of the column holding the `released` versions.
        this: Heading of the column holding the current versions.
    """
    rows = "".join(
        f"| {_cell(value.title)} | {_cell(value.released_cell())} | "
        f"{_cell(value.version_cell())} |\n"
        for value in formats
        if value.changed_since_release()
    )
    return f"| Format | {last} | {this} |\n|---|---|---|\n{rows}"


def main(argv: Sequence[str] | None = None) -> int:
    """Write the table to the given path, or print it when no path is given.

    `--release-summary` renders the changelog table of changed formats instead.
    `--modules FILE` regenerates the format-to-module table inside FILE in place.
    """
    arguments = list(sys.argv[1:] if argv is None else argv)
    if arguments[:1] == ["--modules"] and len(arguments) == 2:
        target = Path(arguments[1])
        target.write_text(
            update_modules(target.read_text(encoding="utf-8")), encoding="utf-8"
        )
        return 0
    summary = arguments[:1] == ["--release-summary"]
    if summary:
        arguments = arguments[1:]
    if len(arguments) > 1:
        print(
            "usage: python -m awere.formats [--release-summary | --modules FILE]"
            " [OUTPUT]",
            file=sys.stderr,
        )
        return 2
    text = render_release_summary() if summary else render()
    if arguments:
        Path(arguments[0]).write_text(text, encoding="utf-8")
    else:
        sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
