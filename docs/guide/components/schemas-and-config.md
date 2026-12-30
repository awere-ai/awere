---
description: Define schemas and constraints for messages, configuration and saved state, and check configuration before a run.
---

# Schemas, constraints and config checks

Define message and configuration schemas in Python. Use constraints to
catch invalid settings before AWERE starts a host.

## Schema classes

In a struct, `x: sdk.JsonValue` requires a value and accepts JSON null.
The SDK rejects `x: sdk.JsonValue = None`. To allow omission, declare
`x: sdk.JsonValue | sdk.Absent = sdk.ABSENT`.

For bulk data use `Annotated[sdk.Object, sdk.MediaTypes("image/png")]`
with `Annotated` from `typing`.
List each allowed lowercase media type exactly. The SDK checks the whole
type and subtype, so wildcards and parameters are invalid. The bytes travel
in chunks. The message containing the reference must fit in one frame
(16 MiB for local hosts).

The project's own schemas are classes in `src/<package>/schemas.py`:

<!-- file: src/chess/schemas.py -->
```{.python title="src/chess/schemas.py"}
--8<-- "docs/_snippets/guides/chess_schemas.py:move-and-board"
```

```{.python title="src/chess/schemas.py"}
--8<-- "docs/_snippets/guides/chess_schemas.py:other-schemas"
```

[Full example](https://github.com/awere-ai/awere/blob/main/docs/_snippets/guides/chess_schemas.py)

`@sdk.schema` makes a class the **root** of a document. By default, the id joins the top-level
Python package name and the kebab-case class name with a dot, and the version is `1.0`.
In the package name, underscores become hyphens and uppercase letters become lowercase.
When the release uses a different name, call `sdk.namespace("bob.chess")` before declaring
schemas. Give an explicit id to preserve it when renaming a released class.

`sdk.Struct` is a
struct. A class based on `sdk.Union` is a union, and each subclass with `variant=` is one of
its variants. `sdk.alias(id, version, T)` makes any other type a root, and
`sdk.library(id, version, types=(...))` makes a document without a root. Pack exports this
`Observation` as:

```json
{
  "format": "awere.schema",
  "format_version": 1,
  "id": "bob.chess.observation",
  "root": {"type": "Observation"},
  "types": {
    "Observation": {
      "by": "kind",
      "common": {"turn": {"min": 0, "type": "int"}},
      "description": "What the World tells a player.",
      "type": "union",
      "variants": {
        "board": {
          "description": "The board after the last move.",
          "fields": {
            "image": {"media_types": ["image/png"], "optional": true, "type": "object"},
            "squares": {"default": {}, "of": {"type": "Piece"}, "optional": true, "type": "map"}
          }
        },
        "over": {
          "fields": {"winner": {"type": "enum", "values": ["black", "draw", "white"]}}
        }
      }
    },
    "Piece": {
      "type": "enum",
      "values": ["bishop", "king", "knight", "pawn", "queen", "rook"]
    }
  },
  "version": "1.0"
}
```

- [Choose schema constructs and represent values](../../reference/schema-constructs.md)

## Validating configuration

Express field limits with constraints such as `Annotated[int, sdk.Min(1)]`.
Patterns match the whole string. Check relationships between fields in
`check_config` and environment requirements in `initialize`.
See [validation order and errors](../../reference/schema-constructs.md#configuration-checks).

Raise `sdk.Invalid("/low", "must be at most high")` for a field or use an
empty JSON pointer for the whole configuration. Keep `check_config`
deterministic and free of side effects. It also runs before a restore. Changing or adding a constraint in a released schema
requires a new major version.

Specification — [S2 Component model](../../spec/S2-component-model.md), [S3 Ports and compatibility](../../spec/S3-ports-and-compatibility.md), [Schema language](../../spec/schema/README.md)
