#!/usr/bin/env bash
# Run in an empty working directory with Python, uv, and the installed wheel
# commands awere, awere-sdk, and awere-verify on PATH. The meeting project must
# be able to resolve the same wheels through uv, such as with UV_FIND_LINKS.
set -eu

if [ "$#" -ne 1 ]; then
  echo "Usage: tools/wheel_smoke.sh SPEC_DIR" >&2
  exit 2
fi
spec=$(cd -- "$1" && pwd -P) || exit 2

awere-sdk example turn-based demo
(
  cd demo
  test ! -e turn-based/build
  awere-sdk pack turn-based
  awere install turn-based/build/
  test -f turn-based/build/awere-release.json
  test -f drafts/turn-based-setup.json
  awere run turn-based-setup --plan --json > plan.json
  awere run turn-based-setup --json > result.json
  awere read summary turn-based-setup --json > summary.json
  awere read evidence turn-based-setup --jsonl > evidence.jsonl
  python - <<'PY'
import json
from pathlib import Path

plan, run, summary = (json.loads(Path(name + ".json").read_text())
                      for name in ("plan", "result", "summary"))
assert set(plan["instances"]) == {"agent", "world"} and plan["connections"] == 2, plan
assert run["state"] == summary["state"] == "succeeded", run
assert plan["lock_digest"] == run["lock_digest"] == summary["lock_digest"]
end = run["end"]["ends"][0]
assert end["condition"] == "end_time" and end["position"] == [2_000_000_000, 0], end
attempt, = summary["attempts"]
assert attempt["number"] == 1 and attempt["start"]["kind"] == "fresh", attempt
assert attempt["state"] == "succeeded", attempt
rows = Path("evidence.jsonl").read_text().splitlines()
assert sum(json.loads(row)["instance"] == "agent" for row in rows) == 6, rows
PY
)
awere-verify --vectors "$spec"
awere-sdk example meeting my-study
cd my-study
uv run awere --version
uv run awere-sdk --version
uv run awere-verify --version
