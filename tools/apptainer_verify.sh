#!/usr/bin/env bash
# Run the real Apptainer tests from a checkout on a host with Apptainer installed.
#
#   tools/apptainer_verify.sh SCRATCH
#
# SCRATCH is a directory outside the checkout. Each run creates and cleans up only
# its own child directory. The checkout is compared before and after.
#   1. records the machine: Apptainer, kernel, LSMs, the site configuration that matters;
#   2. the whole probe suite on Apptainer, also with one GPU when present;
#   3. tests/integration/test_apptainer.py on Apptainer itself: a real component run with
#      capture and restore, termination, a kill of the outer process, the mounts, a data
#      mount at a place the image lacks, and with two GPUs or more a grant of one (it only
#      lists devices and runs `nvidia-smi -L`: no GPU memory, no running job is touched);
#   4. the unit tests of the backend and the stage;
#   5. the network on Apptainer: the Landlock ABI, the mediator probes for `fcntl` owner
#      commands, signals and socket protocols by name (from step 2's report), the network
#      integration tests (tests/integration/test_network_{tls,run,packages}.py, run with
#      AWERE_TEST_BACKEND=apptainer: TLS termination with the CA at /awere/net/ca.pem and
#      over the image's bundles, a run with routes and restore, packages; a test that
#      cannot run there is skipped with its reason in the report), and
#      `awere containment check --network-package DIR` on the example package and the token latency model, with images from
#      tests.support.site_image;
#   6. observations that decide nothing here and settle why the backend is as it is: what
#      `--env` does to HOME and to a value with a comma, and whether a root's own
#      /.singularity.d runs before the program.
#   7. the mandatory imported-SIF test, the optional site SIF (AWERE_TEST_SIF), and
#      continuation property tests on Apptainer. Install mksquashfs and unsquashfs.
# It prints the path to report/REPORT.md inside the run directory and keeps the report
# and its evidence. AWERE_VERIFY_KEEP=1 also keeps temporary files. Exit 0 requires
# steps 2 to 5 and 7 to pass and the checkout to stay unchanged.
#
# The interpreter: AWERE_VERIFY_PYTHON, of an environment with pytest and the `awere`
# command (its installed code is ignored: this checkout's sources come first on
# PYTHONPATH), or else a virtual environment that `uv sync --frozen
# --dev` makes in SCRATCH, with its cache there too. Apptainer itself keeps ~/.apptainer,
# which a user who has run it already has; the launcher gives it a clear environment, so
# that cannot be moved.

set -u
export PYTHONDONTWRITEBYTECODE=1

