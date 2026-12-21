"""Verify the RFC 9485 mapping against the published S3 match vectors."""

import json
from pathlib import Path

import pytest

from awere_verify import iregexp

VECTORS = Path(__file__).resolve().parents[3] / "spec" / "vectors" / "schema-1.json"
MATCH_CASES = [
    case
    for case in json.loads(VECTORS.read_bytes())["cases"]
    if case["input"]["kind"] == "match"
]


@pytest.mark.parametrize("case", MATCH_CASES, ids=lambda case: case["name"])
def test_iregexp_matches_s3_vector(case):
    source, expected = case["input"], case["expected"]
    if "error" in expected:
        with pytest.raises(ValueError):
            iregexp.parse(source["pattern"])
    else:
        pattern = iregexp.parse(source["pattern"])
        assert iregexp.fullmatch(pattern, source["value"]) is expected["ok"]


def test_overlapping_repetitions_do_not_backtrack():
    pattern = iregexp.parse("(a|aa)*b")
    assert not iregexp.fullmatch(pattern, "a" * 10000)
