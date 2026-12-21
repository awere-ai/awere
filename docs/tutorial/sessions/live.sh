#!/usr/bin/env bash
# Paid stage, invoked only by record_reply_llm.sh with the key in the environment.
source "$(dirname -- "$0")/common.sh"
capture run <<'COMMANDS'
# --8<-- [start:run]
awere run drafts/model-live.json --name my-live --credential provider=OPENROUTER_API_KEY
# --8<-- [end:run]
COMMANDS
