---
description: Look up the types and constraints available in an AWERE schema.
---

# Choose schema constructs and represent values

A schema describes which values a message can carry. Choose how to represent Python values so another program can read them.

### Every construct of the language

| Schema language | Python |
|---|---|
| document `id`, `version` | `@sdk.schema(id=, version=)` on a `Struct` or `Union` class; `sdk.alias(id, version, T)`; `sdk.library(id, version, types=)` |
| `format`, `format_version` | implied (`awere.schema`, 1) |
| document `description` | `description=` |
| `root`, a named struct or union (`{"type": "Move"}`) | `@sdk.schema` on the class |
| `root`, an inline struct or union | `@sdk.schema(..., inline=True)` on a class declared with `inline=True` |
| `root`, anything else (a base type, an enum, a collection, an object, a named alias) | `sdk.alias(id, version, <type>)` |
| no `root` | `sdk.library(id, version, types=(...))` |
| `types` | every named class and `type X = ...` alias reachable from the root, and `types=(...)` for others |
| `bool`, `int`, `float`, `string` | `bool`, `int`, `float`, `str` |
| `number` | exactly <code>int &#124; float</code>; a value keeps its form (a Python `int` is an integer, a `float` a float) |
| `any` | `sdk.JsonValue` |
| `enum`, inline or named | `Literal["a", "b"]`, or `type Level = Literal["a", "b"]` (export sorts the values) |
| `struct`, named or inline | `class X(sdk.Struct)`, or `class X(sdk.Struct, inline=True)` |
| `union` with `by` | `class U(sdk.Union, by="kind")`, each variant `class V(U, variant="v")`; inline: `inline=True` on the base |
| union `common`, variant `fields` | the fields of the base class, the fields of the variant class |
| `list`, `set`, `map` | `list[T]`, `frozenset[T]`, `dict[str, T]` (a set's elements are written in ascending order) |
| `object` with `media_types` | `Annotated[sdk.Object, sdk.MediaTypes("image/png", ...)]`. Types match exactly, in lower case and without wildcards. A minor version cannot add one |
| a reference `{"type": "Name"}` | the class or the `type` alias, by name |
| a named definition of a base type | `type Tag = Annotated[str, sdk.Pattern("[a-z]{1,8}")]` |
| `min`, `max` | `Annotated[T, sdk.Min(v), sdk.Max(v)]`, `v` in the type's own form (`1` or `1.0`) |
| `min_length`, `max_length` | `sdk.MinLength(n)`, `sdk.MaxLength(n)`: on the collection, `Annotated[list[T], sdk.MaxLength(8)]`; on its elements, `list[Annotated[str, sdk.MinLength(1)]]`. A string is counted in Unicode code points, not bytes |
| `pattern` | `sdk.Pattern("...")`, an I-Regexp (RFC 9485) that matches the whole string |
| a required field | `x: T` |
| `optional: true` without a default | <code>x: T &#124; None = None</code> |
| `optional: true` with `default: d` | `x: T = d` (the attribute is a `T`: the reader applies the default) |
| an empty collection as the default | `= []`, `= frozenset()`, `= {}` (the SDK makes each a fresh value) |
| an `any` field | `x: sdk.JsonValue`; `None` is JSON `null`, never absence |
| an optional `any` field without a default | <code>x: sdk.JsonValue &#124; sdk.Absent = sdk.ABSENT</code>: `sdk.ABSENT` leaves it out, `None` sends `null` |
| an optional `any` field with `default: d` | `x: sdk.JsonValue = d`; `None` sends `null` and cannot be the default |
| a field name that Python cannot use (`class`, `encode`) | `class_: str = sdk.field(name="class")` |
| a type name that Python cannot use (`None`, `True`, `False`) | `class None_(sdk.Struct, name="None")`; for a `type` alias, `sdk.Name("None")` inside its `Annotated` |

Descriptions:

| Description of | Python |
|---|---|
| the document | `description=` of `schema`, `alias` or `library` |
| a named or inline struct, union or variant | the class docstring (as `inspect.cleandoc` gives it), or `doc=` in the class keywords; not both |
| a field | `sdk.field(doc=...)`; on a field whose type is an inline class, the class docstring instead |
| any other type position (an element, a root reference, a named alias) | `sdk.Doc("...")` inside `Annotated`; `root_doc=` for the root reference of `@sdk.schema` |

Other rules:

- A schema class may have methods, properties and `ClassVar`s.
- A `Struct` and a variant are never subclassed. A `Union` base is never instantiated.
- A class used at two places with `inline=True` is refused: drop `inline=True` to name it.
- Two reachable classes with one name are refused (`schema_name_clash`); give one `name=`.
- A recursive class (`children: list[Node]`) needs `from __future__ import annotations` or a
  string annotation, as usual in Python.

### What has no form

Everything the language can say has exactly one Python form, and every Python form has
exactly one document. A type outside the table has no form, and its export raises
`sdk.SchemaError` (pack refuses it as `schema_python_invalid`), naming the class, the field
and the fix:

| Python | Why, and the fix |
|---|---|
| <code>list[int &#124; None]</code>, a root <code>T &#124; None</code> | an element or a root is never null; only a field is optional |
| <code>T &#124; None</code> without `= None` | an optional field has a default: write <code>x: T &#124; None = None</code> |
| <code>Move &#124; Board</code> | an untagged union has no form: use an `sdk.Union` |
| `tuple[int, str]`, `bytes`, `datetime` | no such type: use a list, an `sdk.Object`, or text |
| `Literal[1]` | an enum lists text values |
| `dict[int, T]` | a map's keys are text: `dict[str, T]` |
| `frozenset[Move]` | a set's elements are integers, text or enum values |
| `type A = B` | a named definition that is another name: use `B` |
| a constraint on a reference | put it on the definition |

A float field with an integer default (`weight: float = 1`) is exported as `1.0`; an integer
beyond 2^53 is refused there.

- [Work with schema values](schema-values.md)

Specification — [S2 Component model](../spec/S2-component-model.md), [S3 Ports and compatibility](../spec/S3-ports-and-compatibility.md), [Schema language](../spec/schema/README.md)

## Configuration checks

| Check | Where | Result |
| --- | --- | --- |
| Shape, scalar bounds and container length | AWERE validates the declared schema while planning. The SDK also validates it when it loads configuration. | Planning refuses an invalid field with `config_invalid` and a pointer. |
| Relations between fields or a semantic constraint | The SDK calls `check_config(self, config)` before `initialize` or `restore`. The test driver also calls it. | Raise `sdk.Invalid(pointer, reason)` to report `config_check_failed`. |

| Check | Where it belongs | When it runs |
|---|---|---|
| One field's range, length or pattern | A constraint such as `Annotated[int, sdk.Min(1)]` | Planning, before any host starts |
| A relationship between fields | `Component.check_config(config)` | Initialize and restore |
| The environment, such as a bound route | `initialize(ctx, config)` | Initialize |

Patterns already match the whole string. Omit `^` and `$` anchors when writing a
pattern. Use `\^` for a literal caret and `[$]` for a literal dollar.
