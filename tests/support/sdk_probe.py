"""The Python SDK's host and its probe component, which the framework's tests use as a
host under test for the protocol conformance suite (the SDK is a development dependency
of the tests only).

`SDK_PROBE` is the probe's code directory as `awere-sdk probe DIR` writes it (the
`awere-host` launcher, the SDK runtime and `awere_probe.py`), made once per process;
`SDK_HOST` is its launcher.
"""

from __future__ import annotations

import atexit
import shutil
import tempfile
from pathlib import Path
from typing import Any

from awere_sdk._authoring.cli import write_probe

from awere.protocol_conformance import HostSetup


def _probe() -> Path:
    base = Path(tempfile.mkdtemp(prefix="awere-sdk-probe-"))
    atexit.register(shutil.rmtree, base, True)
    return write_probe(base / "probe")


SDK_PROBE = _probe()
"""The code directory of the SDK's probe component (`awere_probe:Probe`)."""
SDK_HOST: tuple[str, ...] = (str(SDK_PROBE / "awere-host"),)
"""The SDK's host program: the probe's launcher, which runs the bundle's SDK."""


def sdk_setup(**options: Any) -> HostSetup:
    """The SDK host serving the SDK's probe."""
    return HostSetup(command=SDK_HOST, bundle=SDK_PROBE, **options)
