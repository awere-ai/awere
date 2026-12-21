"""Configuration handover with no sockets or confinement required (Architecture §7, Mediator processes and record release)."""

from __future__ import annotations

import json
import sys

import pytest

from awere.network.confine import Role
from awere.network.mediator import Mediator
from awere.network.table import RouteTable


@pytest.mark.integration
@pytest.mark.timeout(15)
@pytest.mark.parametrize("behavior", ["read", "exit", "ignore"])
def test_a_large_configuration_does_not_depend_on_the_child_reading(
    behavior: str,
) -> None:
    roots = "certificate snapshot\n" * (1 << 18)
    code = {
        "read": (
            "import json, os, sys; "
            "document = json.load(os.fdopen(int(sys.argv[1]))); "
            f"assert document['roots'] == 'certificate snapshot\\n' * {1 << 18}"
        ),
        "exit": "import sys; sys.exit(3)",
        "ignore": "import time; time.sleep(60)",
    }[behavior]
    running = Mediator(
        RouteTable(()),
        programs={Role.PARSING: [sys.executable, "-I", "-B", "-c", code]},
    )
    try:
        running._spawn(Role.PARSING, json.dumps({"roots": roots}).encode(), [])
        process = running.processes[Role.PARSING]
        if behavior == "ignore":
            assert process.poll() is None
        else:
            assert process.wait(10) == (3 if behavior == "exit" else 0)
    finally:
        for process in running.processes.values():
            if process.poll() is None:
                process.kill()
        running.shutdown()
