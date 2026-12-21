#!/usr/bin/env bash
set -eu

# --8<-- [start:setup]
awere-sdk example memory-bot study
cd study
awere-sdk pack memory-bot
awere install memory-bot/build/
# --8<-- [end:setup]

# --8<-- [start:install]
awere install --data memory-bot/inputs/paris --name paris-script
awere list data
awere run drafts/memory-bot-data.json --plan
# --8<-- [end:install]

python3 - <<'PYTHON'
import json
from pathlib import Path

path = Path(".awere/experiment.json")
project = json.loads(path.read_text())
if (not isinstance(project, dict) or project.get("format") != "awere.experiment"
        or type(project.get("version")) is not int or project["version"] != 1):
    raise SystemExit("Expected an AWERE experiment manifest at version 1.")
project["protect_data"] = True
path.write_text(json.dumps(project, indent=2) + "\n")
PYTHON
# The session uses a disposable key. Supply your own key for a real export.
export EXPORT_KEY
EXPORT_KEY=$(python3 -c 'import secrets; print(secrets.token_hex(32))')
# --8<-- [start:protect]
awere export experiment --key EXPORT_KEY --data --accept-carriers -o ../study.awere-exp
# --8<-- [end:protect]
awere-verify ../study.awere-exp
