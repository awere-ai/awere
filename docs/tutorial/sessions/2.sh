#!/usr/bin/env bash
source "$(dirname -- "$0")/common.sh"

edit busy
capture run <<'COMMANDS'
# --8<-- [start:run]
awere run drafts/meeting-setup.json --name chloe-free
# --8<-- [end:run]
COMMANDS
capture evidence <<'COMMANDS'
# --8<-- [start:evidence]
awere read evidence chloe-free
# --8<-- [end:evidence]
COMMANDS
capture name <<'COMMANDS'
# --8<-- [start:name]
awere add spec chloe-free drafts/meeting-setup.json
awere list specs
# --8<-- [end:name]
COMMANDS
cp drafts/meeting-setup.json valid.json
edit memory
capture refusal 2 config_invalid <<'COMMANDS'
# --8<-- [start:refusal]
awere run drafts/meeting-setup.json --name check --plan
# --8<-- [end:refusal]
COMMANDS
mv valid.json drafts/meeting-setup.json
capture plan <<'COMMANDS'
# --8<-- [start:plan]
awere run drafts/meeting-setup.json --name check --plan
# --8<-- [end:plan]
COMMANDS
