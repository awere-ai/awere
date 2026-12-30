---
description: Check a schema release before distributing it with a component.
---

# Validate and use a schema release

A schema describes the values a program accepts. Check a set of schemas and make them available to other programs.

## Check and pack a release

Prepare the `chess-release` source with the schema documents and any vectors
you want the release check to exercise.

```console
awere schema check chess-release
awere release pack chess-release -o build
awere release check build
```

The release check validates the descriptor, layout, component packages, schema documents and their vectors. The path of each schema must match its id and version. Use `awere schema check` on a release source or on individual documents. It reports invalid documents and incompatible minor versions with their diagnostic codes.

## Vectors

A vector file mirrors its document path under `vectors/`, for example `vectors/bob.chess.move/1.0.json`, and lists cases that any
implementation can run: a value, the type to check it against (the root when absent), and either
`ok`, the value with defaults applied, or `error`, the JSON pointer of the first fault.

```json
{
  "format": "awere.schema-vectors",
  "version": 1,
  "cases": [
    {"name": "a move", "value": {"source": "e2", "target": "e4"}, "ok": {"source": "e2", "target": "e4", "comment": ""}},
    {"name": "missing target", "value": {"source": "e2"}, "error": "/target"}
  ]
}
```

## Use a package in an experiment

```console
awere install build
awere list schemas
```

`install` checks the release and adds its documents to the experiment's
schema pool, `.awere/schemas/<id>/<major>.<minor>.json`. A document that is in the pool already is
skipped; a different document under the same `(id, version)` is refused (`schema_conflict`, with
both digests), and so is a document with the id of a built-in schema (`schema_id_builtin`).
Vectors are not installed. Planning resolves every schema a manifest names from the built-ins,
then from the pool; a missing one is `schema_unresolved`, with the fix to install the release that
provides it. `gc` never removes pool documents.

Where a document came from is not recorded: a schema is its `(id, version)` and its digest. The
lock records the digest; a run directory and its run export carry the schemas its lock names, so
a run's messages and configuration can be checked from the export alone, and a checkpoint file
carries them too; an experiment export carries the whole pool. Restore, derive and rerun, also in
another experiment, refuse a pool document that is not the one the run's lock records
(`schema_conflict`): install the release the run was planned with.

## Check a component without an experiment

```console
awere component check PACKAGE --schemas build
```

`--schemas DIR` (repeatable) fills the check's own schema pool with the releases you name.
`awere-sdk check` supplies a staged release with the schemas it uses.
Inside an experiment directory (found from the current directory, or `-e DIR`), the experiment's
pool is used as well; a schema that both provide must be the same document. Since the result can
depend on the directory you run it in, the report names the schema sources it used (the line
`schema sources:`, and `schema_sources` with `--json`).

To check a value against a schema of a release:

```console
awere schema validate build bob.chess.observation 1.0 value.json
```

To check several values in one command, add an `ID VERSION VALUE` triple for each. The command
stops at the first invalid value and names it.

`awere component init DIR --schemas PACKAGE_DIR` writes a hand-written component's message and
config schemas into the release source you name (as `<name>.<component>.value` and
`<name>.<component>.config`), or, without `--schemas`, into a new release source beside the component.

## Validating values

The SDK has no module of its own for schema documents: a value is validated through its
schema class. An instance is checked when it is built, encoded and decoded, and an error is
`sdk.SchemaError` with the JSON `pointer` of the fault. To check JSON text, decode it with
the class; to check a JSON file against an exported document, use `awere schema validate`
on `build`.

```python
import awere_sdk as sdk
from chess.schemas import Move

move = Move.decode(b'{"source": "e2", "target": "e4"}')
assert move.comment == ""  # the default is applied
try:
    Move.decode(b'{"source": "e2"}')
except sdk.SchemaError as error:
    assert error.pointer == "/target"
```

```bash
awere schema validate build bob.chess.move 1.0 move.json
```

Specification — [S2 §2.3.1](../spec/S2-component-model.md), [S3 Ports and compatibility](../spec/S3-ports-and-compatibility.md), [Schema language](../spec/schema/README.md)

## Published ids and layout

The document under `schemas/ID/MAJOR.MINOR.json` must have that id and version. A new schema version is another file beside the previous one. A published `(id, version)` identifies immutable bytes. Publishing changes to the release requires a fresh `release_version`. Put code in component packages under `components/`. Hidden entries such as `.git` and `.gitkeep` are ignored in release layout checks.

A published schema's id is `<publisher>.<name>[.<name>…]`, every segment in lowercase
kebab-case: `bob.chess.world-config`. The publisher is whoever maintains the document, whatever
format it describes: AWERE's OpenAI chat schema is `awere.openai-chat.message`. `awere` is
reserved for the AWERE project. An id without a publisher prefix, such as `turn-based.observation` in
the examples, is private. An id in a package has at least two segments (`<name>.<local>`) and
no `/`: a document with a single-segment id such as `obs` is valid on its own, but no package
or pool can hold it, so rename it before you put it in a package. A schema ID
normally begins with the release name followed by a dot. An ID outside that
namespace is accepted only when a component in the release references that
exact ID and version in its configuration or ports. Otherwise the check reports
`schema_id_outside_release`. The full language rule, and
the rules for evolving a schema, are in the specification of the [schema language](../spec/schema/README.md).
