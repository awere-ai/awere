#!/usr/bin/env bash
set -euo pipefail

session_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
stage=${0##*/}
stage=${stage%.sh}

tutorial_cli() {
    if [[ -n ${AWERE_TUTORIAL_FORCE_COLOR:-} ]]; then
        env -u NO_COLOR FORCE_COLOR=1 "$@"
    else
        command "$@"
    fi
}
export -f tutorial_cli

awere-sdk() {
    tutorial_cli awere-sdk "$@" --awere "$AWERE_TUTORIAL_AWERE"
}
export -f awere-sdk

capture() {
    local name=$1 status=${2:-0} expected=${3:-} actual=0 output raw commands
    output=$AWERE_TUTORIAL_OUTPUT/$stage-$name.txt
    commands=$(cat)
    if [[ -n ${AWERE_TUTORIAL_COLOURS:-} ]]; then
        raw=${output%.txt}.ansi
        AWERE_TUTORIAL_FORCE_COLOR=1 bash -euo pipefail -c "$commands" \
            </dev/null > "$raw" 2>&1 || actual=$?
        sed -E $'s/\033\\[[0-9;]*m//g' "$raw" > "$output"
        if cmp -s "$raw" "$output"; then
            rm "$raw"
        fi
    else
        bash -euo pipefail -c "$commands" </dev/null > "$output" 2>&1 || actual=$?
    fi
    if [[ $actual != "$status" ]] || {
        [[ -n $expected ]] && ! grep -Fq -- "$expected" "$output"; }; then
        printf 'Tutorial %s (%s): expected exit %s and %s, got %s\n' \
            "$stage" "$name" "$status" "$expected" "$actual" >&2
        cat "$output" >&2
        exit 1
    fi
}

edit() {
    python "$session_dir/edit.py" "$@" >> "$AWERE_TUTORIAL_OUTPUT/$stage-edit-lines.txt"
}

awere() {
    local -a backend=()
    if [[ -n ${AWERE_TUTORIAL_BACKEND:-} ]]; then
        case "$1" in
            run|rerun|containment) backend=(--backend "$AWERE_TUTORIAL_BACKEND") ;;
        esac
    fi
    tutorial_cli awere "$@" "${backend[@]}"
}
export -f awere
