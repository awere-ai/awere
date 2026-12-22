---
description: Set up an experiment and organise the component projects and files that its runs use.
---

# Component projects and experiments

A component project holds source code, tests and a build configuration. An experiment holds
editable run specs and change sets in `drafts/`. Its store, `.awere/`, holds
installed content, saved copies and runs. The `components/`, `schemas/` and
`data/` directories there are its pools. One experiment can use releases from several projects, and one project can supply
several experiments. They can share a directory, sit one inside the other, or live apart.

If you need the tools first, see [Install with uv or wheels](uv-and-wheels.md).

<div class="awere-figure" role="img" aria-labelledby="project-desc">
--8<-- "docs/assets/diagrams/project.svg"
</div>

## The experiment directory

An experiment is a directory with a descriptor at `.awere/experiment.json`.
AWERE finds it by searching upward from the current directory. Use
`awere init DIR` to create one or `awere init --protect-data` to enable
[export protection](../reproducibility/data-protection.md) on creation.
An SDK example can create an experiment with a component project and drafts.
Pack and install the components before running the study.

```bash
--8<-- "docs/_snippets/guides/project.sh:project"
```

[Full tested session](https://github.com/awere-ai/awere/blob/main/docs/_snippets/guides/project.sh)

Use `-e DIR` to select a specific experiment. A malformed descriptor stops
discovery there. If only the descriptor is missing from an existing
`.awere/` directory, `awere init` can restore it.

To remove an experiment, delete its directory, for example with `rm -rf DIR`.

| Entry under `.awere/` | What it stores |
| --- | --- |
| `experiment.json` | Version 1 experiment descriptor with the name and description |
| `index.json` | Installed component names and versions, data names, and their digests |
| `specs/`, `changes/` | Saved copies of run specs and change sets |
| `components/`, `schemas/`, `data/` | Installed content by digest or schema identity |
| `runs/`, `sources/` | Local runs and imported run or checkpoint files |
| `journal.json` | A pending install's publication and recovery information |

If AWERE cannot read the index or journal, see
[Troubleshooting](../../reference/troubleshooting.md#install-and-set-up).
Deleting the index loses names and entries for content absent from the experiment.

If AWERE reports an interrupted install, follow the [journal recovery procedure](install.md#recover-an-interrupted-install). See [AWERE and Git](git.md) for what your clone can reconstruct.

Next, choose [Run specs and change sets](run-specs.md) to prepare your own drafts or
[Plan and run](../runs/plan-and-run.md) to start the example.

Specification — [S7 §7.4](../../spec/S7-persistence.md), [S11 §§11.2–11.3](../../spec/S11-command-line.md)
