---
description: Run reproducible experiments with AI agents on your own machine and branch from saved checkpoints to see what changes.
seo_title: "AWERE: reproducible experiments with AI agents"
title: AWERE
template: home.html
hide:
  - navigation
  - toc
  - edit
---

<div class="awere-intro" markdown="1">
<div markdown="1">

# Agent World Experiment & Reproducibility Engine

AWERE is a framework for reproducible experiments with AI agents.
Go back to any saved point of a run, change one decision and see what happens next.
{: .awere-lede }

[Start the tutorial](tutorial/index.md){ .md-button .md-button--primary }
{: .awere-actions }

</div>
<figure class="awere-mark">
<svg viewBox="-4 -4 80 80" aria-hidden="true"><path d="M0 0H26V8H8V64H26V72H0ZM72 0H46V8H64V64H46V72H72Z" fill="currentColor"/><rect x="-14.5" y="-14.5" width="29" height="29" transform="translate(41.741 36) rotate(15)" fill="var(--awere-agent)"/></svg>
</figure>
</div>

<section class="awere-install" aria-labelledby="install-title" markdown="1">

## Install { #install-title }

Linux, or Windows with WSL2 · Python 3.12.3 or newer

Start in an empty directory. If you’re starting the tutorial next, use its [install step](tutorial/before-you-start.md#install).

<div class="awere-tabs" data-awere-tabs="Install with" markdown="1">
<section data-tab="pip" markdown="1">

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -q awere awere-sdk awere-verify
```

</section>
<section data-tab="uv" markdown="1">

```bash
uv venv -q
source .venv/bin/activate
uv pip install -q awere awere-sdk awere-verify
```

</section>
</div>
</section>

<div class="awere-cards" markdown="1">
<section markdown="1">
--8<-- "docs/assets/explorer/art/arrows-counter-clockwise.svg"

### Reproducible

With repeatable code, the same inputs and recorded model replies, you can get the same result again. Go back to a saved point, change one thing and compare.

[Compare two runs →](tutorial/restore-and-derive.md)
</section>
<section markdown="1">
--8<-- "docs/assets/explorer/art/shield-check.svg"

### Sandboxed

Choose a sandbox to keep agents away from your files and the open network. AWERE records each request it lets through the sandbox. It can attach your API key to a request, so the agent never sees the key.

[Control access →](guide/sandbox/index.md)
</section>
<section markdown="1">
--8<-- "docs/assets/explorer/art/seal-check.svg"

### Verifiable

Share a run in one file. A separate program checks the record for inconsistencies without running your code or taking your word for it.

[Check a record →](guide/reproducibility/verify.md)
</section>
<section markdown="1">
--8<-- "docs/assets/explorer/art/package.svg"

### Packaged

Versions and fingerprints identify the exact code, settings, data and saved model replies. An experiment export carries components, run records and saved replies. Use `--data` to include eligible data.

[Package a project →](guide/projects/pack-and-release.md)
</section>
</div>

<section class="awere-works" aria-labelledby="how-it-works" markdown="1">

## How AWERE works { #how-it-works }

<div class="awere-figure" role="img" aria-labelledby="how-awere-works-desc">
--8<-- "docs/assets/diagrams/how-awere-works.svg"
</div>
<div markdown="1">

- **Separate programs.** The world and the agent exchange messages through AWERE. Each runs in its own sandbox.
- **One clock.** AWERE delivers messages in logical time and writes down what happens.
- **Private credentials.** AWERE mediates network requests, so components can call services without seeing your keys.
- **A record of the run.** Save a checkpoint to return to a moment in the run. Export the run so someone else can check it.

[Read the guide →](guide/index.md)

</div>
</section>

<section class="awere-explorer" data-awere-explorer aria-labelledby="example-explorer" markdown="1">

## Examples { #example-explorer }

<div id="example-catalogue"></div>

[Get the examples →](examples.md)

</section>
