---
description: Identify and fix errors during installation, packaging, runs and exports.
---

# Troubleshooting

Start with the refusal's stopped operation, reason, and fix. Add `--json` to an `awere` command for the structured refusal and any JSON pointer. Look up its code in [Refusal codes](refusal-codes.md).

## Install and set up

| Symptom | Check and fix |
| --- | --- |
| `awere_not_found` or `awere_version_unsupported` from the SDK | Install the matching runtime into the active environment or choose it with `--awere CMD`. |
| AWERE cannot find or open the experiment | Run from inside the experiment or use `-e DIR`. Initialize a new experiment with `awere init`. A malformed descriptor stops discovery. |
| `experiment_index_invalid` | Restore a valid `.awere/index.json` from version control or backup. Deleting the index loses names and entries for content absent from the experiment. |
| `experiment_journal_invalid` | Restore the journal file named in the refusal. Use [awere gc --reconcile-journal](cli/awere.md#awere-gc) only when the journal is readable and the refusal recommends reconciliation. |
| `version_unsupported` | Read the data with the release that wrote it. [Reader policy](formats.md#reader-policy) |
| `component_version_conflict` | This component name and version already identify different bytes. Raise the project version and update the draft's references. |
| `schema_unresolved` or `schema_conflict` | Install the release that supplies the exact id and version. For a conflicting document, publish a new schema version or restore the original bytes. |

## Author and pack

| Symptom | Check and fix |
| --- | --- |
| `awere-sdk pack` refuses a class or schema | Check imports, declaration errors and the schema id and version. Run `awere-sdk check` for the selected class. |
| `component_schema_present` | Move the schema document out of the bundle into a release. Install the release or give it to conformance with `--schemas`. |
| Host program missing or not executable | The manifest's executable must ship inside the bundle with its executable bit set. If it is a script, check its interpreter. See [Hand-written hosts](own-host.md). |
| A conformance scenario is refused | Inspect the JSON pointer. See [Conformance](conformance.md) for scenario versions, supported inputs and probe invocation. |

## Plan

| Symptom | Check and fix |
| --- | --- |
| `spec_not_found` | A bare word selects a name. List saved copies, add the desired name, or use a path such as `drafts/study-setup.json`. |
| `spec_path_reference` | Saved copies require installed references. Replace component, data or rebind paths with digests or names. |
| `component_not_found`, `component_unknown` or `component_version_ambiguous` | Check the component name and version using `awere list components`. For a recorded lock, reinstall the exact package digest. |
| `config_invalid` | Fix the field at the pointer in the run spec so it conforms to the schema. |
| `data_binding_missing` or `data_binding_undeclared` | Install the data and bind it to the declared entry name. Required bound entries need a source. |
| Ports are incompatible | Check port kind and both schema identities and versions. Update the declarations or connect through a converting component. |

## Run

| Symptom | Check and fix |
| --- | --- |
| `config_check_failed` | The component rejected a semantic or cross-field constraint at startup. Correct the stated configuration. |
| `image_unavailable` | Install the locked image with `awere install`, then repeat the command. |
| `isolation_unavailable` or `probe_failed` | A plan checks the backend name and required level. Availability and probes run on actual start. Read the backend reason, then [check containment](../spec/S9-containment.md). |
| `output_below_lower_bound` | The output arrived too early. Use the indicated time and bound to correct the handler's declared lookahead and emission delay. |
| The attempt is held | Check `hold.resumable`. If true, fix the cause before sending `resume`. Otherwise, stop the attempt. Stop the held attempt before restoring. Derive can use a published checkpoint while the source is held if the packages are already installed. |
| An HTTP request fails or closes | Read the network settlement and check the route's limits, credentials or recording. See [Network errors](network-errors.md). |

## Restore, derive and import

| Symptom | Check and fix |
| --- | --- |
| `snapshot_unavailable` | Choose a checkpoint with the required snapshots, or rerun from the beginning. Check the component's grade and snapshot capability. |
| `run_imported` | Derive from the imported checkpoint or rerun its lock. Restore applies to a local run. |
| `source_not_found` or `source_unreadable` | Supply the correct source export and its key, if sealed, for lineage. |
| `component_not_found` during a continuation | Install the package and schema digests named by the lock before retrying. |
| `export_root_mismatch` | Compare the file's content root with the sender's expected root. |

## Export and read

| Symptom | Check and fix |
| --- | --- |
| `export_incomplete` | Review each entry, including a data tree that cannot be carried, an external path, or an image with no pull reference. |
| `export_carriers_unreviewed` | Inspect the plaintext package files, saved copies and attachments before accepting them. |
| `spec_not_recorded` | Select an attempt with a recorded input. Its lock alone cannot recover the authored bytes. |
| The verifier accepts a run, but reports reproducibility layer ② or ③ as unmet | The integrity result and reproducibility claims answer different questions. Check the [reproducibility conditions](../spec/S7-persistence.md#79-reproducibility-layers). |
