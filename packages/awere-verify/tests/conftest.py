"""Test setup: the runtime cannot be imported; the spec's vectors are read as data."""

import os
import sys
from pathlib import Path

import pytest

RUNTIME = {"awere", "awere_sdk", "awere_toolkits"}


class RefuseRuntime:
    """An import hook that refuses the reference implementation."""

    def find_spec(self, name, path=None, target=None):
        if name.split(".")[0] in RUNTIME:
            raise ImportError(
                f"{name}: the independent verifier must not import the runtime"
            )
        return None


assert not RUNTIME & {m.split(".")[0] for m in sys.modules}, (
    "the runtime is already imported"
)
sys.meta_path.insert(0, RefuseRuntime())

SPEC = Path(
    os.environ.get("AWERE_SPEC_DIR", Path(__file__).resolve().parents[3] / "spec")
)
VECTORS = SPEC / "vectors"
EXPORTS = VECTORS / "exports"


@pytest.fixture
def spec_dir():
    return SPEC
