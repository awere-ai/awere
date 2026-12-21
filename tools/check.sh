#!/usr/bin/env bash
# AWERE test tiers.
#
#   tools/check.sh fast       lint, types and unit tests
#   tools/check.sh branch     full suite on default Python, compatibility checks on 3.12.3, 3.13, 3.14 and 3.15
#   tools/check.sh release    full suites on all three interpreters, containment and soak
#   tools/check.sh step NAME  run lint, layering, unit, integration, verifier,
#                             release-tests, docs, python-compat or containment
#
# Options:  --python-newest REQUEST
#                           Python 3.15 (default: $PYTHON_NEWEST or uv's installed 3.15)
#           --python-min REQUEST
#                           Python 3.12.3 (default: $PYTHON312_MIN or uv's installed 3.12.3)
#           --workers N     fix the pytest-xdist worker count instead of computing it
#
# The gate uses the default .venv or an external UV_PROJECT_ENVIRONMENT.
# CHECK_PATHS narrows the suite step to other test paths (for working on the gate itself).
# Scratch space (pytest base directories, caches) goes under $TMPDIR, one directory
# per run, removed at the end. Environment knobs: CHECK_QUIET_LOAD (largest 1-minute
# load average accepted before the soak, default half the cores), CHECK_QUIET_WAIT (seconds to wait
# for it, default 600).
#
# Status: 0 passed, 1 failed, 2 usage or environment error, 75 the machine was not
# quiet enough for the soak. The last line of the output is always `exit=N`.

set -u
export PYTHONDONTWRITEBYTECODE=1

ROOT=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
TIER=""
PYTHON_FLOOR=3.12.3
PYTHON_LATEST=3.15
FLOOR_REQUEST="${PYTHON312_MIN:-$PYTHON_FLOOR}"
LATEST_REQUEST="${PYTHON_NEWEST:-$PYTHON_LATEST}"
COMPAT_VERSIONS=("$PYTHON_FLOOR" 3.13 3.14 "$PYTHON_LATEST")
RELEASE_VERSIONS=("$PYTHON_FLOOR" "$PYTHON_LATEST")
declare -A INTERPRETERS=()
WORKERS=""
RUN=""
TEST_PATHS=(tests packages/awere-sdk/tests)
QUIET_LOAD="${CHECK_QUIET_LOAD:-$(( $(nproc) / 2 ))}"
QUIET_WAIT="${CHECK_QUIET_WAIT:-600}"
EXIT_BUSY=75
LOAD_SENSITIVE=()
STEP_LINES=()

say() { printf '== %s\n' "$*"; }
usage() { sed -n '2,/^set -u/{ /^set -u/d; s/^# \{0,1\}//p; }' "${BASH_SOURCE[0]}"; }
uvrun() { uv run --frozen "$@"; }

# Run one named step and record its duration; the step's status is returned.
step() {
    local name=$1 start end step_status=0
    shift
    say "$name"
    start=$SECONDS
    "$@" || step_status=$?
    end=$SECONDS
    STEP_LINES+=("$(printf '%-34s %5ds  %s' "$name" $((end - start)) "$([ "$step_status" -eq 0 ] && echo ok || echo "FAILED ($step_status)")")")
    return "$step_status"
}

free_cpus() {
    local cores load
    cores=$(nproc)
    load=$(cut -d' ' -f1 /proc/loadavg)
    awk -v c="$cores" -v l="$load" 'BEGIN { f = c - l; printf "%d", (f < 0 ? 0 : f) }'
}

choose_workers() {
    local cpus mem_gib n
    cpus=$(free_cpus)
    mem_gib=$(awk '/^MemAvailable:/ { printf "%d", $2 / 1048576 }' /proc/meminfo)
    n=$cpus
    [ "$mem_gib" -lt "$n" ] && n=$mem_gib
    [ "$n" -lt 2 ] && n=2
    [ "$n" -gt 8 ] && n=8
    printf 'workers: %s (free cpus %s = %s cores - load %s; available memory %s GiB at about 1 GiB a worker)\n' \
        "$n" "$cpus" "$(nproc)" "$(cut -d' ' -f1 /proc/loadavg)" "$mem_gib" >&2
    printf '%s' "$n"
}

