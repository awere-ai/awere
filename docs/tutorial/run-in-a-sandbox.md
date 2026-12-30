---
description: Package the bot and run it inside a Linux sandbox.
minutes: 10
prerequisite: "2.2"
download: Python image · 45.4 MB download, 129 MB unpacked
---

# 2.3 Run in a sandbox

At **[L2](../guide/glossary.md#l2)**, AWERE handles [network requests](../guide/glossary.md#network-request) and
runs each component in a [sandbox](../guide/glossary.md#sandbox) with its
working files and any data you grant it.

Start in `bot-study/` with `bot.py` and `drafts/study-setup.json` as they
were at the end of step 2.1. You need Linux on x86-64, or WSL2 on x86-64.
For step 2.4, AWERE’s network process needs Landlock ABI 4 or newer, even with
recorded replies. If planning reports `mediator_unconfined`, use Linux 6.7
or newer with Landlock enabled.

If you cannot run a sandbox here, read this step and step 2.4 without
typing. Step 2.5 works with the release from step 2.1 in `debug`. Part 3
also uses `debug`.

```bash
cd ~/awere-tutorial/bot-study
```

<div class="awere-figure" role="img" aria-labelledby="containment-desc">
--8<-- "docs/assets/diagrams/containment.svg"
</div>

## Check your machine

Install bubblewrap, the Linux program AWERE uses to create a sandbox,
if you need it. On Debian or Ubuntu use `sudo apt install bubblewrap`.
On Fedora use `sudo dnf install bubblewrap`.

Check that your machine allows it.

```bash
--8<-- "docs/tutorial/sessions/8.sh:containment"
```

```text
--8<-- "docs/_snippets/out/8-containment.txt"
```

The check tries the protections on your machine and counts how many tests
pass. If Linux blocks bubblewrap, see [the containment guide](../guide/sandbox/containment.md)
for another way to create a sandbox.

An **[image](../guide/glossary.md#image)** supplies files the component needs
inside the sandbox, including Python. Install this image from Docker Hub.
The model bot in step 2.4 uses it too.

```bash
--8<-- "docs/tutorial/sessions/8.sh:pull"
```

```text
--8<-- "docs/_snippets/out/8-pull.txt"
```

The first line identifies the Linux x86-64 image and its size.
`<image-store>` is the directory where AWERE keeps images for all experiments.

## Install a second version

Open `memory-bot/pyproject.toml`. An installed version identifies one package,
so give the components with the image a new version, `0.2.0`.

<!-- edit version -->
```toml title="pyproject.toml" edit
 [project]
 name = "memory-bot"
-version = "0.1.0"
+version = "0.2.0"
```

The component author names the image in `pyproject.toml`. In the final
`[tool.awere-sdk]` section, add these settings below `components = [...]`.
`image` identifies the exact files by digest. `image-reference` tells AWERE
where to fetch them. The backslash joins the two lines of each value.

<!-- edit image -->
```toml title="pyproject.toml" edit
+image = """sha256:\
+6e13e65c55e33adf203d77ee371cf8bf5d81bd4902ef07565721f46bf44917af"""
+image-reference = """docker.io/library/python@sha256:\
+6e13e65c55e33adf203d77ee371cf8bf5d81bd4902ef07565721f46bf44917af"""
```

Pack and install the new version.

```bash
--8<-- "docs/tutorial/sessions/8.sh:pack"
```

```text
--8<-- "docs/_snippets/out/8-pack.txt"
```

The messages and settings have not changed, so the store already has their schemas.

Now list what is installed.

```bash
--8<-- "docs/tutorial/sessions/8.sh:versions"
```

```text
--8<-- "docs/_snippets/out/8-versions.txt"
```

Both versions are there, side by side. Runs that used `0.1.0` can still be repeated.

## Choose the new version

Your setup still names `0.1.0`. AWERE does not pick the newest version by itself, because
then the same setup would give another result after every install. In
`drafts/study-setup.json`, replace both component versions with `0.2.0`.

<!-- edit release -->
```json title="drafts/study-setup.json" edit
   "components": {
-    "memory-bot.user": "0.1.0",
-    "memory-bot.bot": "0.1.0"
+    "memory-bot.user": "0.2.0",
+    "memory-bot.bot": "0.2.0"
   },
```

The run spec chooses the isolation level. These versions declare an image,
so set `options.isolation` to `L2`.

<!-- edit sandbox -->
```json title="drafts/study-setup.json" edit
   "options": {
-    "isolation": "debug",
+    "isolation": "L2",
```

Run the new setup, then export and check the run.
The first sandbox run after a boot checks the sandbox, which takes about a minute.

```bash
--8<-- "docs/tutorial/sessions/8.sh:run"
```

```text
--8<-- "docs/_snippets/out/8-run.txt"
```

The run used L2 and wrote three evidence records. `--save sandbox-setup`
named the saved setup and the run. Check the exported record.

```bash
--8<-- "docs/tutorial/sessions/8.sh:verify"
```

```text
--8<-- "docs/_snippets/out/8-verify.txt"
```

The [verifier](../guide/glossary.md#verifier) now reports support for all three
[layers](../guide/glossary.md#layer). The sandbox restricts access to outside
inputs that could differ between machines.

## Go further

- [Check sandbox support](../guide/sandbox/containment.md)
- [Build a Python image](../guide/sandbox/image-build.md)
