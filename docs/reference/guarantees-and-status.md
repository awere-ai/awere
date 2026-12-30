---
description: Check which guarantees apply to your runtime, SDK and verifier.
---

# Guarantees and status

Background: [Reproducibility](../guide/reproducibility/index.md)

The framework, the SDK and the independent verifier are released together, at one version.
The SDK is installed separately for Python authoring.
`awere-sdk pack` copies the SDK's runtime into each component's bundle, so the package
digest pins the SDK that a component runs.

## Guarantees

What a run guarantees, and what it asks of components.

| Guarantee | Condition |
|---|---|
| Replay reconstructs the recorded trajectory from the journal | the record is valid and exact, and `lock_as_planned` satisfies the [layer requirements](#layer-requirements) |
| The same lock and seed give the same trajectory | the run meets the [re-execution hypotheses](../spec/S7-persistence.md#79-reproducibility-layers) |
| Every output is valid | the framework checks it against its port's schema before committing |
| A directed output reaches only its receiver | it names a receiver with a connection from the port; time and order are those of fan-out, and the record keeps the receiver |
| What happened is in the journal | every attempt writes its records; nothing needs to be enabled |
| A checkpoint restores | every live component supports `snapshot`; a restore is refused when a component has no snapshot or a package of the lock is missing or differs, and a component may refuse its snapshot with a reason (the run is then held, not resumed) |
| Evidence is a separate stream | no component receives it. Recording can take wall time. See [Evidence records](evidence-records.md#evidence) |
| A run export is verified | reading checks its members, digests and records; the content root identifies it, and `awere read summary` prints it |
| A validity problem is never retried | it is refused or fails the attempt with *stopped / why / fix* |

A checkpoint may capture an open task's network traffic from an execution shared
with another task or a plain handler. Restore, derive and catch-up can refuse such
a checkpoint with `network_restore_ambiguous`. Take a checkpoint between tasks.
See [task recovery checks](sdk-state.md#task-recovery-checks).

Recording is a run setting (`options.recording.messages`: `full` or `digest`, and
`durability`). The chosen level decides what can be answered later; a question about
absent data is answered "unknown", not guessed. A valid run export preserves the evidence;
it does not itself make the executable components available.

A component is asked to use only framework-provided handles (scratch directory,
workspace paths). At `debug`, a component can reach the network outside its mediator
routes, and the run is tagged "developer debug mode — no containment".
The record shows what the framework scheduled, delivered and recorded
under the lock, provided that no component wrote outside its handles; it is not evidence
that a component was confined or could not reach files, network or other components. A
report that uses a debug-mode run says that it is one. A run states its level in `options.isolation`; the levels, credentials and data protection are
specified in [S9 9.4.1](../spec/S9-containment.md).

## Interfaces

| Audience | Interface |
|---|---|
| Experimenters: plan, run, control, restore, derive, import, export, read | the `awere` command ([command line](cli/awere.md)); programs drive it as a child process with `--json` and `--jsonl` |
| Python component implementation and authoring | `awere_sdk` (distribution `awere-sdk`): schema classes, typed declarations, `awere_sdk.testing`; `awere-sdk init`, `example`, `add`, `pack`, `check`, `schema sync`, `probe` |
| Hand-written hosts | `awere component init`, host protocol 1.0 |
| Verified run exports | `awere read evidence`, `awere read records`, `awere read object`, `awere export` |
| Independent verification | `awere-verify FILE`, `awere-verify --vectors DIR`: a separate distribution in `packages/awere-verify`, released at the framework's version (it checks the specification of that release) and outside the frozen surface |
| Canonical JSON | `awere_sdk.canonical` |
| Release schemas and validation | `awere schema check`, `awere schema validate`; schema classes and `awere-sdk schema sync` for Python |
| Component and host conformance | `awere component check`, `awere protocol check` |
| Versions | `awere --version`, `awere-sdk --version`, `awere-verify --version` and `awere_sdk.__version__` |

The `awere` command is the only external interface of the framework. Nothing outside the
framework imports the `awere` package: its Python modules (`awere`, `awere.evidence`,
`awere.component_conformance`, `awere.protocol_conformance` and every other) are internal,
importable or not. The [generated reference](python-api.md) lists the
exports of `awere_sdk`. The SDK's state format, `awere.sdk-state`, is the SDK's own
([the SDK state format](sdk-state.md)), not in the framework's registry.

## Baseline

The [format table](../spec/formats.md) lists the framework contract, host bootstrap and
protocol versions. The protocol negotiates a common minor version with the host.
AWERE needs Python 3.12.3 or newer. Use Linux, or Windows with WSL2.
The [format table](formats.md) records the experiment, release, export and CLI versions.
The command line, the `awere_sdk` modules and the
formats follow the [stability policy](api-stability.md). AWERE is pre-1.0.

A schema document has a format version for the schema language and a separate version for
the schema it defines. The format table lists the versions each reader accepts. Unsupported
versions use `version_unsupported`; missing headers or invalid members use ordinary
format and member errors.

Before an attempt uses installed data, AWERE checks the tree against its digest.
It reuses a verification record only when the framework user owns it and other
users cannot write or replace it. For a shared tree, AWERE checks and uses a
private copy for the attempt. This needs temporary space for the tree.
See [installed data verification](../spec/S9-containment.md#949-component-environments-at-l2).

Runs record the AWERE version and the digest of the `awere` package files that ran them
(`framework_digest`), which serves traceability and covers only that package, not the
interpreter, the other dependencies or any other package. The Python SDK that a component
runs is in its bundle, so its package digest covers it, and the host's `hello` names it.

Python components declare ports, timers, credential needs and data entries in a class
`sdk.Component[Config, State]`, with the config schema, lookahead, determinism
and retry. `restorable` controls snapshot support. `awere-sdk pack` generates the manifest, the launcher and the bundle. Credentials
are value-free identities and grants in run specs and locks; invocation supplies values
only through explicit `--credential ID=ENV` bindings or the SDK's `credentials` mapping.
Plan and launch show each live key id and destination. Recorded-only routes require no key. `sdk.Need` and `sdk.Mediated`
declare mediated credential positions and placeholder delivery. The real value stays in the
mediator's credential process. `insecure_plaintext` remains available only with the required
explicit allowance, per instance.

Sealed exports expose an envelope. Without the key, readers cannot authenticate its
`protect_data`, `tags` or `public_hub_upload` fields. The same master key produces the
same visible `key_id` across exports, so anyone with the envelopes can link them.

An interrupted import or export can leave plaintext staging beside its destination.
The next import or export staged in that parent sweeps AWERE-marked staging
directories whose owner process has exited. Sealed run and checkpoint export readers keep their SQLite
inventory and closure in memory.

Imported setups
require per-command permission for debug execution and for each data path
outside the experiment. They require explicit installation of missing images.
The import marker for experiments loaded with `init --from` is local, untracked
and excluded from exports. `init --from --trusted` treats the experiment as your own.

The CLI provides `init DIR [--from FILE]`, `rerun RUN`, positional checkpoints and
`read trajectory --lineage` and `--digest`. It discovers the nearest experiment descriptor under `.awere/`;
`-e DIR` overrides discovery. Run selectors accept full ids, exact name suffixes or
unique id prefixes. Planning checks all grants without needing credential values
and starts no host.

## Not supported in this release

* A hosted viewer or control UI. Views and `read ... --follow` are built; viewers run as
  separate user programs.
* Live evaluators: evaluators run on run exports and checkpoints after the run, and
  an analysis reads run data through the `awere` command.
* Real-time runs (`clock: real_time` is refused at planning) and real components. Measured
  component and network durations are built, with their reproducibility limits.
* Control of a live run from another process; control is the foreground console, which a
  program drives through the standard input and output of the `awere` child process.
* A registry or component dependency installer. Packed package directories are installed into
  an experiment's pool with `awere install` and found by digest. Images, data entries, snapshot
  directories and output directories are built.
* WebSocket, HTTP/2, non-HTTP network protocols, TLS passthrough and wider DNS/TCP takeover.
* The known-bad component list ([S10 §10.11](../spec/S10-run-control.md#1011-known-bad-versions)): planning has the check, but no list is
  shipped or loaded, so no component is refused or warned about for being on it.
* A report of the reproducibility of each segment of a restored or derived run
  that was patched: the run records its change set and each attempt's lock, but
  does not state per segment which parts ran under which lock.
* Changing the checkpoint times with a `Settings` change set (S6 allows it): a
  derived run keeps the checkpoint times of the lock it derives from.
* Changing data bindings with a change set (`set_data_binding`).
* Registration of plan and journal digests in an external append-only log, against
  selective publication: a deferred [S7 design](https://github.com/awere-ai/awere/blob/main/notes/DEFERRED.md#s7-state-and-persistence).

## Boundaries

* Runs are local. A run states its isolation level (`options.isolation`, required). Both
  `debug` and `L2` are built; `L1`, `L3` and `L4` are refused (`isolation_unavailable`). L2 needs
  a component image and uses bubblewrap or Apptainer. Network access at L2 is through granted
  mediator routes. At `debug`, components are separate child processes with a scrubbed
  environment and no sandbox. Each debug run is tagged "developer debug mode — no containment" and records what the framework
  did, provided that no component wrote outside its handles; it is not evidence that a
  component was confined (S9 9.4.1). Storage is caller-owned.
* Credential values come from the environment at launch. Mediated credentials remain outside
  component sandboxes; the host receives only its declared placeholder. Plaintext credentials
  require an explicit grant and allowance and carry the `insecure_plaintext` tag.
* Serialized formats (manifest, run spec, lock, checkpoints, journals, run exports) have
  their own version numbers; the package version does not replace them.
* The [specification](../spec/README.md) governs the contract; where the implementation and a
  chapter disagree, the chapter wins and the difference is a defect.

## Reproducibility hypotheses

| Hypothesis | Kind | Layers | What the author controls | What must hold in the run |
| --- | --- | --- | --- | --- |
| `lock_as_planned` | Partly checked | All | Supply a run spec for AWERE to plan. | AWERE planned the lock from the spec. |
| `logical_time` | Computed | Re-execution, continuation | Use declared durations. | The clock is logical and no instance, dynamic group or route uses measured duration. |
| `deterministic_components` | Declared | Re-execution, continuation | Declare determinism only when it holds across supported configurations and levels. | All instances and dynamic groups declare it, no catch-up diverged, no request was made outside an execution and none remained open at the end of an execution (`open_at_advanced`). |
| `recorded_inputs` | Computed | Re-execution, continuation | Route external calls. | There are no live intents, including intents without a settlement. Every settlement has `source_mode: recorded` or `source_mode: cached`. Use a recording target or select a recorded source with `--source`. A live run that records interactions produces inputs for a later run. |
| `ordered_replies` | Computed | Re-execution, continuation | Distinguish equal requests that need different replies, or send them in sequence. | No two served entries of the same source execution overlap, match the same request and give different replies. |
| `no_side_doors` | Computed | Re-execution, continuation | Use L2 and bind data from the pool. | Containment agrees with the lock, with no failed profile probe, `debug` instance, host-path data mount, side-door tag such as `insecure_plaintext`, or code change notice such as `bundle_modified`. |
| `complete_snapshots` | Declared | Continuation | Capture everything the future depends on. | Evaluate the checkpoints that started an attempt or derive, or all published checkpoints when none did. Any `capture: none` fails the claim. With no checkpoints the claim is vacuous. |
| `route_limits_not_reached` | Computed | Continuation | — | No request was denied with `route_limit`. |

The verifier examines the attempts of the run, including superseded attempts.
The records can contradict the two author declarations. The
records cannot establish honest execution or determinism across hardware.
`derive.state` and `derive.admissible` are export validity checks for every
derived run, independent of the layer it can claim.

## Isolation levels

Every run states its isolation level in the run spec, as `options.isolation`. Two levels are
built: `debug` and `L2`. `L1`, `L3` and `L4` are refused with `isolation_unavailable`.

| | `debug` | `L2` |
|---|---|---|
| Components run as | separate processes, with a scrubbed environment | separate processes, each in a sandbox made from its image |
| Files | the whole machine | a read-only image, a working directory and the declared mounts |
| Network | anything; routes are configured, but a component can go around them | only the routes you grant, through AWERE's mediator |
| Checked before the run | nothing | the backend's preflight probes |
| Needs | Python | Linux on x86-64, bubblewrap or Apptainer, and an image for each component |
| The record | tagged "developer debug mode — no containment" | names the level, backend and any devices granted to each instance |
| `awere-verify` layers | ① replay only | ① replay, ② re-execution, ③ continuation, if the other hypotheses hold |

`debug` is for development. The record still shows what AWERE scheduled, delivered and
recorded, but it is not evidence that a component could not read files, reach the network or
talk to another component behind AWERE's back. A report that uses a `debug` run should say so.
Debug evidence can depend on the host, including absolute paths and interpreters resolved there.
Expect equal trajectories after moving an experiment only at L2, when the other hypotheses hold.
At L2 AWERE enforces those limits. [S9](../spec/S9-containment.md) specifies the levels.

## Layer requirements

| Layer | Question | Needs |
|---|---|---|
| ① replay | is what happened reconstructed exactly from the record? | `lock_as_planned` |
| ② re-execution | does a new run with the same lock give the same trajectory? | `logical_time`, `deterministic_components`, `recorded_inputs`, `ordered_replies`, `no_side_doors`, `lock_as_planned` |
| ③ continuation | does checkpoint, restore and continue equal running without interruption? | the hypotheses of ②, `complete_snapshots` and `route_limits_not_reached` |

A computed hypothesis `holds` or `fails`. A declared one (`deterministic_components`,
`complete_snapshots`) is `claimed` when it is recorded and nothing contradicts it, `fails` when a
record contradicts it or a declaration is missing, and `not_recorded` when the record
format has no field for it. `lock_as_planned` is `fails` when `spec_lock` fails
and `partly_checked` otherwise. A layer claim requires a `valid` verdict, an empty
`missing` list and an empty `approximate_streams` list. When the evidence cannot
be read to compute the hypotheses, the report omits `layers`.
