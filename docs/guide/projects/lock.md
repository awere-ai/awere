---
description: Inspect the resolved inputs and settings in a run lock to see exactly what AWERE will run.
---

# The lock

A **run spec** says what you want to run, with names and defaults. The **lock**
says what is run: every component, schema and installed data tree by digest, and every
setting written out. Planning turns the first into the second. A run executes its
lock and does not read the run spec again.

<div class="awere-figure" role="img" aria-labelledby="lock-desc">
--8<-- "docs/assets/diagrams/lock.svg"
</div>

## Planning

Planning resolves names, fills in defaults, chooses the seed if you gave none,
and checks the result. It starts no component and needs no credential value. The
outcome is a lock, possibly with notices, or a
[refusal](../runs/failures.md#refusals). Errors such as an incompatible
connection or a missing credential grant therefore appear before anything runs or
costs money.

Digests are looked up only in the experiment’s own pools. AWERE does not search
other directories or download a component. What is missing has to be
[installed](install.md) first. This takes one more step, and in return the
experiment holds the installed content that its locks name. Container images
live in the machine’s image store, outside the experiment, and a missing one is fetched
by digest if the component says where from.

## Causal and other settings

A setting is **causal** if it can change what components receive, when, or in
which order.

| | Examples | Can change by |
|---|---|---|
| Causal, in the lock | Components, configuration, connections, seed, ticks per second (`timebase`), lookaheads, routes, data, end conditions | [Derive](../runs/index.md): a new run |
| Not causal, in the lock | Recording level, durability, failure preset, time limits for calls | Restore or derive |
| Outside the lock | Number of workers, sandbox backend, credential values | Each attempt |

A changed causal setting needs a new run to record the new conditions. Restore allows one exception, for repairs: a new version of the same
component whose ports, schemas and timing declarations are unchanged. The run is
then tagged `patched`. The other settings are locked so that a run is fully described. Settings
outside the lock that shape an attempt, such as the number of workers, are
recorded with the attempt.

When restore or derive changes a lock, the result is planned again with the same
checks, and the new attempt records the lock it runs. The `timebase` and the seed stay
as they were.

A component that [measures real time](../time/index.md#durations) makes more
settings causal: the resources and the placement of its process then influence
the result.

## Digests

A digest is the SHA-256 of some content. It identifies that content wherever it is
stored.

- The **package digest** covers the manifest and every file of the component,
  including stray caches, so nothing in a package can change unnoticed. The
  Python SDK is copied into the package and is covered too.
- The **image** is named by digest in the manifest and so is covered by the
  package digest.
- The **lock digest** covers the whole lock in a canonical encoding. Two equal
  locks have the same digest.

AWERE verifies packages before each attempt and refuses one that was modified
after installation.

## What the lock does not fix

- At `debug`, the Python interpreter and installed libraries come from your
  environment. At L2 they come from the image.
- Data bound by host path can change. Add its digest to have it checked, or
  install the data in the experiment. A path binding keeps the run from
  [claiming re-execution](../reproducibility/index.md).
- Live services can answer differently. Their routes are locked, their replies
  are not. A [recording](../sandbox/recorded-replies.md) used as a route’s
  target is an input with a digest.
- The AWERE version is recorded with each attempt and is not part of the lock.

Equal locks specify the same setup. Live replies can still change its result.
Several runs may share one lock, for example to repeat a study with a live model.

## Related ideas

The run spec and the lock divide the work as
[`Cargo.toml` and `Cargo.lock`](https://doc.rust-lang.org/cargo/guide/cargo-toml-vs-cargo-lock.html)
do: one is written by you, the other holds exact versions. An AWERE lock also
holds the configuration, connections, seed and timing, and each run keeps its
own.

Finding content by its digest is how [Git](https://git-scm.com/book/en/v2/Git-Internals-Git-Objects)
stores objects. [Nix](https://nixos.org/guides/how-nix-works/) names a package by
a hash of everything used to build it. An AWERE package digest describes the
packed files and says nothing about how they were built. The aim that equal
inputs give equal outputs, undisturbed by the host, is what
[Bazel](https://bazel.build/basics/hermeticity) calls hermeticity. A lock states
the inputs, and the [sandbox](../sandbox/index.md) keeps the host out.

## See also

- [Run specs and change sets](run-specs.md) and
  [Plan and run](../runs/plan-and-run.md): how to use them.
- [S6 Declarations and locks](../../spec/S6-declarations-and-locks.md) and
  [S6B Lock format](../../spec/S6B-lock-format.md): every field and check.
