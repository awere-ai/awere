---
description: Test whether your bot remembers a name after a restart.
minutes: 10
prerequisite: "2.1"
download: none
---

# 2.2 Test and check it

Check whether your bot remembers a name after a restart.
Start in `memory-bot`.

```bash
cd ~/awere-tutorial/bot-study/memory-bot
```

## Test a restart

A **[snapshot](../guide/glossary.md#snapshot)** holds the saved state of one
component at a checkpoint. With `check_restore=True`, the test from step 2.1
rebuilds the bot from a snapshot and checks that the copy behaves like the
original. The passing test shows the bot can restart inside pytest.

**[Conformance](../guide/glossary.md#conformance)** means following AWERE's rules for a component. The [SDK](../guide/glossary.md#sdk)
uses the short conversation in `conformance.py` as its [test scenario](../guide/testing/test-a-component.md).
It packs the bot, starts it as a program of its own, as a real run would, and checks it against those
rules, including whether it can restore a snapshot. It creates no run and changes nothing in the store.

```bash
--8<-- "docs/tutorial/sessions/7.sh:check"
```

```text
--8<-- "docs/_snippets/out/7-check.txt"
```

The bot declares zero [lookahead](../guide/glossary.md#lookahead), so that
check is skipped. `grade: 3 Deterministic` is the highest result.

| [Grade](../guide/components/grades.md) | What the check showed |
|---|---|
| 1 Recorded | The component runs and its record can be read, checked and replayed. |
| 2 Continuable | It also restores from a checkpoint. |
| 3 Deterministic | It also gives the same answers for the same inputs. |

Each **[grade](../guide/glossary.md#grade)** includes the one before. The check
covers the inputs in this scenario.

A grade is about one component. The [layers](../guide/glossary.md#layer) in
step 1.4 are about a whole run. Every component must support the relevant behavior.

## Break the memory

In `src/memory_bot/bot.py`, put an empty dictionary on the bot itself in
`initialize`. Replace both references to `self.state.facts` with `self.facts`.

<!-- edit missing -->
```python title="src/memory_bot/bot.py" edit
     def initialize(self, ctx: sdk.Context, config: BotConfig) -> State:
+        self.facts = {}
         return State()
```

<!-- edit outside -->
```python title="src/memory_bot/bot.py" edit
     def reply(self, text: str) -> str:
         if text.startswith("My ") and " is " in text:
             key, value = text[3:].removesuffix(".").split(" is ", 1)
-            self.state.facts[key] = value
+            self.facts[key] = value
             return "OK."
         if text.startswith("What is my "):
             key = text[11:].removesuffix("?")
-            return self.state.facts.get(key, self.config.unknown)
+            return self.facts.get(key, self.config.unknown)
         return self.config.unknown
```

The restore check will fail.

```bash
--8<-- "docs/tutorial/sessions/7.sh:snapshot-refusal"
```

```text
--8<-- "docs/_snippets/out/7-snapshot-refusal.txt"
```

`snapshot_round_trip` failed. The SDK’s default `restore` accepts a saved
`State` when the settings match. It skips `initialize`. The facts were outside
`State`, so the restarted bot has no `facts` attribute.

Why no grade at all, instead of grade 1? The bot still promises that it can be restored,
because that is the default, and the check found the promise broken. If you
mean it to work without snapshots, say so with `restorable = False` next to
`deterministic = True`. The same bot then gets grade 1, and AWERE refuses to restore it or
derive from it.

Undo the three changed lines before continuing. If you added `restorable = False`,
remove it too. Rerun the test and the check. Step 2.3 packs this file.

```bash
--8<-- "docs/tutorial/sessions/7.sh:check-fixed"
```

```text
--8<-- "docs/_snippets/out/7-check-fixed.txt"
```

Look for `grade: 3 Deterministic` again.

## When do settings get checked?

The user component’s settings have rules in two places. The first is the settings class in
`src/memory_bot/schemas.py`:

```{.python title="src/memory_bot/schemas.py"}
@sdk.schema(version="1.0")
class Config(sdk.Struct):
    lines: Annotated[list[str], sdk.MinLength(1)]
    start: Annotated[int, sdk.Min(1)] = 1
```

`MinLength(1)` wants at least one line and `Min(1)` a start of 1 or more. Each rule looks
at one field. `awere-sdk pack` writes them into a schema file and `awere install` puts it into
`.awere/schemas/`, so `awere run --plan` can check them without running your code.

“The start must be one of the lines” needs two fields at once. That takes
a method on the user component.

```{.python title="src/memory_bot/user.py"}
    def check_config(self, config: Config) -> None:
        if config.start > len(config.lines):
            raise sdk.Invalid("/start", "choose a line in the script")
```

Only the component itself can run this, so it happens when the run starts.

Return to `bot-study/` to try the second rule.

```bash
cd ..
```

In `drafts/study-setup.json`, change the user’s starting line from 1 to 4.

<!-- edit start -->
```json title="drafts/study-setup.json" edit
-        "start": 1,
+        "start": 4,
         "lines": [
```

```bash
--8<-- "docs/tutorial/sessions/7.sh:cross-field-plan"
```

```text
--8<-- "docs/_snippets/out/7-cross-field-plan.txt"
```

The plan accepts 4 because it passes `Min(1)`. Start a run named `invalid-start`.

```bash
--8<-- "docs/tutorial/sessions/7.sh:cross-field-refusal"
```

```text
--8<-- "docs/_snippets/out/7-cross-field-refusal.txt"
```

`check_config` finds a three-line script, so the run stops with
`config_check_failed` at `/start`.

Put `start` back to 1 before you go on. A field rule is checked earlier, as in
step 1.2. `awere run --plan` refuses invalid fields with `config_invalid` and
starts no program.

## Go further

- [Write a test scenario](../guide/testing/index.md)
- [See how grades are awarded](../guide/components/grades.md)
- [Test routed code](../guide/testing/test-routed-code.md)
