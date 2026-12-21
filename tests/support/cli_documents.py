"""The types of the command line's documents (spec S11 11.4), for checking its output.

The table of formats is read from `spec/S11-command-line.md` and the type document is the
schema that S11 names as normative, so that a document the command line writes is checked
against what the spec promises.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from functools import cache
from pathlib import Path
from typing import Any

from pytest import MonkeyPatch

from awere.base.schema import Schema, schema_from_value, validate
from tests.support.builtin_schemas import s11_cli_schema

SPEC = Path(__file__).parents[2] / "spec" / "S11-command-line.md"


@cache
def _spec() -> tuple[Schema, dict[str, str]]:
    text = SPEC.read_text(encoding="utf-8")
    schema = schema_from_value(json.loads(s11_cli_schema().read_text("utf-8")))
    types = dict(
        re.findall(
            r"^\| `(awere\.cli\.[a-z-]+)` \| \d+ \|[^|]*\| `(\w+)` \|$", text, re.M
        )
    )
    assert "awere.cli.init" in types
    return schema, types


@cache
def versions() -> dict[str, int]:
    """The version that S11 11.4 gives each document, by `format`."""
    text = SPEC.read_text(encoding="utf-8")
    return {
        name: int(version)
        for name, version in re.findall(
            r"^\| `(awere\.cli\.[a-z-]+)` \| (\d+) \|", text, re.M
        )
    }


def check(document: dict[str, Any]) -> None:
    """Raise `AssertionError` unless `document` is a valid S11 document of its format."""
    schema, types = _spec()
    format_ = document["format"]
    assert format_ in types, f"{format_} is not a document of S11 11.4"
    assert document["version"] == versions()[format_], format_
    try:
        validate(schema, document, types[format_])
        if format_ == "awere.cli.conformance":
            # The report is a document of its own (S2 2.13 item 5, S5 5.16 item 2),
            # whose type the suite names.
            validate(schema, document["report"], REPORTS[document["suite"]])
    except ValueError as error:
        raise AssertionError(f"{format_} does not conform to S11: {error}") from None


REPORTS = {"component": "ComponentReport", "protocol": "ProtocolReport"}
"""The type of the `report` of `awere.cli.conformance`, by its `suite`."""


def install(monkeypatch: MonkeyPatch) -> None:
    """Validate CLI documents written by in-process tests on either output stream."""
    from awere.cli.output import Output
    from tests.support.format_schemas import VIOLATIONS

    write = Output._write
    error = Output.error

    def validate_output(value: Mapping[str, Any]) -> None:
        if not str(value.get("format", "")).startswith("awere.cli."):
            return  # S11 also has commands that write a native document verbatim.
        try:
            check(dict(value))
        except (AssertionError, KeyError) as failure:
            VIOLATIONS.append(str(failure))

    def checked_write(output: Output, value: Mapping[str, Any]) -> None:
        validate_output(value)
        write(output, value)

    def checked_error(output: Output, message: str) -> None:
        if output.json and message.startswith("{"):
            validate_output(json.loads(message))
        error(output, message)

    monkeypatch.setattr(Output, "_write", checked_write)
    monkeypatch.setattr(Output, "error", checked_error)
