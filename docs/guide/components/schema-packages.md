# Share schemas in a release {#schema-packages}

Publish schemas with your components or in a release of their own.
Generate Python bindings from another project’s released JSON.

## Layout {#layout}

```text
chess-release/
    awere-release.json  {"format": "awere.release", "version": 1, "name": "bob.chess", "release_version": "1.0.0"}
    components/        optional
    schemas/
        bob.chess.observation/
            1.0.json
            1.1.json
        bob.chess.move/
            1.0.json
        bob.chess.world-config/
            1.0.json
    vectors/           optional
        bob.chess.observation/
            1.0.json
```

Use a lowercase publisher prefix such as `bob.chess`. Reserve `awere` for
built-ins. Keep published files immutable. Add a file for each new schema
version and raise `release_version`. See [ids and layout](../../reference/validate-a-schema-release.md#published-ids-and-layout).

## Export the project’s schemas {#the-projects-schema-package}

Bind each own root at the top level of `<package>.schemas`. See [schema classes](schemas-and-config.md#schema-classes). The SDK checks that own ids use the namespace in `[tool.awere-sdk] name` (`schema_namespace_mismatch`) and refuses own roots declared elsewhere (`schema_outside_schemas_module`). These rules keep the exported own schemas consistent across pack commands.

```console
awere-sdk pack --component chess.world:World
awere release check build
```

Publish the whole `build/` release. Its `schemas/` tree contains the indented, sorted JSON documents.

### Publish a new minor version

Schema type names come from Python class names. Define each minor version in its own
submodule so the classes can keep the same names. Bind both roots in
`<package>.schemas`. The aliases here give each root a distinct Python binding.

```{.python title="src/messages/schemas/v1_0.py"}
--8<-- "docs/_snippets/guides/schema-versions/src/messages/schemas/v1_0.py"
```

```{.python title="src/messages/schemas/v1_1.py"}
--8<-- "docs/_snippets/guides/schema-versions/src/messages/schemas/v1_1.py"
```

```{.python title="src/messages/schemas/__init__.py"}
--8<-- "docs/_snippets/guides/schema-versions/src/messages/schemas/__init__.py"
```

For a schemas-only SDK project, set `components = []` in `[tool.awere-sdk]`.
For the example above, create an empty `src/messages/__init__.py` and use these project settings.

```{.toml title="pyproject.toml"}
--8<-- "docs/_snippets/guides/schema-versions/pyproject.toml"
```

Run `awere-sdk pack` and `awere release check build` in the project.
The release contains both `schemas/bob.messages.notice/1.0.json` and
`schemas/bob.messages.notice/1.1.json`. In an experiment, use
`awere install PATH/TO/build` to install both versions.
If you already have JSON documents, use the [release layout](#layout) and
`awere release pack chess-release -o build`.

When other components depend on your messages, upgrade receivers before senders.
Planning refuses a connection if the sender uses a newer minor than the receiver.
See [message compatibility](../../spec/S3-ports-and-compatibility.md#35-compatibility).

## Read an installed schema

Look up an installed schema by ID and version. See [schema inspection](../../reference/cli/awere.md#awere-show-schema).

## Others' schemas: schema sync

A schema that another team publishes is a JSON document in their release. It stays the
source. `awere-sdk schema sync` caches the release and generates a Python module
from it.

In this session, `../partner/turn-based/build` is the packed `turn-based` example and the working directory is the consuming component project.

```bash
--8<-- "docs/_snippets/guides/schema-sync.sh:sync"
```

[Full tested session](https://github.com/awere-ai/awere/blob/main/docs/_snippets/guides/schema-sync.sh)

```text
--8<-- "docs/_snippets/out/schema-sync.txt"
```

[Recorded output](https://github.com/awere-ai/awere/blob/main/docs/_snippets/out/schema-sync.txt)

Commit the generated modules. On a clean machine `awere-sdk pack` still
needs the schema documents. With the example’s cache, run
`awere-sdk schema sync --from ../partner/turn-based/build --cache ../cache`
once before `awere-sdk pack --cache ../cache`. Alternatively, pack inside
an experiment with the release installed.

In CI add `--check` to the sync command above. It writes nothing and
exits 1 if it would fill the cache even when every module is current.
Without `--from`, missing documents give `schema_not_cached`.

A generated module is never edited. It names its document and digest, and its classes are
schema classes like your own:

```{.python}
--8<-- "docs/_snippets/guides/turn_based_observation_v1_0.py"
```

[Full generated binding](https://github.com/awere-ai/awere/blob/main/docs/_snippets/guides/turn_based_observation_v1_0.py)

A binding from `schema sync` always exports `SCHEMA`. When the document has a root,
`SCHEMA` names it. A root class takes its name from the document's root type.
Use `from demo.external.turn_based_observation_v1_0 import SCHEMA as Observation`.
If digests conflict, ask the publisher for a new version. Delete the old
module only if it represents an incorrect document.
See [cache options and binding names](../../reference/cli/awere-sdk.md#schema-sync-and-generated-bindings).

- [Use the built-in schemas](../../reference/built-in-schemas.md)
- [Validate and use a schema release](../../reference/validate-a-schema-release.md)

Specification — [S2 §2.3.1](../../spec/S2-component-model.md), [S3 Ports and compatibility](../../spec/S3-ports-and-compatibility.md), [Schema language](../../spec/schema/README.md)
