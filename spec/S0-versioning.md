# S0. Versioning, format classes and reader policy

## 0.1 Versioned things

The specification and the Python distributions share the AWERE release version.
Serialized documents have independent format identifiers of the form
`awere.<kebab-name>`, with additional dot-separated kebab-name segments allowed.
Each format defines its version member. Most use `version`. An
`awere.schema` document uses `format_version` for the language and `version`
for the schema it defines ([S3 §3.2](S3-ports-and-compatibility.md#32-schemas)).
`awere-json-1` identifies an encoding.

JSON members, enum values, record types, and refusal and notice codes use
snake_case. CLI commands and options, format-name segments, and file and directory
names use kebab-case. Journal transitions use past participles and records that
name things use nouns. The discriminators are `kind` for tagged unions,
`record_type` for journal records, and `type` for schema type positions.

## 0.2 Format versions

AWERE 0.9.0 is the first public release. The framework contract is 1.0.
Formats start at version 1, or 1.0 for the host protocol, bootstrap contract
and built-in schema identities. A format identifier and version tell the reader
how to interpret the bytes. The release that wrote them has its own identity.

Each changed format MUST advance once per package release, against the last
published version. A new format starts at 1 and an unchanged format keeps
its version. The [format table](formats.md) records the release baseline.

<a id="08-alpha-releases-and-the-status-of-their-records"></a>

For the recorded framework version and digest, see
[S5 §5.15](S5-host-protocol.md#515-implementation-versions).

## 0.3 Format classes

| Class | Purpose | Examples |
|---|---|---|
| Evidence | Data research results depend on | Run exports, journal records and checkpoints |
| Operational | Inputs and framework state | Manifests, run specs, locks, store layouts and host protocol |

Every format belongs to exactly one class.

## 0.4 Reader policy

**1. Supported inputs.** The [format table](formats.md) lists the versions
each reader accepts. Later 0.x releases MAY change formats and read only
their current versions. To read other public versions use the release
that wrote them. Built-in schema versions are listed in the
[schema reference](schema/README.md#built-in-schemas).

**5. Preserve the source.** Readers MUST leave source bytes unchanged.
They MAY decode a supported older version into their current in-memory
model, retaining the source version and bytes for digests and comparisons.
An explicit conversion writes a new document and records the source format,
target format and changes.

**6. Header checks.** Check format identity before the format version and
check both before interpreting content. A different or missing `format`
is a format error. A scenario reader refuses a run spec with
`scenario_is_run_spec`. A missing version member is a missing-member error.
Refuse a present unsupported version of the expected format with
`version_unsupported` and the shared message:

> version N of X; this release reads version R.

Name the format and version found and the versions read. For an authored
document the fix names the version to write and the section that defines
it. For recorded data it directs the reader to the release that wrote it.
For SDK state it directs the user to rerun to produce current state. The
[bootstrap rule](S5-host-protocol.md#522-bootstrap-contract) defines minor
version tolerance and the fix that names a compatible launcher.

## 0.5 Protocol compatibility

[S5 §5.6.1](S5-host-protocol.md#561-versions-and-features) owns protocol
version and feature negotiation. [S5 §5.2.2](S5-host-protocol.md#522-bootstrap-contract)
owns bootstrap compatibility.

## 0.6 Declared data: fields, descriptive metadata and annotations

| Kind | Purpose | Reader behaviour |
|---|---|---|
| Fields | Validation, assembly, execution, recording, containment and recovery | Refuse unknown fields and unknown versions. |
| Descriptive metadata | Optional description, authors, licence, citation, source repository, keywords and categories | Validate the form. Metadata has no effect at run time. A registry MAY require particular members. Keep computed registry information such as review status in the registry. |
| Annotations | Information for people and external tools | Preserve annotation values under [S1 equality](S1-data-model.md#13-equality) through derivation and export. Apply the owning format's digest rule. |

An annotation key is `namespace/name`. The namespace matches
`[a-z0-9][a-z0-9.-]*` and the name matches `[A-Za-z0-9][A-Za-z0-9_.-]*`.
Readers MUST refuse the namespace `awere` and namespaces beginning `awere.`.
The annotation map's canonical encoding is at most 65,536 bytes.

Implementations MUST leave annotations uninterpreted and keep them out of
component inputs. A requirement that affects execution belongs in a field.
Components receive parameters through configuration validated by their
declared schema.

## 0.7 Conformance

The [specification conventions](README.md#conventions) define the vector
obligation. See [S2 §2.13](S2-component-model.md#213-sdks-and-conformance)
for component conformance and [S5 §5.16](S5-host-protocol.md#516-conformance-and-vectors)
for protocol conformance.
