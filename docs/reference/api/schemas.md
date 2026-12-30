---
description: Find Python types and functions for working with schemas and their values.
---

# Schemas and values

## Schema declarations

::: awere_sdk
    options:
      heading_level: 3
      members:
        - schema
        - namespace
        - Struct
        - Union
        - alias
        - library
        - field
        - Schema
        - SchemaError
        - Invalid

Use `@sdk.schema` on an `sdk.Struct` or `sdk.Union`, `sdk.alias`
for a simple root, and `sdk.library` for a rootless document. An author's
Python classes are the source for exported schemas. For imported schemas,
sync generates bindings from the published JSON, records its digest, and
exports the same canonical bytes.

A bare `@sdk.schema` defaults the version to `1.0` and the id to the
namespace followed by the kebab-case class name. Kebab case splits before a
capital after a lowercase letter or digit and before the last capital of a
run followed by lowercase text, then lowercases the result. `name=` sets the
type name inside the document. An initial underscore requires an explicit
id. The default namespace is the lowercase top-level package name, with
underscores replaced by hyphens. Call `sdk.namespace(...)` in the schema
module or a parent package before declaring its first root. The closest
declaration wins. An inferred id must use the release name as its namespace
at pack time. Pack refuses a different document under the same id and default
version in the output with `schema_conflict`. Synced roots use explicit
identities.

## Generated names

A generated module has a class for every struct, for every union and for every variant of a union
(in the Python SDK, `sdk.Struct` and `sdk.Union` classes, frozen dataclasses with `encode` and
`decode`), and a `type` alias for an enum and a named definition that is not a struct or union. A named type keeps its name. A struct or union defined inline is named by its path: the
type's name (or `Root`), the field names in CamelCase, `Item` for the elements of a collection, and
for a union variant the variant's name: `MessageUsage`, `MessagePartsItem` and `MessagePartsItemText`
are the struct of the field `usage` of `Message`, the union in the list `parts`, and its variant
`text`. There is no option to name an inline type; use a name in `types` for a class that code
mentions often, and prefer an import alias to editing a generated module, which a regeneration
overwrites. The Python SDK's module reaches the SDK as `import awere_sdk as _sdk`, so a type may
take any name of the SDK. A type name that Python or the module cannot use (`None`, `True`,
`False`, `Annotated`, `Literal`, `SCHEMA`) gets a trailing underscore and keeps its schema name
(`name=`), a field named like a Python keyword or like a name that the annotations or the class use
(`int`, `list`, `encode`, `mro`, ...) gets one too and keeps its wire name (`sdk.field(name=...)`). Two
types or two fields that would get the same Python name are told apart deterministically, so that
every valid document generates: a name that Python can use as it is keeps it (a named type before a
generated one, and a variant's fields after its union's common ones), and the others get trailing
underscores, in order, until they are free (the fields `class` and `class_` are the attributes
`class__` and `class_`; an inline struct whose generated name `MUsage` is a named type's is
`MUsage_`). The schema names and wire names stay as they are. Descriptions, enum values, defaults and the
source name reach the generated file only as escaped string literals or as a one-line comment.

`SCHEMA` is the generated binding for the root when the document declares one.
Generated bindings preserve declared defaults.

## Constraints and descriptions

::: awere_sdk
    options:
      heading_level: 3
      members:
        - Doc
        - Name
        - Min
        - Max
        - MinLength
        - MaxLength
        - Pattern
        - MediaTypes

Use schema constraints for individual fields. A new or changed constraint
requires a new major schema version. For project-owned patterns, pack
refuses an unescaped leading `^` or trailing `$`. An odd number of
backslashes before the final dollar escapes it, and the SDK exports the
literal as `[$]`. Synced schemas are exempt.

## Values and state references

::: awere_sdk
    options:
      heading_level: 3
      members:
        - JsonValue
        - Object
        - Absent
        - ABSENT
        - Duration
        - Value
        - FileState
        - DirectoryState
        - __version__
