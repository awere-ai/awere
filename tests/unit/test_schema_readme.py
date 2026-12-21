"""The examples of spec/schema/README.md are documents and values that behave as stated."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from awere.base.canonical import JsonValue
from awere.base.schema import Schema, ValidationError, schema_from_value, validate

README = Path(__file__).resolve().parents[2] / "spec" / "schema" / "README.md"
DIGEST = "sha256:" + "ab" * 32


def _schemas() -> dict[str, Schema]:
    blocks = re.findall(r"```json\n(.*?)\n```", README.read_text("utf-8"), re.DOTALL)
    loaded = [schema_from_value(json.loads(block)) for block in blocks]
    return {schema.id: schema for schema in loaded}


def test_every_example_document_loads() -> None:
    assert set(_schemas()) == {"example.chat", "example.score", "example.tags"}


CHAT: list[tuple[JsonValue, JsonValue | str]] = [
    ({"kind": "user"}, {"kind": "user", "parts": []}),
    (
        {"kind": "user", "parts": [{"kind": "text", "text": "hi"}]},
        {"kind": "user", "parts": [{"kind": "text", "text": "hi"}]},
    ),
    (
        {"kind": "tool", "call_id": "call_7"},
        {"kind": "tool", "call_id": "call_7", "parts": []},
    ),
    ({"kind": "tool", "call_id": "7"}, "/call_id"),
    ({"kind": "robot"}, "/kind"),
    ({"role": "user"}, "/kind"),
    ({"kind": "user", "parts": [{"kind": "text", "text": ""}]}, "/parts/0/text"),
    (
        {
            "kind": "user",
            "parts": [
                {
                    "kind": "image",
                    "ref": {"digest": DIGEST, "size": 3, "media_type": "image/png"},
                }
            ],
        },
        {
            "kind": "user",
            "parts": [
                {
                    "kind": "image",
                    "ref": {"digest": DIGEST, "size": 3, "media_type": "image/png"},
                }
            ],
        },
    ),
]
SCORE: list[tuple[JsonValue, JsonValue | str]] = [
    (
        {"player": "ann", "score": 3},
        {"player": "ann", "score": 3, "level": "easy", "history": []},
    ),
    ({"player": "ann", "score": -1}, "/score"),
    ({"player": "ann", "score": 3, "history": [{"at": 1}]}, "/history/0/points"),
]
TAGS: list[tuple[JsonValue, JsonValue | str]] = [
    ({"tags": ["a", "b"]}, {"tags": ["a", "b"]}),
    ({"tags": ["b", "a"]}, "/tags/1"),
    ({"tags": ["A"]}, "/tags/0"),
]


@pytest.mark.parametrize(
    ("schema_id", "value", "expected"),
    [
        (schema_id, value, expected)
        for schema_id, cases in (
            ("example.chat", CHAT),
            ("example.score", SCORE),
            ("example.tags", TAGS),
        )
        for value, expected in cases
    ],
)
def test_the_example_values_behave_as_the_readme_says(
    schema_id: str, value: JsonValue, expected: JsonValue | str
) -> None:
    schema = _schemas()[schema_id]
    if isinstance(expected, str):
        with pytest.raises(ValidationError) as caught:
            validate(schema, value)
        assert caught.value.pointer == expected
    else:
        assert validate(schema, value) == expected
