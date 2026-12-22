---
description: Watch recorded agent studies branch at a checkpoint and try the example projects yourself.
hide:
  - toc
---

# Examples

Press **Play** to watch the original run, then a branch with one change from
the saved checkpoint. Drag along either line to revisit a step.

<section class="awere-explorer" data-awere-explorer aria-labelledby="example-explorer" markdown="1">

## Example explorer { #example-explorer }

<div id="example-catalogue"></div>

</section>

## Try a study

Use `awere-sdk example NAME DIR` to put the project in `DIR/NAME/`. With
`DIR` omitted, it goes in the current experiment. Use `cd ..` between
standalone examples. Most run with access to your files and network.

### Warehouse

Three robots move six packages. Use their movement rules as a model for
studies where one agent can block another.

```bash
awere-sdk example warehouse my-warehouse
cd my-warehouse
awere-sdk pack warehouse
awere install warehouse/build/
awere run warehouse-setup
```

### Meeting

Three attendees try to agree on a day. The tutorial uses this study to
[compare two conversations](tutorial/restore-and-derive.md).

```bash
awere-sdk example meeting my-meeting
cd my-meeting
awere-sdk pack meeting
awere install meeting/build/
awere run meeting-setup
```

### Chess

White gives up the queen and wins on the seventh turn. Change how White picks
a move and see why it misses mate.

```bash
pip install python-chess
awere-sdk example chess my-chess
cd my-chess
awere-sdk pack chess
awere install chess/build/
awere run chess-setup
```

### memory-bot

A user tells a bot two facts and asks a question. The basic setup reads prompts
from the user’s settings. The data setup uses the same components with an
installed prompt file.

```bash
awere-sdk example memory-bot my-memory-bot
cd my-memory-bot
awere-sdk pack memory-bot
awere install memory-bot/build/
awere run memory-bot-setup
awere install --data memory-bot/inputs/paris --name paris-script
awere run drafts/memory-bot-data.json
```

### model-bot

The `model-bot` project provides a text bot that calls an OpenAI-compatible
chat-completions endpoint. It uses the user from `memory-bot`. The two model
drafts use the same `memory-bot.user@0.2.0` sandbox release as Tutorial 2.3.

If you finished step 2.4, you already have this run. To try it from the
examples, run this block in `my-memory-bot/` after setting up [L2](guide/sandbox/containment.md).
If you finished [step 2.3](tutorial/run-in-a-sandbox.md), you can instead enter
`~/awere-tutorial/bot-study` and skip this first block.

```bash
image=docker.io/library/python@sha256:6e13e65c55e33adf203d77ee371cf8bf5d81bd4902ef07565721f46bf44917af
awere install "$image"
awere-sdk pack memory-bot --release-version 0.2.0 \
  --image "${image##*@}" --image-reference "$image"
awere install memory-bot/build/
```

Add the model bot and import the recording in the same experiment.

```bash
awere-sdk example model-bot
awere-sdk pack model-bot
awere install model-bot/build/
awere import model-bot/model-live.awere-run
awere run drafts/model-recorded.json
awere read evidence model-recorded
```

The recorded draft needs no key or internet connection after setup.
[Tutorial 2.4](tutorial/use-a-language-model.md) explains both drafts.

## Four smaller examples

Use the first column as `NAME`. For example, run `turn-based` in a new
experiment with these commands.

```bash
awere-sdk example turn-based my-turn-based
cd my-turn-based
awere-sdk pack turn-based
awere install turn-based/build/
awere run turn-based-setup
```

For the others, replace `turn-based` with the name in the first column.
Use the saved run spec in the last column for `awere run`.

| Example | What to copy | Setup |
|---|---|---|
| `turn-based` | Ask a question and wait for one answer before continuing. | `turn-based-setup` |
| `simultaneous` | Wait for both agents, even if one takes longer. | `simultaneous-setup` |
| `timer-driven` | Wake a program at a set time without sending it a message. | `timer-driven-setup` |
| `mixed-timing` | Connect programs that work at different speeds. | `mixed-timing-setup` |

Use `awere run turn-based-tasks` in `my-turn-based/` to try the coroutine agent.
