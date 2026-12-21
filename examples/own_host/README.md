# A component with its own host program

`awere` schedules instances, records runs and applies containment. It starts
one host per instance to speak the host protocol on the component's side of
the connection. The Python SDK supplies the host for Python components.
[Hand-written hosts](../../docs/reference/own-host.md)

To get one component running in another language or runtime, start with
the template in [minimal_host](../minimal_host/README.md). You can create
and check a fresh copy from a directory of your choice.

```sh
awere component init host
awere component check host --schemas host-schemas
```

For a reusable host or SDK, study `probe/bundle/bin/host`. It uses the Python
standard library for framing, validation, the handshake, objects, evidence,
snapshots and lifecycle calls. The 87-case `awere protocol check` suite has
it serve the probe and sends messages the host must refuse. The probe's
schemas (`awere.probe.*`) are built into the framework.
[Conformance probe](../../spec/conformance/probe.md)

| File | What it is |
|---|---|
| `probe/` | the component's development directory: `manifest.json`, `bundle/` and `conformance.json` |
| `probe/manifest.json` | the probe's manifest (version 1, hand-written: `awere-sdk pack` is not used) with `"host": {"command": ["bin/host"]}` |
| `probe/bundle/bin/host` | the host program and the only file in the bundle. Its argument points to the bootstrap file. It accepts bootstrap version 1.x and ignores unknown top-level members and `bundle`. |
| `probe/conformance.json` | the scenario of the component conformance suite, packed with the component |
| `run-spec.json` | a run that injects commands: set, get, timer, evidence, count; it names `probe` (the development directory, or its package) |
| `conformance.json` | the scenario that names `run-spec.json` for the component conformance suite |

Run these commands from the root of a repository clone with `awere` installed.
`awere component check`
and a run spec's `path` accept the development directory. `awere component pack`
writes a package with the same package digest. `python -m examples` packs it into
a temporary directory.

```console
python -m examples own_host
awere protocol check --command "$PWD/examples/own_host/probe/bundle/bin/host" \
  --bundle examples/own_host/probe/bundle
awere component check examples/own_host/probe
mkdir -p build/own_host && cp examples/own_host/*.json build/own_host/
awere component pack examples/own_host/probe -o build/own_host/probe
awere component check build/own_host/conformance.json
awere component check build/own_host/probe
```

The host serves only the probe, so `--bundle` names its own bundle; the host ignores it.

The host starts with `#!/usr/bin/env python3`. At debug it finds `python3` on
the caller's `PATH`. In a sandbox it uses the image's `PATH` by default
(S5 §5.2.1 item 6). The program must be executable
(`awere component pack` refuses it otherwise), and the package digest covers the file and its
executable bit, so the lock pins the exact program that runs.

`tests/integration/test_own_host.py` runs the host through the framework's internal run layer under the test
interpreter, passes the protocol conformance suite with it, and checks that its run equals
the run of the SDK's probe. See [your own environment or another
language](../../docs/reference/own-host.md) for how to write a host and
how to keep the SDK but run it from an installation of your own.

The example drops the probe’s `token` credential need so it runs without a credential.
The full normative probe in `spec/conformance/probe.md` retains that need.

## How much of this a host needs

The [minimal host](../minimal_host/README.md) runs its component with 150
lines total, or 130 after excluding blank and comment-only lines. It
handles the handshake, credentials, initialization, advances and close. It
records each input as evidence and passes `awere component check` at grade 1
(Recorded). That is enough to run the component with AWERE.

Protocol conformance also requires a host to serve the probe and validate
every message it receives. The suite sends invalid frames and messages,
including invalid call order and correlation, and checks that the host
refuses them and closes the connection. Those checks account for much of
this example's code. [S5 §§5.3–5.8, 5.12 item 6 and 5.16](../../spec/S5-host-protocol.md#516-conformance-and-vectors)

The probe exercises features a component can choose to use. Evidence uses
receipts and a negotiated window. References in inputs, outputs, evidence
or binary snapshots require object transfer. With `snapshot: false`, S5
calls for `snapshot_unavailable` on capture and `refused` on restore.
[S5 §§5.7.1–5.7.4, 5.8 and 5.10](../../spec/S5-host-protocol.md#57-message-catalogue)

This program has 1,084 lines on the same count of nonblank,
non-comment lines, including docstrings.

| Part | Lines |
|---|---:|
| Strict JSON and frame reading | 70 |
| Tables and checks for received messages | 225 |
| Connection, including frame writing, handshake, calls, evidence and object transfer | 313 |
| Probe component and its helpers | 337 |
| Launcher line, imports, constants, startup and reporting | 139 |
