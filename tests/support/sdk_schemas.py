"""The schemas of the SDK example components (`sdk_components`), as documents.

A component package carries no schemas: the tests put these into schema pools
(`sdk_examples`), and `fixture_schemas.py` of `sdk_components` holds their classes,
generated from these documents (`python -m tests.support.fixture_schema_modules`).
"""

from __future__ import annotations

from typing import Any

from awere_sdk.canonical import JsonValue


def _struct(schema_id: str, **fields: dict[str, Any]) -> dict[str, JsonValue]:
    return {
        "format": "awere.schema",
        "format_version": 1,
        "id": schema_id,
        "version": "1.0",
        "root": {"type": "Root"},
        "types": {"Root": {"type": "struct", "fields": fields}},
    }


SCHEMAS: dict[tuple[str, str], JsonValue] = {
    ("example.config", "1.0"): _struct(
        "example.config", name={"type": "string", "optional": True, "default": "agent"}
    ),
    ("turn.obs", "1.0"): _struct(
        "turn.obs", turn={"type": "int"}, action={"type": "int"}
    ),
    ("turn.act", "1.0"): _struct(
        "turn.act",
        agent={"type": "string"},
        action={"type": "int"},
        observed={"type": "int"},
    ),
    ("ask.question", "1.0"): _struct("ask.question", q={"type": "int"}),
    ("ask.answer", "1.0"): _struct("ask.answer", a={"type": "int"}),
    ("chaos.config", "1.0"): _struct(
        "chaos.config",
        mode={"type": "string", "optional": True, "default": "none"},
        at={"type": "int", "optional": True, "default": 0},
        marker={"type": "string", "optional": True},
        bulk={"type": "int", "optional": True, "default": 0},
    ),
    # A port that carries one object (S5 5.5.2).
    ("blob.data", "1.0"): {
        "format": "awere.schema",
        "format_version": 1,
        "id": "blob.data",
        "version": "1.0",
        "root": {"type": "object", "media_types": ["application/octet-stream"]},
        "types": {},
    },
    # A port whose values hold objects inside them (S5 5.5.2, 5.7.2).
    ("doc.data", "1.0"): _struct(
        "doc.data",
        caption={"type": "string"},
        image={"type": "object", "media_types": ["image/png"], "optional": True},
        gallery={
            "type": "map",
            "of": {"type": "object", "media_types": ["image/png"]},
            "optional": True,
            "default": {},
        },
        note={"type": "any", "optional": True},
    ),
}


FILES_CONFIG: dict[str, Any] = {
    "format": "awere.schema",
    "format_version": 1,
    "id": "files.config",
    "version": "1.0",
    "root": {"type": "Root"},
    "types": {
        "Root": {
            "type": "struct",
            "fields": {
                "count": {"type": "int", "optional": True, "default": 3},
                "size": {"type": "int", "optional": True, "default": 500},
                "hook": {"type": "bool", "optional": True, "default": False},
                "tree": {"type": "bool", "optional": True, "default": False},
                "model_size": {"type": "int", "optional": True, "default": 1000},
                "big": {"type": "int", "optional": True, "default": 0},
                "table": {"type": "int", "optional": True, "default": 0},
            },
        }
    },
}
"""The configuration of `state_files` (its tests add it to the pool)."""
