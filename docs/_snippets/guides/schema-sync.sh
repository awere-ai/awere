#!/usr/bin/env bash
set -eu

awere-sdk example turn-based partner
awere-sdk pack partner/turn-based
awere-sdk init demo --publisher bob
cd demo

# --8<-- [start:sync]
awere-sdk schema sync turn-based.observation@1.0 --from ../partner/turn-based/build --cache ../cache
# --8<-- [end:sync]

# --8<-- [start:check]
awere-sdk schema sync --check --cache ../cache
# --8<-- [end:check]
