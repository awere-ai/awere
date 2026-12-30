---
description: Record a language model’s answers and reuse them in another run.
minutes: 8
prerequisite: "2.3"
download: none
---

# 2.4 Use a language model

A model can answer differently each time. A **[recording](../guide/glossary.md#recording)**
keeps requests and replies so you can reuse the same answers.

Start in `bot-study/` with the release and image from step 2.3 installed.

```bash
cd ~/awere-tutorial/bot-study
```

<div class="awere-figure" role="img" aria-labelledby="model-agent-desc">
--8<-- "docs/assets/diagrams/model-agent.svg"
</div>

## Run with recorded replies

Add the model bot.

```bash
--8<-- "docs/tutorial/sessions/9.sh:example"
```

```text
--8<-- "docs/_snippets/out/9-example.txt"
```

Import the run export with three replies from `openai/gpt-4.1-mini`.

```bash
--8<-- "docs/tutorial/sessions/9.sh:import"
```

```text
--8<-- "docs/_snippets/out/9-import.txt"
```

List the runs to see it.

```bash
--8<-- "docs/tutorial/sessions/9.sh:runs"
```

<!-- result 9-runs -->
The list shows your runs and the imported one.

`model-live` is marked `(imported)`. You can read it and start new runs from it,
but AWERE never continues it.

The install adds `model-bot.bot`. In `drafts/model-recorded.json` it takes
the place of your bot. A **[route](../guide/glossary.md#route)**
names a service a component can contact and says how AWERE answers it.
This one answers `openrouter.ai` from the `model-live` run you just listed.
A spec names a run by its id, shown by `awere list runs` and ending with the
run's name if it has one.

```json title="drafts/model-recorded.json · network.routes"
--8<-- "packages/awere-sdk/src/awere_sdk/_authoring/examples/model-bot/drafts/model-recorded.json:67:84"
```

With the image installed, the run needs no key or internet connection.
The draft selects the recording, so the run command needs no option.

```bash
--8<-- "docs/tutorial/sessions/9.sh:recorded"
```

<!-- result 9-recorded -->
The run succeeds with three evidence records and three recorded replies.

`3 of 3 recorded replies from run …-model-live` means all three answers came from the recording,
without sending a request to the provider. The route’s [`duration_source`](../guide/glossary.md#duration-source)
adds a tenth of a second to the logical clock for each call.

Export and verify the run.

```bash
--8<-- "docs/tutorial/sessions/9.sh:verify"
```

<!-- result 9-verify -->
The verifier supports replay, re-execution and continuation.

The recorded replies supply the same model input for
[re-execution](../guide/glossary.md#re-execution) and
[continuation](../guide/glossary.md#continuation).

## How the bot calls the model

A component asks AWERE for anything it needs from the network. In the SDK the
call for that is `ctx.fetch`. It takes a method, a URL, headers and a body, like
any HTTP client, and returns the reply. AWERE checks the request against the
run’s routes. Then it either sends the request or answers it from a recording,
and it records the request and the reply. The component cannot tell which
happened. That is why a run with a model can be repeated with the same replies.

`model-bot` calls it in its `respond` handler. The bot keeps the conversation in
its state, as your bot kept facts. It adds the new message and sends the whole
conversation to the model. The full `bot.py` also handles errors.

```{.python title="model-bot/src/model_bot/bot.py · respond"}
--8<-- "packages/awere-sdk/src/awere_sdk/_authoring/examples/model-bot/src/model_bot/bot.py:45:79"
```

## Change one prompt

A recording answers only requests it has seen. Copy the draft and change one
prompt to see what happens when the request differs.

```bash
--8<-- "docs/tutorial/sessions/9.sh:copy"
```

<!-- edit miss -->
```json title="drafts/model-miss.json" edit
         "lines": [
-          "My name is Ana.",
+          "My name is Jo.",
           "My city is Lima.",
```

```bash
--8<-- "docs/tutorial/sessions/9.sh:miss-run"
```

```text
--8<-- "docs/_snippets/out/9-miss-run.txt"
```

`0 of 3 recorded replies` means the first request already differed.
`/messages/1/content` points to the user line where Ana became Jo. AWERE
stops with `recording_miss`. Use the real model for new prompts.

## Optional · Use a real model

`drafts/model-live.json` sends three paid requests to OpenRouter.
Use a separate key with a spending cap set at the provider.

- `"target": "real"` sends each request to OpenRouter. With `"side_effects": false`, AWERE can repeat a request after an interrupted call without asking you to acknowledge it. A repeated live request can cost money again.
- The route allows up to three POST requests to the chat endpoint, with a 30-second timeout per request.
- The bot sends a placeholder. AWERE inserts the [credential](../guide/glossary.md#credential) when the request leaves and keeps the key out of the run record.

Use the [paid run checklist](../guide/sandbox/routes-and-credentials.md#before-a-paid-run)
before starting. Preview the destinations first. Planning sends no requests.

```bash
--8<-- "docs/tutorial/sessions/9.sh:plan"
```

```text
--8<-- "docs/_snippets/out/9-plan.txt"
```

`key provider → openrouter.ai` shows where the key will go. In bash or zsh,
run `read -rs OPENROUTER_API_KEY && export OPENROUTER_API_KEY`. Paste the key and
press Enter. The shell reads it without echoing it.

`--credential provider=OPENROUTER_API_KEY` names the variable. Use
`--name my-live` so `model-live` still names a single run on the command line.

```bash
--8<-- "docs/tutorial/sessions/live.sh:run"
```

```text
--8<-- "docs/_snippets/out/live-run.txt"
```

The example live run finished with three replies. To reuse your own replies,
copy the id of `my-live` from `awere list runs` and put it in place of the shipped
id in `drafts/model-recorded.json`. Export the live run to
use the replies in another experiment.

```bash
--8<-- "docs/tutorial/sessions/export-live.sh:export"
```

```text
--8<-- "docs/_snippets/out/export-live-export.txt"
```

`my-live.awere-run` contains the live recording ready to import elsewhere.

## Go further

- [Routes and credentials](../guide/sandbox/routes-and-credentials.md)
- [Record and reuse replies](../guide/sandbox/recorded-replies.md)
- [A study with language-model agents](../guide/runs/model-study.md)
