#!/usr/bin/env bash
source "$(dirname -- "$0")/common.sh"
capture version <<'SH0'
# --8<-- [start:version]
awere --version
# --8<-- [end:version]
SH0
