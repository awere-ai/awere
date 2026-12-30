---
description: Install AWERE and prepare a directory for the tutorial.
minutes: 5
prerequisite: none
download: 1.87 MB for three wheels, plus dependencies
---

# Before you start

Make a directory for the tutorial.

```bash
mkdir ~/awere-tutorial
cd ~/awere-tutorial
```

## Install

Use Linux, or Windows with WSL2, and Python 3.12.3 or newer. Until step 2.3 the examples run with access to your files and network. Use code you trust.

Install these three tools.

| Tool | What it does |
|---|---|
| `awere` | Runs studies and shows what happened. |
| `awere-sdk` | Creates Python projects and tests your programs. |
| `awere-verify` | Checks results someone shares with you. |

<div class="awere-tabs" data-awere-tabs="Install the tools" markdown="1">
<section data-tab="pip" markdown="1">

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -q awere awere-sdk awere-verify pytest
```

If Debian or Ubuntu cannot create the environment, run
`sudo apt install python3-venv` first.

</section>
<section data-tab="uv" markdown="1">

```bash
uv venv -q
source .venv/bin/activate
uv pip install -q awere awere-sdk awere-verify pytest
```

</section>
</div>

```bash
--8<-- "docs/tutorial/sessions/0.sh:version"
```

```text
--8<-- "docs/_snippets/out/0-version.txt"
```

The version confirms `awere` is available. Use this environment throughout. In a new shell, activate
it again with `source ~/awere-tutorial/.venv/bin/activate`.

## Read the outputs

The output below a command shows what it printed when recorded. Some values use placeholders.

| On the page | In your terminal, for example |
|---|---|
| `sha256:<digest>` | `sha256:3fa9c17e02b4`, a **[digest](../guide/glossary.md#digest)** or fingerprint of content |
| `<run-id>-meeting-setup` | `20261215T093012-4f1c2a9b-meeting-setup`, a start time and a random part before the name |
| `/work` | `/home/you/awere-tutorial`, the directory you created above |

## Complete commands with Tab

Tab can complete commands and run names. In bash:

```bash
source <(awere completion bash)
source <(awere-sdk completion bash)
```

In a fresh zsh shell, initialize completion before loading the two commands.

```bash
autoload -Uz compinit && compinit -D
source <(awere completion zsh)
source <(awere-sdk completion zsh)
```

To have it in every new shell, see
[Complete commands with Tab](../guide/projects/uv-and-wheels.md#complete-commands-with-tab).

## Go further

- [Projects with uv or wheels](../guide/projects/uv-and-wheels.md)
- [How the tools fit together](../guide/projects/index.md)
