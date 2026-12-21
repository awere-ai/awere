"""Logical key declarations and machine-local launch bindings."""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass

from awere.values.errors import KeyAccessError, KeyBindingError

_PORTABLE_NAME = re.compile(r"[a-z0-9](?:[a-z0-9._-]*[a-z0-9])?\Z")


def _name(value: str, label: str) -> str:
    if not isinstance(value, str) or _PORTABLE_NAME.fullmatch(value) is None:
        raise KeyAccessError(f"{label} is not a portable lowercase name")
    return value


class LocalKeyBindings:
    """Immutable machine-local providers keyed by logical key slot.

    Bindings are operational launch state. They are never portable experiment
    configuration and are intentionally absent from canonical serialization.
    """

    __slots__ = ("_providers", "_source_kinds")

    def __init__(
        self, providers: Mapping[str, Callable[[], str]] | None = None
    ) -> None:
        normalized: dict[str, Callable[[], str]] = {}
        for slot, provider in (providers or {}).items():
            name = _name(slot, "key slot")
            if not callable(provider):
                raise TypeError("local key provider must be callable")
            if name in normalized:
                raise KeyBindingError("local key slots must be unique")
            normalized[name] = provider
        self._providers = normalized
        self._source_kinds = {name: "provider" for name in normalized}

    @property
    def slots(self) -> tuple[str, ...]:
        """Logical slots with a configured local provider."""
        return tuple(sorted(self._providers))

    def __repr__(self) -> str:
        rendered = ", ".join(
            f"{slot}={self._source_kinds[slot]}" for slot in sorted(self._providers)
        )
        return f"LocalKeyBindings({rendered})"

    def _resolve(self, requirements: tuple[str, ...]) -> dict[str, str]:
        required = tuple(sorted(set(requirements)))
        missing = tuple(value for value in required if value not in self._providers)
        if missing:
            raise KeyBindingError(
                "required local key bindings are missing",
                details={"slots": missing},
            )
        resolved: dict[str, str] = {}
        for slot in required:
            try:
                value = self._providers[slot]()
            except BaseException as error:
                if not isinstance(error, Exception):
                    raise
                raise KeyBindingError(
                    "local key provider failed",
                    details={"slot": slot, "exception_type": type(error).__name__},
                ) from None
            if not isinstance(value, str) or not value:
                raise KeyBindingError(
                    "local key provider returned an invalid value",
                    details={"slot": slot},
                )
            resolved[slot] = value
        return resolved


_EXPORT_KEY_TEXT = re.compile(r"[0-9a-fA-F]{64}\Z")


@dataclass(frozen=True, slots=True)
class ExportKey:
    """Experimenter-held master key of encrypted run exports and checkpoint files.

    The key is read from one logical key slot through machine-local
    bindings each time it is needed (S7A 7A.5, S9 9.8). The slot holds the
    256-bit key as 64 hexadecimal digits. AWERE never stores the key, never
    writes it to a record and never passes it to a component; an export
    records only its fingerprint.

    Attributes:
        slot: Logical key slot holding the key.
        bindings: Machine-local bindings that provide the slot.
    """

    slot: str
    bindings: LocalKeyBindings

    def __post_init__(self) -> None:
        _name(self.slot, "run export key slot")
        if not isinstance(self.bindings, LocalKeyBindings):
            raise TypeError("run export key bindings must be LocalKeyBindings")

    def _material(self) -> bytes:
        """Resolve the slot and return the 32 key bytes; the value is never shown."""
        value = self.bindings._resolve((self.slot,))[self.slot]
        if _EXPORT_KEY_TEXT.fullmatch(value) is None:
            raise KeyBindingError(
                "run export key slot must hold a 256-bit key as 64 hexadecimal digits",
                details={"slot": self.slot},
            )
        return bytes.fromhex(value)
