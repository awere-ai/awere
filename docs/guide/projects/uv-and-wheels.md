# Install with uv or wheels

Install matching releases in a project environment or take their wheels
to an offline machine. A separate environment lets each project pin its
own dependencies.

## Install from PyPI

<div class="awere-tabs" data-awere-tabs="Install from PyPI" markdown="1">
<section data-tab="pip" markdown="1">

Install into the active Python environment.

```bash
pip install awere awere-sdk awere-verify
```

</section>
<section data-tab="uv" markdown="1">

Add all three packages to the uv project.

```bash
uv add awere awere-sdk awere-verify
```

</section>
</div>

Compare `awere --version` with `awere-sdk --version`.

## One environment for several projects

One environment can serve all component projects of an experiment. Install each project in
editable mode, so that editors, type checkers and scripts find its modules from any directory:

```sh
pip install -e bot-study/memory-bot -e bot-study/model-bot
```

Runs do not use these links. They use the packed copy in the experiment.

## One environment per project

In a generated project, run `uv sync` beside `pyproject.toml`, then
`uv run pytest` or `uv run awere-sdk pack`. A packed component carries
the SDK. Install its third-party dependencies separately. See
[distribution dependencies](../../reference/cli/awere-sdk.md#distribution-dependencies).

## Complete commands with Tab

`awere` and `awere-sdk` complete their commands and options at Tab, and the names in your
experiment: runs, checkpoints, saved run specs and change sets, releases and instances. In zsh
each run also shows its status and when it started. The script asks the `awere` on your `PATH`
at each Tab, so save it once; an upgrade or another environment needs no new script.

<div class="awere-tabs" data-awere-tabs="Complete commands with Tab" markdown="1">
<section data-tab="bash" markdown="1">

With the bash-completion package, which most distributions install, save the scripts where it
looks for them. They load in every new shell.

```bash
dir=${XDG_DATA_HOME:-~/.local/share}/bash-completion/completions
mkdir -p "$dir"
awere completion bash > "$dir/awere"
awere-sdk completion bash > "$dir/awere-sdk"
```

Without it, save the scripts anywhere and `source` them from `~/.bashrc`.

</section>
<section data-tab="zsh" markdown="1">

Save the scripts in a directory of your own on `fpath`.

```bash
mkdir -p ~/.zfunc
awere completion zsh > ~/.zfunc/_awere
awere-sdk completion zsh > ~/.zfunc/_awere-sdk
```

In `~/.zshrc`, add the directory before `compinit` runs:

```bash
fpath=(~/.zfunc $fpath)
autoload -U compinit && compinit
```

</section>
</div>

To try it in the current shell only, run `source <(awere completion bash)`, or in zsh
`source <(awere completion zsh)` after `compinit`.

## Install offline

Copy the wheels for all three packages and all their dependencies to `wheels/`
on the target machine. Activate the project environment and run

```bash
python -m pip install --no-index --find-links ./wheels awere awere-sdk awere-verify
```

## Extras

`awere-verify[sealed]` adds `cryptography` to open encrypted exports.

The framework and the SDK have no extras. A component that uses `httpx` or `httpx2` through
the SDK's transports ([network access](../sandbox/routes-and-credentials.md)) lists that package as its own dependency.

Specification — [S11 Command line](../../spec/S11-command-line.md)
