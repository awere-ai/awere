"""The run export: its format identity, its error and its report (S7 7.4.4).

A run export (`RUN_EXPORT_FORMAT`) holds one complete run and no code. It is immutable,
self-verifying and independently versioned. The package never imports or runs
component code. `construction` writes a run export, `verification` reads one,
`checkpoint_file` and `experiment_export` hold the two other export files.
"""

from __future__ import annotations

from dataclasses import dataclass

from awere.values.common import FrozenMap

RUN_EXPORT_FORMAT = "awere.run-export"
RUN_EXPORT_VERSION = 1
RUN_EXPORT_ROOT = "run-export.json"


class RunExportError(ValueError):
    """The source evidence or the container is malformed or inconsistent."""


@dataclass(frozen=True, slots=True)
class RunExportReport:
    """Small verified structural projection suitable for CLI display.

    `source_version` is the format version of the created or inspected run export.
    This release reads only the current version; older run exports are refused with
    the pinned release that reads them.
    """

    content_root: str
    created_at_unix_ns: int
    completeness: FrozenMap
    counts: FrozenMap
    warnings: tuple[FrozenMap, ...]
    source_storage_verified: bool | None
    expected_content_root_supplied: bool
    expected_content_root_matched: bool | None
    source_version: int = RUN_EXPORT_VERSION
    protect_data: bool = False
    project_protect_data: bool = False

    def document(self) -> FrozenMap:
        """Return a canonical, machine-local-path-free inspection result."""
        return FrozenMap(
            {
                "format": RUN_EXPORT_FORMAT,
                "version": self.source_version,
                "structurally_verified": True,
                "source_storage_verified": self.source_storage_verified,
                "expected_content_root": FrozenMap(
                    {
                        "supplied": self.expected_content_root_supplied,
                        "matched": self.expected_content_root_matched,
                    }
                ),
                "content_root": self.content_root,
                "created_at_unix_ns": self.created_at_unix_ns,
                "completeness": self.completeness,
                "counts": self.counts,
                "warnings": self.warnings,
            }
        )
