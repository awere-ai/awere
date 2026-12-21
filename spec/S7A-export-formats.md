# S7A. Annex: the export formats

This annex defines ZIP members, encoding, inventories and byte checks for
[run exports](S7-persistence.md#744-run-export),
[checkpoint files](S7-persistence.md#745-checkpoint-file) and
[experiment exports](S7-persistence.md#749-experiment-export).
The schemas are [run export](schema/awere/schemas/run-export-1.0.json),
[checkpoint file](schema/awere/schemas/checkpoint-file-1.0.json),
[experiment export](schema/awere/schemas/experiment-export-1.0.json) and
[sealed export](schema/awere/schemas/sealed-export-1.0.json). Value types are
defined in [S6A A.2](S6A-run-spec-format.md#a2-value-types). The
[export fixtures](vectors/README.md#export-fixtures) include fresh, restored and
derived runs.

## 7A.1 Rules of all containers

| Item | Rule |
|---|---|
| Container | Use unique normalized relative UTF-8 member names, with no backslash, empty part, `.` or `..`. Exclude C0, DEL, C1 and Unicode `Bidi_Control`. Check the original name before normalization or NUL truncation. Non-ASCII names require the UTF-8 flag. Local and central name bytes, flags and compression method MUST agree. |
| ZIP headers | Write regular Unix files with mode `0o100600` and modification time 1980-01-01 00:00:00. Readers require the Unix creator and regular file type. Permission bits and modification time are ignored. Refuse encrypted ZIP entries and malformed or non-ZIP64 extra fields in either header. |
| ZIP64 | The only permitted extra field ID is `0x0001`. A writer can select ZIP64 when opening a streamed member regardless of final size. A local ZIP64 extra field supplies both sizes, uncompressed then compressed. In the central entry, the field supplies only the values marked by ZIP64 sentinels, in order: uncompressed size, compressed size, local header offset and disk number. |
| Compression | Stored or deflated. Experiment and sealed exports require stored entries. A sealed export reader checks this for every member, including the envelope, before reading member bytes or selecting a key. |
| Inventory | Refuse missing and unlisted members. The root and each manifest determine the member set, together with the envelope in a sealed export. |
| Root member | One JSON document at a fixed name: `run-export.json`, `checkpoint-file.json` or `experiment-export.json`. It is the `awere-json-1` canonical encoding ([S1 1.4](S1-data-model.md#14-canonical-encoding-awere-json-1)) of `{format, version, creation, content, content_root}`; all five members are required. The decoded root is at most 64 MiB. A sealed export keeps the same root inside a sealed member (7A.5). |
| `creation` | `{created_at_unix_ns, producer, producer_version}`: wall-clock nanoseconds (an integer at least 0), the text `awere`, and the framework version that wrote the file (nonempty text). The readers of the run export, the checkpoint file and the experiment export refuse another producer and an empty or non-text version. It is not part of `content_root`. |
| `content_root` | `sha256:` and the SHA-256 of the canonical encoding of `content` (exactly, without a newline). A reader recomputes it and refuses a mismatch; a caller may also pass the root it expects. A sealed export's root covers its protection document (7A.5). |
| Digest forms | A digest is `sha256:<hex>` in JSON and `sha256-<hex>` in a member name. Member digests and sizes cover the logical bytes after ZIP decompression and, for sealed members, after decryption. |
| JSONL members | One canonical JSON object per line. Structural JSONL lines are at most 64 MiB including the terminating `\n`. See [S8 8.2.3](S8-observation.md#823-storage) and 7A.2 Views for view lines. |
| Segmented manifests | A list that grows with the run (the object table, and per run the entries, journal streams and run locks) is a **segmented manifest**: JSONL members `<prefix>/NNNNNN.jsonl` (six digits, from `000001`) of at most 65 536 records, every segment but the last full. The content holds `{count, segments}`; a segment is `{path, digest, size, count}`. A reader streams the segments, checks digest, size and count of each, and that the counts add up. An empty manifest has `count` 0 and no segment. |
| Versions | `format` is the container's identifier and `version` its version below. Readers accept version 1 of each container. Any other version is `version_unsupported` with the release that reads it ([S0 0.4](S0-versioning.md#04-reader-policy)). Unknown members and missing members are refused (`document_invalid`-style errors of the reader, not codes). |
| Encoding of text lists | `tags` are sorted and without repeats. |

## 7A.2 Run export (`awere.run-export` 1)

### Members

| Member | Content |
|---|---|
| `run-export.json` | The root (7A.2 Root). |
| `run/metadata.jsonl` | The metadata records of the run: the run record and its attempt records (MetadataLine), ordered by `kind` and then by `identity`, each compared as text by code point: every attempt line before the run line, and the attempts in text order of their ids, so `R:attempt-10` precedes `R:attempt-2`. |
| `run/journals/NNNNNN.jsonl` | One member per journal stream, numbered from `000001` in stream id order (JournalLine). |
| `run/manifest/entries/NNNNNN.jsonl` | Rows of Entry: one for each of the two kinds above. |
| `run/manifest/journal-streams/NNNNNN.jsonl` | Rows of JournalStream. |
| `run/manifest/run-locks/NNNNNN.jsonl` | Rows of RunLock. |
| `manifest/objects/NNNNNN.jsonl` | Rows of EmbeddedObject. |
| `objects/sha256-<hex>` | One embedded object, its bytes verbatim. |
| `schemas/<id>/<major>.<minor>.json` | A schema document that a lock names (built-ins excluded), in its canonical encoding. |
| `manifest/views/NNNNNN.jsonl` | Only in an export made with `--views`: rows of ViewRow (7A.2 Views). |
| `views/attempt-N/<instance>.jsonl` | Only in an export made with `--views`: the complete lines of one view file, verbatim (7A.2 Views). |
| `envelope.json` | Only in a sealed export (7A.5). |

### Root content

| Member | Type | Meaning |
|---|---|---|
| `run` | Run | The one run and its manifests |
| `objects` | Segments | Rows of EmbeddedObject, in digest order |
| `external_objects` | list of CitedObject | Objects that a role field cites and the export does not embed, each once, ascending by the canonical encoding ([S1 1.4](S1-data-model.md#14-canonical-encoding-awere-json-1)) of the CitedObject, compared as unsigned bytes |
| `schemas` | list of SchemaRow | In path order, with one member per non-built-in schema named by the locks |
| `protect_data`, `project_protect_data` | boolean | Effective protection and the exporting project setting (7A.6) |
| `protection` | Protection | `{encryption, redaction, public_hub_upload}` (7A.6) |
| `tags` | Tags | The tags that the export's protection choices imply (7A.6) |
| `views` | `null` or Segments | The optional view inventory: the `{count, segments}` of the manifest `manifest/views/`, or `null` (7A.2 Views). It lies outside the closure |
| `completeness`, `counts`, `warnings` | as in `awere.cli` 1.0 | The types `Completeness`, `ExportCounts` and `ExportWarning` ([S11 11.4](S11-command-line.md#114-documents)); the verifier derives them from the records again and requires equality; `warnings` are ascending by the canonical encoding of each warning, compared as unsigned bytes |

| `run` member | Type | Meaning |
|---|---|---|
| `run_id` | text | The run id |
| `lock_digest` | Digest | The lock of the run's first attempt |
| `origin` | `null` or Origin | Origin of a derived run, defined in [S7B 7B.7](S7B-record-formats.md#7b7-origin-awereorigin-1) |
| `entries`, `journal_streams`, `run_locks` | Segments | Manifests of the rows below |

### Rows

| Row | Members | Order and rules |
|---|---|---|
| Entry | `path`, `kind` (`metadata` or `journal_record`), `digest`, `size`, `record_count` | In strictly increasing path order; one for each `run/` member outside the manifests; bytes as in 7A.1 and `record_count` counts its lines |
| JournalStream | `stream_id`, `path`, `record_count`, `journal_digest` | In strictly increasing stream id order; `journal_digest` is the chain head (below) |
| RunLock | `object` (CitedObject), `content_digest`, `instances` (names, sorted), `dynamic_groups` (ids, sorted), `recording` `{messages}` | One row for each distinct lock that the run record's `lock` and the attempt records' `lock` cite, and no other, in order of the lock's digest; the object is the lock (media type `application/vnd.awere.lock+json`, S6B); `content_digest` is the object's digest; `instances`, `dynamic_groups` and `recording.messages` are those of the lock document |
| EmbeddedObject | `digest`, `size`, `media_types` (sorted), `roles` (sorted), `path` | In strictly increasing digest order, one row per digest; `path` is `objects/sha256-<hex>`; `roles` are the declared role fields that own the object ([S7 7.4.4](S7-persistence.md#744-run-export)); the owned closure derived from the records MUST equal the table |
| CitedObject | `scheme`, `locator`, `digest`, `media_type` (text or `null`), `size` | [S7 7.2](S7-persistence.md#72-persisted-objects-and-their-containment); the objects of the framework have scheme `awere-object` and the digest as locator |
| SchemaRow | `path`, `digest`, `size` | The path is `schemas/<id>/<major>.<minor>.json` for the canonical schema document. The document's identity matches the path. For a locked schema, its digest matches the lock. |
| ViewRow | `path`, `attempt`, `instance`, `formats`, `digest`, `size`, `lines` | In order of (`attempt`, `instance`); `path` is `views/attempt-<n>/<instance>.jsonl` for the attempt id `RUN:attempt-<n>`; `formats` sorted without repeats; `digest` (SHA-256), `size` (bytes) and `lines` are those of the member |
| MetadataLine | `kind` (`run` or `attempt`), `identity` (`RUN` or `RUN:attempt-N`), `revision`, `record_version`, `created_at_unix_ns`, `updated_at_unix_ns`, `payload_digest`, `payload` | `payload_digest` is the digest of the canonical encoding of `payload`; the payload is the record of [S7B 7B.9](S7B-record-formats.md#7b9-run-record-attempt-record-and-checkpoint-document) |
| JournalLine | `stream_id`, `sequence`, `record_type` (`run.*`), `record_version`, `payload_digest`, `payload`, `created_at_unix_ns` | Use the [journal rules of S7B 7B.1–2](S7B-record-formats.md#7b1-common-forms-and-registry). Logical positions belong in the payload. |

The **chain head** is defined by annex [S7B 7B.2](S7B-record-formats.md#7b2-the-chain-awerejournal-chain-1).

[S7B 7B.9](S7B-record-formats.md#7b9-run-record-attempt-record-and-checkpoint-document)
defines the metadata payloads used in verification.
[S7B 7B.1](S7B-record-formats.md#7b1-common-forms-and-registry) defines journal
payload validation. [S7 7.4.4](S7-persistence.md#744-run-export) defines role fields.
[S7B 7B.9.1](S7B-record-formats.md#7b91-cross-record-checks-on-a-run-export) defines cross-record checks.

### Schema members

Include exactly the schemas named by the locks, excluding the release's
[(id, version) built-ins](schema/README.md#built-in-schemas). Order rows by
path without repeats. Check the member's size and digest against the row
and the digest against every lock that names it. Decode canonical bytes,
validate the document as an [S3](S3-ports-and-compatibility.md) schema and
compare its id and version with the path. Writers and readers use their own
release's built-in catalog. A verifier that lacks a named built-in reports
the unavailable catalog check.

### Run export summaries

Recompute `completeness`, `counts` and `warnings` from the records and owned
closure. Require equality with the root content.

- `terminal_outcome_present` requires at least one attempt and terminal
  metadata (`stopped`, `failed` or `succeeded`) for every attempt.
  The classification is `terminal_evidence` when this holds,
  otherwise `checkpoint_boundary` when `checkpoint_at_current_cut` holds,
  and `partial_capture` otherwise.
- Overall `payload_coverage` is `full` when all streams are full,
  `unknown` when at least one stream is unknown and the rest are full or
  unknown, `partial` otherwise when any message is saved, and `none`
  otherwise. `causal_payloads_complete_through_exported_cut` is true exactly
  for full coverage. Each `payload_coverage_streams` row records
  `run_id`, `stream_id`, `message_level` (null when the stream's lock is
  unknown), `approximate_streams` (empty in 0.9), `saved_causal_records`,
  `saved_messages`, `message_gaps` and `coverage`. The three tallies count
  commits with an output list, outputs with values and outputs with
  `value_digest`, respectively. Sort rows by stream id, including attempts
  with no journal yet. A stream without gaps has coverage `full` with a
  known lock and `unknown` otherwise. A stream
  with gaps has coverage `partial` if it retains messages and `none` otherwise.
  An empty set of streams has overall coverage `none`.
- Each `current_cut_coverage` row gives `run_id`, `stream_id`, `journal_cut`,
  `checkpoint_ids` and its checkpoint and reproducibility booleans. A
  reproducible checkpoint has author captures throughout its cut. Compare
  publications at their sequence and derived starts at zero with the last
  exported sequence (zero before the first record). Sort checkpoint ids
  and order the rows by stream id. The two cut booleans require at least one
  row and the corresponding property in every row.
  `missing_or_nonreproducible_streams` lists the run and stream ids with
  no reproducible checkpoint at the cut.
- `absent_or_external` lists applicable missing conditions in sorted order:
  `checkpoint-at-current-cut`, `complete-causal-payloads`,
  `embedded-external-objects` (a role field cites an object outside the
  export), `restorable-checkpoint` (no checkpoint has author captures
  throughout its cut) and `terminal-outcome`.
- `counts` gives the number of metadata records, journal streams, journal
  records, embedded objects and external objects. Each external role
  citation generates a warning of kind `external_object_reference` with
  the cited `object` and `availability: "not_embedded"`. Sort warnings by
  canonical bytes.

### Output directory tar

Encode the [captured tree](S7-persistence.md#7111-composition) as a POSIX pax
tar with regular files and directories only. Traverse depth first in sibling
name order. Use zero mtime and owner ids, empty owner and group names,
and modes 0644 for files and 0755 for directories and files with any execute
bit. Write non-UTF-8 member names as raw bytes in pax binary names.
See [S11 11.3.3](S11-command-line.md#1133-experiment-setup-and-exchange)
for omissions and their report.

### Views

Included view files contain the complete lines of each stored file
([S8 8.2.3](S8-observation.md#823-storage)). They are outside the object
table and the `completeness` and `counts` summaries. Dropping an included
inventory requires a new root. See [S8 8.4](S8-observation.md#84-exports).

Check each manifest as in 7A.1 and each ViewRow as in the row table. Check
unique row keys, member size and digest, every line's canonical encoding and
shape, and equality of line count and set of formats with the row. These
checks establish agreement with the inventory covered by the content root.
Protection applies to view files and manifests as to other members.

### Example

In [the run export fixture](vectors/exports/run-export-1.awere-run),
`run/manifest/entries/000001.jsonl` gives this Entry for a journal member.

<!-- fixture: export-row entry -->
```json
{
  "digest": "sha256:221d533cbb9e3717b5d5903b6f34d5c99a99cb78143aefc722aed27753e6e630",
  "kind": "journal_record",
  "path": "run/journals/000001.jsonl",
  "record_count": 41,
  "size": 21711
}
```

Check the digest over the 21,711 decoded bytes, including all 41 newlines.
The compressed ZIP data occupies 5,317 bytes. Separately, compute the chain
head over the records and compare it with the JournalStream row.

The same fixture supplies `run-export.json`, the JournalStream and RunLock
rows in `run/manifest/journal-streams/000001.jsonl` and
`run/manifest/run-locks/000001.jsonl`, the EmbeddedObject rows in
`manifest/objects/000001.jsonl`, and the JournalLine records in
`run/journals/000001.jsonl`. Its verdict on completeness is
`terminal_evidence`: the attempt ended after the checkpoint cut.

## 7A.3 Checkpoint file (`awere.checkpoint-file` 1)

The ZIP holds `checkpoint-file.json`, one `objects/sha256-<hex>` member for
each object in the checkpoint's owned closure (document, framework state,
snapshots and lock), and one canonical
`schemas/<id>/<major>.<minor>.json` member for each non-built-in schema named
by the lock. Apply the schema member rules of 7A.2.

| `content` member | Type | Meaning |
|---|---|---|
| `checkpoint` | `{name, object, content_digest}` | The store-local name, the checkpoint document (a CitedObject, media type `application/vnd.awere.checkpoint+json`) and its content digest, which the file keeps byte for byte |
| `lock` | `{object, content_digest}` | The lock the checkpoint was captured under |
| `origin` | `null` or Origin | The run's origin, for a derived run, as in 7A.2 |
| `source_export_root` | Digest or `null` | The content root of the run export the checkpoint was taken from; `null` when it was taken from a working store |
| `protect_data`, `protection`, `tags` | as in 7A.2 | |
| `substitution_checks` | map of text to text | Check values of substitution keys, checked before live access ([S9 9.8](S9-containment.md#98-credentials)) |
| `containment_tags` | optional list of text | Accepted probe-failure tags of the source run ([S9 9.16.3](S9-containment.md#9163-run-tags)), inherited by derives and reruns; omitted when empty |
| `objects` | list of EmbeddedObject | Inline, in the strict digest order of EmbeddedObject (7A.2) |
| `external_objects` | list of CitedObject | Includes the origin's `source_checkpoint_object`; the checkpoint file does not embed it or its closure through the origin |
| `schemas` | list of SchemaRow | Same path, order and lock checks as in 7A.2 |

See `checkpoint-file.json` in
[the checkpoint fixture](vectors/exports/checkpoint-file-1.awere-ckpt).

## 7A.4 Experiment export (`awere.experiment-export`)

### Members

The ZIP uses stored entries and its root is `experiment-export.json` with
format `awere.experiment-export` and version 1 (7A.1).

| Member | Content |
|---|---|
| `experiment-export.json` | Root document with the content below. |
| `runs/<run-id>.awere-run` | Complete run export bytes, which may be sealed. |
| `components/sha256-<hex>/<file>` | The package's manifest, bundle and scenario files. |
| `schemas/<id>/<major>.<minor>.json` | A canonical schema document. |
| `sources/<name>` | Original bytes of an imported run export or checkpoint file. |
| `attachments/<path>` | Opaque bytes. The reader checks size and digest. Loading leaves the attachment in the container. See [S7 7.4.9](S7-persistence.md#749-experiment-export). |
| `data/trees/sha256-<hex>.json` | Canonical node document. Its byte digest is the tree digest. |
| `data/blobs/sha256-<hex>` | File bytes, shared by all nodes with that digest. |
| `specs/<name>.json`, `changes/<name>.json` | Original bytes of a named run spec or change set. |

| `content` member | Rows and rules |
|---|---|
| `experiment` | Optional descriptor fields `name` and `description` (text) and `protect_data` (Boolean project setting). |
| `runs` | `{run_id, path, digest, size, content_root}` in run id order, unique. The path is `runs/<run_id>.awere-run`. The nested run must have this id and content root. |
| `components` | `{package_digest, files}` in package digest order. Each `files` list contains `{path, digest, size}` in path order, relative to the package. Check the package digest as in [S2 2.3](S2-component-model.md#23-declarations). |
| `schemas`, `sources`, `attachments` | `{path, digest, size}` in path order, unique, with full member names. Schema members use the SchemaRow identity and byte rules of 7A.2. |
| `protect_data` | Boolean outer protection decision. An invalid index is a refusal. |
| `unread_sources` | `{path, reason}` in source member path order, unique by path. Each path is present in `sources`. The reason is `key_missing`, `wrong_key`, or `unreadable`. A nonempty list requires `protect_data: true`. |
| `packages_missing` | `{package_digest}` in digest order, unique and disjoint from `components`. |
| `schemas_missing` | `{id, version, digest}` in `(id, version)` order, unique and disjoint from `schemas` by that pair. A schema identity has one digest across readable locks, rows and the built-in catalog. Schema digests are of the canonical document, and carried schemas use that encoding. |
| `component_names` | Installed component rows `{name, version, digest}` (S7 7.4.1). Each digest occurs in `components` or `packages_missing`. |
| `data` | `{digest, state, reason?, names?, size?, files?, member?}` in digest order, unique. The state is `carried` (bytes in the container), `referenced` (in the exporter's pool), or `missing` (outside the pool). Exactly a referenced row has `reason`. Exactly a carried row has `member`, a `{path, digest, size}` row with the tree path and digest. For unprotected output, `names` is required and both `size` and `files` are required for carried and referenced rows only. A name follows `[a-z][a-z0-9-]*` and occurs in one row only. Under protection, the tree cannot be carried and `names`, `size` and `files` are absent. |
| `blobs` | `{path, digest, size}` in path order, unique. The path is `data/blobs/sha256-<hex of digest>`. The set of blobs equals the set of file digests of the carried trees. |
| `images` | `{digest, references, packages}` in digest order, unique. Each row has at least one package, each in `components` or `packages_missing`. Both lists are sorted and unique. The references are the union of the values of the package manifests' `image.reference` for that digest (S2 2.3 item 9). An empty list gives `image_not_fetchable`. Image bytes are never carried. |
| `externals` | `{origin, subject, entry}` sorted by the triple, unique. The origin is a run id or the name after `sources/`, the subject an instance name or dynamic group id of a lock, and the entry a data binding name. The host path itself does not appear in the row. |
| `specs`, `changes` | `{path, digest, size}` in path order, unique. The name is `[a-z0-9][a-z0-9_-]{0,63}` with the device names `con`, `prn`, `aux`, `nul`, `com1`–`com9` and `lpt1`–`lpt9` reserved. |

The [annex experiment fixture](vectors/exports/experiment-export-annex-1.awere-exp)
has four members: its root, a run export, a schema and an attachment.
The [full experiment fixture](vectors/exports/experiment-export-1.awere-exp)
also shows a checkpoint source. The annex fixture uses a compact example run
id for verification. The [load fixture](vectors/exports/experiment-export-load-1.awere-exp)
uses a minted run id for loading.

### Dependency inventory

The inventory uses every lock of every attempt of every carried run and every
lock of every source the exporter could read. The exporter records every
source it could not read in `unread_sources`, with the source member path
and the reason. Its locks contribute no rows to the inventory. A recipient
who opens one of those sources still checks the evidence member and reports
its dependency inclusion as `not checked: the exporter could not read this source`.
The inventory includes the packages of instances, dynamic
groups and `network.packages`, locked schemas, data binding digests and bindings with a `path`. A binding with both
`path` and `digest` contributes both. The inventory also includes every
pooled package and schema, every indexed tree, and the images
from the package manifests. Unindexed data trees present only in the pool and
not reached by a readable carried lock are neither inventoried nor carried. A
built-in schema is satisfied by the catalog
when its id, version and canonical digest agree. It appears in neither schema
list.

The outer `protect_data` decision is true when the exporting project is
protected, a contributing run or source records protection, a readable live
starter records protection, or a contributing store or source cannot be read.
An abandoned starter without a committed attempt contributes no protection.
A protected export withholds every tree. Available trees are referenced with
reason `protected`. Absent trees are missing. Names, file counts and sizes are
withheld. No tree or blob member is permitted. On load the receiving project's
protection is set when the outer decision is true.

Available unprotected trees are referenced with reason `not_requested` unless
carried. Trees with links are referenced with reason `has_links`, which takes
precedence. If any tree is carried, `not_requested` is excluded.

Named documents contribute no dependencies to the inventory. Report separately
which component, data and rebind references have bytes in the container.
[S11 11.3.3](S11-command-line.md#1133-experiment-setup-and-exchange)
defines the exchange options, portability report, refusals and recipient requirements.

#### Node documents

A node document is the [installed tree's canonical list](S7-persistence.md#741-working-store),
in Unicode code-point path order without repeats. Its byte digest is the
installed tree digest. A directory node is exactly
`{path, kind: "directory"}`. A file node is exactly
`{path, kind: "file", digest, size, executable}`. The digest is
`sha256:` followed by 64 lowercase hexadecimal digits, the size a
nonnegative integer and the executable flag a boolean. Paths are UTF-8 text
without escapes at the tree-path level, with segments separated by `/`.
A path has no NUL and no empty, `.` or `..` segment. The parent is either the
root or a directory node of this document. A carried tree contains no link
nodes. The digest of an installed tree with links continues to use its
installed node document, and such a tree can be reinstalled by digest. Each
file has a blob of its digest and size. Tree `size` is the sum of the
file sizes and `files` the number of file nodes, counting every path.

For a tree installed from a directory, derive the file's `executable` Boolean
using the owner-execute rule of [S7 7.4.1](S7-persistence.md#741-working-store).

#### Reader checks

| Claim | Check |
|---|---|
| Envelope, inventory, member bytes and ordering | 7A.1, exact inventory, all row sizes and byte digests, sorted lists and unique keys. The root format, missing version and unsupported version give distinct refusals. |
| Carried trees | Check node forms, canonical bytes, paths and parents, file counts and total sizes, and the exact blob set and sizes. Check the protection and reason rules above. |
| Carried packages and images | Check that each manifest has a supported format and version. At install, export and load, validate any present `image` (including an explicit null, which fails) as an object with exactly a digest and optional nonempty text reference. A network package MUST have one. Recompute each package digest (S2 2.3 item 6). A carried package with an image has the corresponding row and membership, and every carried package in an image row names that image. Check inclusion of the carried manifests' pull references, with set equality when all the packages of the row are carried. |
| Carried schemas | Check canonical bytes and validate each document as an [S3](S3-ports-and-compatibility.md) schema with the id and version in its path, including I-Regexp syntax and defaults constrained by a pattern. |
| Source collection | For each run id, accept one full source export or checkpoint sources with distinct checkpoint digests, as in [S7 7.4.2](S7-persistence.md#742-immutability-and-loading). Refuse a source for an id under `runs/`. |
| Readable run and source locks | Check lock inclusion for the runs and the sources outside `unread_sources` that the recipient can read. Every package, schema and tree identity they name has a matching inventory row, including missing and referenced rows, or matches the built-in catalog for a schema. A locked `awere.*` schema absent from the verifier's catalog is reported as `not checked: a built-in this verifier does not know`. Check schema identity conflicts even across different members for the schemas the verifier can check. Each path source has an external row. When all contributing locks can be read, the external rows equal their set of path sources. A source marked in `unread_sources` can still pass its evidence checks when opened. Its dependencies receive `not checked: the exporter could not read this source`. |
| Named docs | Validate the full authored document as [S6A](S6A-run-spec-format.md) (run spec version 1) or [S10 10.8.1](S10-run-control.md#1081-document-form) (change set version 1). Require an explicit version on installed component references, including those under a component label and in a rebind. Refuse component paths, data paths (also with a digest), and rebind directories. No planning or resolution against the container is required. |
| Exporter statements | Report referenced sizes, counts and names, availability and the outer protection decision beyond the evidence-derived lower bound as statements. Manifest facts of a missing package remain unverified. |

The loader checks the container before publishing any entries.

The default allowance is 8 GiB (8589934592 bytes) per package and per load.
A package includes its decoded tar streams and padding and loose package
documents. A release shares the allowance across packages. A run or checkpoint
export counts decoded ZIP members. An experiment load checks the outer member
total separately, then shares an allowance across decoded packages, decoded
members of nested exports, and materialized tree files. Count every file path
across trees, including each occurrence of a repeated blob.
See [S11 11.3.3](S11-command-line.md#1133-experiment-setup-and-exchange) for limit refusals.

The default tar limits are 1,000,000 headers, 200 path segments, 16 consecutive
extension headers of at most 1 MiB each, and 256 MiB of names and extension
metadata, including inherited global attributes.

Publish each finished run export, checkpoint file or experiment export
at a new destination. Sync the completed file before publication and the
destination directory before reporting success. If a file's publication
fails, remove that file if the writer published it.

[S7 7.4.9](S7-persistence.md#749-experiment-export) defines load publication.
Preserve every indexed identity and recompute availability from
what was carried. A referenced tree becomes missing on re-export until
reinstalled by digest. A command that needs an absent tree refuses with
`data_unavailable` and gives reinstallation by digest as the fix.

Re-sealing a run produces a new content root even with the same key and
options. The experiment's outer root can change. Compare trajectory
digests across sealed run exports.

#### Independent verification and report

Verify a run export under 7A.1–2 and
[S7B 7B.9.1](S7B-record-formats.md#7b91-cross-record-checks-on-a-run-export).
For an experiment, verify the outer inventory and the readable nested evidence.
The source name matches the verified run id and, for a checkpoint file, its
checkpoint digest ([S7 7.4.2](S7-persistence.md#742-immutability-and-loading)).
Apply run or checkpoint verification to each nested member. A failed check
fails the member. An unavailable check makes the member incomplete if all
other checks pass.

Separate keys can open runs and sources. The run key also opens sources when
no source key is supplied. An intact sealed member without a usable key is
`not_checked` with detail `not verified: key needed`. A malformed envelope,
failed authentication after a matching `key_id`, or a failed check after the
data key opens fails the member. See the [verifier command reference](../docs/reference/cli/awere-verify.md)
for invocation, key input and exit status.

The JSON report is `awere.verification-report` 1. A reader of the report
requires version 1. Both reports use the header, verdict and checks below.
A check status is `pass`, `fail`, `not_applicable` or `not_checked`.
A run export report uses input kind `run-export` or `sealed-run-export`,
with `run_id`, `content_root` and, when sealed, `key_id`. It gives the
trajectory and lineage trajectory digests when available.
Its `hypotheses` list follows S7 7.9 in table order. Each entry
has `id` (hypothesis name), `basis` (`computed`, `declared` or `partly checked`),
`status` (`holds`, `fails`, `claimed`, `not_recorded` or `partly_checked`) and
`evidence` (list of strings). The `layers` object has `replay`, `reexecution` and
`continuation`. Each has a boolean `claimable`, a list `missing` of required hypothesis
ids that do not support the claim, a list `approximate_streams` of string pairs
`{instance, port}` (empty outside replay), and `verdict` equal to the report verdict.
A claim requires a valid verdict and both lists empty. When the evidence cannot be
read to compute hypotheses, the list is empty and `layers` is omitted.

| Member | Meaning |
|---|---|
| `format`, `version`, `verifier` | The report header is `format: "awere.verification-report"` and integer `version: 1`. The verifier identity is `{name, version, source_digest}`. The verifier MUST document the input to its source identity digest. |
| `input` (experiment) | `{kind: "experiment", version, content_root}` with the version and root of the outer container. An absent or malformed root digest is reported as `null`. |
| `verdict` | `invalid` if any check or nested member fails, `incomplete` if any check or member could not be verified, otherwise `valid`. |
| `checks` | `{id, status, clause, detail}` rows. For an experiment, they cover the outer container, member inventory and dependency rules. |
| `members` (experiment) | Nested evidence, in path order. Each row has `{path, status, detail}`. Status is `pass`, `fail` or `not_checked`. A nested run with unfinished verification gives `not_checked`. |
| `dependencies` (experiment) | The inventory rows `protect_data`, `unread_sources`, `components`, `packages_missing`, `schemas`, `schemas_missing`, `component_names`, `data`, `externals` and `images`. The dependency report describes availability independently of the integrity verdict. |

## 7A.5 Sealed export (`awere.sealed-export` 1)

The envelope records the protection decision and holds a run export or checkpoint file. Generate a fresh random 32-byte data key for each sealed export.
The AEAD and HKDF construction is specified in [vectors/sealed-export-1.json](vectors/sealed-export-1.json).

The experimenter holds the 256-bit master key. The writer reads it from a
machine-local key binding supplied for the invocation. It MUST NOT store,
record, show or pass the key to a component.
The visible `key_id` is its stable fingerprint and can link exports.

A sealed export is a run export or a checkpoint file whose members are encrypted. It has the same member names, except that an object member is `objects/hmac-sha256/<hex>` (the HMAC of the object's digest under a key derived from the data key, so that a guess of a low-entropy object cannot be confirmed), and one plaintext member:

| Member | Content |
|---|---|
| `envelope.json` | The canonical encoding of the Envelope below |
| every other member | Sealed with the AEAD of the suite, in chunks of 64 KiB, each member under its own key; the layout, key derivation, nonces and associated data are in [vectors/sealed-export-1.json](vectors/sealed-export-1.json). The sealed size of a member is its plaintext size plus 16 bytes per chunk |

| Envelope member | Type | Meaning |
|---|---|---|
| `format`, `version` | `"awere.sealed-export"`, `1` | |
| `container` | `{format, version}` | The container held: `awere.run-export` or `awere.checkpoint-file`, version 1 |
| `protect_data`, `tags`, `protection` | as in 7A.2 | The reader requires them to equal those of the decrypted root |

`protection.encryption` is the Encryption option `{kind: "aead", suite, key_id, salt, wrapped_key}`: `suite` is `aes-256-gcm+hkdf-sha256` or `chacha20-poly1305+hkdf-sha256`, `key_id` 16 bytes, `salt` 32 bytes and `wrapped_key` 48 bytes, all lowercase hexadecimal. Without the master key a reader can check the ZIP structure, the envelope and the well-formedness of every sealed size; it cannot check the content, so it refuses the export (a key is needed to inspect, import, read or derive). With the key, the decrypted root and rows are those of 7A.2 or 7A.3 with the encryption option in `protection`, and the content root covers it.

See `envelope.json` in the
[sealed run export fixture](vectors/exports/sealed-run-export-1.awere-run).
The fixture uses the test key `5e` repeated 32 times.

## 7A.6 Protection and tags

A run export's Boolean `protect_data` equals the run record's Boolean OR the
root's `project_protect_data` statement of the exporting project's current
setting. A standalone checkpoint records the logical OR of the source's effective
data protection at extraction and the extracting project's current setting.
A working store supplies the run record's `protect_data`. A run export supplies
the effective `protect_data` in its content. Run exports with a non-null
`run.failed.log` also require protection. Run exports embedded in an experiment
agree with its descriptor's project setting. See 7A.4 for the outer decision.

A protected export requires a key unless plaintext is explicitly accepted,
and refuses public-hub upload unless explicitly permitted. A key may also seal
ordinary output. Refuse a run or checkpoint export with both an output key
and explicit acceptance of plaintext. Readers check actual sealing, required null `redaction` and
the exact sorted tags. The cause is `protected data` when `protect_data` is
true and `host log` otherwise for a run export containing a host log. For a
protected export the tags are `<cause>, unprotected export` when plaintext
and `<cause>, public-hub upload permitted` when upload is permitted. Ordinary
output has no tags and permits upload. Included views share the export's
protection. The sealed envelope's `protect_data`, `tags` and `protection`
equal those of the decrypted root.

## 7A.7 What the schemas cannot say

Apply the [schema and reader checks](schema/README.md#reader-checks) to each container.
