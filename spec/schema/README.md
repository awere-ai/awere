# The schema language

`awere.schema` is AWERE's language-neutral schema language. Every document written in it is
a **schema**, identified by its `id` and `version` and by its digest. "Schema" names nothing
else: conformance scenarios are not schemas, the working store's layout is the store layout,
and a journal payload's version is its record version.

## Uses and where each lives

Schemas define document shapes. Readers also apply each format's rules for
encoding, digests, ordering and agreement across records or members. A field
of type `any` follows the format's rules for the values it can carry.

A schema is named by its use:

| Use | What it describes | Where it lives |
|---|---|---|
| **message schema** | the values of a port (S3), `awere.dynamic-instances` included ([S3 3.8](../S3-ports-and-compatibility.md#38-dynamic-instances)) | a release; `awere.dynamic-instances` is built in |
| **config schema** | a component's configuration (`config_schema`, [S2 2.3](../S2-component-model.md#23-declarations)) | a release |
| **protocol schema** | the host protocol's messages ([S5 5.5.2](../S5-host-protocol.md#552-schema)) | built in: [host-protocol-1.0.json](awere/schemas/host-protocol-1.0.json), `awere.host-protocol` |
| **CLI schema** | the documents of the command line ([S11 11.4](../S11-command-line.md#114-documents)) | built in: `awere.cli` |

Schemas are placed by kind, not by reuse: every schema lives in a release, and
component packages contain none; they reference every schema by `{id, version}` ([S2 2.3](../S2-component-model.md#23-declarations)). The
framework ships its own schemas as **built-in schemas** and resolves them without import:
`awere.host-protocol`, `awere.dynamic-instances`, `awere.cli`, the conformance probe's
`awere.probe.*` (`../conformance/probe.md`), `awere.conformance.requester.config` and the schemas of the serialized formats, listed under "Built-in schemas" below. The built-in tree is part of the specification and uses flat file names.
The framework's and the Python SDK's development scripts generate host-protocol code
from it ("Tools" below).
[dynamic-instances-1.0.json](awere/schemas/dynamic-instances-1.0.json) is `awere.dynamic-instances` version 1.0,
the schema of dynamic-instance request and reply ports ([S3 3.8](../S3-ports-and-compatibility.md#38-dynamic-instances)): `add{group, name, config, reference}`,
`remove{instance, reason, reference}` and the replies `added`, `removed` and `refused`, whose reasons are
`max_instances`, `unknown_group`, `not_authorized` and `unknown_instance`. The optional text `reference` is in
every variant, and a reply repeats it from its request.
Vectors:
[../vectors/schema-1.json](../vectors/schema-1.json) (documents, validation, objects,
compatibility, digests and the I-Regexp cases).

A document has `format: "awere.schema"`, `format_version: 1`, its schema `id` and `version`.
Other schema-language versions are
refused as [S0 §0.4](../S0-versioning.md#04-reader-policy) specifies. The described schema retains its own major.minor version. There
is no meta-schema.

### Built-in schemas

The built-in tree `awere/` publishes the current document for each built-in schema at
`schemas/<local>-<major>.<minor>.json`. All built-in schemas start at 1.0. The schema
identity has its own version, independent of the format the schema describes.

| Schema id | Versions | Describes |
|---|---|---|
| `awere.host-protocol` | 1.0 | the host protocol's messages (S5) |
| `awere.dynamic-instances` | 1.0 | dynamic-instance request and reply ports ([S3 3.8](../S3-ports-and-compatibility.md#38-dynamic-instances)) |
| `awere.cli` | 1.0 | the documents of the command line ([S11 11.4](../S11-command-line.md#114-documents)) |
| `awere.probe.answer`, `.ask`, `.binary`, `.command`, `.config`, `.document`, `.out` | 1.0 | the conformance probe's ports and configuration ([../conformance/probe.md](../conformance/probe.md)) |
| `awere.conformance.requester.config` | 1.0 | the configuration of the component suite's requester ([S2 2.13](../S2-component-model.md#213-sdks-and-conformance)) |
| `awere.release` | 1.0 | the [release manifest](awere/schemas/release-1.0.json) (S2) |
| `awere.manifest` | 1.0 | the component manifest ([S2 2.3](../S2-component-model.md#23-declarations)) |
| `awere.run-spec` | 1.0 | the run spec (S6A) |
| `awere.lock` | 1.0 | the lock (S6B) |
| `awere.experiment-index` | 1.0 | installed component names and data names (S7 7.4.1) |
| `awere.install-journal` | 1.0 | the experiment install journal (S7 7.4.1) |
| `awere.change-set` | 1.0 | the change set ([S10 10.8.1](../S10-run-control.md#1081-document-form)) |
| `awere.run-export` | 1.0 | the run export's documents (S7A) |
| `awere.checkpoint-file` | 1.0 | the checkpoint file's documents (S7A) |
| `awere.experiment` | 1.0 | the project descriptor ([S7 7.4.1](../S7-persistence.md#741-working-store)) |
| `awere.experiment-export` | 1.0 | the experiment export's document (S7A) |
| `awere.sealed-export` | 1.0 | the sealed export's envelope (S7A) |
| `awere.verification-report` | 1.0 | the independent verification report (S7A 7A.4) |
| `awere.journal-record` | 1.0 | journal record payloads (S7B) |
| `awere.framework-state` | 1.0 | the framework state ([S7B 7B.5](../S7B-record-formats.md#7b5-the-framework-state-awereframework-state-1)) |
| `awere.schedule-spec` | 1.0 | the scheduling spec ([S7B 7B.8](../S7B-record-formats.md#7b8-the-scheduling-spec-awereschedule-spec-1)) |
| `awere.trajectory` | 1.0 | the trajectory document ([S4 4.19](../S4-time-and-scheduling.md#419-the-trajectory)) |
| `awere.directory-tree` | 1.0 | a captured directory ([S7 7.11.1](../S7-persistence.md#7111-composition)) |
| `awere.replay-list` | 1.0 | the replay list of a checkpoint ([S7 7.11.1](../S7-persistence.md#7111-composition)) |
| `awere.network-package` | 1.0 | the manifest of a network package (S9) |
| `awere.containment-report` | 1.0 | the containment report ([S9 9.16.1](../S9-containment.md#9161-probes)) |

The checkpoint, origin and snapshot documents are defined by their chapters.

## Schema ids

The language rule for an `id` is in the table below (ASCII letters, digits and `_ . : -`,
starting with a letter or digit). On top of it, a convention names who maintains a published
schema:

- A published schema's id is `<publisher>.<name>[.<name>…]`, every segment lowercase kebab-case
  (letters, digits, `-`). The publisher maintains the document, whatever format it describes:
  AWERE's OpenAI chat schema is `awere.openai-chat.message`.
- `awere` is reserved for the AWERE project.
- An id without a publisher prefix is private. Publisher assignment waits for an online
  registry.
- A published `(id, version)` is immutable: a change is a new version.
- An id that a release or a schema pool holds has at least two dot-separated segments
  (`<name>.<local>`, "Releases" below). A pool keeps a document at
  `schemas/<id>/<major>.<minor>.json` ([S7 7.4.1](../S7-persistence.md#741-working-store)).
  A single-segment id such as `obs` is valid in a document and must be renamed before
  it can be put in a release or pool.

## Releases

A release holds schemas and vectors in the pool's layout
([S2 2.3.1](../S2-component-model.md#231-releases)). Each document's id and version
must match its path (`schema_file_name_invalid`), each pair occurs once
(`schema_duplicate`), and each minor must be a valid evolution of the previous one
(`schema_minor_invalid`). The optional vector file at the corresponding path under
`vectors/` is an `awere.schema-vectors` document version 1. A vector file without a
corresponding schema is refused with `release_entry_unknown`. The document has a `cases` list of
`{name, type?, value, ok | error}`. The result `ok` includes defaults. An `error`
identifies the first fault by JSON pointer. A mismatch is `schema_vector_failed`.

`awere schema check DIR` checks the schemas in a source or packed release.
The built-in tree of the specification is read by the framework as supplied.

## The schema pool

An experiment directory holds a schema pool, `schemas/<id>/<major>.<minor>.json`, with one
read-only document per `(id, version)` ([S7 7.4.1](../S7-persistence.md#741-working-store)). `awere install DIR` of a release checks
the release as `release check` does and adds each document: a document identical to the pooled one
is skipped, a different document under a pooled `(id, version)` is refused (`schema_conflict`,
naming the document and both digests), and a document with a built-in id is refused
(`schema_id_builtin`), even an identical one. Vectors are not imported. Planning resolves each
reference from the built-ins, then from the pool; a missing one is `schema_unresolved`, whose fix
is to install the release that provides it. The lock records each document's digest (S6),
a run directory, its run export and a checkpoint file carry the documents the lock names (S7
7.4.4 rule 11, 7.4.5), and an experiment export carries the whole pool ([S7 7.4.9](../S7-persistence.md#749-experiment-export)). Restore,
derive and rerun require each document the lock names to have the lock's digest ([S6 6.2](../S6-declarations-and-locks.md#62-resolution) item 7).
The framework never sees where a document came from: a schema is its `(id, version)` and its
digest. `schema_conflict`, a different document under a recorded `(id, version)`, is of the
validity class; every other code of this section is of the engineering class ([S10 10.1](../S10-run-control.md#101-principles)).

## Document

| Member | Meaning |
|---|---|
| `format` | `"awere.schema"`, the schema language identifier |
| `format_version` | `1`, the schema language version |
| `id` | schema id: ASCII letters, digits and `_ . : -`, starting with a letter or digit |
| `version` | `"major.minor"`, decimal, no leading zeros |
| `root` | the type that a top-level value conforms to: a type object (see below), most often `{"type": "Name"}`, or an inline definition, for example `{"type": "object", "media_types": ["image/png"]}` for a port that carries one object ([S5 5.5.2](../S5-host-protocol.md#552-schema)). A document may omit it, but planning refuses a schema without `root` that a port or a configuration uses (`schema_no_root`): its values could not be checked |
| `types` | named types: a map from a CamelCase name to a type object that defines it. Required, and empty if there are none |
| `description` | optional text, here and on every type object and variant |

**Identity.** A schema is (`id`, `version`); the language version in `format_version` is a separate thing. The document is content-addressed: its digest
is SHA-256 over its canonical `awere-json-1` encoding ([S1 1.7](../S1-data-model.md#17-digests)). Whitespace and member
order in the file do not matter.

**Evolution** ([S3 3.2](../S3-ports-and-compatibility.md#32-schemas)): a minor version only adds optional fields, enum values and union
variants. Anything else is a new major version, including adding or changing a
constraint or a union's `by`. Compatibility ([S3 3.5](../S3-ports-and-compatibility.md#35-compatibility)): sender (id, a.b)
and receiver (id, c.d) are compatible if and only if the ids are equal, a = c and b <= d.
When the receiver's minor is newer than the sender's, planning also compares the two
documents ([S3 3.5](../S3-ports-and-compatibility.md#35-compatibility) item 3): see "Evolution check" below.

## Types

**Every type position is an object with `type`.** A position is a field, the element `of` a
collection, the `root`, or a definition in `types`. `type` is a **base type**, a **constructor**
that defines a structure on the spot, or the **name** of a type in `types`. A definition may
stand inline wherever a type is expected, at any depth, including `root`; `types` is needed
only to reuse a definition or to make it recursive.

One table lists every `type` and every member that it accepts. `description` is accepted
everywhere and says nothing about values; a field also accepts `optional` and `default`
(see "Fields"), which no other position does.

| `type` | Values | Members besides `type` and `description` |
|---|---|---|
| `bool` | `true`, `false` | none |
| `int` | S1 integer, written without fraction or exponent | `min`, `max` |
| `float` | S1 finite binary64, written with a fraction or exponent | `min`, `max` |
| `number` | an `int` or a `float`; the value keeps its type by its literal form: `1` is an integer and `1.5` and `1.0` are floats, as [S1 1.5](../S1-data-model.md#15-float-layout) says | `min`, `max` |
| `string` | S1 string | `min_length`, `max_length`, `pattern` |
| `any` | any S1 portable value, with no inner check | none |
| `enum` | one of the strings in `values` | `values` (required): sorted, distinct, nonempty strings |
| `struct` | object with exactly the members of `fields` | `fields` (required): a map from a snake_case name to a field |
| `union` | object whose member `by` names a variant; it has the `common` fields and the variant's fields | `by` (required): the snake_case name of the member that names the variant; `variants` (required): a map from a snake_case name to `{"fields": {...}, "description": text}`; `common`: fields of every variant |
| `list` | array of `of` | `of` (required): a type object; `min_length`, `max_length` |
| `set` | array of `of`, strictly ascending | `of` (required): an `int`, a `string` or an `enum`, or a name of a definition of one of them; `min_length`, `max_length` |
| `map` | object with values of `of` (the keys are strings) | `of` (required): a type object; `min_length`, `max_length` |
| `object` | wire form `{"digest", "size", "media_type"}`, `media_type` one of the listed media types ([S5 5.10.1](../S5-host-protocol.md#5101-references)) | `media_types` (required): sorted, distinct `type/subtype` strings, at least one |
| `Name` | a value of the named type | none: a reference takes no constraint, put it on the definition |

`object` is a constructor and has no other form. A `set` element is an `int`, a `string` (each
may carry constraints), an `enum` (inline or by name) or the name of a definition of base type `int` or `string`;
nothing else has a total order (a `number` and an `any` are not elements, and a set of objects
could never validate). Integers and floats are told apart by their literal form: `1` is never a
`float`, `1.0` never an `int`; a `number` takes either.

The base types and constructors are lower case and the names in `types` are CamelCase, so a name
is never a keyword or a base type. A definition in `types` is a type object, not a reference to
another name.

### Keywords

| Keyword | In | Meaning |
|---|---|---|
| `type` | every type object | the base type, constructor or name |
| `description` | every type object, a variant, the document | nonempty text for readers; not part of validation or of the evolution check |
| `fields` | `struct`, a variant | the members: name to field |
| `values` | `enum` | the allowed strings |
| `by` | `union` | the member of a value that names its variant; required; no field of the union (common or variant) has this name |
| `common` | `union` | fields that every variant has; at least one |
| `variants` | `union` | the variants: name to `{"fields", "description"}` |
| `of` | `list`, `set`, `map` | the type of the elements; carries neither `optional` nor `default` |
| `media_types` | `object` | the media types the reference may have |
| `min`, `max` | `int`, `float`, `number` | inclusive bounds, see "Constraints" |
| `min_length`, `max_length` | `string`, `list`, `set`, `map` | inclusive bounds on code points, elements or entries |
| `pattern` | `string` | an I-Regexp (RFC 9485) that matches the whole string |
| `optional` | a field | `true`: the field may be absent; a field without it is required |
| `default` | a field | the value, not `null`, that an absent optional field has, see "Rules" |

Constraints of a collection sit beside its `type`; constraints of its elements sit inside `of`.

### Fields

A field is a type object plus `optional`, `default` and `description`. Field and variant names
are snake_case. Structures may refer to themselves (through an optional field or a collection).

**No meaningless spellings.** A member that says what leaving it out
says is refused, so that one schema has one spelling: `"optional": false`, `"default": null`,
`"description": ""` and an empty `"common": {}`. They are refused wherever a schema document is
read strictly (`awere schema check`, `awere install`, planning and the schema pool), at the
member's JSON pointer, with the fix "omit it" (vectors `load-*-refused` of
`spec/vectors/schema-1.json`).

### Examples

A schema and values it accepts and refuses. The values are read from `root`.

```json
{
  "format": "awere.schema", "format_version": 1,
  "id": "example.chat",
  "version": "1.0",
  "root": {
    "type": "Message"
  },
  "types": {
    "Message": {
      "type": "union",
      "by": "kind",
      "common": {
        "parts": {
          "type": "list",
          "of": {
            "type": "Part"
          },
          "max_length": 8,
          "optional": true,
          "default": []
        }
      },
      "variants": {
        "user": {
          "fields": {
            "name": {
              "type": "string",
              "optional": true
            }
          }
        },
        "tool": {
          "fields": {
            "call_id": {
              "type": "string",
              "pattern": "call_[0-9]+"
            }
          }
        }
      }
    },
    "Part": {
      "type": "union",
      "by": "kind",
      "variants": {
        "text": {
          "fields": {
            "text": {
              "type": "string",
              "min_length": 1
            }
          }
        },
        "image": {
          "fields": {
            "ref": {
              "type": "object",
              "media_types": [
                "image/png"
              ]
            },
            "alt": {
              "type": "string",
              "optional": true
            }
          }
        }
      }
    }
  }
}
```

| Value | Result |
|---|---|
| `{"kind": "user"}` | valid; read through the schema it is `{"kind": "user", "parts": []}` |
| `{"kind": "user", "parts": [{"kind": "text", "text": "hi"}]}` | valid |
| `{"kind": "tool", "call_id": "call_7"}` | valid |
| `{"kind": "tool", "call_id": "7"}` | invalid at `/call_id`: does not match the pattern |
| `{"kind": "robot"}` | invalid at `/kind`: not a variant |
| `{"role": "user"}` | invalid at `/kind`: the member `by` names is missing |
| `{"kind": "user", "parts": [{"kind": "text", "text": ""}]}` | invalid at `/parts/0/text`: below `min_length` |
| `{"kind": "user", "parts": [{"kind": "image", "ref": {"digest": "sha256:" + 64 hex digits, "size": 3, "media_type": "image/png"}}]}` | valid; the ref is an object, listed at `/parts/0/ref` in the message's `object_pointers` |

Definitions may stand inline. This is a whole schema, with no `types`:

```json
{
  "format": "awere.schema", "format_version": 1,
  "id": "example.score",
  "version": "1.0",
  "root": {
    "type": "struct",
    "fields": {
      "player": {
        "type": "string"
      },
      "score": {
        "type": "int",
        "min": 0
      },
      "level": {
        "type": "enum",
        "values": [
          "easy",
          "hard"
        ],
        "optional": true,
        "default": "easy"
      },
      "history": {
        "type": "list",
        "of": {
          "type": "struct",
          "fields": {
            "at": {
              "type": "int",
              "min": 0
            },
            "points": {
              "type": "int"
            }
          }
        },
        "optional": true,
        "default": []
      }
    }
  },
  "types": {}
}
```

`{"player": "ann", "score": 3}` is valid (and read as `{"player": "ann", "score": 3, "level": "easy", "history": []}`);
`{"player": "ann", "score": -1}` is invalid at `/score`; `{"player": "ann", "score": 3, "history": [{"at": 1}]}` is invalid at `/history/0/points`.

A named definition of a base type with constraints is reusable, and sets of it work:

```json
{
  "format": "awere.schema", "format_version": 1,
  "id": "example.tags",
  "version": "1.0",
  "root": {
    "type": "Tags"
  },
  "types": {
    "Tag": {
      "type": "string",
      "pattern": "[a-z]{1,8}"
    },
    "Tags": {
      "type": "struct",
      "fields": {
        "tags": {
          "type": "set",
          "of": {
            "type": "Tag"
          },
          "max_length": 4
        }
      }
    }
  }
}
```

`{"tags": ["a", "b"]}` is valid; `{"tags": ["b", "a"]}` is invalid at `/tags/1` (not ascending); `{"tags": ["A"]}` is invalid at `/tags/0`.

## Constraints

A type object may carry value constraints. They constrain the value of that very position
(the list, not its elements); a value MUST satisfy the type first and then the constraints. They are
validation like the type: a violation makes the value invalid wherever the framework or
an implementation checks against the schema (outputs at commit, configuration and
injections at planning, `awere schema validate`, and the Python SDK's schema classes when a
value is built, encoded or decoded), and the error path is that of the position.

| Member | Applies to | Meaning |
|---|---|---|
| `min`, `max` | `int`, `float`, `number` | inclusive bounds. The bound is written in the literal form of the type: an integer for `int` (-2^63 ... 2^64-1), a finite float (with a fraction or exponent) for `float`, either for `number`. A `number` compares an integer and a float by exact value |
| `min_length`, `max_length` | `string`, `list`, `set`, `map` | inclusive bounds on the number of code points of a string, elements of a list or set, entries of a map. Integers from 0 |
| `pattern` | `string` | an I-Regexp (RFC 9485) that MUST match the **whole** string (no anchors exist) |

The loader refuses a constraint on any other type (`bool`, `any`, `enum`, `struct`, `union`,
`object`, a reference to a named type), a bound in the wrong literal form, `min` above `max`,
`min_length` above `max_length`, a pattern that is not an I-Regexp, and a default that
does not satisfy the constraints.

**Named definitions of base types.** To share one constraint between fields, or to constrain the
elements of a collection by name, define the type in `types`:
`"WorkspaceId": {"type": "string", "pattern": "ws-[0-9]{6}"}`. A reference to it (`{"type": "WorkspaceId"}`)
is used wherever a type is, as a field, an element of a `list`, `set` or `map`; a collection of
it may have `min_length` and `max_length`, beside its `type`. The error path is the value's own
(`/ids/1`). The Python SDK writes it as a `type` alias of its base type with its constraints
(`type WorkspaceId = Annotated[str, sdk.Pattern("ws-[0-9]{6}")]`) and checks it like any
constraint.

**I-Regexp.** The pattern is RFC 9485: concatenation, `|`, `( )` grouping, the
quantifiers `* + ?` and `{n}`, `{n,}`, `{n,m}`, the character `.` (any code point except
U+000A and U+000D), character classes `[a-z]`, `[^a]` with single-character escapes, and
`\p{L}`, `\P{Lu}` general categories. There are no anchors, classes such as `\d` or
`\w`, non-capturing or lazy forms, back references or lookaround, and the loader refuses
them. `^` and `$` are ordinary characters, so a pattern written `^[a-z]+$` is valid and
matches only strings that contain those characters: write `[a-z]+`. Escape `( ) * + - . ? [ \ ] ^ { | }`
with a backslash, and `\n \r \t`. Inside a class, `-` is written first or last or
escaped, and `[` is escaped. Categories follow the Unicode database of the
implementation, so rely on assigned characters.

*Limits.* A pattern is refused at load, from its syntax and before any matching or
compilation, if it exceeds any of these four limits. They are the same for every
implementation, so a schema is loaded by all or by none:

| Limit | Value |
|---|---|
| length of the pattern | 4,096 code points |
| nesting depth of `( )` | 32 (a pattern with no parenthesis has depth 0) |
| a number in a quantifier (`n`, `m`) | 256 |
| expanded size | 256 |

The *expanded size* is computed from the syntax tree: a character, `.`, a class or a
`\p{..}` counts 1; a concatenation counts the sum of its items, and at least 1 (an empty
group or an empty branch counts 1); a choice counts the sum of its branches (so `a|`
counts 2); a repetition counts its item's size times the number of copies, at least 1:
`x?` and `x*` 1, `x+` 2, `x{n}` n, `x{n,m}` m, `x{n,}` n+1 (and `x{0}` still counts
`x` once). Every item costs at least 1, so a pattern cannot be large without being
counted: `((){256}){256}` is refused (size 65,536) like `a{300}`. `[a-z]{256}` and
`(a|b){128}` are the largest of their kind that load; `a{257}`, `(a|b){129}` and a pattern
nested 33 deep are refused.

The reference implementation (the Python SDK keeps its own
copy, checked against the same vectors) matches without backtracking, in
time linear in the text for a given pattern, and checks the limits in a parser that
needs no unbounded recursion. A 1 MiB string against a pattern of the maximal expanded
size is matched in under 1 s (measured). Another
implementation may translate the pattern to its own regex engine, anchored at both ends,
with `.` as `[^\n\r]`, `^` and `$` outside a class escaped (they are ordinary
characters here), and `\p{..}` supported only by an engine with Unicode general
categories (the `u` flag in ECMAScript), as long as it agrees with the vectors
(`../vectors/schema-1.json`, op `match`, which hold patterns just under and just over
each limit).

## Rules

- **Optional fields.** A field is required unless `optional` is true. A sender MAY omit an
  optional field whose value equals its default: the same S1 value, so for a `number`
  default `1` the value `1.0` is not equal (it is a float) and is sent. A receiver
  applies the default when it reads the value through the schema: `awere schema validate` and the
  Python SDK, which decodes every input into its schema class, insert it. The framework itself
  delivers a value exactly as it was committed, with no default inserted, so that the value
  matches the record and its digest. The
  default `null` (the default of `default`) means no value: the field is absent.
  Defaults of struct, union and `object` fields are `null`, and collection defaults are
  empty, so a default is a scalar, an enum value, an empty collection or any portable
  value of an `any` field. A default never holds an object. A default conforms to its type
  and to its constraints.
- **Unknown members.** A receiver refuses an unknown field, enum value or union variant,
  a missing required field, and a `null` where the type does not admit one.
- **Text.** Messages are canonical `awere-json-1` ([S1 1.4](../S1-data-model.md#14-canonical-encoding-awere-json-1)); receivers decode strictly (S1
  1.6) and then validate.

## Evolution check

A schema (id, a.b) and a later (id, a.d) with b < d are two documents. A later minor may add
named definitions, optional fields to a struct or variant, enum values and
union variants. Root presence stays fixed within the major. Apply the same
rules to an inline root and to existing named definitions. Keep all existing
fields and types, constraints (patterns compared as exact strings, bounds and
lengths as values), defaults, `optional` flags, union `by` fields and media type
lists. Ignore descriptions. [S3 §3.5](../S3-ports-and-compatibility.md#35-compatibility)
defines when planning makes this comparison.

## Reader checks

Schemas define document and value shapes. A reader also applies its format's
checks for encoding, byte layout, digests, ordering, inventories and agreement
across records or members. A field of type `any` still follows the format's
rules for that field.

## Host-protocol conventions

[host-protocol-1.0.json](awere/schemas/host-protocol-1.0.json) uses the format as it is, with the definitions `Ticks`
(an `int` from 0 to 2^64-1: ticks of the run's timebase, [S4 4.2](../S4-time-and-scheduling.md#42-time-representation)) and `Digest` (a `string` with the
pattern `sha256:[0-9a-f]{64}`). Four conventions cover what the format has no member for; the reference implementation reads them from the file
(and so does the Python SDK), so
the file stays the single source:

- **Routing prefix of a message kind.** The description of each `Message` variant starts with
  `[from=host|framework|both scope=instance|connection|either re=none|required|optional
  answers=KIND|KIND feature=NAME]`. `scope` says whether the envelope `instance` names the component
  instance (`instance`), is the empty string (`connection`), or names it exactly when the message
  answers a call (`either`, for `failure`). `answers` lists the kinds that the message may answer.
- **Gated fields.** A field description that starts with `[feature=NAME]` may be sent only when the
  feature was negotiated. A kind with `feature=NAME` needs it too.
- **References.** `ObjectReference` has the shape `{digest, size, media_type}`.
  [S5 §5.10.1](../S5-host-protocol.md#5101-references) defines transfer checks.
  The port schema declares permitted media types, which the framework checks
  under [S5 §5.14](../S5-host-protocol.md#514-validation-duties-of-the-framework).
  `Input` and `Output` carry an `any` `value` and the `object_pointers` inside it
  (`Pointer`s: the JSON pointers of the references in the value), and so does `EvidenceBody` for its
  record: the objects are listed out of band, never marked in the value ([S5 5.7.2](../S5-host-protocol.md#572-advance-and-advanced)). A value that is
  one object is the reference itself, listed at `""`.
- Optional collections write their `default` (`[]` or `{}`); without one a missing member is absent.

## Tools

`awere schema check` checks schema documents and releases. `awere schema validate RELEASE_DIR
ID VERSION VALUE` validates a value, constraints included, against a schema of a release
addressed by id and version. The reference implementation's own bindings of the protocol and
dynamic-instance schemas are generated from the built-in tree.

Schema bindings preserve schema names, wire names and declared defaults.
See the [Python schema reference](../../reference/api/schemas.md#generated-names)
for generated Python bindings.

<a id="generated-names"></a>