ROOT=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
[ $# -eq 1 ] && [ "$1" != --help ] || {
    sed -n '2,/^$/p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
    [ "${1:-}" = --help ] && exit 0
    exit 2
}
PARENT=$(realpath -m -- "$1") || exit 2
case "$PARENT/" in
"$ROOT"/*) echo "SCRATCH lies inside the checkout" >&2; exit 2 ;;
esac
for tool in apptainer mksquashfs unsquashfs; do
    command -v "$tool" >/dev/null || { echo "$tool is not on PATH" >&2; exit 2; }
done
mkdir -p -- "$PARENT" || exit 2
SCRATCH=$(mktemp -d -- "${PARENT%/}/awere-apptainer.XXXXXXXX") || exit 2

REPORT="$SCRATCH/report"
DATA_TMP=""
cleanup() {
    if [ -n "$DATA_TMP" ] && [ "$DATA_TMP" != "$SCRATCH/tmp" ]; then
        chmod -R u+rwX "$DATA_TMP" 2>/dev/null
        rm -rf -- "$DATA_TMP"
    fi
    if [ -z "${AWERE_VERIFY_KEEP:-}" ]; then
        for entry in "$SCRATCH"/* "$SCRATCH"/.[!.]* "$SCRATCH"/..?*; do
            [ -e "$entry" ] || [ -L "$entry" ] || continue
            [ "$entry" = "$REPORT" ] && continue
            [ -L "$entry" ] || chmod -R u+rwX "$entry" 2>/dev/null
            rm -rf -- "$entry"
        done
    fi
}
trap cleanup EXIT
mkdir -p "$REPORT" "$SCRATCH/tmp" "$SCRATCH/cache" || exit 2
chmod 700 "$SCRATCH/tmp" || exit 2
export TMPDIR="$SCRATCH/tmp"
export XDG_CACHE_HOME="$SCRATCH/cache"
export AWERE_IMAGE_STORE="$SCRATCH/cache/awere/images"
export AWERE_VERIFY_OUT="$REPORT"
export PYTHONPATH="$ROOT/src:$ROOT/packages/awere-sdk/src"
cd "$ROOT" || exit 2

state() { git --no-optional-locks -C "$ROOT" status --porcelain --ignored && git -C "$ROOT" rev-parse HEAD; }
state >"$SCRATCH/state-before" || exit 2

PYTHON="${AWERE_VERIFY_PYTHON:-}"
if [ -z "$PYTHON" ]; then
    export UV_PROJECT_ENVIRONMENT="$SCRATCH/venv"
    export UV_CACHE_DIR="$SCRATCH/uv-cache"
    uv sync --frozen --dev --quiet || { echo "uv sync failed" >&2; exit 2; }
    PYTHON="$SCRATCH/venv/bin/python"
fi

line() { printf '%s\n' "$*" >>"$REPORT/REPORT.md"; }
awere() { "$(dirname -- "$PYTHON")/awere" "$@"; }
status_word() { [ "$1" -eq 0 ] && echo passed || echo "FAILED ($1)"; }

: >"$REPORT/REPORT.md"
line "# Apptainer verification"
line
line "- Date: $(date -u +%FT%TZ); host: $(hostname); checkout: $(git rev-parse HEAD)"
line "- $(apptainer --version); kernel $(uname -r); LSMs: $(cat /sys/kernel/security/lsm 2>/dev/null)"
line "- Yama ptrace_scope: $(cat /proc/sys/kernel/yama/ptrace_scope 2>/dev/null)"
line "- starter-suid: $(ls "$(dirname "$(dirname "$(readlink -f "$(command -v apptainer)")")")"/libexec/apptainer/bin 2>/dev/null | tr '\n' ' ')"
gpu_count=$(ls /dev | grep -c '^nvidia[0-9][0-9]*$')
line "- GPUs: $gpu_count"
line
line "Site configuration (\`bind path\`, overlay, underlay):"
line '```'
grep -hE '^[[:space:]]*(always use nv|use nvidia-container-cli|bind path|enable overlay|enable underlay|mount |sessiondir max size)' \
    /etc/apptainer/apptainer.conf "$(dirname "$(dirname "$(readlink -f "$(command -v apptainer)")")")"/etc/apptainer/apptainer.conf \
    2>/dev/null >>"$REPORT/REPORT.md"
line '```'
line

# 2. The probe suite.
check_sandbox() {
    local name=$1 status
    shift
    awere containment check --backend apptainer --level L2 --json "$@" \
        >"$REPORT/$name-report.json" 2>"$REPORT/$name-stderr.txt"
    status=$?
    line "## Probe suite ${*:-without a device}: $(status_word "$status")"
    line
    "$PYTHON" -I - "$REPORT/$name-report.json" >>"$REPORT/REPORT.md" 2>&1 <<'PYTHON'
import json, sys
try:
    document = json.load(open(sys.argv[1]))
except ValueError as error:
    print(f"No report in {sys.argv[1]}: {error}.")
    raise SystemExit
probes = document["probes"]
failed = [probe for probe in probes if probe["result"] != "passed"]
print(f"{len(probes) - len(failed)} of {len(probes)} passed; suite {document['suite']};")
print(f"backends {json.dumps(document['backends'])}.")
print(f"{len(document['gpu_mounts'])} mounts added by --nv (see {sys.argv[1].split('/')[-1]}).")
for probe in failed:
    print(f"- {probe['id']}: {probe.get('detail', '')}")
PYTHON
    line
    return "$status"
}
check_sandbox containment
check_status=$?
gpu_check_status=0
if [ "$gpu_count" -gt 0 ]; then
    check_sandbox containment-gpu --resource gpu=1
    gpu_check_status=$?
fi

# 3 and 4. The tests on Apptainer itself.
DATA_TMP=$("$PYTHON" -m tests.support.apptainer_tmpdir "$SCRATCH/tmp") || exit 2
line "Temporary directory for installed data copies: \`$DATA_TMP\`"
TMPDIR="$DATA_TMP" "$PYTHON" -m pytest -q --tb=short -rfEs -p no:cacheprovider --basetemp="$SCRATCH/pytest" \
    tests/integration/test_apptainer.py tests/unit/test_sandbox_apptainer.py \
    tests/unit/test_sandbox_stage.py >"$REPORT/pytest.txt" 2>&1
test_status=$?
line "## Component run, capture, restore, termination, mounts, GPU, unit tests: $(status_word $test_status)"
line
line '```'
tail -n 25 "$REPORT/pytest.txt" >>"$REPORT/REPORT.md"
line '```'
line

# 5. The network on Apptainer.
line "## Network"
line
abi=$("$PYTHON" -I -c 'import ctypes; print(max(ctypes.CDLL(None, use_errno=True).syscall(444, None, 0, 1), 0))' 2>&1)
line "- Landlock ABI seen (0: none; the fcntl owner-command fix matters at 4 and 5): $abi"
line
line "Mediator probes for \`fcntl\` and \`ioctl\` owner commands, signals and socket protocols (containment-report.json):"
line '```'
"$PYTHON" -I - "$REPORT/containment-report.json" >>"$REPORT/REPORT.md" 2>&1 <<'PY'
import json, re, sys
try:
    probes = json.load(open(sys.argv[1]))["probes"]
except (OSError, ValueError, KeyError) as error:
    print(f"No report: {error}")
    raise SystemExit
pattern = re.compile(r"^mediator/\w+: (fcntl |ioctl |a signal|kill |tgkill |socket|sendto|sendmmsg)")
chosen = [p for p in probes if pattern.match(p["id"])]
if not chosen:
    print("none ran (see the probe suite above)")
for p in chosen:
    print(f"{p['result']:8} {p['id']}" + (f"  [{p['detail']}]" if p.get("detail") and p["result"] != "passed" else ""))
bad = [p for p in chosen if p["result"] != "passed"]
print(f"{len(chosen) - len(bad)} of {len(chosen)} passed")
PY
line '```'
line
AWERE_TEST_BACKEND=apptainer "$PYTHON" -m pytest -q --tb=short -rfEs -p no:cacheprovider \
    --basetemp="$SCRATCH/pytest-network" tests/integration/test_network_tls.py \
    tests/integration/test_network_run.py tests/integration/test_network_packages.py \
    >"$REPORT/pytest-network.txt" 2>&1
network_status=$?
line "### Network integration tests on Apptainer: $(status_word $network_status)"
line
line '```'
tail -n 25 "$REPORT/pytest-network.txt" >>"$REPORT/REPORT.md"
line '```'
line
site_status=0
if "$PYTHON" -m tests.support.site_image "$SCRATCH/site-image" >"$REPORT/site-image.txt" 2>&1; then
    awere containment check --backend apptainer --network-package "$SCRATCH/site-image/site" \
        >"$REPORT/network-check.txt" 2>&1
    site_status=$?
    line "### \`awere containment check --network-package DIR\` on the example package: $(status_word $site_status)"
    line
    line '```'
    tail -n 25 "$REPORT/network-check.txt" >>"$REPORT/REPORT.md"
    line '```'
    if "$PYTHON" -m tests.support.site_image "$SCRATCH/site-image" tokens \
        >>"$REPORT/site-image.txt" 2>&1; then
        awere containment check --backend apptainer --network-package "$SCRATCH/site-image/tokens" \
            >"$REPORT/network-check-tokens.txt" 2>&1
        tokens_status=$?
    else
        tokens_status=1
    fi
    [ $tokens_status -eq 0 ] || site_status=1
    line "### \`awere containment check --network-package DIR\` on the token latency model: $(status_word $tokens_status)"
    line
    line '```'
    tail -n 25 "$REPORT/network-check-tokens.txt" >>"$REPORT/REPORT.md" 2>/dev/null
    line '```'
else
    site_status=1
    line "### \`awere containment check --network-package DIR\`: FAILED, the example image could not be built (site-image.txt)"
    line
    line '```'
    tail -n 10 "$REPORT/site-image.txt" >>"$REPORT/REPORT.md"
    line '```'
fi
line

# 6. Observations: they fail nothing.
line "## Observations (decide nothing; see the module text of awere.sandbox.apptainer)"
line
FLAGS=(--userns --containall --no-privs --net --network none)
# Both were made in the cache by the steps above.
FRAME=$(ls -d "$XDG_CACHE_HOME"/awere/sandbox-frame/*/ | head -n 1)
PROBE_ROOT=$(ls -d "$XDG_CACHE_HOME"/awere/probe-root/python-*/ | head -n 1)
line "What \`--env\` delivers (HOME=/awere/work, A='a,b=c', B='x=y', C='\$(id)'):"
line '```'
apptainer exec "${FLAGS[@]}" --env HOME=/awere/work --env 'A=a,b=c' --env 'B=x=y' --env 'C=$(id)' \
    "$PROBE_ROOT" /opt/python/bin/python3 -I -c \
    'import os; print({k: v for k, v in os.environ.items()})' >>"$REPORT/REPORT.md" 2>&1
