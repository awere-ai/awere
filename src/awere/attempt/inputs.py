"""An attempt's original authored input and its size limit."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

from awere.base.canonical import canonical_bytes
from awere.base.refusal import RefusalClass
from awere.base.refusing import refuse
from awere.values.common import Sha256Digest

AUTHORED_INPUT_LIMIT = 32 * 1024 * 1024
"""Maximum bytes of the canonical JSON value of an attempt's authored input."""

type InputKind = Literal["run_spec", "change_set"]


@dataclass(frozen=True, slots=True)
class AuthoredInput:
    """The exact document supplied to an attempt (S7B 7B.9)."""

    kind: InputKind
    digest: str
    source: str | None
    text: str = field(repr=False)

    @classmethod
    def from_bytes(
        cls, kind: InputKind, source: str | None, data: bytes
    ) -> AuthoredInput:
        if len(data) > AUTHORED_INPUT_LIMIT:
            _input_too_large(source)
        item = cls(
            kind, Sha256Digest.from_bytes(data).value, source, data.decode("utf-8")
        )
        item.check_size()
        return item

    def check_size(self) -> None:
        if len(canonical_bytes(self.document())) > AUTHORED_INPUT_LIMIT:
            _input_too_large(self.source)

    def document(self) -> dict[str, str]:
        document = {
            "kind": self.kind,
            "digest": self.digest,
            "text": self.text,
        }
        if self.source is not None:
            document["source"] = self.source
        return document


def _input_too_large(
    source: str | None, limit: str = "32 MiB encoded input limit"
) -> None:
    refuse(
        "input_too_large",
        f"starting an attempt with {source or 'an in-memory document'}",
        f"the authored input would exceed the {limit}",
        "reduce the size of the authored document and try again",
        RefusalClass.VALIDITY,
    )
