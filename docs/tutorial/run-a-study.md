---
description: Run the meeting study and inspect the day the agents choose.
minutes: 5
prerequisite: start
download: none
---

# 1.1 Run a study

Three attendees try to agree on a meeting day. Start in the directory from
[Before you start](before-you-start.md). You will run their setup and read what they said.

```bash
cd ~/awere-tutorial
```

## Meet the attendees

Copy the shipped meeting example into a new directory, `my-study`.

```bash
--8<-- "docs/tutorial/sessions/1.sh:example"
```

```text
--8<-- "docs/_snippets/out/1-example.txt"
```

`my-study/` is the **[experiment](../guide/glossary.md#experiment)**, the directory
for the study’s setup, code and results. Use [`pack`](../guide/glossary.md#pack)
to prepare the meeting code for installation.

```bash
cd my-study
--8<-- "docs/tutorial/sessions/1.sh:pack"
```

```text
--8<-- "docs/_snippets/out/1-pack.txt"
```

A **[component](../guide/glossary.md#component)** is a packaged program. An
**[instance](../guide/glossary.md#instance)** is a copy of it with its own settings
and memory. Ana, Ben and Chloe are instances of `meeting.attendee`. A fourth
instance uses `meeting.room` to give them turns. The four `added` lines are the
rules for messages and settings you’ll see in step 1.2.

The directory now looks like this.

```text title="my-study/"
my-study/
├── .awere/
├── drafts/
│   ├── ben-forgets.json
│   ├── ben-free.json
│   └── meeting-setup.json
└── meeting/
    ├── pyproject.toml
    ├── src/
    ├── tests/
    └── build/
```

Open `drafts/meeting-setup.json`. This **[run spec](../guide/glossary.md#run-spec)**
says what to run, with which settings and who can talk to whom.

`instances` lists the four participants. Chloe is busy on Monday.

```json title="drafts/meeting-setup.json · instances"
    "chloe": {
      "component": "meeting.attendee",
      "config": {
        "name": "chloe",
        "busy": [
          "Monday"
        ],
        "memory": 10
      }
    }
```

`connections` says who can talk to whom. The room can send Chloe a turn.

```json title="drafts/meeting-setup.json · connections"
    {
      "from": "room.floor",
      "to": "chloe.listen"
    },
```

`options` sets a limit of 20 seconds and asks for a **[checkpoint](../guide/glossary.md#checkpoint)**
at `15/4`, or 3.75 seconds. A checkpoint saves a point you can continue from.
These are seconds on the study’s clock.

```json title="drafts/meeting-setup.json · options"
  "options": {
    "isolation": "debug",
    "end": {
      "logical_end": "20"
    },
    "checkpoints": [
      "15/4"
    ],
    "seed": 1
  }
```

## Listen in

List the saved run specs.

```bash
--8<-- "docs/tutorial/sessions/1.sh:specs"
```

```text
--8<-- "docs/_snippets/out/1-specs.txt"
```

The list shows one saved spec, `meeting-setup`. Start it by name.

```bash
--8<-- "docs/tutorial/sessions/1.sh:run"
```

```text
--8<-- "docs/_snippets/out/1-run.txt"
```

A **[run](../guide/glossary.md#run)** is one execution of a setup. This run takes
its name from the spec and ends at 7.5 seconds on the study’s clock.

If you run the command again, AWERE makes a second run with the same name.
Use that run’s [id](../guide/glossary.md#run-id) from `awere list runs` to select it in later commands,
or [use `awere remove run`](restore-and-derive.md#remove-an-extra-run) to remove the extra run.
You can repeat the read commands below.

Read what they said.

```bash
--8<-- "docs/tutorial/sessions/1.sh:evidence"
```

```text
--8<-- "docs/_snippets/out/1-evidence.txt"
```

These lines are **[evidence](../guide/glossary.md#evidence)**, notes a component
writes for you to read later. The room notes each speaker and sentence, then the
agreed day and number of messages.

Chloe rules out Monday and Ana rules out Tuesday. Ben remembers both. He is busy
on Wednesday and Thursday, so he proposes Friday. They settle on Friday in seven
messages.

## Check the run

Read the summary to find the [checkpoint](../guide/glossary.md#checkpoint).

```bash
--8<-- "docs/tutorial/sessions/1.sh:summary"
```

```text
--8<-- "docs/_snippets/out/1-summary.txt"
```

The [debug](../guide/glossary.md#debug-mode) lines show that AWERE ran the programs as ordinary processes.
`scheduled` means the setup asked for `cp-1-1` at 3.75 seconds. Step 1.3 returns
to that point.

## Go further

- [Read summaries and evidence](../guide/evidence/read-a-run.md)
- [How the clock advances](../guide/time/index.md)
