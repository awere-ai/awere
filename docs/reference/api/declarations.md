---
description: Find the Python declarations for ports, settings and component requirements.
---

# Declarations

## Ports and timers

::: awere_sdk
    options:
      heading_level: 3
      members:
        - In
        - Out
        - Request
        - Serve
        - Timer

## Spawned tasks

::: awere_sdk.task
    options:
      show_root_heading: true
      show_root_full_path: false
      heading_level: 3

Use `@port.handler` for an input, request or reply and `@timer.handler` for
a timer. Use `@sdk.task` for a method started by [`ctx.spawn`](components.md#task-context).
A subclass inherits the task. Decorate an override with `@sdk.task` to keep
it available to `ctx.spawn`. An undecorated override or `None` removes it.

## Manifest declarations

::: awere_sdk
    options:
      heading_level: 3
      members:
        - Credential
        - CredentialUse
        - Data
        - Image
        - View

## Bound declarations

Access a declaration through the component instance to obtain its bound form.
Use bound ports, timers and credentials with the handler context. Read a data
directory's path from its declaration.

::: awere_sdk.BoundIn
    options:
      show_root_heading: true
      show_root_full_path: false
      heading_level: 3
      show_signature: false
      members: false

::: awere_sdk.BoundOut
    options:
      show_root_heading: true
      show_root_full_path: false
      heading_level: 3
      show_signature: false
      members: false

::: awere_sdk.BoundRequest
    options:
      show_root_heading: true
      show_root_full_path: false
      heading_level: 3
      show_signature: false
      members: false

::: awere_sdk.BoundServe
    options:
      show_root_heading: true
      show_root_full_path: false
      heading_level: 3
      show_signature: false
      members: false

::: awere_sdk.BoundTimer
    options:
      show_root_heading: true
      show_root_full_path: false
      heading_level: 3
      show_signature: false
      members: false

::: awere_sdk.BoundCredential
    options:
      show_root_heading: true
      show_root_full_path: false
      heading_level: 3
      show_signature: false
      members: false

::: awere_sdk.BoundData
    options:
      show_root_heading: true
      show_root_full_path: false
      heading_level: 3
      show_signature: false
      members: false

- `name` is the declared data entry name.
- `mount` is the path specified by the declaration.
- `path` is a read-only property that gives the directory's `pathlib.Path` for this attempt, available from initialization or restore.

### Matching inputs and timer events

::: awere_sdk.BoundIn.matches
    options:
      show_root_heading: true
      show_root_full_path: true
      heading_level: 4

::: awere_sdk.BoundRequest.matches
    options:
      show_root_heading: true
      show_root_full_path: true
      heading_level: 4

::: awere_sdk.BoundServe.matches
    options:
      show_root_heading: true
      show_root_full_path: true
      heading_level: 4

::: awere_sdk.BoundTimer.matches
    options:
      show_root_heading: true
      show_root_full_path: true
      heading_level: 4

## Conformance scenarios

::: awere_sdk
    options:
      heading_level: 3
      members:
        - Scenario
        - Injection
        - ScenarioRequest
        - inject
        - send_request

## Component declarations

| Declaration | What it declares |
|---|---|
| `name = sdk.In(T)` | an input port `name` whose values are of the schema `T`; `role="control"` makes it a control port |
| `name = sdk.Out(T)` | an output port |
| `name = sdk.Request(Q, R)` | an output port `name` of role `request`, and its input port of role `reply`, `name_reply` by default (`reply_port=` names it) |
| `name = sdk.Serve(Q, R)` | the reverse: an input port `name` of role `request`, and its output port of role `reply` |
| `name = sdk.Timer()` | a timer |
| `name = sdk.Credential(use=..., scope=...)` | a credential need (or `destination=` instead of `scope=`) |
| `name = sdk.Data(mount="data/name")` | a data entry, mounted at that place below the working directory; its name is the attribute's, with `-` for `_` |
| `views = (sdk.View("name", version=1),)` | the view formats the component emits for people who watch a run; see [view formats](../evidence-records.md#view-formats) |

The attribute names `config` and `state` are reserved: the SDK sets `self.config` (the
configuration in force) and `self.state`, so a declaration of either name is refused at class
creation (`component_declaration_invalid`) instead of being shadowed. Give the declaration another
attribute name; `name="config"` still gives it that wire name.

`sdk.In`, `sdk.Out`, `sdk.Request` and `sdk.Serve` take `json=True` for ports whose values are
the JSON values of the schema's type ([the JSON form](../schema-values.md#the-json-form)).
Every declaration takes `name=` for a wire name that differs from the attribute. A schema `T`
is a schema root: a schema class with `@sdk.schema`, or the `sdk.Schema` that `sdk.alias`
returns for a root that is not a class (`Score = sdk.alias("bob.chess.score", "1.0", int)`).

The class variables complete the manifest:

| Variable | Default | Meaning |
|---|---|---|
| `lookahead` | `0` | the least delay, in seconds, of an output that reacts to an input |
| `deterministic` | `False` | `True` claims that the same configuration, state, inputs and timers give the same outputs. Conformance then checks the claim, and retry and catch-up follow it (S10) |
| `retry` | `None` | `"none"` or `"single_step"`. With `None`, planning chooses `"none"` for components without `deterministic = True`, and `"single_step"` otherwise |
| `snapshot_directories` | `()` | directories that the framework keeps whole at a capture; see [declared directories](../sdk-state.md#declared-directories) |
| `output_directories` | `()` | directories whose files are results, read when the instance ends; see [declared directories](../sdk-state.md#declared-directories) |
| `config_schema` | `None` | the configuration's schema (an `sdk.alias`, or a schema class): needed when `Config` is `sdk.JsonValue` ([the JSON form](../schema-values.md#the-json-form)), and otherwise only when `Config` is not a schema class, then `Config` is the schema's type |

Pack derives the manifest from the class ([packing](../cli/awere-sdk.md#manifest-and-packing)).
Python checks a class when it creates it. Two declarations with one name, a port whose schema
is not a schema root, a data mount with `.`, `..` or empty segments, two data mounts inside
one another, and a missing handler raise `sdk.AuthorError`; pack refuses them as
`component_declaration_invalid`. An absolute mount is accepted at declaration and refused at planning for `debug`
(`data_mount_unsupported`).

Declarations follow Python's method resolution order. If a subclass sets an
inherited port or timer to `None`, it omits that declaration and its handler
from the manifest and dispatch table. Components and mixins can use `entry`,
`ports`, `credentials` and `timer` as ordinary Python attributes.

## Credential declarations

A credential grants access to an external resource. For an HTTP or HTTPS service, declare it
with `sdk.Mediated` on an `sdk.Need`: the program only ever sees a placeholder, and the
mediator puts the real value into the request.

For any other resource, declare a plaintext need on the class,
`api_key = sdk.Credential(use="insecure_plaintext", scope="db.example.org")`, and read it
during a call with `ctx.insecure_credential(self.api_key)`. The run spec grants an identity to
the need's name (`api_key`). The plaintext reaches your process, and the literal-value guards
only catch accidental leaks. Never keep it in state, outputs or evidence, and never base
experimental decisions on it. Task keys, passwords and decoys belong to experiment data and
travel as ordinary recorded inputs.

Pack refuses the uses `http_header` and `http_query`: declare an `sdk.Need` with
`sdk.Mediated` instead. The other uses (`request_signature`, `oauth2`, `database`, `ssh`,
`data_decryption`) are declared but refused at planning with "not supported by this
implementation", and `ctx.insecure_credential` of a need of another use is refused.

## Static checks

The SDK is typed (`py.typed`), and its declarations carry their schema types, so a type
checker sees most mistakes before a run. The design was checked with mypy 2.4 (`--strict`),
pyright 1.1.414 (standard and strict) and ty 0.0.69, and every component on these pages
passes ty. A checker reports:

- a wrong value on `ctx.emit`, `ctx.request` or `ctx.reply`, and a wrong variant on
  `sdk.inject` or `Driver.inject`;
- a declaration read through the class (`ctx.emit(World.observation, ...)`), an input port
  given to `emit`, and a timer of another kind given to `set_timer`;
- a handler whose input type is not its declaration's (`sdk.Input[Board]` on `sdk.In(Move)`,
  `sdk.Reply[Ask]` on `sdk.Request(Ask, Answer)`);
- a wrong or unknown field when a schema instance is built, an assignment to a field (schema
  instances are frozen), and a wrong return type of `initialize`;
- an evidence record with a key that is not text.

The run-time checks cover what the checkers cannot see: a `Union` base that is instantiated,
`sdk.In(X)` where `X` is not a schema root, and a missing handler.

`sdk.alias` takes the type as a PEP 747 `TypeForm`, which current mypy, pyright and ty read, and
infers `Schema[int]` for `sdk.alias("bob.chess.score", "1.0", int)`. A checker without
`TypeForm` infers `Schema[Any]`; annotate the variable as `sdk.Schema[int]`.

mypy widens a literal argument to `str`, so on a port whose schema is a bare enum
(`sdk.alias(..., Literal["easy", "hard"])`) it rejects `ctx.emit(self.level, "easy")`. Type
the value: `level: Level = "easy"`, then `ctx.emit(self.level, level)`. Ruff's `RUF012` flags
an empty collection default of a schema class field (`squares: dict[str, Piece] = {}`); the
SDK gives every instance a fresh value, so ignore it there.

## Data entries and mounts

Pack copies `data/openings/` into the package as `data/openings.tar`, and the manifest says
`"data": {"openings": {"mount": "data/openings"}}`. A declared entry without its directory, or
with an empty one, is refused (`data_directory_missing`, `data_directory_empty`); a directory
that no packed class declares gets a warning (`data_directory_undeclared`).

A data entry's name is `[a-z][a-z0-9-]*`. At the start of every attempt, and so before every
restore, each instance gets a fresh, writable copy of each part at its mount, its own,
verified against the package digest. `self.openings.path` is that place. Mounts are
writable because data is often what a component lets an agent operate on; a component that
changes its data puts what it needs into its state ([file restore](../sdk-state.md#file-restore)), and the framework records no
change to data. An absolute mount needs a sandbox and is refused at planning for `debug`
(`data_mount_unsupported`); two mounts may not overlap. `sdk.Data(mount=..., mode="ro")` is one shared
part that a sandbox binds read-only (the default, `"rw"`, is the fresh writable copy above).

For a bound entry, declare `sdk.Data(mount=..., mode="ro", bound=True)`.
An experiment supplies a binding for a required entry, which has no package
part. Add `optional=True` and package a default directory to allow an
unbound entry. Use `self.entry.path` in synchronous and task handlers.
A conformance scenario with a required binding uses a run spec with
`data_bindings`. See [S2 §2.3 item 8](../../spec/S2-component-model.md#23-declarations).

## Python packing

The component class supplies the declaration fields, including
`config_schema` when supplied explicitly or inferred from `Config`, and
`restorable` (default `True`), which sets `snapshot`. A class with `restorable = False` cannot
declare snapshot directories or override `snapshot()` or `restore()`.
The class can select either `declared` or `measured` as its
`duration_source`. Pack derives the entry and launcher from the class
selection. The SDK does not take manifest metadata or annotations from
the class.

An image can come from the class, the project configuration or the
packing command. A command option overrides the corresponding project
setting. If the class and supplied setting name conflicting digests or
references, pack refuses with `component_declaration_invalid`. A supplied
reference needs a digest from one of those sources. See the
[SDK command reference](../cli/awere-sdk.md#manifest-and-packing) for the release
layout, command options and schema sources.

The selected module must resolve to a file within the source directory
when packing and within the bootstrap bundle when hosting. For `a.b:Attr`
that file is `a/b.py` or `a/b/__init__.py`. The host checks where the SDK
was loaded from before importing the entry. It puts the bundle first on
the import path and checks the entry module's path after import.
An invalid entry exits with status 2 and a fix. For an entry module or SDK
loaded from outside the bundle, the diagnostic names both the offending
path and the launched bundle path. The SDK host derives
the declarations again from the class for `hello`.

Pack bundles project code, the SDK runtime and the `awere-host` launcher.
It checks that source and data roots have only directories and regular
files, and uses the owner execute bit to mark package executables.
Pack checks the project modules and their parent packages in a staged copy
of `src/`. It omits bytecode caches and bundles that same copy.
The launcher sets `PYTHONHASHSEED=0`, `PYTHONUNBUFFERED=1` and
`PYTHONSAFEPATH=1`. It starts the bundled host with `python3 -B -S` and
an empty `PYTHONPATH`. The host validates the bootstrap and marks the
inherited connection close-on-exec. It then puts the bundle first on the
import path, restores the supplied Python paths and runs site hooks.

The launcher uses the `python3` on `PATH`. The default `PATH` comes from
the caller at debug and from the image in a sandbox. An explicit
`launch.environment.PATH` takes precedence. The package pins the SDK runtime.
The selected environment supplies the interpreter and dependencies outside
the bundle. See also
[choosing a host interpreter](../choose-a-host-interpreter.md).