line "status $?"
line '```'
line
OWN="$SCRATCH/own-root"
mkdir -p "$OWN/.singularity.d/env" "$OWN/awere" "$OWN/work" "$OWN/sys" "$OWN/proc" "$OWN/dev" "$OWN/tmp"
printf 'echo ran > /awere/work/marker\n' >"$OWN/.singularity.d/env/90-awere.sh"
apptainer exec "${FLAGS[@]}" --bind "${FRAME}awere:/awere:ro" --bind "$OWN/work:/awere/work" \
    "$OWN" /awere/stage >/dev/null 2>"$REPORT/own-root-stderr.txt"
own_status=$?
if [ -e "$OWN/work/marker" ]; then
    line "A root's /.singularity.d/env ran before the program (status $own_status): the refusal is needed."
else
    line "A root's /.singularity.d/env did not run (status $own_status): see own-root-stderr.txt."
fi
line

# 7. Require a passing test case for the imported SIF. Pytest can exit 0 on a skip.
AWERE_TEST_BACKEND=apptainer "$PYTHON" -m pytest -q --tb=short -rfEs -p no:cacheprovider \
    --basetemp="$SCRATCH/pytest-imported-sif" --junitxml="$REPORT/imported-sif.xml" \
    tests/integration/test_sif_l2.py::test_component_runs_from_imported_sif_at_l2 \
    >"$REPORT/pytest-imported-sif.txt" 2>&1