check_layering() {
    local found=0
    if grep -rn "awere_sdk\|awere-sdk" src/awere; then
        echo "layering: src/awere mentions the SDK"
        found=1
    fi
    if grep -rnE "^\s*(from|import) awere(\.|\s|$)" packages/awere-sdk/src; then
        echo "layering: the SDK imports awere"
        found=1
    fi
    return $found
}

# Ignore the project's .venv, but keep bytecode and caches out of the source tree.
hygiene() {
    local found
    found=$(find . \( -path ./.git -o -path ./.venv \) -prune -o \( -name .venv -o -name '*.pyc' -o -name __pycache__ \
        -o -name .pytest_cache -o -name .ruff_cache -o -name .mypy_cache -o -name .ty_cache \) -print | head -10)
    if [ -n "$found" ]; then
        echo "hygiene: environment, bytecode or cache in the checkout (delete it):"
        echo "$found"
        return 1
    fi
}

# Failure ids ("FAILED id - reason" and "ERROR id" lines of pytest's -rfE summary).
failed_ids() {
    sed -n -E 's/^(FAILED|ERROR) ([^ ]+).*/\2/p' "$1" | sort -u
}

# pytest with the options every tier shares. Drop passing test paths at teardown
# so their fixtures do not build up across the gate.
pytest_run() {
    local label=$1 log=$2
    shift 2
    local status=0
    uvrun "${PYTEST_GROUP[@]}" pytest -q --tb=short -rfEs \
        -o cache_dir="$RUN/cache" -o tmp_path_retention_policy=failed \
        --basetemp="$RUN/base-$label" "$@" 2>&1 | tee "$log"
    status=${PIPESTATUS[0]}
    if grep -Eq '^SKIPPED .*gate dependency missing:' "$log"; then
        echo "a test skipped because a required gate dependency was unavailable"
        return 2
    fi
    return "$status"
}

# The full suite in parallel; a failure is rerun once serially.
suite() {
    local workers=$1 first_log="$RUN/parallel.log" rerun_log="$RUN/serial.log"
    local parallel_status=0 rerun_status=0 marked_status=0
    local selection="${2:-not soak}"
    pytest_run suite "$first_log" -n "$workers" --timeout=600 -m "($selection) and not serial" "${TEST_PATHS[@]}" || parallel_status=$?
    # Only pytest's ordinary test-failure status (1) can be load-sensitive. An interruption
    # (2), internal error (3), usage error (4) or "no tests" (5) means the suite did not
    # complete, so it is never rescued by a serial rerun of the cached failures.
    if [ "$parallel_status" -ne 0 ] && [ "$parallel_status" -ne 1 ]; then
        echo "the parallel run did not complete (pytest status $parallel_status: not a test failure); no rerun"
        return "$parallel_status"
    fi
    if [ "$parallel_status" -eq 1 ]; then
        say "failed in parallel (status $parallel_status); rerunning the failures once, serially"
        # Pytest clears the previous base directory. The failure cache is separate.
        pytest_run suite "$rerun_log" --timeout=600 --lf --lfnf none -m "$selection" "${TEST_PATHS[@]}" || rerun_status=$?
        if [ "$rerun_status" -eq 0 ]; then
            if [ -z "$(failed_ids "$first_log")" ]; then
                echo "the parallel run failed without a test failure (status $parallel_status)"
                return 1
            fi
            mapfile -O "${#LOAD_SENSITIVE[@]}" -t LOAD_SENSITIVE < <(failed_ids "$first_log")
        else
            if [ "$rerun_status" -ne 1 ]; then
                echo "the serial rerun did not complete (pytest status $rerun_status)"
                return 1
            fi
            echo "failed serially too (status $rerun_status): a real failure"
            # Tests that failed in parallel and pass serially are still load-sensitive.
            if [ -n "$(failed_ids "$rerun_log")" ]; then
                comm -23 <(failed_ids "$first_log") <(failed_ids "$rerun_log") >"$RUN/sensitive.txt"
                mapfile -O "${#LOAD_SENSITIVE[@]}" -t LOAD_SENSITIVE <"$RUN/sensitive.txt"
            fi
            return 1
        fi
    fi
    # Tests marked `serial` cannot share the machine; they run after the parallel part.
    if grep -rqE 'mark\.serial|pytestmark.*serial' "${TEST_PATHS[@]}" --include='*.py'; then
        pytest_run marked "$RUN/marked.log" --timeout=600 -m "($selection) and serial" "${TEST_PATHS[@]}" || marked_status=$?
        # A serial test may belong to a different CI tier.
        [ "$marked_status" -eq 5 ] && [ "$#" -eq 2 ] && return 0
        return "$marked_status"
    fi
}

