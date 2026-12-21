"""Read-only storage inspection."""

from awere.storage.inspection.report import (
    StorageInspectionReport,
    StorageInspector,
    inspect_storage,
)
from awere.values.common import FrozenMap as FrozenMap

__all__ = ["StorageInspectionReport", "StorageInspector", "inspect_storage"]
