"""Local storage and read-only inspection: the package's importable surface."""

from awere.storage.composition.local import LocalStorage, StorageTransaction
from awere.storage.composition.local import (
    LocalTransaction as LocalTransaction,
)
from awere.storage.inspection import (
    StorageInspectionReport,
    StorageInspector,
    inspect_storage,
)
from awere.storage.objects import LocalObjectStore

__all__ = [
    "LocalObjectStore",
    "LocalStorage",
    "StorageInspectionReport",
    "StorageInspector",
    "StorageTransaction",
    "inspect_storage",
]