# The independent verifier (packages/awere-verify): its own suite, with its
# own pytest configuration and its import hook that refuses the runtime, and its run
# over the spec's vectors. Its test configuration and import guard apply even when
# the workspace environment contains the runtime. The runtime's corpus test
# (tests/integration/test_independent_verifier.py) runs it as a program in the suite.
verifier_suite() {
    if [ "$#" -eq 0 ]; then set -- packages/awere-verify/tests; fi
    uvrun python -m pytest -q --tb=short -rfE -c packages/awere-verify/pyproject.toml \
        --rootdir packages/awere-verify -o cache_dir="$RUN/cache-verify" \
        --basetemp="$RUN/base-verify" "$@"
}

verifier_vectors() { PYTHONPATH=packages/awere-verify/src uvrun python -m awere_verify --vectors spec; }

verifier_checks() {
    step "verifier suite" verifier_suite || return 1
    step "verifier vectors" verifier_vectors
}

static_checks() {
    step "hygiene (before)" hygiene || return 1
    step "ruff check" uvrun ruff check --no-cache . || return 1
    step "ruff format --check" uvrun ruff format --check --no-cache . || return 1
    step "ty check" uvrun ty check
}

fast_gate() {
    [ -n "${CHECK_PATHS:-}" ] || TEST_PATHS=(tests/unit)
    static_checks || return 1
    step "unit tier ($WORKERS workers)" suite "$WORKERS" || return 1
    step "hygiene (after)" hygiene || return 1
}

default_suite() {
    step "recorded documentation versions" uvrun python tools/bump_version.py --check-recordings || return 1
    static_checks || return 1
    step "layering" check_layering || return 1
    verifier_checks || return 1
    step "suite ($WORKERS workers)" suite "$WORKERS" || return 1
}

branch_gate() {
    default_suite || return 1
    compatibility_matrix || return "$?"
    step "hygiene (after)" hygiene
}

wait_until_quiet() {
    local waited=0 load
    while :; do
        load=$(cut -d' ' -f1 /proc/loadavg)
        if awk -v l="$load" -v m="$QUIET_LOAD" 'BEGIN { exit !(l <= m) }'; then
            echo "machine is quiet: load average $load (limit $QUIET_LOAD)"
            return 0
        fi
        if [ "$waited" -ge "$QUIET_WAIT" ]; then
            echo "the machine is busy: load average $load stayed above $QUIET_LOAD for ${QUIET_WAIT}s;" \
                "not running the soak under load (rerun when it is quiet)"
            return $EXIT_BUSY
        fi
        echo "waiting for a quiet machine: load average $load, limit $QUIET_LOAD (${waited}s of ${QUIET_WAIT}s)"
        sleep 15
        waited=$((waited + 15))
    done
}

soak() { pytest_run soak "$RUN/soak.log" -m soak tests; }

# Every release must pass the probe suite of S9 9.16.1 in a real sandbox. A refusal (no
# bubblewrap here) fails the tier. Use tools/apptainer_verify.sh on an Apptainer host.
containment() { uvrun awere containment check --level L2; }

