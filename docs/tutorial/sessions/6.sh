#!/usr/bin/env bash
source "$(dirname -- "$0")/common.sh"

capture template <<'COMMANDS'
# --8<-- [start:template]
awere init bot-study
cd bot-study
awere-sdk init memory-bot --template dialogue
# --8<-- [end:template]
COMMANDS
cd bot-study/memory-bot
edit bot test
capture test <<'COMMANDS'
# --8<-- [start:test]
pytest -q
# --8<-- [end:test]
COMMANDS
capture pack <<'COMMANDS'
# --8<-- [start:pack]
awere-sdk pack
cd ..
awere install memory-bot/build/
# --8<-- [end:pack]
COMMANDS
cd ..
capture run <<'COMMANDS'
# --8<-- [start:run]
awere run study-setup
# --8<-- [end:run]
COMMANDS
capture evidence <<'COMMANDS'
# --8<-- [start:evidence]
awere read evidence study-setup
# --8<-- [end:evidence]
COMMANDS

cp drafts/study-setup.json drafts/by-path.json
edit path
capture path-refusal 2 spec_path_reference <<'COMMANDS'
# --8<-- [start:path-refusal]
awere add spec by-path drafts/by-path.json
# --8<-- [end:path-refusal]
COMMANDS
rm drafts/by-path.json

cd memory-bot
cp src/memory_bot/bot.py before.py
edit comment
capture repack <<'COMMANDS'
# --8<-- [start:repack]
awere-sdk pack
# --8<-- [end:repack]
COMMANDS
cd ..
capture version-refusal 2 component_version_conflict <<'COMMANDS'
# --8<-- [start:version-refusal]
awere install memory-bot/build/
# --8<-- [end:version-refusal]
COMMANDS
mv memory-bot/before.py memory-bot/src/memory_bot/bot.py
