---
description: Package two scripts with your study and share the data your bot used.
minutes: 5
prerequisite: "2.4"
download: none
---

# 2.5 Bring your data

Run your bot with two scripts and share the data it used. In `bot-study/`,
use the setup from 2.3 or the `debug` setup from 2.1.

```bash
cd ~/awere-tutorial/bot-study
```

## Run with Paris

The dialogue template wrote two scripts under `inputs/`, with one prompt
per line.

```text title="inputs/paris/lines.txt"
--8<-- "packages/awere-sdk/src/awere_sdk/_authoring/examples/memory-bot/inputs/paris/lines.txt"
```

Install the Paris script directory as `paris-script`, then list the installed data.

```bash
--8<-- "docs/tutorial/sessions/10.sh:paris-install"
```

<!-- result 10-paris-install -->
AWERE installs a copy of the directory, and the list shows its name and digest.

A component in a sandbox cannot see your files, so it declares what it needs
in advance. In `memory-bot/src/memory_bot/user.py`, `script = sdk.Data(...)`
declares a data directory, just as `sdk.In` and `sdk.Out` declare ports. With
`bound=True` the run supplies the directory through `data_bindings`, and
`optional=True` lets the run omit the binding. In a handler, `self.script.path`
gives the directory's location in this run, so the same code reads whichever
copy the run binds.

```python title="memory-bot/src/memory_bot/user.py · script"
    script = sdk.Data(mount="script", mode="ro", bound=True, optional=True)
```

```python title="memory-bot/src/memory_bot/user.py · initialize"
    def initialize(self, ctx: sdk.Context, config: Config) -> State:
        ctx.set_timer(self.turn, at=1)
        path = self.script.path / "lines.txt"
        if path.is_file():
            return State(path.read_text(encoding="utf-8").splitlines(), 0)
        return State(list(config.lines), config.start - 1)
```

Add the Paris **[binding](../guide/glossary.md#binding)** under `instances.user`
in `drafts/study-setup.json`.

<!-- edit paris_binding -->
```json title="drafts/study-setup.json" edit
       },
+      "data_bindings": {"script": {"name": "paris-script"}},
       "run_ending": true
```

Save this setup as `paris-setup` and run it.

```bash
--8<-- "docs/tutorial/sessions/10.sh:paris-run"
```

<!-- result 10-paris-run -->
The bot answers that the city is Paris.

The last evidence record pairs the script’s question with the bot’s answer.

## Run with Rome

Install the Rome script directory as `rome-script`.

```bash
--8<-- "docs/tutorial/sessions/10.sh:rome-install"
```

<!-- result 10-rome-install -->
AWERE installs a copy of the Rome directory.

In `drafts/study-setup.json`, change the script binding from `paris-script`
to `rome-script`.

<!-- edit rome_binding -->
```json title="drafts/study-setup.json" edit
-      "data_bindings": {"script": {"name": "paris-script"}},
+      "data_bindings": {"script": {"name": "rome-script"}},
```

Save this setup as `rome-setup` and run it.

```bash
--8<-- "docs/tutorial/sessions/10.sh:rome-run"
```

<!-- result 10-rome-run -->
The bot answers that the city is Rome.

Changing the script binding changes the answer with the same component code.

## See what each run used

Compare the two bindings with the installed data.

```bash
--8<-- "docs/tutorial/sessions/10.sh:inputs"
```

<!-- result 10-inputs -->
The specs name different scripts, and the data list shows a digest for each.

The bindings name different installed scripts. Your digests should match these
because they come from the directory contents.

## Share both scripts

Export the experiment as in step 1.4. `--data` includes the installed scripts.

```bash
--8<-- "docs/tutorial/sessions/10.sh:export"
```

<!-- result 10-export -->
The inventory lists the saved Paris and Rome specs and their portable script bindings.

`portable` on the `data_bindings` line means the script is in the export.
If you ran step 2.4, expect its runs in the count and `1 sources` for the
imported `model-live` run.

Check the export and look for the trees it carries.

```bash
--8<-- "docs/tutorial/sessions/10.sh:trees"
```

<!-- result 10-trees -->
The verifier lists two carried trees, one for each script.

The two `tree` lines show the script digests recorded by the runs. Compare
them with the data list above.

## Go further

- [Data entries and mounts](../guide/state/packaged-data.md)
- [Install experimenter data](../guide/projects/install.md#experimenter-data)
- [Data protection](../guide/reproducibility/data-protection.md)