compatibility_tests() {
    verifier_suite \
        packages/awere-verify/tests/test_package_limits.py \
        packages/awere-verify/tests/test_exports.py::test_usage_messages \
        packages/awere-verify/tests/test_exports.py::test_cli_stays_plain_with_colour_overrides || return "$?"
    pytest_run compatibility "$RUN/compatibility.log" -n "$WORKERS" --timeout=600 \
        tests/unit/test_import_limits.py \
        tests/unit/test_release.py::test_install_limits_are_engineering_refusals \
        tests/unit/test_cli_contract.py \
        tests/unit/test_probe_program.py::test_a_crash_is_judged_by_where_it_goes_and_the_limit_that_holds_it \
        tests/unit/test_probe_program.py::test_the_probe_program_names_only_what_this_interpreter_has \
        tests/unit/test_sandbox_planning.py::test_limits_rechecked_before_cache \
        tests/integration/test_experiment_export_2.py::test_nested_package_budget_is_engineering_refusal \
        tests/integration/test_package_bundles_run.py::test_an_sdk_host_uses_the_python3_on_the_callers_path \
        packages/awere-sdk/tests/test_authoring.py::test_the_sdk_reports_the_interpreter_when_python_is_below_the_floor \
        tests/integration/test_public_documentation.py::test_cli_reference_is_complete_and_current
}

on_python() {
    local version=$1
    shift
    local RUN="$RUN/python-$version"
    mkdir "$RUN" || return 2
    # Export both settings for uv subprocesses started by the tests too.
    local -x UV_PYTHON="${INTERPRETERS[$version]}" UV_PROJECT_ENVIRONMENT="$RUN/venv"
    uvrun python -c '
import platform
import sys

expected = tuple(map(int, sys.argv[1].split(".")))
actual = platform.python_version()
if sys.version_info[:len(expected)] != expected:
    sys.exit(f"expected Python {sys.argv[1]}, got {actual}")
print(f"Python {actual}")
' "$version" || return "$?"
    "$@"
}

compatibility_matrix() {
    local version
    for version in "${COMPAT_VERSIONS[@]}"; do
        step "compatibility on Python $version" on_python "$version" compatibility_tests || return "$?"
    done
}

release_suites() {
    step "verifier suite on Python $1" verifier_suite || return "$?"
    step "suite on Python $1 ($WORKERS workers)" suite "$WORKERS"
}

release_gate() {
    default_suite || return 1
    local version
    for version in "${RELEASE_VERSIONS[@]}"; do
        on_python "$version" release_suites "$version" || return "$?"
    done
    step "containment (probe suite)" containment || return 1
    step "quiet machine" wait_until_quiet || return "$?"
    step "soak (serial)" soak || return 1
    step "hygiene (release)" hygiene || return 1
}

named_step() {
    case "$1" in
        lint)
            step "lockfile" uv lock --check &&
                static_checks && step "layering" check_layering &&
                step "hygiene (after)" hygiene ;;
        unit)
            step "unit tier ($WORKERS workers)" suite "$WORKERS" \
                "not integration and not conformance and not release and not slow and not soak" ;;
        integration)
            step "integration tier ($WORKERS workers)" suite "$WORKERS" \
                "(integration or conformance or slow) and not release and not soak" ;;
        verifier) verifier_checks ;;
        python-compat) compatibility_matrix ;;
        release-tests)
            step "recorded documentation versions" uvrun python tools/bump_version.py --check-recordings &&
                step "release tests" suite "$WORKERS" "release and not soak" ;;
        docs) step "landing session replay" pytest_run docs "$RUN/docs.log" \
            --timeout=600 tests/docs/test_explorer.py::test_explorer_recording ;;
        containment) step "containment (probe suite)" containment ;;
        *) echo "unknown step: $1" >&2; usage >&2; return 2 ;;
    esac
}

