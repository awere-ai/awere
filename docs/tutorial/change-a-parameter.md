---
description: Change one calendar and compare the two meeting outcomes.
minutes: 5
prerequisite: "1.1"
download: none
---

# 1.2 Change a parameter

Compare two calendars by giving Chloe Monday off. Edit the **[draft](../guide/glossary.md#draft)**, the file you can change before saving it by name. Start in `my-study`.

```bash
cd ~/awere-tutorial/my-study
```

## Try another calendar

In `drafts/meeting-setup.json`, clear Chloe’s busy list. Remove lines marked −
and add lines marked +. Copy gives you the edited lines.

<!-- edit busy -->
```json title="drafts/meeting-setup.json" edit
         "name": "chloe",
-        "busy": [
-          "Monday"
-        ],
+        "busy": [],
         "memory": 10
```

Run the file you just edited by giving its path. The **[saved copy](../guide/glossary.md#saved-copy)** named
`meeting-setup` still has Chloe’s old calendar. Use `--name` to give the new run
a fresh name. Without it, you would have two runs called `meeting-setup`.

```bash
--8<-- "docs/tutorial/sessions/2.sh:run"
```

```text
--8<-- "docs/_snippets/out/2-run.txt"
```

`chloe-free` succeeded and ended at 3.5 seconds. Read what the room wrote down.

```bash
--8<-- "docs/tutorial/sessions/2.sh:evidence"
```

```text
--8<-- "docs/_snippets/out/2-evidence.txt"
```

All three accept Monday in three messages.

Save this version as `chloe-free` before editing the [draft](../guide/glossary.md#draft)
again. AWERE keeps saved setups in its **[store](../guide/glossary.md#store)**,
`my-study/.awere/`.

```bash
--8<-- "docs/tutorial/sessions/2.sh:name"
```

```text
--8<-- "docs/_snippets/out/2-name.txt"
```

The list now shows both saved setups.

## Check a setup before you run it

A **[plan](../guide/glossary.md#plan)** checks the setup and shows what would run.
To see `--plan` catch a mistake, change Chloe’s memory from `10` to `0`.

<!-- edit memory -->
```json title="drafts/meeting-setup.json" edit
         "name": "chloe",
         "busy": [],
-        "memory": 10
+        "memory": 0
```

```bash
--8<-- "docs/tutorial/sessions/2.sh:refusal"
```

```text
--8<-- "docs/_snippets/out/2-refusal.txt"
```

The **[refusal](../guide/glossary.md#refusal)** gives the reason the run could
not start. Chloe’s `/memory` is below 1. A **[schema](../guide/glossary.md#schema)**
is a named, versioned set of rules for settings or messages. `meeting.schedule 1.0`
is one of the four schemas installed in step 1.1.

Change `0` back to `10` and plan again.

```bash
--8<-- "docs/tutorial/sessions/2.sh:plan"
```

```text
--8<-- "docs/_snippets/out/2-plan.txt"
```

The plan now accepts the four instances and six connections.

- The **[lock](../guide/glossary.md#lock)** is the exact setup, with every version filled in. The output shows its [digest](../guide/glossary.md#digest).
- The **[seed](../guide/glossary.md#seed)** decides the order of [messages](../guide/glossary.md#message) that arrive at the same moment.
  Both runs used 1, so the only difference between them is Chloe's calendar.
- `not checked` lists checks that need a real start.

`awere run` checks the plan again before it starts.

## Go further

- [Save and recover settings](../guide/projects/run-specs.md)
- [What planning fixes](../guide/projects/lock.md)
