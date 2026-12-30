---
description: Export both meeting runs and check the comparison with awere-verify.
minutes: 5
prerequisite: "1.3"
download: none
---

# 1.4 Export, share and verify

Share the two meeting runs so someone else can check them with `awere-verify`.
Start in `my-study` with `meeting-setup` and `ben-forgets`.

```bash
cd ~/awere-tutorial/my-study
```

## Share the comparison

An **[export](../guide/glossary.md#export)** copies run records or other contents
of the store into one file you can send.

Export both runs. `-o` names the file, and it goes into the current directory.

```bash
--8<-- "docs/tutorial/sessions/4.sh:export-runs"
```

```text
--8<-- "docs/_snippets/out/4-export-runs.txt"
```

The note tells you to keep both files for the branch check. `ben-forgets`
starts at the [checkpoint](../guide/glossary.md#checkpoint), so its file
contains only the branch and its starting memory.

| | `meeting-setup` | `ben-forgets` |
|---|---|---|
| Messages and evidence | Both attempts | From message 4 on, plus what everyone remembered of the first three |
| The moment of the checkpoint | Everyone’s saved memory | The same memory as its starting point |
| Setup | Full run spec settings and [schemas](../guide/glossary.md#schema) | The same, with Ben's new memory |
| Where it came from | Fresh start | The source run ID and the digests of its lock and checkpoint |
| The components' code | No, only its digest | No, only its digest |

Now play the recipient. `awere-verify`, the [verifier](../guide/glossary.md#verifier), checks the files without AWERE or access to your experiment. `--source` supplies the source run.

```bash
--8<-- "docs/tutorial/sessions/4.sh:verify-run"
```

```text
--8<-- "docs/_snippets/out/4-verify-run.txt"
```

`valid` means the file is intact and its records agree. The check is about
the file’s contents. Someone could still write a consistent record by hand.

`Branch from the source run: checked` means the supplied export contains the
source run and checkpoint named by the branch. Without `--source`, that check
reads `not checked; pass its export with --source`.

The last three lines say what else the record supports.

| Line | The recipient wants to | Here |
|---|---|---|
| **[Replay](../guide/glossary.md#replay)** | see exactly what happened, message by message, without running anything | Supported |
| **[Re-execution](../guide/glossary.md#re-execution)** | run from the start and get the same messages at the same times on the study’s clock | Unsupported |
| **[Continuation](../guide/glossary.md#continuation)** | continue from a checkpoint with the same sequence of events as an uninterrupted run | Unsupported |

AWERE calls these three the reproducibility **[layers](../guide/glossary.md#layer)**.

The restore worked in step 1.3. Ben’s program still had access to files that
someone else might lack. Part 2 uses a **[sandbox](../guide/glossary.md#sandbox)**
to limit what programs can access.

## Share a working copy

A [run export](../guide/glossary.md#run-export) is enough to read and check a result.
To continue the work, the recipient also needs the code. The
[experiment export](../guide/glossary.md#experiment-export) for this example holds all four runs,
the saved specs and change sets, the [schemas](../guide/glossary.md#schema)
and the installed components. Your editable `drafts/` and `src/` stay behind.

```bash
--8<-- "docs/tutorial/sessions/4.sh:export-experiment"
```

```text
--8<-- "docs/_snippets/out/4-export-experiment.txt"
```

The export lists the saved setups. `portable` means the component is in the
file. `0 sources` means it carries no imported run exports. Verify the file.

```bash
--8<-- "docs/tutorial/sessions/4.sh:verify-experiment"
```

```text
--8<-- "docs/_snippets/out/4-verify-experiment.txt"
```

All four runs pass. `carried` lists the dependencies present in the file.
`data protection: disabled` means this export has no
[data protection](../guide/reproducibility/data-protection.md) requirement.

This export includes the messages and evidence for the four runs in readable form.
Look through it before you send it.

## Continue from the file

Play the recipient again. Unpack the file into a new experiment, `copy`, next to this one.

```bash
--8<-- "docs/tutorial/sessions/4.sh:unpack"
```

```text
--8<-- "docs/_snippets/out/4-unpack.txt"
```

The specs, the change sets and the runs are all there, so the recipient can branch from
`meeting-setup` just as you did in step 1.3.

```bash
--8<-- "docs/tutorial/sessions/4.sh:branch"
```

```text
--8<-- "docs/_snippets/out/4-branch.txt"
```

`ben-copy` succeeds in the new experiment. It needs a fresh name because
`ben-forgets` came with the export. Use `--allow-no-sandbox` only if you trust
the imported code. Verification and unpacking leave the code idle.

For an export of your own or one you trust, `awere init --from FILE --trusted`
treats the loaded experiment as yours.

## Go further

- [What the verifier checks](../guide/reproducibility/verify.md)
- [Move projects between machines](../guide/reproducibility/export-and-import.md)
- [When the layers hold](../guide/reproducibility/index.md)
