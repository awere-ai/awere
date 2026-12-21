#!/usr/bin/env bash
source "$(dirname -- "$0")/common.sh"
capture export <<'COMMANDS'
# --8<-- [start:export]
awere export run my-live -o my-live.awere-run
# --8<-- [end:export]
COMMANDS
awere-verify my-live.awere-run
