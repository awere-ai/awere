"""Interfaces through which planning obtains components, schemas and the known-bad list.

Planning never reads the file system or a registry itself. The caller passes a
`Resolver` (tests stub it), a `KnownBadList` (S10 10.11) and the `FrameworkSupport`
(the S5 versions and features of this framework).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Protocol

from awere.base.canonical import JsonValue
from awere.base.protocol.constants import (
    FEATURE_REAL_COMPONENT,
    FRAMEWORK_FEATURES,
    MAJOR,
    SUPPORTED_MINOR_MAX,
)
from awere.base.schema.compat import SchemaRef
from awere.lock.runspec import ComponentRef


class ResolutionError(Exception):
    """A component or schema cannot be resolved; the message says why.

    `code` and `fix` replace the planning refusal's default (`component_not_found`
    and "install or publish ...") when the cause has a code of its own, as a pool
    package that was modified (`package_modified`) has."""

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        fix: str | None = None,
        schema_package: str | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.fix = fix
        self.schema_package = schema_package


@dataclass(frozen=True, slots=True)
class ResolvedComponent:
    """A component resolved to its package digest and its manifest document."""

    package_digest: str
    manifest: object
    """The decoded manifest document (`awere.manifest`)."""


class Resolver(Protocol):
    """Resolves component references and schema references (S6 6.2 item 1)."""

    def component(self, ref: ComponentRef) -> ResolvedComponent:
        """The package_digest and manifest named by `ref`; raises `ResolutionError`."""
        ...

    def schema(self, ref: SchemaRef) -> JsonValue:
        """The schema document of `ref` (decoded JSON); raises `ResolutionError`."""
        ...


@dataclass(frozen=True, slots=True)
class KnownBadEntry:
    """An entry of the known-bad list (S10 10.11)."""

    policy: str
    """`refuse` or `warn`, for new runs."""
    effect: str
    fix: str

    def __post_init__(self) -> None:
        if self.policy not in ("refuse", "warn"):
            raise ValueError("a known-bad policy is 'refuse' or 'warn'")


class KnownBadList(Protocol):
    """Matches package digests and core versions against the known-bad list (S10 10.11)."""

    def lookup(
        self, package_digest: str, framework_version: str
    ) -> KnownBadEntry | None: ...


class NoKnownBad:
    """The empty known-bad list: there is none yet."""

    def lookup(
        self, package_digest: str, framework_version: str
    ) -> KnownBadEntry | None:
        return None


@dataclass(frozen=True, slots=True)
class FrameworkSupport:
    """The S5 versions and optional features that this framework implements.

    `versions` maps a major version to its supported `(minor_min, minor_max)`.
    """

    versions: Mapping[int, tuple[int, int]] = field(default_factory=dict)
    features: frozenset[str] = frozenset()
    framework_version: str = ""
    """The core version, which a known-bad entry may name (S10 10.11). The
    caller that plans a run for this release sets it (`awere.runs.plan`)."""
    mediator_confined: bool = True
    """Whether this machine can confine the mediator with Landlock ABI 4 or above.
    The caller supplies the probe result; the lock planner itself does no I/O."""


CURRENT_SUPPORT = FrameworkSupport(
    versions={MAJOR: (0, SUPPORTED_MINOR_MAX)},
    features=FRAMEWORK_FEATURES - {FEATURE_REAL_COMPONENT},
)
"""Host protocol support for planning (S5 5.6.1).

Connections offer `real_component` for host protocol negotiation. The planner
refuses components that require it because the runtime cannot launch them."""
