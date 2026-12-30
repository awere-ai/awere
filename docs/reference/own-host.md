---
description: Plan a component host for another language or runtime.
---

# Hand-written hosts

`awere` is the framework that schedules instances, records their runs and
applies containment. It starts a host on the component's side of the
connection to speak the host protocol for one instance. The Python SDK
supplies this program for Python components, so most authors never write one.
Writing a host means writing that one program for another language or runtime.
It does not mean building another framework.

## Where to start

To run one component in another language or runtime, start from the small
component that `awere component init` writes. Its 150-line host uses the
Python standard library and records its inputs as evidence. The template
passes the check below at grade 1 (Recorded). See the same files and a run
spec in [minimal_host](https://github.com/awere-ai/awere/tree/main/examples/minimal_host).

```sh
awere component init host
awere component check host --schemas host-schemas
```

For a host or SDK that will serve many components, start with
[own_host](https://github.com/awere-ai/awere/tree/main/examples/own_host).
It handles the lifecycle, snapshots, objects and evidence. The
87-case `awere protocol check` suite has the host serve the conformance probe
and checks how it refuses invalid messages.

Every component names its host program in its manifest: the framework has no default host,
and it never installs an interpreter or a dependency. For a Python SDK component, `awere-sdk
pack` writes that declaration, a copy of the SDK's runtime and a launcher, `awere-host`, into
the bundle; the launcher [selects the interpreter](choose-a-host-interpreter.md) for the bundle's SDK. A component that needs something else brings its own host program. The host
protocol ([S5](../spec/S5-host-protocol.md)) is the only contract between framework and host: a host
may use an SDK or speak the protocol directly, in any language.

A component may operate in its own environment and start processes directly in its own sandbox.
Those processes share its containment, limits and snapshot rules. To keep an environment an agent
operates, for example as root, separate from the component's code, including the code that talks to
AWERE, use a separate environment component. The agent's component operates it through messages.

## The `host` declaration

```json
{
  "format": "awere.manifest",
  "version": 1,
  "entry": "my_pkg:Pilot",
  "host": {"command": ["awere-host"]},
  ...
}
```

`host.command` is an argument list. Its first element is the program, a path relative to
the bundle root; the others are fixed arguments that go before the bootstrap file. `host` is
required in the manifest. The framework reads [manifest version 1](../spec/formats.md) and refuses other versions with `version_unsupported`. `entry` is
an opaque string for the host program; planning does not read it.

What the framework checks before it starts the program:

* The package has the digest that the lock names (as always), checked while the run unpacks
  the bundle into the code directory. The program is a file of the bundle, so the lock
  pins the program that runs. The digest covers each file's executable bit, so a program that
  loses it is another package.
* The program is a plain relative path: not absolute, and without `..`, `.` or empty
  segments. The manifest is refused otherwise.
* Resolved through every symbolic link it still lies inside the code directory, and it is a
  regular file that this user may execute. A bundle holds no links: a reader refuses them.

A program that is missing or not executable (`host_program_missing`,
`host_program_not_executable`), one that the system cannot start (`host_not_started`, for
example a script without a `#!` line) or one that leaves the bundle (`host_program_outside`)
is a launch failure that says what was stopped, why and the fix; it is not retried. `awere
component pack` refuses a missing or non-executable program before that.

The program is started with the bootstrap file as its last argument, in its working directory,
a scratch directory that is empty apart from the component's
[data mounts](../spec/S6A-run-spec-format.md), with a
scrubbed environment. At `debug` it supplies the caller's `PATH` (with a
fallback of `/usr/local/bin:/usr/bin:/bin`) and `LC_ALL=C.UTF-8`. It sets
`HOME` and `TMPDIR` to the scratch directory. At L2 the image supplies the
default `PATH`. The instance's `launch.environment` takes precedence. The host
program finds its runtime through its first line and `PATH`. A sandbox image for
a host that starts with `#!/usr/bin/env python3` needs `/usr/bin/env` and a
`python3` on `PATH`. The attempt's
instances share a code directory with files at 0444 or 0555 and directories writable by the
owner on the host. At L2 the whole code directory is mounted read-only. Below L2 the
framework checks the code at the end of each attempt. A change leaves the run's outcome
intact and adds a `bundle_modified` notice
with the changed paths and the run the tag "code changed during a run"; the command that ran
the attempt prints the notice, and `awere read summary` lists it. The host connects to the framework through the socket
named in the bootstrap file and exits after `close`.

Ordinary writable data entries get a fresh private copy below the working directory
in every attempt. Ordinary absolute mounts require L2 (`data_mount_unsupported`).
For experimenter directories, declare a read-only bound data entry and bind its name
through `data_bindings` in the run spec. Read the framework-set JSON map
`AWERE_DATA_MOUNTS` in any language, or use `self.entry.path` in the Python SDK.
At L2, the SDK handle resolves to the manifest mount with read-only access.
In debug mode it resolves to the host directory, even for an absolute mount.
This is the resolved path source, the verified installed tree, or a fresh copy
of an unbound optional entry's packaged default. Use the handle for code that
runs in both modes. See
[experimenter data](../spec/S6A-run-spec-format.md).

The working directory is the scratch directory, not the code directory, and `argv[0]` is the
absolute path of the program after resolution. A program finds the other files of its bundle
relative to `argv[0]` (a script: `$(dirname "$0")`) or from the bootstrap file's `bundle`; the
fixed arguments are passed unchanged and are not resolved against the bundle. No variable names
the code.

- [Choose the SDK host interpreter](choose-a-host-interpreter.md)

Specification — [S2 Component model](../spec/S2-component-model.md), [S5 Host protocol](../spec/S5-host-protocol.md), [S9 Containment](../spec/S9-containment.md)

## Development directory layout

| Entry | What it is |
|---|---|
| `host/manifest.json` | the manifest; its `host.command` names `host`, and its `data` declares one data entry, `example`, mounted at `data/example` |
| `host/bundle/` | the files that become the bundle; `bundle/host` is a working host program for the template's component, written with Python's standard library only |
| `host/data/example/` | the data entry's part, with a short README (a part is never empty) |
| `host/conformance.json` | a minimal scenario |

The schemas go into `host-schemas` (or the release source `--schemas DIR` names).
Keep `schemas/` and files with `format` equal to `awere.schema` out of the bundle.
Change or replace `bundle/host` with your executable host program and adjust the
manifest. Then check and pack the component. A component that needs no data deletes
`data/example/` and the manifest's `data`. Entries
whose names start with `.` (`.git`, `.gitignore`) are ignored at every level and never packed.
`awere component pack DIR -o OUT` writes the package; it refuses a host program that `bundle/`
does not hold or that is not executable, links, special files, schemas, data entries and data
directories that do not match, and a scenario that names `package` or `run_spec`. This route
also requires an empty or missing directory. `awere-sdk pack` stages exactly such a directory
and hands it to `awere component pack`. See [your own environment or another
language](#the-host-declaration).

Port roles are `data` (default), `control` (an input), `request` and `reply`. Requests need
exactly one reverse reply connection in the run spec. Declarations are claims: the framework
compares the host's handshake with the manifest, and [conformance](conformance-scenarios.md) checks behaviour.

## Package contents and digests

The package digest covers the manifest's bytes and the path, content and executable bit of
every file of the bundle, the launcher and the SDK copy included, of every data part, and the
scenario files; not the tar's bytes, so another tool's tar of the same files has the same
digest. The SDK that runs a component is therefore pinned by its package digest. The host's
`hello` names it (`awere-python-sdk X.Y.Z`, the SDK's version), and the run journals that. The framework's
digest in a run record (`framework_digest`, [S7 §7.3.2](../spec/S7-persistence.md#732-run)) covers the `awere` package only, never
the SDK. Dependencies imported from the environment are outside every digest: include a
dependency lock, or vendor the dependencies, for reproducible studies.

A component travels as a **package**, a directory that holds only `manifest.json`, the bundle
`bundle.tar` (or `bundle.tar.gz`), a data part `data/<name>.tar` (or `.tar.gz`) for every ordinary entry
and every optional bound entry, and optionally `conformance.json` with
`conformance-objects.tar`. A required bound entry gets its data from the run spec
and has no packaged part. Anything else is
refused (`package_entry_unknown`). `awere component check` and a run spec's `path` take a
package or a development directory, which have the same package digest; a run packs a
development directory into the experiment's component pool. Pack an SDK project before
installing it. `awere install` takes a packed release, a component package, or a data tree
with `--data`.

The bundle is a deterministic POSIX tar of regular files and directories, with relative paths,
mode 0755 for an executable file and for every directory and 0644 for any other file, time 0
and no owners. A data part has the same form. `host.command[0]` is relative
to the bundle root. Relative mount and snapshot directory paths resolve from
the working directory. Absolute paths are allowed only under their respective
[mount rules](api/declarations.md#data-entries-and-mounts) and
[snapshot directory rules](sdk-state.md#declared-directories). A run unpacks the bundle once per attempt, into a code
directory that its instances share, and the host runs with that directory as the bootstrap
file's `bundle` and the attempt's scratch directory as its working directory.
