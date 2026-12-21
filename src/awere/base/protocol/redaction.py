"""Credential redaction of diagnostics (spec S5 5.9, 5.12 item 4).

Replace each known nonempty credential value with ``<redacted>``, longest first.
Tracebacks and diagnoses can quote a value with Python or JSON escapes.
The host redacts before sending. The framework redacts again before recording.
"""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Iterable, Mapping

from awere.base.generated import host_protocol_1 as wire

REDACTED = "<redacted>"


class Redactor:
    """Replaces known credential values in text, portable values and failure records."""

    def __init__(self, credentials: Iterable[str] = ()) -> None:
        self._needles: tuple[str, ...] = ()
        self.add(credentials)

    def add(self, credentials: Iterable[str]) -> None:
        needles = set(self._needles)
        for credential in credentials:
            if credential:
                needles.add(credential)
                needles.add(repr(credential)[1:-1])
                needles.add(ascii(credential)[1:-1])
                needles.add(json.dumps(credential)[1:-1])
                needles.add(json.dumps(credential, ensure_ascii=False)[1:-1])
        self._needles = tuple(sorted(needles, key=lambda text: (-len(text), text)))

    def text(self, text: str) -> str:
        for needle in self._needles:
            if needle:
                text = text.replace(needle, REDACTED)
        return text

    def value(self, value: object) -> object:
        """A copy of a portable value with every string redacted (keys too)."""
        if isinstance(value, str):
            return self.text(value)
        if isinstance(value, (list, tuple)):
            return [self.value(item) for item in value]
        if isinstance(value, Mapping):
            return {
                self.text(str(key)): self.value(item) for key, item in value.items()
            }
        return value

    def failure(self, body: wire.FailureBody) -> wire.FailureBody:
        """The failure record with message, code, detail and diagnosis redacted."""
        return dataclasses.replace(
            body,
            code=None if body.code is None else self.text(body.code),
            component_diagnosis=self.value(body.component_diagnosis),
            detail=None if body.detail is None else self.text(body.detail),
            message=self.text(body.message),
        )

    def refusal(self, body: wire.ProtocolErrorBody) -> wire.ProtocolErrorBody:
        return wire.ProtocolErrorBody(
            fix=self.text(body.fix),
            stopped=self.text(body.stopped),
            why=self.text(body.why),
        )

    def __bool__(self) -> bool:
        return bool(self._needles)
