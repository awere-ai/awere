#!/usr/bin/env bash
source "$(dirname -- "$0")/common.sh"

capture example <<'COMMANDS'
# --8<-- [start:example]
awere-sdk example meeting my-study
# --8<-- [end:example]
COMMANDS
cd my-study
capture pack <<'COMMANDS'
# --8<-- [start:pack]
awere-sdk pack meeting
awere install meeting/build/
# --8<-- [end:pack]
COMMANDS
capture specs <<'COMMANDS'
# --8<-- [start:specs]
awere list specs
# --8<-- [end:specs]
COMMANDS
capture run <<'COMMANDS'
# --8<-- [start:run]
awere run meeting-setup
# --8<-- [end:run]
COMMANDS
capture summary <<'COMMANDS'
# --8<-- [start:summary]
awere read summary meeting-setup
# --8<-- [end:summary]
COMMANDS
capture evidence <<'COMMANDS'
# --8<-- [start:evidence]
awere read evidence meeting-setup
# --8<-- [end:evidence]
COMMANDS
