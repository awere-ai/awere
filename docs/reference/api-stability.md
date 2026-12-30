---
description: Check which Python interfaces AWERE supports across releases.
---

# API stability policy

## Scope

This policy defines the Python compatibility boundary of AWERE. It does not cover the
separately versioned formats (manifest, run spec, lock, journals, checkpoints, run exports,
host protocol). Their identifiers, versions, format classes and accepted reader versions are
listed in the [format table](../spec/formats.md). Package versioning and format versioning
are independent.

## The stable surface

This release carries framework contract 1.0 and host protocol 1.0. The stable surface includes the following interfaces.

- the `awere` command line ([S11](../spec/S11-command-line.md), with its own rules in S11 11.7);
- the public modules of `awere_sdk` in the table below;
- the serialized formats and the host protocol, under their own version rules
  ([S0](../spec/S0-versioning.md)).

The Python SDK is a separate distribution, `awere-sdk`, with the project changelog. `awere`
depends on no SDK, and `awere_sdk` never imports `awere`: the SDK implements the host
protocol from the specification, and its `awere-sdk` command runs the `awere` command and
reads its versioned `--json` and `--jsonl` documents. The two are released in lockstep: `awere-sdk` X requires
`awere` X for its authoring tools and refuses any other version, naming the one it needs,
since it reads `awere`'s documents at their exact versions. Each release bumps both together.

In `awere_sdk` and its public submodules only the names in `__all__` are public; every
underscore module (`awere_sdk._authoring`, `_engine`, `_protocol`, ...) is internal. The
Python modules of the `awere` package are **not an interface**: `awere` exports `__version__`
and nothing else, and `awere.evidence`, `awere.protocol_conformance`,
`awere.component_conformance` and every other module are internal, importable or not. The
`awere` command is the interface of the framework (see [use by audience](#use-by-audience)).
Conformance tools are used through it: `awere component check` and `awere protocol check`.

The modules whose surface the tests track are listed below. The CLI contract for this release is [major 1](formats.md#command-line-documents).

| Stable module | Audience |
| --- | --- |
| `awere` | internal: `__version__` |
| `awere_sdk` | component authors (distribution `awere-sdk`): schema classes (`Struct`, `Union`, `schema`, `alias`, `library`, `field`, the `Annotated` metadata, and `ABSENT`/`Absent` for an optional `any` field left out), typed declarations and their bound objects, `Component[Config, State]`, `Context`, handler inputs, `Scenario`; `__version__` is its package version |
| `awere_sdk.canonical` | canonical JSON (S1): `JsonValue` and `canonical_json_bytes`; public because `JsonValue` is in public signatures |
| `awere_sdk.runs` | experiment users and tools driving `awere` from Python (distribution `awere-sdk`): the typed client of the command line (`Experiment`, plans, runs, exports, reads) and the dataclasses of its versioned `--json` and `--jsonl` documents |
| `awere_sdk.testing` | component authors: the in-process `Driver` for pytest, its observation records (`Snapshot`, `Sent`, `Emitted`, `Ended`, `Pending`, `TaskView`), `pack`, `scratch_experiment` and `assert_succeeded` |

The independent verifier `awere-verify` is a separate distribution, released at the
framework's version because it checks the specification of that release. Its interface is
its [command line](cli/awere-verify.md), outside this policy.

`awere_sdk.dynamic_instances` and `awere_sdk.probe` are public modules
outside the compatibility snapshot. Other modules outside the table are internal,
as are names absent from a documented `__all__`, underscore modules and names,
and implementation packages.

## How the surface is checked

A test of the repository compares the live surface of the stable modules with a reviewed
snapshot: their exports, declared origins, signatures, dataclass fields and defaults, and
enum values. The snapshot changes only with a reviewed change.

The same test checks that annotations of the stable modules resolve and are closed: no
annotation of a stable signature, field or member exposes `Any`, a bare `object`, or a type
or alias that no stable module exports. The exemption is `awere_sdk`, `awere_sdk.runs` and
`awere_sdk.testing`: their annotations are recorded in the snapshot but not required to be
closed, since the SDK's typed ports and schema handles are generic over their values.
`awere_sdk.canonical` is checked. A JSON value is a `JsonValue` (`awere_sdk.canonical`); the
SDK's `ctx` is an `awere_sdk.Context`.

The [Python API reference](python-api.md) is generated from the modules, and a test keeps it
current.

## Pre-1.0 compatibility promises

For the stable modules during the 0.x series:

- patch releases do not intentionally remove names, change parameter kind, order or
  defaults, change stable record fields or defaults, or alter enum values;
- minor releases prefer additive changes and preserve documented behavior;
- a stable removal or incompatible signature change is announced in one minor release and
  keeps a working path through at least the following minor release, unless that would
  violate safety, data integrity or a documented correctness invariant;
- urgent safety or correctness exceptions need an explicit release note and a migration path.

Experimental additions do not enter a stable `__all__`. They are marked experimental in
their module and documentation. Promotion needs the same API review as any other stable
addition.

## Use by audience

- The `awere` command (S11) is the framework's only external interface. Nothing outside
  `src/awere` imports an `awere` module, and a test enforces it for the examples, the
  packages, the documentation snippets and the documentation tools.
- Python components live in an SDK project, import `awere_sdk`, and declare their contract
  on the class with typed declarations; `awere-sdk pack` generates the manifest and the
  bundle, which carries a copy of the SDK's runtime. They never import runtime, storage or
  host internals. Their conformance is `awere-sdk check` (`awere component check`), and
  `awere_sdk.testing.Driver` runs them in a unit test.
- Experiment users and analysts call the `awere` command (S11), from a shell or as a child
  process with `--json` and `--jsonl`. They read run data and verified run exports with
  `awere read summary|checkpoints|trajectory|records|evidence|network|views|progress|object|lineage` and `awere export`.
- Ordinary toolkit or library authors need no AWERE base class or dependency unless their
  code consumes an AWERE contract.
- Protocol-package authors publish releases containing schemas: JSON documents checked with `awere schema
  check`. Python projects write their own schemas as classes, which `awere-sdk pack` exports,
  and generate modules of others' schemas with `awere-sdk schema sync`; generated modules
  import only `awere_sdk`.
- Host implementers use `awere protocol check`.
