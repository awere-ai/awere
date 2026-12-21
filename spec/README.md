# AWERE specification

This specification defines how implementations exchange data, run components
and read evidence under framework contract 1.0 and host protocol 1. The Python
package `awere` is the reference implementation. The specification governs
when an implementation differs.

Use this specification to write a host or SDK for another language or to
build an independent verifier. It also describes exactly what AWERE
guarantees when it runs components and records evidence.

## Where to find things

| What | Where |
|---|---|
| Formats, protocols and supported versions | [Format table](formats.md) |
| The schema language and built-in schemas | [Schema reference](schema/README.md) |
| Test vectors and the clauses they cover | [Vector index](vectors/README.md) |
| The protocol suite's probe component | [Conformance probe](conformance/probe.md) |

## Conventions

Read the words MUST, MUST NOT, REQUIRED, SHALL, SHALL NOT, SHOULD, SHOULD NOT,
RECOMMENDED, MAY and OPTIONAL as in BCP 14 (RFC 2119, RFC 8174) only when
they appear in all capitals.

In chapters and annexes, present-tense statements of observable behaviour
have the force of MUST. Notes, examples, rationale, guidance and text marked
non-normative are informative. Text marked as reference implementation detail,
including descriptions of the Python SDK and its tools, describes that
implementation. Where a requirement names a mechanism, any implementation that
provides equivalent observable behaviour satisfies the requirement.

A conforming implementation reproduces every [test vector](vectors/README.md)
of the chapters it claims.

## Chapters

| Ch. | File | Subject |
|---|---|---|
| S0 | [S0-versioning.md](S0-versioning.md) | Versioning and reader policy |
| S1 | [S1-data-model.md](S1-data-model.md) | Portable values, canonical encoding and digests |
| S2 | [S2-component-model.md](S2-component-model.md) | Component declarations, lifecycle and conformance |
| S3 | [S3-ports-and-compatibility.md](S3-ports-and-compatibility.md) | Ports, connections and schema compatibility |
| S4 | [S4-time-and-scheduling.md](S4-time-and-scheduling.md) | Logical time, scheduling and run end |
| S5 | [S5-host-protocol.md](S5-host-protocol.md) | Host launch, handshake and wire protocol |
| S6 | [S6-declarations-and-locks.md](S6-declarations-and-locks.md) | Run declarations, planning and locks |
| S6A, S6B | [S6A-run-spec-format.md](S6A-run-spec-format.md), [S6B-lock-format.md](S6B-lock-format.md) | Run spec and lock formats |
| S7 | [S7-persistence.md](S7-persistence.md) | Persistence, checkpoints, replay and recovery |
| S7A | [S7A-export-formats.md](S7A-export-formats.md) | Export and checkpoint containers |
| S7B | [S7B-record-formats.md](S7B-record-formats.md) | Journal payloads, chain and framework state |
| S8 | [S8-observation.md](S8-observation.md) | Views and observation |
| S9 | [S9-containment.md](S9-containment.md) | Containment, network mediation and data protection |
| S10 | [S10-run-control.md](S10-run-control.md) | Run control, changes and failure handling |
| S11 | [S11-command-line.md](S11-command-line.md) | Command-line behaviour and documents |
| S12 | [S12-sdk-projects.md](S12-sdk-projects.md) | SDK projects and experiments |
