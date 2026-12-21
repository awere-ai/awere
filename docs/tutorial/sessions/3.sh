#!/usr/bin/env bash
source "$(dirname -- "$0")/common.sh"

capture checkpoints <<'COMMANDS'
# --8<-- [start:checkpoints]
awere read checkpoints meeting-setup
# --8<-- [end:checkpoints]
COMMANDS
before=$(awere read trajectory meeting-setup --digest --json)
capture restore <<'COMMANDS'
# --8<-- [start:restore]
awere read trajectory meeting-setup --digest
awere restore meeting-setup cp-1-1
awere read trajectory meeting-setup --digest
# --8<-- [end:restore]
COMMANDS
after=$(awere read trajectory meeting-setup --digest --json)
[[ $before == "$after" ]]
grep -Fq '13 evidence records across all attempts' "$AWERE_TUTORIAL_OUTPUT/3-restore.txt"
capture plan <<'COMMANDS'
# --8<-- [start:plan]
awere derive meeting-setup cp-1-1 -c ben-forgets --plan
# --8<-- [end:plan]
COMMANDS
capture derive <<'COMMANDS'
# --8<-- [start:derive]
awere derive meeting-setup cp-1-1 -c ben-forgets
# --8<-- [end:derive]
COMMANDS
capture lineage <<'COMMANDS'
# --8<-- [start:lineage]
awere read lineage ben-forgets
# --8<-- [end:lineage]
COMMANDS
capture evidence <<'COMMANDS'
# --8<-- [start:evidence]
awere read evidence ben-forgets
# --8<-- [end:evidence]
COMMANDS
capture calendar <<'COMMANDS'
# --8<-- [start:calendar]
awere derive meeting-setup cp-1-1 -c ben-free
awere read evidence ben-free
# --8<-- [end:calendar]
COMMANDS
capture runs <<'COMMANDS'
# --8<-- [start:runs]
awere list runs
# --8<-- [end:runs]
COMMANDS
grep -Fq '"day":"Wednesday","messages":6' "$AWERE_TUTORIAL_OUTPUT/3-calendar.txt"
capture cleanup <<'COMMANDS'
# --8<-- [start:cleanup]
awere remove run ben-free
# --8<-- [end:cleanup]
COMMANDS
