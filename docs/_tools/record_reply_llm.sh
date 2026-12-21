#!/usr/bin/env bash
set +x
set -euo pipefail

root=$(cd -- "$(dirname -- "$0")/../.." && pwd)
sessions=$root/docs/tutorial/sessions
example=$root/packages/awere-sdk/src/awere_sdk/_authoring/examples/model-bot
work=$(mktemp -d)

cleanup() {
    local result=$?
    if (( result == 0 )); then
        rm -r -- "$work"
    else
        printf 'Kept Tutorial 9 workspace at %s\n' "$work" >&2
    fi
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
export AWERE_TUTORIAL_AWERE
AWERE_TUTORIAL_AWERE=$(command -v awere)
export AWERE_TUTORIAL_OUTPUT=$work/output
export PYTEST_DISABLE_PLUGIN_AUTOLOAD=1
if [[ -n ${AWERE_IMAGE_STORE:-} && $AWERE_IMAGE_STORE != /* ]]; then
    export AWERE_IMAGE_STORE=$PWD/$AWERE_IMAGE_STORE
fi
mkdir "$AWERE_TUTORIAL_OUTPUT"

cd "$work"
env -u OPENROUTER_API_KEY bash "$sessions/6.sh"
cd bot-study
env -u OPENROUTER_API_KEY bash "$sessions/8.sh"
env -u OPENROUTER_API_KEY bash "$sessions/9.sh" --prepare-live
# The reader's own run is called my-live, because the shipped one is model-live.
# The one paid run makes both: it runs under the shipped name, and the transcripts
# below show the reader's name.
mkdir "$work/sessions"
cp -- "$sessions/common.sh" "$work/sessions/"
for script in live export-live; do
    sed 's/ --name my-live//; s/my-live/model-live/g' "$sessions/$script.sh" \
        > "$work/sessions/$script.sh"
done
bash "$work/sessions/live.sh"
env -u OPENROUTER_API_KEY bash "$work/sessions/export-live.sh"
unset OPENROUTER_API_KEY

awere read network --path model-live.awere-run | python -c '
import json, sys

rows = [json.loads(line)["record"] for line in sys.stdin]
rows = [row for row in rows if row["route"] == "openrouter.ai"]
settled = [row for row in rows if row["phase"] == "settled"]
assert sum(row["phase"] == "intent" for row in rows) == 3, "expected three live requests"
assert len(settled) == 3, "expected three recorded exchanges"
assert all(
    row["outcome"] == "ok" and row["code"] is None and row["response"]["status"] == 200
    for row in settled
)
'

study=$PWD
run_id=$(awere read summary --path model-live.awere-run --json | python -c '
import json
import sys

print(json.load(sys.stdin)["run_id"])
')
python - "$study" "$example" "$run_id" <<'PYTHON'
import json
import sys
from pathlib import Path

study, example = map(Path, sys.argv[1:3])
run_id = sys.argv[3]

for path in sorted((example / "drafts").glob("*.json")):
    draft = json.loads(path.read_text(encoding="utf-8"))
    updated = False
    for route in draft.get("network", {}).get("routes", {}).values():
        target = route["target"]
        selector = (
            target.get("recording") if isinstance(target, dict) else route.get("cache")
        )
        if selector is not None:
            selector["run"] = run_id
            updated = True
    if updated:
        (study / "drafts" / path.name).write_text(
            json.dumps(draft, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )
PYTHON

awere init "$work/replay"
(
    cd "$work/replay"
    backend=()
    if [[ -n ${AWERE_TUTORIAL_BACKEND:-} ]]; then
        backend=(--backend "$AWERE_TUTORIAL_BACKEND")
    fi
    awere install "$study/memory-bot/build/"
    awere install "$study/model-bot/build/"
    awere import "$study/model-live.awere-run"
    awere run "$study/drafts/model-recorded.json" "${backend[@]}" </dev/null
    awere read evidence model-live > live-evidence.txt
    awere read evidence model-recorded > recorded-evidence.txt
    cmp live-evidence.txt recorded-evidence.txt
)

cd "$root"
python -m docs._tools.record_reply_publication "$work" "$study"
