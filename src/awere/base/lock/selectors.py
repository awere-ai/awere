"""Names used by authored component and data selectors (S2, S6A, S7)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import NoReturn, Protocol

from awere.base.lock.reading import DeclarationError, join, members, text
from awere.base.refusing import refuse

COMPONENT_NAME = re.compile(r"[a-z][a-z0-9-]*")
RELEASE_NAME = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*(?:\.[a-z0-9]+(?:-[a-z0-9]+)*)*")
INSTALLED_COMPONENT_NAME = re.compile(
    rf"{RELEASE_NAME.pattern}\.{COMPONENT_NAME.pattern}"
)
_PRERELEASE = r"(?:0|[1-9][0-9]*|[0-9]*[A-Za-z-][0-9A-Za-z-]*)"
RELEASE_VERSION_PATTERN = re.compile(
    rf"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)"
    rf"(?:-{_PRERELEASE}(?:\.{_PRERELEASE})*)?"
)


class ReservedComponentName(DeclarationError):
    """The declaration uses a component name in the framework's namespace."""


def selector_text(value: object, path: str, pattern: re.Pattern[str], kind: str) -> str:
    value = text(value, path)
    if not pattern.fullmatch(value):
        raise DeclarationError(path, f"expected a valid {kind}")
    return value


def release_reserved(name: str) -> bool:
    """Whether a release name starts in the framework's namespace."""
    return name.partition(".")[0] == "awere"


def installed_component_name(value: object, path: str) -> str:
    """Read an installed component name, including its namespace restriction."""
    name = selector_text(
        value, path, INSTALLED_COMPONENT_NAME, "installed component name"
    )
    if release_reserved(name):
        raise ReservedComponentName(
            path,
            f"the component name {name!r} starts with the reserved segment 'awere'",
        )
    return name


def data_name(value: object, path: str) -> str:
    return selector_text(value, path, COMPONENT_NAME, "data name [a-z][a-z0-9-]*")


def version_order(version: str) -> tuple[object, ...]:
    """A sort key of a release version in SemVer precedence: a pre-release before its
    release, numeric identifiers by value and before alphanumeric ones."""
    core, _, pre = version.partition("-")
    identifiers = tuple(
        (0, int(part), "") if part.isdigit() else (1, 0, part)
        for part in pre.split(".")
        if pre
    )
    return (*(int(part) for part in core.split(".")), not pre, identifiers)


def component_selector(name: str, version: str) -> str:
    """Display a resolved component reference in command output."""
    return f"{name}@{version}"


@dataclass(frozen=True, slots=True)
class ComponentName:
    name: str
    version: str | None = None

    @classmethod
    def read(
        cls, value: object, path: str, *, require_version: bool = False
    ) -> ComponentName:
        required = ("component", "version") if require_version else ("component",)
        fields = members(
            value,
            path,
            required=required,
            optional=("version",) if not require_version else (),
        )
        return cls(
            installed_component_name(fields["component"], join(path, "component")),
            selector_text(
                fields["version"],
                join(path, "version"),
                RELEASE_VERSION_PATTERN,
                "component version",
            )
            if "version" in fields
            else None,
        )

    def document(self) -> dict[str, str]:
        result = {"component": self.name}
        if self.version is not None:
            result["version"] = self.version
        return result


class NameIndex(Protocol):
    """The name lookups a planner can make against a held snapshot."""

    def resolve_component(
        self, ref: ComponentName, stopped: str
    ) -> tuple[str, str]: ...

    def resolve_data(self, name: str, stopped: str) -> str: ...


class NoNames:
    """A planner outside an experiment has an empty index."""

    def resolve_component(self, ref: ComponentName, stopped: str) -> NoReturn:
        label = (
            ref.name
            if ref.version is None
            else component_selector(ref.name, ref.version)
        )
        refuse(
            "component_unknown",
            stopped,
            f"no installed component {label}",
            f"install the component with `awere install DIR --component {ref.name.rpartition('.')[2]}`",
        )

    def resolve_data(self, name: str, stopped: str) -> NoReturn:
        refuse(
            "data_name_unknown",
            stopped,
            f"no data tree is named {name!r}",
            f"install it with `awere install --data DIR --name {name}`",
        )
