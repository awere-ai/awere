#!/usr/bin/env bash
# Build the stage (src/awere/sandbox/stage/stage.c) into its shipped program, or into the
# file given as the first argument. tests/unit/test_sandbox_stage.py rebuilds it with this
# script and compares bytes when the compiler is the one named in stage/COMPILER.
set -eu
ROOT=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
DIRECTORY="$ROOT/src/awere/sandbox/stage"
TARGET="${1:-$DIRECTORY/stage.elf}"
gcc -static -nostdlib -ffreestanding -fno-stack-protector -fno-pie -no-pie \
    -fcf-protection=none -fno-asynchronous-unwind-tables -O2 -s \
    -Wl,--build-id=none -Wl,-z,noexecstack -Wl,-z,noseparate-code \
    -o "$TARGET" "$DIRECTORY/stage.c"
if [ $# -eq 0 ]; then gcc --version | head -n 1 >"$DIRECTORY/COMPILER"; fi
