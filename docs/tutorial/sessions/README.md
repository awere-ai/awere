# Tutorial sessions

From the repository root, run `python docs/_tools/sessions.py` to check the published
transcripts or add `--update` to refresh them. Use `--stage 7` to select one stage.
The runner builds and installs the three distributions in a temporary virtual environment
and uses temporary project directories. Each selected stage also runs its prerequisites.

Stages 8–10 need L2 and reuse your usual AWERE image store. Set `AWERE_IMAGE_STORE`
to use a different store or `AWERE_TUTORIAL_BACKEND=apptainer` to select Apptainer.
Refreshing stage 8 also measures the compressed layers in the local image manifest.
Stage 9 uses the drafts and recording shipped with the model-bot example.
The tutorial runner uses the recording. Maintainers refresh it with
`docs/_tools/record_reply_llm.sh`, which makes one live run with three paid
requests and checks the export in a fresh experiment. It refreshes stage 9
and the stage 10 transcripts for the same study. Stage 11 starts in a new directory.

The session scripts use `edit.py` to apply the named blocks on the pages.
Stages with edits publish their starting line numbers in `<stage>-edit-lines.txt`.
The finished memory-bot example has a 0.1.0 draft for use as ordinary processes
and a draft that binds the Paris script to the same components. Stage 10 uses the
0.2.0 sandbox release from stage 8 for both cities. Step 2.2 temporarily moves the
bot's memory outside its saved state to demonstrate a snapshot failure.
