#!/usr/bin/env bash
source "$(dirname -- "$0")/common.sh"

capture paris-install <<'COMMANDS'
# --8<-- [start:paris-install]
awere install --data inputs/paris --name paris-script
awere list data
# --8<-- [end:paris-install]
COMMANDS

edit paris_binding
capture paris-run 0 '"reply":"Paris"' <<'COMMANDS'
# --8<-- [start:paris-run]
awere run drafts/study-setup.json --save paris-setup
awere read evidence paris-setup
# --8<-- [end:paris-run]
COMMANDS
capture rome-install <<'COMMANDS'
# --8<-- [start:rome-install]
awere install --data inputs/rome --name rome-script
# --8<-- [end:rome-install]
COMMANDS

edit rome_binding
capture rome-run 0 '"reply":"Rome"' <<'COMMANDS'
# --8<-- [start:rome-run]
awere run drafts/study-setup.json --save rome-setup
awere read evidence rome-setup
# --8<-- [end:rome-run]
COMMANDS

capture inputs <<'COMMANDS'
# --8<-- [start:inputs]
awere read spec paris-setup | grep data_bindings
awere read spec rome-setup | grep data_bindings
awere list data
# --8<-- [end:inputs]
COMMANDS

capture export <<'COMMANDS'
# --8<-- [start:export]
awere export experiment --data -o bot-study.awere-exp
# --8<-- [end:export]
COMMANDS
grep -Eq '^    /instances/user/data_bindings/script +portable$' "$AWERE_TUTORIAL_OUTPUT/10-export.txt"
capture trees <<'COMMANDS'
# --8<-- [start:trees]
awere-verify bot-study.awere-exp | grep tree
# --8<-- [end:trees]
COMMANDS
for city in paris rome; do
    digest=$(awk -v name="$city-script" '$1 == name {print $NF}' \
        "$AWERE_TUTORIAL_OUTPUT/10-inputs.txt")
    grep -Fxq "  tree $digest carried" "$AWERE_TUTORIAL_OUTPUT/10-trees.txt"
done
