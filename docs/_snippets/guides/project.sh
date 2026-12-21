#!/usr/bin/env bash
set -eu

# --8<-- [start:project]
awere-sdk example meeting study
cd study
awere-sdk pack meeting
awere install meeting/build/
awere list components
# --8<-- [end:project]

# --8<-- [start:plan]
awere run meeting-setup --plan
awere run drafts/meeting-setup.json --save my-setup
# --8<-- [end:plan]

# --8<-- [start:input]
awere read spec my-setup
awere add spec recovered-setup --from-run my-setup
awere list specs
# --8<-- [end:input]

# --8<-- [start:change]
awere add change variant drafts/ben-forgets.json
awere show change variant
# --8<-- [end:change]

# --8<-- [start:continue]
awere restore my-setup cp-1-1
awere derive my-setup cp-1-1 -c variant
awere rerun my-setup --name second-try
# --8<-- [end:continue]
awere add change recovered-change --from-run variant

# --8<-- [start:read]
awere read summary my-setup
awere read checkpoints my-setup
awere read evidence my-setup --jsonl
awere read spec variant
# --8<-- [end:read]

# --8<-- [start:exchange]
awere export run my-setup -o ../my-setup.awere-run
awere export run variant -o ../variant.awere-run
awere export experiment -o ../study.awere-exp
awere init ../copy --from ../study.awere-exp
# --8<-- [end:exchange]

# --8<-- [start:verify]
awere-verify ../variant.awere-run --source ../my-setup.awere-run
awere-verify ../study.awere-exp
# --8<-- [end:verify]

# --8<-- [start:gc]
awere gc
# --8<-- [end:gc]
