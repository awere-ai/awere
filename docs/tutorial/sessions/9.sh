#!/usr/bin/env bash
source "$(dirname -- "$0")/common.sh"

capture example <<'COMMANDS'
# --8<-- [start:example]
awere-sdk example model-bot
awere-sdk pack model-bot
awere install model-bot/build/
# --8<-- [end:example]
COMMANDS
plan_live() {
    capture plan <<'COMMANDS'
# --8<-- [start:plan]
awere run drafts/model-live.json --plan
# --8<-- [end:plan]
COMMANDS
    grep -Fq 'key provider → openrouter.ai' "$AWERE_TUTORIAL_OUTPUT/9-plan.txt"
}
if [[ ${1:-} == --prepare-live ]]; then
    plan_live
    exit 0
fi
capture import <<'COMMANDS'
# --8<-- [start:import]
awere import model-bot/model-live.awere-run
# --8<-- [end:import]
COMMANDS
capture runs 0 '(imported)' <<'COMMANDS'
# --8<-- [start:runs]
awere list runs
# --8<-- [end:runs]
COMMANDS
capture recorded <<'COMMANDS'
# --8<-- [start:recorded]
awere run drafts/model-recorded.json
awere read evidence model-recorded
# --8<-- [end:recorded]
COMMANDS
capture verify 0 'Continuation: supported' <<'COMMANDS'
# --8<-- [start:verify]
awere export run model-recorded -o model-recorded.awere-run
awere-verify model-recorded.awere-run
# --8<-- [end:verify]
COMMANDS
grep -Fxq 'Replay: supported' "$AWERE_TUTORIAL_OUTPUT/9-verify.txt"
grep -Fxq 'Re-execution: supported' "$AWERE_TUTORIAL_OUTPUT/9-verify.txt"
awere-verify model-recorded.awere-run --json | python -c '
import json, sys
inputs = next(h for h in json.load(sys.stdin)["hypotheses"] if h["id"] == "recorded_inputs")
assert inputs["status"] == "holds" and inputs["evidence"][0].startswith("3 settlement")
'

# --8<-- [start:copy]
cp drafts/model-recorded.json drafts/model-miss.json
# --8<-- [end:copy]
edit miss
capture miss-run 1 <<'COMMANDS'
# --8<-- [start:miss-run]
awere run drafts/model-miss.json
# --8<-- [end:miss-run]
COMMANDS
grep -Fq recording_miss "$AWERE_TUTORIAL_OUTPUT/9-miss-run.txt"
grep -Fq "the body differs at JSON pointer '/messages/1/content'" "$AWERE_TUTORIAL_OUTPUT/9-miss-run.txt"
plan_live
