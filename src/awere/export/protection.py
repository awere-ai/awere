"""Portable export protection and weaker-setting tags (S7A 7A.6)."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass

from awere.base.canonical import canonical_bytes
from awere.export.sealing import (
    DEFAULT_SUITE,
    SUITES,
    Envelope,
    Seal,
    new_seal,
    verify_option,
)
from awere.values.common import FrozenMap
from awere.values.keys import ExportKey
from awere.values.recording import WeakerSettingWarning

_PROTECTION_FIELDS = {"encryption", "redaction", "public_hub_upload"}


@dataclass(frozen=True, slots=True)
class ExportProtection:
    """Key and explicit choices for weaker export protection."""

    key: ExportKey | None = None
    suite: str = DEFAULT_SUITE
    accept_unprotected: bool = False
    permit_public_hub: bool = False

    def __post_init__(self) -> None:
        if type(self.accept_unprotected) is not bool or (
            type(self.permit_public_hub) is not bool
        ):
            raise TypeError("protection choices must be booleans")
        if self.key is not None and not isinstance(self.key, ExportKey):
            raise TypeError("protection key must be an ExportKey")
        if self.suite not in SUITES:
            raise ValueError(f"encryption suite {self.suite!r} is not supported")
        if self.key is not None and self.accept_unprotected:
            raise ValueError("an encrypted export cannot also be accepted unprotected")

    def apply(
        self,
        error: Callable[[str], Exception],
        protect_data: bool,
        noun: str,
        *,
        host_log: bool = False,
    ) -> tuple[
        FrozenMap, tuple[str, ...], tuple[str, type[Warning]] | None, Seal | None
    ]:
        """Return the document, tags, warning and seal of one export."""
        cause = _cause(protect_data, host_log)
        if cause and self.key is None and not self.accept_unprotected:
            raise error(
                f"{cause} requires an encrypted {noun}: supply a run export key. "
                "Explicitly accept plaintext to use weaker protection."
            )
        seal = new_seal(self.key, self.suite, error) if self.key is not None else None
        tags = _tags(cause, seal is not None, self.permit_public_hub)
        document = protection_document(
            cause is not None,
            self.permit_public_hub,
            seal.option if seal is not None else None,
        )
        warning = (
            (
                f"weaker export protection for this {noun}: " + ". ".join(tags),
                WeakerSettingWarning,
            )
            if tags
            else None
        )
        return document, tags, warning, seal


def _cause(protect_data: bool, host_log: bool) -> str | None:
    if protect_data:
        return "protected data"
    return "host log" if host_log else None


def _tags(cause: str | None, sealed: bool, permit_hub: bool) -> tuple[str, ...]:
    if cause is None:
        return ()
    tags = []
    if permit_hub:
        tags.append(f"{cause}, public-hub upload permitted")
    if not sealed:
        tags.append(f"{cause}, unprotected export")
    return tuple(tags)


def protection_document(
    required: bool, public_hub_permitted: bool, encryption: FrozenMap | None = None
) -> FrozenMap:
    """Canonical protection document; redaction is reserved."""
    return FrozenMap(
        {
            "encryption": encryption,
            "redaction": None,
            "public_hub_upload": (
                "refused" if required and not public_hub_permitted else "permitted"
            ),
        }
    )


def recorded_protection(error: Callable[[str], Exception], run: object) -> bool:
    """Read the required Boolean from run metadata."""
    value = run.get("protect_data") if isinstance(run, Mapping) else None
    if type(value) is not bool:
        raise error("run record protect_data is missing or is not Boolean")
    return value


def verify_protection(
    error: Callable[[str], Exception],
    protect_data: object,
    protection: object,
    tags: object,
    envelope: Envelope | None = None,
    *,
    host_log: bool = False,
) -> None:
    """Check policy, exact tags and encryption against the exported evidence."""
    if type(protect_data) is not bool:
        raise error("export protect_data is not Boolean")
    if not isinstance(protection, dict) or set(protection) != _PROTECTION_FIELDS:
        raise error("export protection fields are not exact")
    if protection["redaction"] is not None:
        raise error("redacted exports are not readable by this release")
    encryption = protection["encryption"]
    if envelope is None and encryption is not None:
        raise error("an export that is not sealed claims encryption")
    if envelope is not None and (
        encryption is None
        or verify_option(encryption, error) != envelope.option
        or protection != envelope.protection
        or protect_data != envelope.protect_data
        or tags != envelope.tags
    ):
        raise error("sealed export protection differs from its envelope")
    cause = _cause(protect_data, host_log)
    permit_hub = protection["public_hub_upload"] == "permitted"
    if tags != list(_tags(cause, envelope is not None, permit_hub)):
        raise error("export protection tags differ from its evidence and protection")
    document = protection_document(
        cause is not None, permit_hub, envelope.option if envelope is not None else None
    )
    if canonical_bytes(document) != canonical_bytes(protection):
        raise error("export protection differs from its evidence and tags")
