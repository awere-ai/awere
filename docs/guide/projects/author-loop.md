# The author’s loop

After changing code you have already used in an experiment, give the new code a version so both versions remain available.

1. In the component project, edit the code and run its tests and conformance checks.
2. Raise the project version in `pyproject.toml`. Update the affected component versions in your draft JSON. Installing different code at an installed name and version gives `component_version_conflict`.
3. Pack in the component project. From the experiment, install its `build/` directory and inspect the available versions with `awere list components`.
4. In the experiment, plan and run the draft by path. Once settled, use `awere run FILE --save NAME` or `awere add spec NAME FILE`. Use a distinct name if you want both configurations available.

Keep old releases available to [rerun or continue](../runs/restore-derive-rerun.md)
their runs. Editing a draft or replacing a saved copy leaves the run's spec, change
sets and lock digests intact.

For a component developed outside the SDK, see [development directories](../components/development-directories.md) and [Pack and release](pack-and-release.md).

## Two ways to protect old runs

Start with a fresh dialogue project and install its first release.

```bash
awere init bot-study
cd bot-study
awere-sdk init memory-bot --template dialogue
(cd memory-bot && awere-sdk pack)
awere install memory-bot/build/
```

Copy the [draft](../glossary.md#draft) to try a path in place of the installed user. Replace the
installed `memory-bot.user` entry with a `user` component label and a path. Point the
user instance at that component label.

```bash
cp drafts/study-setup.json drafts/by-path.json
```

<!-- edit path -->
```json title="drafts/by-path.json" edit
   "components": {
-    "memory-bot.user": "0.1.0",
+    "user": {"path": "../memory-bot/build/components/user"},
     "memory-bot.bot": "0.1.0"
   },
   "instances": {
     "user": {
-      "component": "memory-bot.user",
+      "component": "user",
```

AWERE will refuse to save this path.

```bash
--8<-- "docs/tutorial/sessions/6.sh:path-refusal"
```

```text
--8<-- "docs/_snippets/out/6-path-refusal.txt"
```

`spec_path_reference` means a saved copy cannot depend on a local path.
Leave the original `study-setup` as it is.

Next, add a comment above `deterministic` in `memory-bot/src/memory_bot/bot.py`. Installation will fail because the version stayed the same.

<!-- edit comment -->
```python title="src/memory_bot/bot.py" edit
 class Bot(sdk.Component[BotConfig, State]):
+    # Remember facts between turns.
     deterministic = True
```

```bash
cd memory-bot
--8<-- "docs/tutorial/sessions/6.sh:repack"
cd ..
```

```text
--8<-- "docs/_snippets/out/6-repack.txt"
```

```bash
--8<-- "docs/tutorial/sessions/6.sh:version-refusal"
```

```text
--8<-- "docs/_snippets/out/6-version-refusal.txt"
```

`component_version_conflict` means the installed name and version already
point to a different package. Remove the comment or raise the project version.

Specification — [S2 §2.3.1](../../spec/S2-component-model.md), [S6A Run spec](../../spec/S6A-run-spec-format.md), [S7B §7B.9](../../spec/S7B-record-formats.md)
