#!/usr/bin/env bash
source "$(dirname -- "$0")/common.sh"

capture export-runs <<'COMMANDS'
# --8<-- [start:export-runs]
awere export run meeting-setup -o meeting-setup.awere-run
awere export run ben-forgets -o ben-forgets.awere-run
# --8<-- [end:export-runs]
COMMANDS
capture verify-run <<'COMMANDS'
# --8<-- [start:verify-run]
awere-verify ben-forgets.awere-run --source meeting-setup.awere-run
# --8<-- [end:verify-run]
COMMANDS
capture export-experiment <<'COMMANDS'
# --8<-- [start:export-experiment]
awere export experiment -o my-study.awere-exp
# --8<-- [end:export-experiment]
COMMANDS
capture verify-experiment <<'COMMANDS'
# --8<-- [start:verify-experiment]
awere-verify my-study.awere-exp
# --8<-- [end:verify-experiment]
COMMANDS
capture unpack <<'COMMANDS'
# --8<-- [start:unpack]
awere init ../copy --from my-study.awere-exp
cd ../copy
awere list specs
# --8<-- [end:unpack]
COMMANDS
cd ../copy
capture branch <<'COMMANDS'
# --8<-- [start:branch]
awere derive meeting-setup cp-1-1 -c ben-forgets --name ben-copy --allow-no-sandbox
# --8<-- [end:branch]
COMMANDS
cd "$OLDPWD"
[[ ! -e ../copy/drafts ]]