import_status=$?
if [ "$import_status" -eq 0 ]; then
    "$PYTHON" -I - "$REPORT/imported-sif.xml" >>"$REPORT/pytest-imported-sif.txt" 2>&1 <<'PY'
import sys
from xml.etree import ElementTree

cases = ElementTree.parse(sys.argv[1]).findall('.//testcase')
if (len(cases) != 1 or cases[0].get('name') != 'test_component_runs_from_imported_sif_at_l2'
        or any(child.tag in {'failure', 'error', 'skipped'} for child in cases[0])):
    sys.exit('The mandatory imported-SIF test did not pass.')
PY
    import_status=$?
fi
line "## Imported SIF on Apptainer: $(status_word $import_status)"
line
line '```'
tail -n 25 "$REPORT/pytest-imported-sif.txt" >>"$REPORT/REPORT.md"
line '```'
line

# The site SIF is optional. Restore and empty derive are compared with the uninterrupted run.
AWERE_TEST_BACKEND=apptainer "$PYTHON" -m pytest -q --tb=short -rfEs -p no:cacheprovider \
    --durations=10 --basetemp="$SCRATCH/pytest-continuation" \
    tests/integration/test_sif_l2.py::test_site_sif_probe_component \
    tests/integration/test_run_continuation.py tests/integration/test_run_continuation_witnesses.py \
    tests/integration/test_run_properties.py >"$REPORT/pytest-continuation.txt" 2>&1
continuation_status=$?
line "## SIF images and continuation properties on Apptainer: $(status_word $continuation_status)"
line
line '```'
tail -n 30 "$REPORT/pytest-continuation.txt" >>"$REPORT/REPORT.md"
line '```'
line

# The checkout.
if state >"$SCRATCH/state-after" && cmp -s "$SCRATCH/state-before" "$SCRATCH/state-after"; then
    clean_status=0
else
    clean_status=1
    diff "$SCRATCH/state-before" "$SCRATCH/state-after" >"$REPORT/checkout-changes.txt"
fi
line "## Checkout unchanged: $(status_word $clean_status)"
line
line "Files: containment-report.json, pytest.txt, sandbox-facts.txt, sandbox-mountinfo.txt, sandbox-gpu.txt, pytest-network.txt, network-check.txt, pytest-imported-sif.txt, imported-sif.xml, pytest-continuation.txt."

echo "$REPORT/REPORT.md"
[ $check_status -eq 0 ] && [ $gpu_check_status -eq 0 ] && [ $test_status -eq 0 ] && [ $network_status -eq 0 ] &&
    [ $site_status -eq 0 ] && [ $import_status -eq 0 ] &&
    [ $continuation_status -eq 0 ] && [ $clean_status -eq 0 ]
