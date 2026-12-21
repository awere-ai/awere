"""Refusal codes and guidance for experiment indexes and run specs."""

import re
from pathlib import Path

import pytest

from awere import runs
from awere.base.canonical import canonical_bytes
from awere.base.refusal import Refused
from awere.experiment.index import parse_index
from tests.support.lock_fixtures import ZERO, run_spec

pytestmark = pytest.mark.integration


def test_index_refuses_reserved_component_name(tmp_path: Path) -> None:
    doc = {
        "format": "awere.experiment-index",
        "version": 1,
        "components": [
            {"name": "awere.demo.reader", "version": "1.0.0", "digest": ZERO}
        ],
        "data": [],
    }
    with pytest.raises(Refused, match="reserved") as refused:
        parse_index(tmp_path, canonical_bytes(doc))
    assert refused.value.refusal.code == "component_name_reserved"
    assert refused.value.refusal.pointer == "/components/0/name"


def test_run_spec_unsupported_version_has_authoring_fix() -> None:
    with pytest.raises(Refused) as refused:
        runs.read_spec(canonical_bytes(run_spec({}, version=0)))
    item = refused.value.refusal
    assert item.code == "version_unsupported"
    assert item.pointer == "/version"
    assert re.search(r"\bawere\.run-spec version 1\b", item.fix)
    assert re.search(r"\bS6A\b", item.fix)
