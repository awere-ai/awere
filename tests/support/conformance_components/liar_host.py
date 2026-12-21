"""A host program whose `hello` claims more than the manifest says (for the suite's tests).

``python liar_host.py LIE BOOTSTRAP`` runs the Python SDK host with one declaration
changed on the wire: ``lookahead`` states 0, ``snapshot`` states false. The host runs
the SDK of the bundle the bootstrap names (the SDK host refuses one loaded from
elsewhere), so the bundle goes first on the import path before `awere_sdk` is imported.
"""

from __future__ import annotations

import dataclasses
import json
import sys
from pathlib import Path
from typing import Any


def main() -> int:
    lie, bootstrap = sys.argv[1], sys.argv[2]
    sys.path.insert(0, json.loads(Path(bootstrap).read_bytes())["bundle"])
    from awere_sdk import host

    original = host.declarations

    def declarations(component: Any, timebase: int) -> Any:
        honest = original(component, timebase)
        if lie == "lookahead":
            return dataclasses.replace(honest, lookahead=0)
        return dataclasses.replace(honest, snapshot=not honest.snapshot)

    setattr(host, "declarations", declarations)
    return host.main([bootstrap])


if __name__ == "__main__":
    raise SystemExit(main())
