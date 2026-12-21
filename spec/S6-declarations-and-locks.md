# S6. Declarations and locks

[S6A](S6A-run-spec-format.md) defines `awere.run-spec` version 1 and
[S6B](S6B-lock-format.md) defines `awere.lock` version 1. See
[S2 2.3](S2-component-model.md#23-declarations) for manifests,
[S3 3.1](S3-ports-and-compatibility.md#31-ports) for ports, and
[S10 10.8.1](S10-run-control.md#1081-document-form) for change sets.

## 6.1 Terms

A **run spec** is the author's selection of components, instances, configuration,
connections and settings. **Planning** resolves it into a **lock**, the run's
immutable configuration with component packages and schemas fixed by digest.
**Engineering settings** affect execution without changing the trajectory (6.5).

## 6.2 Resolution

1. **Planning.** Resolve components, manifests, port and configuration schemas,
    and the common host-protocol version and required features ([S5 5.6](S5-host-protocol.md#56-handshake)).

2. **Defaults.** Planning MUST make every applied default explicit in the lock.
    See [S6A A.3](S6A-run-spec-format.md#a3-objects).

3. **Timebase.** Apply [S4 4.2](S4-time-and-scheduling.md#42-time-representation)
    to lookaheads, sampling periods, checkpoints, injection times, pacing and
    the logical end. The lock records these in exact seconds and ticks rounded
    up at the chosen timebase. Route durations stay in exact seconds. The
    scheduler rounds the combined network charge ([S4 4.5.6](S4-time-and-scheduling.md#456-network-requests-and-the-charge)).

4. **Result.** Planning MUST return a lock and notices or refusals (6.6).

5. **Identity.** The lock digest is defined by [S6B B.1](S6B-lock-format.md#b1-identity).
    Runs, attempts and checkpoints cite it ([S7 7.3](S7-persistence.md#73-identities)).

6. **Components and sources.** Use one experiment index snapshot
    ([S7 7.4.1](S7-persistence.md#741-working-store)).

    - A dotted component key selects an installed name and exact version. An
      installed-component reference under a component label can omit the version. An
      absent match is `component_unknown`. Several matching versions are
      `component_version_ambiguous`, listing the candidates. One match without
      an authored version gives the notice `component_version_implied`.
    - Resolve `path` relative to the run spec. A package and its development
      directory give the same digest ([S2 2.3](S2-component-model.md#23-declarations)
      item 5). A real start publishes the resolved package if absent, after
      verifying the staged copy against the resolved digest. For an installed
      name or `digest`, use the experiment's component pool alone.
      Restore, derive and rerun also open their locked packages by digest from
      that pool. For an absent digest, refuse `component_not_found` with the fix
      to install the package in the experiment. Verify pooled packages on
      planning and unpacking. Changed bytes or an unexpected file give
      `package_modified` (validity), with the fix to delete and reinstall.
    - Resolve a selected network package by digest from the same component pool.
    - Resolve a data name from the same index to a tree digest
      (`data_name_unknown` if absent). Planning refuses `data_unavailable` when
      a selected pooled data tree is absent. Required bound entries have no
      package part and need a binding. An optional bound entry without a
      binding uses its package part. Check machine sources at each attempt
      under [S9 9.4.9](S9-containment.md#949-component-environments-at-l2).
    - For a recording target or cache, resolve the source run and route and
      compute the ordered exchange list's reference ([S7 7.12.3](S7-persistence.md#7123-matching-replies)).
      Lock the source run ID, source route key and list reference. A real start
      stores the list and bodies before publishing the run. A plan computes
      the same list without writing it.

7. **Schemas and releases.** Standalone component packages cannot carry schema
    documents or a `schemas/` directory (`component_schema_present`, with the
    fix to distribute schemas in a release). Identify a schema document by
    `format: "awere.schema"` regardless of its format version. Resolve each manifest schema
    reference by id and version from the [built-ins](schema/README.md), then
    from the experiment schema pool. For `schema_unresolved`, install the
    release providing the schema. Restore, derive and rerun require the locked
    digest. A different digest at the same id and version yields
    `schema_conflict` (validity), naming both digests. The fix is to install
    the release used to plan the run and give any changed schema a new version.
    Only the built-ins and schema pool are searched.

    Verify packed releases and select components and required schemas under
    [S2 2.3.1](S2-component-model.md#231-releases). Publish packages, schemas
    and index rows together under
    [S7 7.4.1](S7-persistence.md#741-working-store). See the [install reference](../reference/cli/awere.md)
    for selectors and [S11 11.3.4](S11-command-line.md#1134-named-inputs-pools-and-removal)
    for release-install results.

## 6.3 Lock fields

[S6B B.2](S6B-lock-format.md#b2-members) defines the locked members and their causal status.

### 6.3.1 Run level

See [S6A Options](S6A-run-spec-format.md#options) for authored defaults and
injections, and [S6A Watchdog](S6A-run-spec-format.md#watchdog) for the run-wide
watchdog layer. See [S6B Run level](S6B-lock-format.md#run-level) for the result.

### 6.3.2 Per instance

An instance's retry resolves to `none` unless its manifest declares
`deterministic: true`. For a deterministic component use the manifest's retry,
defaulting to `single_step`. The instance can lower retry to `none`.
The authored duration source must match the manifest's `declared` or
`measured` kind. The lock keeps these spellings. The host protocol uses
`model` for `declared` ([S5 5.6](S5-host-protocol.md#56-handshake)). A measured instance may supply a concurrency limit.

See [S6A Watchdog](S6A-run-spec-format.md#watchdog) for all watchdog defaults
and [S6B Instance](S6B-lock-format.md#instance) for the locked instance, including
the requested isolation, command and component digests.

### 6.3.3 Graph

See [S3](S3-ports-and-compatibility.md) for connections and dynamic instances
and [S6B B.2](S6B-lock-format.md#b2-members) for their locked forms. A dynamic
instance takes the launch settings of its group.

## 6.4 Causal settings

A setting is causal if it can change what components receive, when or in
what order. The component's configured environment variables are causal.
Advance bounds are journaled and obey bound invariance. The `environment`
member of `initialize` and `restore`, credentials, execution ids and input
ids are non-causal handles
([S4 4.14](S4-time-and-scheduling.md#414-bound-invariance)). At debug, the
launcher takes its default `PATH` from the caller. The framework neither locks
nor records that default. An explicit `launch.environment.PATH` enters the lock.

For measured components, placement, resources and concurrency limits are
causal because hardware and contention affect measured durations
([S4 4.8](S4-time-and-scheduling.md#48-measured-components)). The lock also records
non-causal choices such as recording, durability and failure handling.

Changing a causal experimental setting goes through derive. Restore can
change only the settings allowed by [S10 10.8.1](S10-run-control.md#1081-document-form).
That list permits rebinding to a new version of the same component under
the compatibility checks of [S10 10.8](S10-run-control.md#108-change-sets).
A changed lock is planned again. The attempt runs the lock it records.

## 6.5 Engineering settings (outside the lock)

The eager-advance policy and worker count satisfy bound invariance
([S4 4.14](S4-time-and-scheduling.md#414-bound-invariance)) and stay outside
the lock. Apply [S4 4.13](S4-time-and-scheduling.md#413-eager-advance) for
`never` and `threshold`. Each attempt journals its settings as `workers`,
`eager_advance` and `delta_min`, with the duration in seconds.

## 6.6 Planning checks

A real start and a dry plan perform the same preparation, including
digests, lock resolution and invocation checks. Only a start publishes
the result, after revalidating the experiment view. Backend selection and
probes belong to beginning the attempt. See
[S11 11.3](S11-command-line.md#113-commands-and-options) for planning's CLI
semantics.

Refusals carry stopped/why/fix and a class
([S10 10.12](S10-run-control.md#1012-refusals)). Apply the resolution
refusals in 6.2 and the following checks:

- connections and groups ([S3 §§3.3–3.8](S3-ports-and-compatibility.md#33-connections));
- timebase, clock mode, batch order and logical end ([S4](S4-time-and-scheduling.md));
- isolation, mounts, routes and credential grants ([S9 9.4](S9-containment.md#94-isolation-levels-and-backends), [9.6](S9-containment.md#96-network) and [9.8](S9-containment.md#98-credentials));
- known-bad packages and framework versions ([S10 10.11](S10-run-control.md#1011-known-bad-versions)).

| Code | Class | Check |
|---|---|---|
| `component_not_found`, `package_modified`, `component_schema_present`, `manifest_invalid` | by cause | See 6.2 and [S2 2.3](S2-component-model.md#23-declarations). Overlapping or reserved manifest mounts give `manifest_invalid` (validity). |
| `schema_unresolved`, `schema_conflict`, `schema_invalid`, `schema_no_root` | by cause | See 6.2 item 7 and [S3 3.2](S3-ports-and-compatibility.md#32-schemas). A port or config schema must have a root. |
| `hold_with_real_component` | engineering | A real-time run with a real component requests `hold`. Use `unattended` or `strict`. See the [deferred recovery design](https://github.com/awere-ai/awere/blob/main/notes/DEFERRED.md#s10-run-control). |
| `retry_above_manifest` | validity | An instance requests retry above the policy resolved in [6.3.2](#632-per-instance). |
| `evaluator_in_run` | engineering | An evaluator is selected for an instance or group ([S2 2.2](S2-component-model.md#22-categories)). |
| `config_invalid`, `injection_invalid` | validity | A configuration or injected value against its schema |
| `protocol_feature_unsupported`, `version_unsupported` | engineering | [S5 5.6](S5-host-protocol.md#56-handshake) |
| `eager_advance_adaptive` | engineering | The policy is not implemented |
| `launcher_internal` | engineering | The run spec names the launcher `peer` of the conformance suite ([S5 5.2.1](S5-host-protocol.md#521-launch) item 5) |

**Notices** do not refuse. Planning MUST give a notice for:

- a zero-lookahead cycle ([S4 4.7.1](S4-time-and-scheduling.md#471-progress));
- reconvergent zero-delay paths, along which inputs reach one receiver at one instant in causal-depth order ([S4 4.7.1](S4-time-and-scheduling.md#471-progress));
- a run with no logical end time, no `max_messages` and no run-ending component: "may not terminate" ([S4 4.12.1](S4-time-and-scheduling.md#4121-conditions));
- a static advance-driven instance with `declared` duration in a `real_time` lock plan (`declared_duration_real_time`). The notice gives the [deferred design](https://github.com/awere-ai/awere/blob/main/notes/DEFERRED.md#s4-time-and-scheduling) for receipt stamps and unused `t_end`;
- a component on the known-bad list with policy `warn`;
- a `debug` run: the tag "developer debug mode — no containment" ([S9 9.4.1](S9-containment.md#941-sandbox-everywhere-debug-mode)); with an image and the allowance for the mismatch, also "environment not as declared";
- a `path` source of `data_bindings`: the tag "mutable data mount" ([S9 9.4.9](S9-containment.md#949-component-environments-at-l2));
- a port with no connection and no planned or continuation injection targeting it
    (`port_unconnected`);
- an instance whose manifest declares `snapshot: false`: restore and derive from a checkpoint of the run will be refused (`snapshot_unavailable`; [S10 10.8](S10-run-control.md#108-change-sets)).

## 6.7 Extensions

Locks and manifests follow [S0 0.6](S0-versioning.md#06-declared-data-fields-descriptive-metadata-and-annotations):

- typed fields for AWERE concepts;
- a descriptive-metadata section;
- annotations for tools.

There are no `awere.*` keys. A field is added only if it is general, necessary and always in effect.
