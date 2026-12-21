#!/usr/bin/env bash
source "$(dirname -- "$0")/common.sh"
capture project <<'COMMANDS'
# --8<-- [start:project]
awere init lunch-study
cd lunch-study
mkdir -p drafts lunch/src/lunch lunch/tests
cd lunch
# --8<-- [end:project]
COMMANDS
cd lunch-study/lunch
edit project types
edit agents test_agent
capture agent <<'COMMANDS'
# --8<-- [start:agent]
pytest -q
# --8<-- [end:agent]
COMMANDS
edit chat choice_import choice_test
capture choice <<'COMMANDS'
# --8<-- [start:choice]
pytest -q
# --8<-- [end:choice]
COMMANDS
capture setup <<'COMMANDS'
# --8<-- [start:setup]
awere-sdk pack
cd ..
awere install lunch/build/
# --8<-- [end:setup]
COMMANDS
cd ..
edit race
capture first <<'COMMANDS'
# --8<-- [start:first]
awere run drafts/lunch-setup.json
awere read evidence lunch-setup
# --8<-- [end:first]
COMMANDS
edit compare
capture results <<'COMMANDS'
# --8<-- [start:results]
python compare.py
# --8<-- [end:results]
COMMANDS
awk 'NR > 1 {
        if ($1 != NR-1 || $2 !~ /^(Ana|Ben)$/ || $3 !~ /^(Ana|Ben)$/) exit 1
        if ($2 == "Ana" && $3 == "Ben") exit 1
        usual += ($2 == "Ben")
        late += ($3 == "Ben")
     }
     END {if (NR != 11 || usual != 2 || late != 0) exit 1}' \
    "$AWERE_TUTORIAL_OUTPUT/11-results.txt"
