---
description: Set up language-model agents and compare their behaviour across study conditions using recorded replies.
---

# A study with language-model agents

Compare meeting outcomes with one, two or three language-model agents.
Keep the calendars fixed and check each result against a recorded rerun.

## Keep the room

[Model-bot](https://github.com/awere-ai/awere/tree/main/packages/awere-sdk/src/awere_sdk/_authoring/examples/model-bot) exchanges text messages with
the tutorial user. The meeting room sends its own `Turn` and expects a
`Remark`, so this project defines a `Guest` that speaks the room’s protocol.

Use a fresh meeting, an [L2 sandbox](../sandbox/containment.md) and the
[Python image](../sandbox/images.md) named in the pack command. Start in an empty directory.

```bash
awere-sdk example model-bot model-bot-reference --source-only
awere-sdk example meeting model-meeting
cd model-meeting
```

For more components, see [awere-ai/components](https://github.com/awere-ai/components).

## Call a model in your own agent

In `model-meeting/meeting/`, create `src/meeting/guest.py`. The agent listens on every turn but
asks the model only when it has the floor. The system prompt gives
the model its own free days. The user message contains recent sentences.

```{.python title="src/meeting/guest.py"}
--8<-- "docs/_snippets/guides/custom_agent.py:request"
```

`ctx.fetch` sends a chat request through AWERE. The authorization header
holds a placeholder. AWERE inserts the real key outside the sandbox.

Declare the bound provider need and the bearer credential it expects.

```{.python title="src/meeting/guest.py"}
--8<-- "docs/_snippets/guides/custom_agent.py:provider"
```

Append the component class.

```{.python title="src/meeting/guest.py"}
--8<-- "docs/_snippets/guides/custom_agent.py:guest"
```

The handler checks HTTP status, parses the answer and accepts only a free
weekday. If the answer is unreadable or says “Friday.” with a period,
the handler raises `AuthorError`. The comparison uses the `strict` preset,
so a handler failure ends that trial.
A valid day becomes a typed proposal or acceptance. The model can still
suggest a day someone else rejected.

For provider errors, see [retries and backoff in a handler](../time/time.md#blocking-on-the-real-world).
To model latency from token counts, see the [token latency example](../../reference/network-limits.md#exchange-durations).
To analyse token use, read the usage counts from the provider's reply and
[record them with `ctx.evidence`](../evidence/evidence-and-views.md).

[Pack](../projects/pack-and-release.md) the two kinds of attendee with
the room. Use the same image for all three classes.

```bash
awere-sdk pack meeting --component meeting.room:Room --component meeting.attendee:Attendee \
  --component meeting.guest:Guest --release-version 0.2.0 \
  --image sha256:6e13e65c55e33adf203d77ee371cf8bf5d81bd4902ef07565721f46bf44917af \
  --image-reference docker.io/library/python@sha256:6e13e65c55e33adf203d77ee371cf8bf5d81bd4902ef07565721f46bf44917af
awere install meeting/build/
```

## Compare three conditions

Create `model_study.py` in `model-meeting/` beside `drafts/`. Start from the complete meeting draft.
Copy only the route, key identity and permissions from the live model-bot
draft. The first condition changes Ana’s component to `guest`.
Each additional model gets the same route but its own settings and state.

```{.python title="model_study.py"}
--8<-- "docs/_snippets/guides/model_study.py:setup"
```

Append the comparison. The script runs only when you give it `--run`.
It uses the CLI for the rerun so it can select recorded replies explicitly.

```{.python title="model_study.py"}
--8<-- "docs/_snippets/guides/model_study.py:compare"
```

Check the plans first. This makes no model calls.

```bash
python model_study.py
```

Check for `key provider → openrouter.ai`. Use a separate key with a
spending limit. Set `OPENROUTER_API_KEY` privately. The script explicitly
passes it to the live runs.

Each model turn costs one request at your provider’s input and output
token rates. The room stops after 18 messages, so the three conditions
cost at most 6, 12 and 18 requests per trial. The full comparison can
cost 108 requests. To try just one conversation with Ana as the only
model, change both loops in `compare` to `(1,)`. Use fresh names
for later runs.

```bash
python model_study.py --run
```

Each row gives the model count, trial number, agreed day (or `None`),
message count and whether the rerun’s evidence matched. A failed trial or
recorded rerun prints its name and state. The comparison continues with the
next trial.

The room gives one person the floor at a time. There’s no tie for the
run seed to break. The script repeats each setup three times with
the same seed. The provider can still give different replies.

Each run records its own exchanges. The rerun takes replies from that
run in order. A miss ends the run as failed. It makes no provider calls.
Use `awere read evidence run-1-1` to inspect the first conversation.

## Check the pair

```bash
awere export run run-1-1 -o live-result.awere-run
awere export run run-1-1-recorded -o recorded-result.awere-run
awere-verify live-result.awere-run
awere-verify recorded-result.awere-run
```

Expect replay only for the live run because a provider supplied new
answers. For the recorded rerun expect replay, re-execution and
continuation if the [other conditions](../reproducibility/hypotheses.md) hold.
Check for private text before [sharing](../reproducibility/data-protection.md).
