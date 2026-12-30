---
description: Write a Python agent that remembers facts and answers questions about them.
minutes: 10
prerequisite: "1.5"
download: none
---

# 2.1 Write an agent

To use an agent of your own in a [study](../guide/glossary.md#study), you write it as a component, test it alone
and pack it so AWERE can run it. In this step you write a bot that remembers facts.

Two components exchange messages. The user component gives your bot two facts
and asks it to recall the first one.

Step 1.5 left you in `my-study`. Return to its parent, `~/awere-tutorial`.
The **[dialogue template](../guide/glossary.md#template)** is a starter project for this conversation.

```bash
cd ~/awere-tutorial
--8<-- "docs/tutorial/sessions/6.sh:template"
```

```text
--8<-- "docs/_snippets/out/6-template.txt"
```

`awere init` made an experiment, `bot-study/`. `awere-sdk init` made a component project in it,
`memory-bot/`, and put the template's setup and scripts into the experiment's
`drafts/` and `inputs/` directories.

Work in `memory-bot/` to edit, test and pack the code. Install and run it from
`bot-study/`.

In the setup, `user.says` connects to `bot.hears`, and `bot.says` to `user.hears`. All four
ports carry the project's own `Message`, whose only field is `text`.

Start with the code.

```bash
cd memory-bot
```

If your editor marks `from memory_bot...` imports as errors, run `pip install -e .` here once
(`uv pip install -e .` if you made the environment with uv). Runs do not need it.

## Give the bot a memory

Open `src/memory_bot/bot.py`. The SDK calls the [handler](../guide/components/component-handlers.md) `respond` for each incoming message.
It passes the text to `reply` and sends the answer back.

```{.python title="src/memory_bot/bot.py"}
    @hears.handler
    def respond(self, ctx: sdk.Context, event: sdk.Input[Message]) -> None:
        ctx.emit(self.says, Message(text=self.reply(event.value.text)))
```

The template gives each bot an empty `facts` dictionary in its [state](../guide/glossary.md#state).

```{.python title="src/memory_bot/bot.py"}
@dataclass
class State:
    facts: dict[str, str] = field(default_factory=dict)
```

Replace the TODO and `return text` at the end of `reply`.

<!-- edit bot -->
```python title="src/memory_bot/bot.py" edit
     def reply(self, text: str) -> str:
-        # TODO Replace this echo with a reply from memory.
-        return text
+        if text.startswith("My ") and " is " in text:
+            key, value = text[3:].removesuffix(".").split(" is ", 1)
+            self.state.facts[key] = value
+            return "OK."
+        if text.startswith("What is my "):
+            key = text[11:].removesuffix("?")
+            return self.state.facts.get(key, self.config.unknown)
+        return self.config.unknown
```

“My name is Ana.” sets `facts["name"]` to `"Ana"`. After “My city is Lima.”
the bot still knows how to answer “What is my name?”. For anything it
doesn't know, `self.config.unknown` supplies “I don't know.”

Open `tests/test_world.py`. [`Driver`](../guide/testing/test-a-component.md) runs the bot
inside the test. `inject` delivers each message at its given time. `run_until(3)`
advances the clock to 3 seconds, and `outputs` lists the replies.

```python title="tests/test_world.py"
def test_reply() -> None:
    with Driver(Bot, config=BotConfig(), check_restore=True) as driver:
        lines = ["My name is Ana.", "My city is Lima.", "What is my name?"]
        for t, text in enumerate(lines):
            driver.inject(Bot.hears, Message(text=text), at=t)
        driver.run_until(3)
        replies = [row.value.text for row in driver.outputs(Bot.says)]
```

Replace the assertion with the expected replies.

<!-- edit test -->
```python title="tests/test_world.py" edit
-        assert replies == lines
+        assert replies == ["OK.", "OK.", "Ana"]
```

```bash
--8<-- "docs/tutorial/sessions/6.sh:test"
```

```text
--8<-- "docs/_snippets/out/6-test.txt"
```

One passing test confirms the three expected replies.

## Run the conversation

`awere-sdk pack` builds a **[release](../guide/glossary.md#release)** in `memory-bot/build/`,
with the project’s components and schemas under one version. Pack it, then
return to `bot-study/` to install it.

```bash
--8<-- "docs/tutorial/sessions/6.sh:pack"
```

```text
--8<-- "docs/_snippets/out/6-pack.txt"
```

The bot and user are installed at version `0.1.0`, along with their
[schemas](../guide/glossary.md#schema).

From `bot-study/`, run the saved setup.

```bash
--8<-- "docs/tutorial/sessions/6.sh:run"
```

```text
--8<-- "docs/_snippets/out/6-run.txt"
```

The run ended at 3.4 seconds with three evidence records. Read those records.

```bash
--8<-- "docs/tutorial/sessions/6.sh:evidence"
```

```text
--8<-- "docs/_snippets/out/6-evidence.txt"
```

The bot answers “Ana”, so its memory works. The last answer arrives at 3.3 seconds, and the user
waits a tenth of a second before it ends the [run](../guide/glossary.md#run).

## Go further

- [Explore the Python SDK](../guide/components/component.md)
- [Write a component without the SDK](../guide/components/component.md#other-languages)
- [Build a release](../guide/projects/pack-and-release.md)
- [Write handlers](../guide/components/component-handlers.md)
