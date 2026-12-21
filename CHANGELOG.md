# Changelog

This file records releases of AWERE, the Python SDK and the independent verifier.
The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## 0.9.0 - Unreleased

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
