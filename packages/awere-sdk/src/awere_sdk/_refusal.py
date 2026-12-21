"""The shared refusal and notice types of planning (spec S6 6.6, S10 10.12).

Every AWERE refusal carries what was stopped, why it matters, the fix and a class.
Planning produces `Refusal` values; S10 run control reuses the same type for refusals
during a run. A `Notice` is a planning observation that does not refuse.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum

from awere_sdk.canonical import JsonValue


class RefusalClass(StrEnum):
    """Whether a refusal concerns the experiment's validity or its execution."""

    VALIDITY = "validity"
    ENGINEERING = "engineering"


@dataclass(frozen=True, slots=True)
class Refusal:
    """A refusal with the stopped/why/fix fields and the class of S10 10.12.

    `code` is a stable identifier of the check that refused, for tools and tests.
    `pointer` is the JSON pointer of the member that broke the format of a document,
    for a refusal that reads one.
    """

    code: str
    stopped: str
    why: str
    fix: str
    refusal_class: RefusalClass
    pointer: str | None = None

    def __post_init__(self) -> None:
        for name in ("code", "stopped", "why", "fix"):
            if not getattr(self, name):
                raise ValueError(f"a refusal states its {name}")

    def to_document(self) -> dict[str, JsonValue]:
        """Encode the refusal as a JSON object."""
        document: dict[str, JsonValue] = {
            "class": self.refusal_class.value,
            "code": self.code,
            "fix": self.fix,
            "stopped": self.stopped,
            "why": self.why,
        }
        if self.pointer is not None:
            document["pointer"] = self.pointer
        return document

    @classmethod
    def from_document(cls, document: Mapping[str, JsonValue]) -> Refusal:
        """The refusal that `to_document` wrote."""
        pointer = document.get("pointer")
        return cls(
            str(document["code"]),
            str(document["stopped"]),
            str(document["why"]),
            str(document["fix"]),
            RefusalClass(str(document["class"])),
            None if pointer is None else str(pointer),
        )

    def __str__(self) -> str:
        return (
            f"{self.refusal_class.value} refusal [{self.code}]: stopped: {self.stopped};"
            f" why: {self.why}; fix: {self.fix}"
        )


@dataclass(frozen=True, slots=True)
class Notice:
    """A planning notice: something to know about a run that is not refused.

    `subjects` names the instances or ports the notice is about.
    """

    code: str
    message: str
    subjects: tuple[str, ...] = ()

    def to_document(self) -> dict[str, JsonValue]:
        """The notice as a portable value."""
        return {
            "code": self.code,
            "message": self.message,
            "subjects": [*self.subjects],
        }


class Refused(Exception):
    """An operation was refused; `refusals` say what was stopped, why and the fix.

    Planning, run control (S10 10.12) and the public `awere.runs` raise it. A
    refusal states its class: `validity` (the experiment would not mean what it
    says) or `engineering` (the execution cannot proceed as asked).
    """

    def __init__(self, *refusals: Refusal) -> None:
        if not refusals:
            raise ValueError("a refusal states what it stopped")
        super().__init__("; ".join(str(r) for r in refusals))
        self.refusals: tuple[Refusal, ...] = refusals

    def __reduce__(self) -> tuple[object, ...]:
        """Keep the refusals when another process raised this."""
        return type(self), self.refusals, self.__dict__

    @property
    def refusal(self) -> Refusal:
        """The first refusal."""
        return self.refusals[0]
