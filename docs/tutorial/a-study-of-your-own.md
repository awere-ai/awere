---
description: Build a group chat study and compare two conditions across ten seeds.
minutes: 25
prerequisite: "2.5"
download: none
---

# 3.1 A study of your own

Build a [study](../guide/glossary.md#study) from scratch and compare two
conditions over ten component seeds in Python.

Ana and Ben suggest places to eat in a group chat. Chloe accepts the first
suggestion she hears. **How much does a second’s hesitation cost Ben?**

Create `lunch-study/` beside `bot-study/`.

```bash
cd ~/awere-tutorial
--8<-- "docs/tutorial/sessions/11.sh:project"
```

```text
--8<-- "docs/_snippets/out/11-project.txt"
```

The experiment is ready. The last `cd` puts you in its `lunch/` project.

## Messages

Create `pyproject.toml`. The SDK uses the `module:Class` entries to find the
components. The last line lets pytest import from `src`.

<!-- edit project -->
```toml title="pyproject.toml"
[project]
name = "lunch"
version = "0.1.0"
requires-python = ">=3.12"
dependencies = ["awere", "awere-sdk"]

[tool.awere-sdk]
name = "lunch"
components = ["lunch:Suggest", "lunch:Choose", "lunch:Chat"]

[tool.pytest.ini_options]
pythonpath = ["src"]
```

Write two [schemas](../guide/glossary.md#schema). `Settings` describes a
participant. An `Idea` carries a name and place.

<!-- edit types -->
```python title="src/lunch/schemas.py"
import awere_sdk as sdk


@sdk.schema(version="1.0")
class Settings(sdk.Struct):
    name: str = ""
    place: str = ""
    seed: int = 1
    delay: int = 0


@sdk.schema(version="1.0")
class Idea(sdk.Struct):
    name: str
    place: str
```

## One agent and a test

If Ana and Ben both send at 1 second, the run seed decides who Chloe hears
first. We want their thinking time to decide that instead.

Create the `Suggest` agent. At 1 second it draws a thinking time of 1 to 2000
milliseconds. Each friend draws from a separate random stream. The same name and
seed give the same thinking time, and the two friends can tie. `Fraction` keeps
the time exact.

`initialize` sets a timer that AWERE saves at the checkpoint. Ben’s delay
changes in the branch, so `Suggest` supplies its own [`restore`](../guide/glossary.md#restore)
to accept it. It keeps no state to update.

<!-- edit agents -->
```python title="src/lunch/__init__.py"
import random
from fractions import Fraction

import awere_sdk as sdk

from lunch.schemas import Idea, Settings


class Suggest(sdk.Component[Settings, None]):
    deterministic = True
    wake = sdk.Timer()
    post = sdk.Out(Idea)

    def initialize(self, ctx, config):
        ctx.set_timer(self.wake, at=1)

    def restore(self, ctx, config, state, *, previous):
        return state

    @wake.handler
    def send(self, ctx, event):
        cfg = self.config
        rng = random.Random(f"{cfg.name}-{cfg.seed}")
        think = Fraction(rng.randint(1, 2000), 1000)
        idea = Idea(name=cfg.name, place=cfg.place)
        ctx.emit(self.post, idea, after=think + cfg.delay)
```

Create `tests/test_lunch.py`. Check that the same seed gives the same time and
that hesitation adds one second.

<!-- edit test_agent -->
```python title="tests/test_lunch.py"
from awere_sdk.testing import Driver

from lunch import Suggest
from lunch.schemas import Idea, Settings


def arrival(delay):
    ben = Settings(name="Ben", place="Cafe", seed=1, delay=delay)
    with Driver(Suggest, config=ben) as bot:
        bot.run_until(5)
        (sent,) = bot.outputs(Suggest.post)
        assert sent.value == Idea(name="Ben", place="Cafe")
        return sent.time


def test_suggestion():
    usual = arrival(0)
    assert arrival(0) == usual
    assert arrival(1) == usual + 1
```

```bash
--8<-- "docs/tutorial/sessions/11.sh:agent"
```

```text
--8<-- "docs/_snippets/out/11-agent.txt"
```

The passing test confirms that hesitation adds exactly one second.

## Chloe and the chat

Append two classes to `src/lunch/__init__.py`. `Choose` is Chloe. She passes
on the first idea at once, without an `after` delay. A flag records whether
she has picked. `Chat` records her pick as [evidence](../guide/glossary.md#evidence).
It sets no timer and keeps no state. Both classes use the default `restore`
because their settings stay the same.

<!-- edit chat -->
```python title="src/lunch/__init__.py" edit
+
+
+class Choose(sdk.Component[Settings, bool]):
+    deterministic = True
+    inbox = sdk.In(Idea)
+    pick = sdk.Out(Idea)
+
+    def initialize(self, ctx, config):
+        return False
+
+    @inbox.handler
+    def hear(self, ctx, event):
+        if not self.state:
+            ctx.emit(self.pick, event.value)
+            self.state = True
+
+
+class Chat(sdk.Component[Settings, None]):
+    deterministic = True
+    choice = sdk.In(Idea)
+
+    def initialize(self, ctx, config):
+        pass
+
+    @choice.handler
+    def record(self, ctx, event):
+        idea = event.value
+        ctx.evidence({"name": idea.name, "place": idea.place})
```

Import `Choose` in `tests/test_lunch.py`.

<!-- edit choice_import -->
```python title="tests/test_lunch.py" edit
-from lunch import Suggest
+from lunch import Choose, Suggest
 from lunch.schemas import Idea, Settings
```

Append this test. Give Chloe the deli idea first. Unpacking one [output](../guide/glossary.md#output) checks
that she answered only once.

<!-- edit choice_test -->
```python title="tests/test_lunch.py" edit
+
+
+def test_first_idea():
+    deli = Idea(name="Ana", place="Deli")
+    cafe = Idea(name="Ben", place="Cafe")
+    with Driver(Choose, config=Settings()) as chloe:
+        chloe.inject(Choose.inbox, deli, at=1)
+        chloe.inject(Choose.inbox, cafe, at=2)
+        chloe.run_until(3)
+        (answer,) = chloe.outputs(Choose.pick)
+        assert answer.value == deli
```

```bash
--8<-- "docs/tutorial/sessions/11.sh:choice"
```

```text
--8<-- "docs/_snippets/out/11-choice.txt"
```

Both tests pass. Chloe sent exactly one pick. Pack in `lunch/`, then return
to `lunch-study/` to install the release.

```bash
--8<-- "docs/tutorial/sessions/11.sh:setup"
```

```text
--8<-- "docs/_snippets/out/11-setup.txt"
```

`Suggest`, `Choose` and `Chat` are installed at version `0.1.0`.

## Connect and run

In `lunch-study/`, create `drafts/lunch-setup.json`. A [run spec](../guide/glossary.md#run-spec)
starts with the required format and version. Under `components`, write each
installed component name and its exact version. Under `instances`, use those
names to select what each instance runs. Two copies
of `Suggest` have different settings in `config`.

Under `connections`, write each end as `instance.port`. Connect an output to an input
of the same type.
Both suggestions go to Chloe. Her pick goes to the chat.
Use ordinary processes (`debug`), fix the [run seed](../guide/glossary.md#seed)
(`options.seed`), save at half a second before anyone
speaks, and set a limit of 5 seconds with `logical_end`. The run ends
earlier when no messages or timers remain.

<!-- edit race -->
```json title="drafts/lunch-setup.json"
{
  "format": "awere.run-spec",
  "version": 1,
  "components": {
    "lunch.suggest": "0.1.0",
    "lunch.choose": "0.1.0",
    "lunch.chat": "0.1.0"
  },
  "instances": {
    "ana": {
      "component": "lunch.suggest",
      "config": {"name": "Ana", "place": "Deli"}
    },
    "ben": {
      "component": "lunch.suggest",
      "config": {"name": "Ben", "place": "Cafe"}
    },
    "chloe": {
      "component": "lunch.choose"
    },
    "chat": {
      "component": "lunch.chat"
    }
  },
  "connections": [
    {"from": "ana.post", "to": "chloe.inbox"},
    {"from": "ben.post", "to": "chloe.inbox"},
    {"from": "chloe.pick", "to": "chat.choice"}
  ],
  "options": {
    "isolation": "debug", "seed": 1,
    "checkpoints": ["1/2"], "end": {"logical_end": "5"}
  }
}
```

Run once and read the result.

```bash
--8<-- "docs/tutorial/sessions/11.sh:first"
```

<!-- result 11-first -->
One record gives the name and place Chloe chose.

Ana thought for 0.283 seconds. Chloe heard her at 1.283 seconds and chose
the deli. Ben’s idea arrived at 1.793 seconds. Chloe ignored it, and the run
ended with nothing left to do.

## Compare ten pairs

Create `compare.py` beside `drafts/`. `Experiment` opens `lunch-study/`. Load the
spec as a dictionary and vary the friends’ `seed` settings from 1 to 10.
Keep the run seed at 1. Within each pair, the friends use the same draws.

[Derive](../guide/glossary.md#derive) from each run’s checkpoint. The
[change set](../guide/glossary.md#change-set) uses `set`, as in step 1.3, to
change only `delay`. The checkpoint here is before anyone speaks, so starting
fresh would give the same answer. Derive lets you skip a long shared beginning.

<!-- edit compare -->
```python title="compare.py"
import json
from pathlib import Path

from awere_sdk import runs


def winner(study, run):
    if run.state != "succeeded":
        raise RuntimeError(f"{run.run_id} {run.state}")
    (row,) = study.read_evidence(run)
    return row.record["name"]


if __name__ == "__main__":
    study = runs.Experiment(Path.cwd())
    spec = json.loads(Path("drafts/lunch-setup.json").read_text())
    people = spec["instances"]
    print("Seed  Usual  Ben waits")
    for seed in range(1, 11):
        for friend in ("ana", "ben"):
            people[friend]["config"]["seed"] = seed
        run = study.run(spec, name=f"usual-{seed}")
        usual = winner(study, run)
        wait = {
            "kind": "set_config",
            "instance": "ben",
            "set": {"delay": 1},
        }
        name = f"late-{seed}"
        late = study.derive(run, "cp-1-1", changes=[wait], name=name)
        print(f"{seed:4}  {usual:5}  {winner(study, late)}")
```

Run the comparison. Read across each row to see whether the delay changes
Chloe’s choice.

```bash
--8<-- "docs/tutorial/sessions/11.sh:results"
```

<!-- result 11-results -->
Ten rows show whose suggestion Chloe accepts with and without the delay.

Ben wins **2 of 10** at his usual pace and **none** when he waits.
Both friends draw from the same range, so over many seeds each would win
about half at the usual pace. Ten pairs is a small sample. Raise the
`range` for a firmer answer.

Rerunning creates fresh IDs under the same names. The script uses the
returned results, so it still works. For an ambiguous name use the
full ID from `awere list runs`.

Try adding a friend. Give them another instance of `lunch.suggest`,
connect its `post` to `chloe.inbox` and set their seed in the loop.

## Go further

- [Compare repeated trials with model agents](../guide/runs/model-study.md)
- [Write a run spec](../guide/projects/run-specs.md)
- [Python API for running studies](../guide/runs/python.md)
