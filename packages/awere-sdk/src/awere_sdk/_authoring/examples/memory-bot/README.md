# memory-bot

This is the finished bot from [Tutorial 2.1 to 2.5](https://awere.dev/latest/tutorial/write-an-agent/).
`Bot` stores the facts it is told in its state. `User` is a scripted user.
It speaks the lines in `lines.txt` from its bound script directory. If the file
is absent, it uses the lines in its settings.

From the experiment directory, pack and install the components. Run the study
with the script from the settings, then run it with the Paris script.

```sh
awere-sdk pack memory-bot
awere install memory-bot/build/
awere run memory-bot-setup
awere read evidence memory-bot-setup
awere install --data memory-bot/inputs/paris --name paris-script
awere run drafts/memory-bot-data.json
```

The data draft selects `paris-script` by name and uses the same component
versions as `memory-bot-setup`. Try another script in
[Bring your data](https://awere.dev/latest/tutorial/bring-your-data/).
To use a language model in the same experiment, use the
[`model-bot` example](https://awere.dev/latest/examples/#model-bot).
It supplies both model drafts and uses the `memory-bot.user@0.2.0` sandbox release.