main() {
    local selected_step=""
    local -a PYTEST_GROUP=()
    if [ "${1:-}" = step ]; then
        selected_step="${2:-}"
        [ -n "$selected_step" ] || { usage >&2; return 2; }
        TIER=step
        shift 2
    fi
    while [ $# -gt 0 ]; do
        case $1 in
            fast | branch | release)
                [ -z "$selected_step" ] || { usage >&2; return 2; }
                TIER=$1 ;;
            --python-newest | --python-min | --workers)
                [ -n "${2:-}" ] && [[ "$2" != -* ]] || { echo "$1 requires a value" >&2; return 2; }
                case "$1" in
                    --python-newest) LATEST_REQUEST=$2 ;;
                    --python-min) FLOOR_REQUEST=$2 ;;
                    --workers) WORKERS=$2 ;;
                esac
                shift ;;
            -h | --help) usage; return 0 ;;
            *) echo "unknown argument: $1" >&2; usage >&2; return 2 ;;
        esac
        shift
    done
    [ -n "$TIER" ] || { usage >&2; return 2; }
    if [ "$selected_step" = layering ]; then
        cd "$ROOT" && check_layering
        return $?
    fi
    case "$TIER:$selected_step" in
        branch: | release: | step:release-tests | step:docs) PYTEST_GROUP=(--group docs) ;;
    esac
    if [ -n "${CHECK_PATHS:-}" ]; then
        read -r -a TEST_PATHS <<<"$CHECK_PATHS"
        [ -n "${TEST_PATHS[0]:-}" ] || { echo "CHECK_PATHS must name at least one test path" >&2; return 2; }
    fi
    command -v uv >/dev/null || { echo "uv is not on PATH" >&2; return 2; }
    local versions=() version request
    if [[ "$TIER" == branch || "$selected_step" == python-compat ]]; then
        versions=("${COMPAT_VERSIONS[@]}")
    elif [[ "$TIER" == release ]]; then
        versions=("${RELEASE_VERSIONS[@]}")
    fi
    for version in "${versions[@]}"; do
        case "$version" in
            "$PYTHON_FLOOR") request=$FLOOR_REQUEST ;;
            "$PYTHON_LATEST") request=$LATEST_REQUEST ;;
            *) request=$version ;;
        esac
        INTERPRETERS["$version"]=$(uv python find --no-project --no-python-downloads "$request") || return 2
    done

    local scratch default_scratch=~/.cache project_environment
    scratch=$(cd -- "${TMPDIR:-${XDG_CACHE_HOME:-$default_scratch}}" && pwd -P) || return 2
    case $scratch/ in "$ROOT"/*) echo "TMPDIR must be outside the checkout" >&2; return 2 ;; esac
    cd "$ROOT" || return 2
    project_environment=$(realpath -m -- "${UV_PROJECT_ENVIRONMENT:-.venv}") || return 2
    case $project_environment/ in
        "$ROOT/.venv/") ;;
        "$ROOT"/*) echo "UV_PROJECT_ENVIRONMENT must be .venv or outside the checkout" >&2; return 2 ;;
    esac
    export TMPDIR="$scratch"
    RUN=$(mktemp -d "$scratch/chk.XXXXXX") || return 2
    trap 'chmod -R u+rwX "$RUN" 2>/dev/null; rm -rf "$RUN"' EXIT
    # Every temporary file of the run's processes lands in the run directory, which the trap
    # removes, so test workers that are killed leave nothing behind in the shared TMPDIR.
    mkdir "$RUN/t" || return 2
    export TMPDIR="$RUN/t"
    if [ "$TIER" = step ]; then
        say "step $selected_step in $ROOT (scratch $RUN)"
    else
        say "tier $TIER in $ROOT (scratch $RUN)"
    fi
    if [ -n "$WORKERS" ]; then
        echo "workers: $WORKERS (given)"
    else
        WORKERS=$(choose_workers)
    fi

    local gate_status=0
    if [ "$TIER" = step ]; then
        named_step "$selected_step" || gate_status=$?
    else
        "${TIER}_gate" || gate_status=$?
    fi

    echo
    say "steps"
    [ -z "${STEP_LINES[0]:-}" ] || printf '%s\n' "${STEP_LINES[@]}"
    if [ -n "${LOAD_SENSITIVE[0]:-}" ]; then
        echo
        echo "LOAD-SENSITIVE: failed in parallel, passed when rerun serially (fix these tests):"
        printf '  %s\n' "${LOAD_SENSITIVE[@]}"
    fi
    return "$gate_status"
}

exit_status=0
main "$@" || exit_status=$?
# The scratch directory is removed by the EXIT trap; the status is the last line printed.
echo "exit=$exit_status"
exit "$exit_status"
