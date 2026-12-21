"""The `awere` command line, AWERE's experimenter interface (spec S11).

    awere init [DIR] [--from FILE] [--name N] [--description D]
    awere list -e DIR
    awere run SPEC -e DIR [--name NAME] [--seed N] [--credential ID=ENV]... [--commands FILE] [--plan]
    awere rerun RUN -e DIR [--name NAME] [--key ENV] [--credential ID=ENV]... [--plan]
    awere restore RUN -e DIR CHECKPOINT [--changes FILE] [--credential ID=ENV]... [--plan]
    awere derive RUN -e DIR [CHECKPOINT] [--changes FILE] [--name NAME] [--key ENV] [--plan]
    awere install PACKAGE -e DIR
    awere import FILE -e DIR [--key ENV]
    awere export run RUN -e DIR --out FILE [--key ENV] [--allow-unencrypted]
    awere export checkpoint RUN CHECKPOINT -e DIR --out FILE [--key ENV] [--source-key ENV]
    awere gc -e DIR [--confirm]
    awere read summary|checkpoints|checkpoint|trajectory|records|evidence|object (RUN -e DIR | --path P)
    awere read lineage RUN -e DIR
    awere schema check|validate ...
    awere component init|pack|check ...
    awere protocol check ...
    awere add spec|change NAME FILE
    awere show spec|change NAME
    awere install IMAGE
    awere remove KIND NAME...

Commands offer `--json` (one document) or, for streams, `--jsonl`.
Without `-e`, discover the nearest .awere above the current directory.
Exit status: 0 succeeded; 1 failed, stopped or held (conformance: a check failed); 2 refused
(stopped/why/fix and a stable code); 64 usage; 70 internal error; 130 interrupted.
`main(argv)` returns the status.
"""

from __future__ import annotations

from awere.cli.entry import main

__all__ = ["main"]
