#!/usr/bin/env bash
source "$(dirname -- "$0")/common.sh"

cd memory-bot
capture check <<'COMMANDS'
# --8<-- [start:check]
awere-sdk check memory_bot.bot:Bot
# --8<-- [end:check]
COMMANDS
cp src/memory_bot/bot.py before.py
edit missing outside
capture snapshot-refusal 1 snapshot_round_trip <<'COMMANDS'
# --8<-- [start:snapshot-refusal]
awere-sdk check memory_bot.bot:Bot
# --8<-- [end:snapshot-refusal]
COMMANDS
mv before.py src/memory_bot/bot.py
capture check-fixed 0 'grade: 3 Deterministic' <<'COMMANDS'
# --8<-- [start:check-fixed]
pytest -q
awere-sdk check memory_bot.bot:Bot
# --8<-- [end:check-fixed]
COMMANDS
cd ..
cp drafts/study-setup.json before.json
edit start
capture cross-field-plan <<'COMMANDS'
# --8<-- [start:cross-field-plan]
awere run drafts/study-setup.json --plan
# --8<-- [end:cross-field-plan]
COMMANDS
capture cross-field-refusal 1 config_check_failed <<'COMMANDS'
# --8<-- [start:cross-field-refusal]
awere run drafts/study-setup.json --name invalid-start
# --8<-- [end:cross-field-refusal]
COMMANDS
mv before.json drafts/study-setup.json
