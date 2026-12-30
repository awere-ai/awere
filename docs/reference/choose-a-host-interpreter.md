---
description: Select the interpreter that starts a component host.
---

# Choose the SDK host interpreter

Choose which Python installation runs your code when it needs libraries outside the default environment.

## Choose the interpreter

The SDK launcher runs the `python3` on `PATH`. It needs Python 3.12.3 or
later and the component's dependencies. At debug, activate the environment
that has those dependencies before running `awere`. The launcher uses the
caller's `PATH`. In a sandbox the image supplies the default `PATH`.

To select an environment for one instance, set `launch.environment.PATH` in
its run spec. Put that environment's `bin` directory first and include the
directories that provide any other commands the host uses. The explicit
value enters the lock. The framework neither locks nor records the caller's
default `PATH` at debug.

If Python is too old or the entry module cannot be imported, the SDK names
the interpreter it used. Activate the environment that has the component's
dependencies or set `launch.environment.PATH` to select it for the instance.

The Python SDK host loads the component from the bundle root, given by the bootstrap file's
`bundle` member, and checks the actual path of the entry module; it derives its declarations
from the class, and the framework refuses a `hello` whose declarations differ from the locked
manifest. The digest covers the manifest and the bundle, the SDK's copy included, and nothing
that the interpreter imports from its environment. A `host` declaration that builds or uses a
pinned environment, with the dependencies' lock inside the bundle (or the dependencies vendored
into it), is how a study makes those dependencies reproducible.

The SDK of a bundle and the framework only have to speak a common protocol version. The host
offers the range it speaks. The framework chooses the highest common version
within the locked manifest’s range and checks that the host offers the features
required by that manifest. A version refusal names both ranges and a version
that would work.
Which implementation each host claimed (`awere-python-sdk` and its version) is journaled
(`run.host_started`) and shown by `awere read summary` (the `hosts` of each attempt).

- [Implement a host without the Python SDK](implement-a-host.md)

Specification — [S2 Component model](../spec/S2-component-model.md), [S5 Host protocol](../spec/S5-host-protocol.md), [S9 Containment](../spec/S9-containment.md)

## Generated launcher

The framework runs it by its absolute path. It puts the bundle first on the import path (a run
spec's own `PYTHONPATH` after it), keeps the working directory off the path (`PYTHONSAFEPATH=1`,
which an interpreter older than 3.11 ignores, so that the SDK can report the minimum version), fixes
the hash seed, and writes no byte-code. The host refuses an entry module or an `awere_sdk` that it
imports from outside the bundle. The environment selected by `PATH` supplies the interpreter and third-party dependencies.
The launcher's text names no machine, so the package digest does not depend on the
interpreter path. See [the host environment](own-host.md#the-host-declaration)
for the variables the framework supplies.
