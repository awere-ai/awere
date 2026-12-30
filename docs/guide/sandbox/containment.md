---
description: Configure isolation with bubblewrap or Apptainer and check whether your machine supports the containment you need.
---

# Containment levels and checks

Select an isolation level in `options.isolation` and test the backend
on the machine that will run your components.

## `debug` and L2

Use `debug` only with trusted development code. Report that the run had
no containment. Host paths and interpreters can affect its evidence.
For L2, supply an [image](images.md) per component and grant only the
[routes](routes-and-credentials.md) it needs. See [isolation guarantees](../../reference/guarantees-and-status.md#isolation-levels).

## bubblewrap or Apptainer

AWERE takes the first available backend. `--backend NAME` on `run`, `rerun`, `restore`
and `derive` selects one. The attempt records this choice outside the lock.

<div class="awere-tabs" data-awere-tabs="Check a backend" markdown="1">
<section data-tab="bubblewrap" markdown="1">

Use bubblewrap (`bwrap`) where it can create a user namespace and a network namespace,
as on most desktop and server distributions.

```bash
awere containment check --backend bubblewrap
```

</section>
<section data-tab="Apptainer" markdown="1">

Use Apptainer on machines where bubblewrap cannot create the namespaces, as on many
clusters.

```bash
awere containment check --backend apptainer
```

AWERE needs two things of an Apptainer installation.

- A version that passes every probe: 1.5.5 and 1.6.1 do. Apptainer 1.4.5 fails
  `filesystem/every mount outside /dev refuses device nodes`.
- Leave to create a user namespace without privilege: AWERE passes `--userns`. Where the
  system restricts these, as Ubuntu 24.04 and later do, Apptainer stops with "Failed to
  create container process: Operation not permitted" until an AppArmor profile allows it.

On Ubuntu 26.04 the distribution's package, 1.4.5 without a profile, meets neither. The
Apptainer project's own package has both:

```bash
sudo add-apt-repository -y ppa:apptainer/ppa
sudo apt update
sudo apt install -y apptainer
```

</section>
</div>

Use `awere containment check` to check the first available backend. The text summary gives the backend, level, passing and total probe counts, and the suite digest.

The probes try what a component must not be able to do: write outside its directory, see
the machine's processes, reach the network directly, lower its limits, and more. The exit
status is 1 when any probe fails, and `--json` writes the report of every probe. Before a run
at L2 starts its components, AWERE runs preflight probes of the backend too.
In a terminal, both the containment check and the run preflight show probe progress.

## GPUs

`launch.resources` names resource kinds. Each backend determines which devices
it can grant. A GPU grant currently gives an NVIDIA GPU through Apptainer.

The general check requests no device. To test a grant of one GPU, run
`awere containment check --backend apptainer --resource gpu=1`.
Request the same resource in the instance's launch.

```json
"launch": {
  "launcher": "local",
  "resources": {"gpu": 1},
  "environment": {"CUDA_VISIBLE_DEVICES": "GPU-5f1c"}
}
```

A component with a GPU calls the host's GPU driver directly, so its sandbox
is weaker than one without. Grant a GPU only to components that need it,
and keep the driver updated.

After a run, `awere read summary RUN` shows the granted models and driver
versions when the backend could read them.

Give each instance its own `CUDA_VISIBLE_DEVICES` to avoid sharing.
GPU memory is outside the checkpoint, so save what you need in the
component snapshot. See [GPU selection](../../reference/cli/awere.md#gpu-selection).
Without Apptainer the example gives this refusal.

```text
refused [engineering] isolation_unavailable
  stopped: the sandbox of worker
  why: no backend provides L2 here: bubblewrap: it has no GPU capability; apptainer: apptainer is not on PATH
  fix: see the reason of each backend, name another with `--backend`, or run at `debug`
```

## When a probe fails

When `awere containment check` reports a failed probe, a run at L2 on that backend is refused with
`probe_failed`. In order of preference:

1. Fix the machine. The probe's id and message say what leaked. If bubblewrap cannot create
   its namespaces, unprivileged user namespaces are disabled or restricted: enable them, or ask
   the administrator.
2. Use the other backend. Install Apptainer and pass `--backend apptainer`, or run
   `awere containment check --backend apptainer` first.
3. Accept an individual failure from a completed suite. Repair setup errors, incomplete
   suites and failed positive controls before using an exception. `--accept-probe-failure ID` on `run`, `rerun`, `restore` or `derive`
   accepts one failed probe by its exact id; repeat it for each. There is no blanket form. The
   run is tagged "containment not as claimed: probe ID failed", and runs derived from it or rerun
   from it inherit the tag. Use it only when you know the failure does not matter for your claim.
4. Run at `debug`, and report the run as uncontained. For a component that
   declares an image, also pass `--allow-environment-mismatch`.

An `isolation_unavailable` refusal names the reason for each backend. For example, choosing Apptainer on a machine without the executable gives an explanation that it is absent from `PATH`. Choose another backend or install the missing executable.

Specification — [S9 Containment](../../spec/S9-containment.md)
