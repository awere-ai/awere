import re
import sys

import pytest

from awere_sdk._authoring._colour import Colour
from awere_sdk._authoring.build import describe_report


@pytest.mark.parametrize(
    ("code", "sentence"),
    [
        (
            "snapshot_off",
            "for 2 Continuable: put everything the future depends on in the snapshot,"
            " set restorable = True and pass the snapshot checks",
        ),
        (
            "duration_not_declared",
            "for 3 Deterministic: use declared durations and pass the determinism checks",
        ),
        (
            "not_deterministic",
            "for 3 Deterministic: declare deterministic = True and pass the determinism"
            " check (Guide › Time in components: Randomness)",
        ),
    ],
)
def test_class_advice_depends_on_the_code(code: str, sentence: str) -> None:
    grade = {"summary": "grade", "next_step_code": code, "next_step": "Reworded advice"}
    document = {"ok": True, "report": {"grades": {"subject": grade}}}
    assert describe_report(document)[-2] == sentence


def test_unknown_advice_code_keeps_the_framework_sentence() -> None:
    sentence = 'set "snapshot": true in the manifest'
    grade = {
        "summary": "grade",
        "next_step_code": "future_advice",
        "next_step": sentence,
    }
    document = {"ok": True, "report": {"grades": {"subject": grade}}}
    assert describe_report(document)[-2] == sentence


def test_report_colours_status_fields_and_escapes_a_relayed_message(monkeypatch):
    digest = "sha256:" + "a" * 64
    message = "\x1b[33mnote:\x1b[0m failed to read failed.json"
    document = {
        "ok": False,
        "package_digest": digest,
        "report": {
            "grades": {
                "subject": {
                    "name": "none",
                    "untested": [],
                    "summary": "none (conformance failed)",
                    "next_step": "for 1 Recorded: fix the failed checks",
                }
            },
            "results": [
                {"status": "pass", "check": "declarations"},
                {"status": "skip", "check": "lookahead"},
                {"status": "fail", "check": "run", "message": message},
            ],
        },
    }
    plain = describe_report(document, verbose=True)
    monkeypatch.setenv("FORCE_COLOR", "1")
    monkeypatch.delenv("NO_COLOR", raising=False)
    coloured = describe_report(
        document, verbose=True, colour=Colour.for_stream(sys.stdout)
    )
    escaped = r"\x1b[33mnote:\x1b[0m failed to read failed.json"
    assert plain[2] == f"FAIL run: {escaped}"
    assert coloured[:3] == [
        "\x1b[32mPASS\x1b[0m declarations",
        "\x1b[33mSKIP\x1b[0m lookahead",
        f"\x1b[31mFAIL\x1b[0m run: {escaped}",
    ]
    assert f"package digest \x1b[2m{digest}\x1b[0m" in coloured
    assert coloured[-3:-1] == [
        "grade: none (conformance failed)",
        "for 1 Recorded: fix the failed checks",
    ]
    assert coloured[-1] == "\x1b[31mfailed\x1b[0m"
    assert [re.sub(r"\x1b\[\d+m", "", line) for line in coloured] == [
        re.sub(r"\x1b\[\d+m", "", line) for line in plain
    ]
