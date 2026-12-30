# Changelog

This file records releases of AWERE, the Python SDK and the independent verifier.
The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## 0.9.2 - 2026-12-30

No format, protocol or refusal code changed. Experiments and exports made with 0.9.0 and
0.9.1 work with 0.9.2. This release answers what the first experiments built on the public
packages found hard.

### Changed

- An "unknown member" refusal lists the members the object accepts.
- A plan prints a notice that applies to several instances once, with their names.
- `awere component check` says what a scenario exercised: calls, inputs and outputs per port,
  requests and capture boundaries. It notes an input port that received nothing, a scenario
  without output and a captured state that never changed.
- `awere component init --help` says that the command is for a component whose host program
  you write yourself, and `awere component check --help` mentions run-spec scenarios.
- `https://awere.dev/` is the home page itself, pages have titles and descriptions of their
  own, and search results get an icon that survives a round crop.
- The "How AWERE works" diagram is redrawn and now shows the sandbox, the mediator and what a
  run leaves.

### Fixed

- A sandbox that does not start leaves the end of its stage's standard error, redacted, in
  the failure record.
- A symbolic link above `TMPDIR` no longer makes the temporary-path check refuse a safe
  directory. The refusal names the directory that is open to others and why, and for a
  group-writable directory how to change it.
- `sdk.Invalid` in `check_config` may name a field that the schema has and the configuration
  omits.
- `sdk.DirectoryState` on a data mount at an absolute path explains that file state cannot
  restore it and what to use instead.
- The moving mark on the site no longer jumps when a press is short, when it is pressed in
  flight, or when the page loses focus or changes its colour scheme.
- Four links in the specification and the reference pointed to pages that do not exist.

### Documentation

- Dynamic instances: a complete group in a run spec, the member's configuration, and how to
  replace members when the group is full.
- Checkpoints: what a checkpoint's time means, how to schedule one, and how the spec, the
  listing and the JSON form write the same moment.
- Restore, derive and rerun side by side: where replies come from by default and when a call
  can cost money, with a section on replaying without new charges and a list of checks before
  a paid run.
- Changing a configuration on a derive: what `restore` receives, for SDK components and for
  hand-written hosts.
- Schemas of another project on a clean machine; starting a Python component with
  `awere-sdk init`; exit status and `--json` in scripts.
- Rebinding on a derive works on 0.9 only when the new component can read the old state, and
  0.10 will limit it to versions of the same component.
- Migration: port the components and run the experiment again; loading earlier replies is a
  reconstruction.
- Apptainer: what AWERE needs of an installation, which versions pass every probe, and what
  to install on Ubuntu, where the distribution's package is too old and cannot start a sandbox.
- The roadmap is rewritten after the first release's feedback.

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
