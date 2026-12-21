#!/usr/bin/env bash
source "$(dirname -- "$0")/common.sh"
if [[ ! -v AWERE_TUTORIAL_L2_CHECKED ]]; then
  capture containment <<'COMMANDS'
# --8<-- [start:containment]
awere containment check --level L2
# --8<-- [end:containment]
COMMANDS
fi
capture pull <<'COMMANDS'
# --8<-- [start:pull]
awere install docker.io/library/python@sha256:6e13e65c55e33adf203d77ee371cf8bf5d81bd4902ef07565721f46bf44917af
# --8<-- [end:pull]
COMMANDS
(cd memory-bot && edit version image)
capture pack <<'COMMANDS'
# --8<-- [start:pack]
awere-sdk pack memory-bot
awere install memory-bot/build/
# --8<-- [end:pack]
COMMANDS
capture versions <<'COMMANDS'
# --8<-- [start:versions]
awere list components
# --8<-- [end:versions]
COMMANDS
grep -Eq '^[[:space:]]+memory-bot\.bot[[:space:]]+0\.1\.0[[:space:]]' "$AWERE_TUTORIAL_OUTPUT/8-versions.txt"
grep -Eq '^[[:space:]]+memory-bot\.bot[[:space:]]+0\.2\.0[[:space:]]' "$AWERE_TUTORIAL_OUTPUT/8-versions.txt"
edit release sandbox
capture run <<'COMMANDS'
# --8<-- [start:run]
awere run drafts/study-setup.json --save sandbox-setup
awere export run sandbox-setup -o sandbox-setup.awere-run
# --8<-- [end:run]
COMMANDS
capture verify 0 'Continuation: supported' <<'COMMANDS'
# --8<-- [start:verify]
awere-verify sandbox-setup.awere-run
# --8<-- [end:verify]
COMMANDS
grep -Fxq 'Replay: supported' "$AWERE_TUTORIAL_OUTPUT/8-verify.txt"
grep -Fxq 'Re-execution: supported' "$AWERE_TUTORIAL_OUTPUT/8-verify.txt"
