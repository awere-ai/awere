"""Structured AWERE framework exceptions."""

from collections.abc import Mapping

from awere.values.common import FrozenMap


class AwereError(Exception):
    """Base class for typed AWERE failures with portable details."""

    def __init__(
        self, message: str, *, details: Mapping[str, object] | None = None
    ) -> None:
        if not isinstance(message, str) or not message:
            raise ValueError("an AWERE error message must be nonempty")
        self.message = message
        self.details = FrozenMap(details or {})
        super().__init__(message)


class ContractValidationError(AwereError, ValueError):
    """A public contract value or implementation is invalid."""


class KeyAccessError(ContractValidationError):
    """An invalid logical slot was requested for a framework key."""


class KeyBindingError(AwereError):
    """Machine-local key providers cannot satisfy a key requirement."""


class StorageError(AwereError):
    """A durable storage operation failed structurally."""


class StoreLayoutError(StorageError):
    """The store layout or its history is unsupported."""


class StoreLayoutMissingError(StoreLayoutError):
    """The database exists but its store layout has yet to be created."""


class StorageRecoveryRequiredError(StorageError):
    """A read refused a store whose write-ahead log needs recovery by a writer.

    Read interfaces never repair a store (S7 7.4.1). The error carries the
    stopped/why/fix text in its message and in `details`.
    """


class TransactionStateError(StorageError):
    """A local write transaction was nested, closed, or explicitly rolled back."""


class StorageConflictError(StorageError):
    """A durable identity already names different content."""


class RevisionConflictError(StorageConflictError):
    """An optimistic metadata or working-record revision is stale."""


class ObjectNotFoundError(StorageError):
    """A content-addressed object is not durably available."""


class ObjectIntegrityError(StorageError):
    """A content-addressed object's identity, size, or bytes are corrupt."""
