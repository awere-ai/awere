# Changelog

This file records releases of AWERE, the Python SDK and the independent verifier.
The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## 0.9.1 - 2026-12-22

No format changed. Experiments and exports made with 0.9.0 work with 0.9.1.

### Fixed

- On phones and tablets, the documentation keeps commands intact, makes diagrams
  and tables readable, and fits the example explorer to its boards.
- `awere install` explains how to unpack a release or component tar file and
  install its directory. It preserves release links in refusals and explains
  how to check the unpacked release digest.
- `awere init`, `awere install` and `awere-sdk pack` work on NFS, which lacks the
  no-replace rename that they used.
- `sdk.Object` refuses text when it is made, and says how to encode it.
- The source distributions for AWERE, the SDK and the verifier use pax tar
  headers for PyPI.
- Documentation pages respect light and dark browser settings. The site root
  opens the latest documentation immediately and offers a link there on its
  page for missing URLs.
- The installed-data refusal names the directory that fails the temporary-path
  protection check and explains what `TMPDIR` and its parents need.
- The Guide shows how to publish multiple schema minors from an SDK project,
  import generated schema roots, and upgrade receivers before senders.
- The documentation says when a component that calls a model can declare that
  it is deterministic.
- Documentation pages describe their content in search and link previews, and
  the site publishes canonical URLs and a sitemap for the latest documentation.

### Added

- The Guide shows how to share a release as a tar file and check its digest before
  installing it.
- The Guide explains schema-only releases, how to rebind an installed component
  at a checkpoint, and how to move recordings with a run export.
- The model and network documentation covers request retries, time, route limits,
  network outcomes, token latency and token usage evidence.
- The testing and sandbox guides explain where to get pytest and the image
  builder. The Reference points to Python conformance scenarios for directed
  outputs and documents `Input.sender`.

## 0.9.0 - 2026-12-21

First public release.

AWERE is a framework for reproducible experiments with AI agents. It runs on
your own machine.

### Added

- **Framework (`awere`).** AWERE schedules components on a logical clock,
  records their messages and evidence in a journal, and saves checkpoints.
  Use `restore` to continue a run from a checkpoint, `derive` to start a new
  run from one with a change set, and `rerun` to start a new run from the
  source run's lock. Use `--plan` with `run` or any of these commands to see what
  would start without starting it.
- **Sandbox.** Components run in separate processes on Linux. Isolation level
  L2 uses bubblewrap or Apptainer on x86-64 to limit file and network access.
  AWERE's network mediator enforces the routes you grant, records exchanges
  and can serve the recorded replies to a later run. Check a device grant
  with `awere containment check --resource gpu=1`. The attempt records the
  granted devices and the digest of the GPU mount list.
- **Experiments.** Installed components have names and versions, such as
  `meeting.room@0.1.0`. Save run specs and change sets under names. Export
  runs to `.awere-run`, checkpoints to `.awere-ckpt` and whole experiments
  to `.awere-exp`. Use `awere remove KIND NAME` to remove individual items.
- **Python SDK (`awere-sdk`).** Write components with schema classes and a
  typed base class. Test them with an in-process driver or conformance
  checks. Start from a template or example and pack releases with the CLI.
- **Independent verifier (`awere-verify`).** Check run and experiment exports
  against the specification and see which reproducibility claims their
  records support.

Formats may change before 1.0.
