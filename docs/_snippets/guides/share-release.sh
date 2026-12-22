#!/usr/bin/env bash
set -eu

awere-sdk example meeting sender
awere-sdk pack sender/meeting

# --8<-- [start:publish]
tar -czf meeting.tar.gz -C sender/meeting build
awere release check sender/meeting/build
# --8<-- [end:publish]

awere init receiver

# --8<-- [start:receive]
tar -xzf meeting.tar.gz -C receiver
awere release check receiver/build
# --8<-- [end:receive]

# --8<-- [start:install]
awere install receiver/build -e receiver
# --8<-- [end:install]
