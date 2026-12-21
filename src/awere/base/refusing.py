"""Making a refusal (S10 10.12): the framework's constructors of `Refusal` values and of
the `Refused` exception, so that a call says by its name whether it raises.

- `engineering` and `validity` return a `Refusal` of that class, for a list of refusals;
- `refused` returns the `Refused` exception with one refusal, for `raise refused(...)`
  (also `raise ... from error`);
- `refuse` raises it.

`awere.base.refusal` holds the types; it is a deliberate copy (ARCHITECTURE section 3),
and these constructors are the framework's own.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import NoReturn

from awere.base.canonical import JsonValue
from awere.base.refusal import Refusal, RefusalClass, Refused


@dataclass(frozen=True, slots=True, kw_only=True)
class SchemaPackageRefusal(Refusal):
    """A missing schema with a package directory to show in human output."""

    package_directory: str


@dataclass(frozen=True, slots=True)
class RemovalRefusal(Refusal):
    dependants: tuple[str, ...] = ()

    @staticmethod
    def needed(kind: str, name: str, labels: set[str]) -> RemovalRefusal:
        dependants = tuple(sorted(labels))
        why = "needed by " + ", ".join(dependants[:3])
        if len(dependants) > 3:
            why += f" and {len(dependants) - 3} more"
        return RemovalRefusal(
            "remove_in_use",
            f"removing {kind} {name}",
            why,
            "remove what needs it first, or keep this item",
            RefusalClass.VALIDITY,
            dependants=dependants,
        )

    def to_document(self) -> dict[str, JsonValue]:
        return {**Refusal.to_document(self), "dependants": list(self.dependants)}


def engineering(
    code: str, stopped: str, why: str, fix: str, pointer: str | None = None
) -> Refusal:
    """An engineering refusal: the execution cannot proceed as asked."""
    return Refusal(code, stopped, why, fix, RefusalClass.ENGINEERING, pointer)


def validity(
    code: str, stopped: str, why: str, fix: str, pointer: str | None = None
) -> Refusal:
    """A validity refusal: the experiment would not mean what it says."""
    return Refusal(code, stopped, why, fix, RefusalClass.VALIDITY, pointer)


def refused(
    code: str,
    stopped: str,
    why: str,
    fix: str,
    refusal_class: RefusalClass = RefusalClass.ENGINEERING,
    pointer: str | None = None,
) -> Refused:
    """The exception `Refused` with one refusal, engineering unless `refusal_class`
    says otherwise."""
    return Refused(Refusal(code, stopped, why, fix, refusal_class, pointer))


def refuse(
    code: str,
    stopped: str,
    why: str,
    fix: str,
    refusal_class: RefusalClass = RefusalClass.ENGINEERING,
    pointer: str | None = None,
) -> NoReturn:
    """Raise `refused(...)`."""
    raise refused(code, stopped, why, fix, refusal_class, pointer)


__all__ = ["SchemaPackageRefusal", "engineering", "refuse", "refused", "validity"]
