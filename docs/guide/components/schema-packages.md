# Share schemas in a release {#schema-packages}

Publish schemas with your components or in a release of their own.
Generate Python bindings from another project’s released JSON.

## Layout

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

Publish the whole `build/` release. Its `schemas/` tree contains the indented, sorted JSON documents. To publish a new schema version, bind another class with the new `version` and keep the old one if clients still use it. For a schemas-only release, create the layout above and use `awere release pack chess-release -o build`.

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

Sync caches documents by digest and regenerates existing bindings. In CI
use `--check` to detect changes without writing. Check the generated modules
into version control.

A generated module is never edited. It names its document and digest, and its classes are
schema classes like your own:

```{.python}
--8<-- "docs/_snippets/guides/turn_based_observation_v1_0.py"
```

[Full generated binding](https://github.com/awere-ai/awere/blob/main/docs/_snippets/guides/turn_based_observation_v1_0.py)

Import the class with `from demo.external.turn_based_observation_v1_0 import Root as Observation`.
If digests conflict, ask the publisher for a new version. Delete the old
module only if it represents an incorrect document. Pack can also use matching
schema documents installed in the enclosing experiment.
See [cache options and binding names](../../reference/cli/awere-sdk.md#schema-sync-and-generated-bindings).

- [Use the built-in schemas](../../reference/built-in-schemas.md)
- [Validate and use a schema release](../../reference/validate-a-schema-release.md)

Specification — [S2 §2.3.1](../../spec/S2-component-model.md), [S3 Ports and compatibility](../../spec/S3-ports-and-compatibility.md), [Schema language](../../spec/schema/README.md)
