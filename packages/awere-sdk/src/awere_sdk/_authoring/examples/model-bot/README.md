# model-bot

This project supplies the model-backed bot for [Tutorial 2.4](https://awere.dev/latest/tutorial/use-a-language-model/).
Read `src/model_bot/bot.py` for the text conversation and chat-completions request.

The ports use `memory-bot.message@1.0`. Set up L2 and install the
`memory-bot.user@0.2.0` sandbox release as shown in
[Examples](https://awere.dev/latest/examples/#model-bot). If you still need
the project, run `awere-sdk example model-bot` in the experiment. Then use
these commands there to run the study with recorded replies.

```sh
awere-sdk pack model-bot
awere install model-bot/build/
awere import model-bot/model-live.awere-run
awere run drafts/model-recorded.json
awere read evidence model-recorded
```

The example writes `drafts/model-recorded.json` and `drafts/model-live.json` in
the experiment. The recorded draft uses the imported replies without a key.
The tutorial explains how to pass a key for the optional live draft.

From the component project directory, check startup offline with `awere-sdk check model_bot.bot:Bot --allow-environment-mismatch`.
