"""A derive records every placement and refuses injections into ended targets
(S7B 7B.7, S10 10.8.1, S4 4.11.3)."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from awere.attempt.changes import ChangeError, change_state, placed_changes
from awere.attempt.specdoc import spec_from_document

VECTORS = Path(__file__).resolve().parents[2] / "spec" / "vectors" / "derive-1.json"


def _case(name: str) -> dict[str, Any]:
    cases = json.loads(VECTORS.read_text(encoding="utf-8"))["cases"]
    return next(case["input"] for case in cases if case["name"] == name)


@pytest.mark.parametrize("name", ["inject-earliest", "ordered-changes"])
def test_an_inject_without_at_is_recorded_with_its_placement(name: str) -> None:
    value = _case(name)
    spec = spec_from_document(value["spec"])
    state, recorded = placed_changes(
        spec, value["state"], value["change_set"], value["timebase"]
    )
    for given, written in zip(value["change_set"], recorded, strict=True):
        if given["kind"] == "inject":
            assert "at" not in given and isinstance(written["at"], str)
        else:
            assert written == given
    # The recorded set places every change where the defaulted one did.
    assert change_state(spec, value["state"], recorded, value["timebase"]) == state


def test_an_injection_into_an_ended_instance_is_refused() -> None:
    value = _case("inject-earliest")
    target = value["change_set"][0]["instance"]
    state = copy.deepcopy(value["state"])
    state["components"][target]["status"] = "ended"
    with pytest.raises(ChangeError) as caught:
        change_state(
            spec_from_document(value["spec"]),
            state,
            value["change_set"],
            value["timebase"],
        )
    assert caught.value.code == "instance_not_live"


def test_replace_earlier_injection_is_validated_on_its_port() -> None:
    from fractions import Fraction

    from awere.attempt import preparation
    from awere.attempt.changes import Inject, ReplacePending
    from awere.attempt.fold import Fold
    from awere.base.refusal import Refused
    from awere.schedule.model import ComponentDecl, ScheduleSpec

    spec = ScheduleSpec((ComponentDecl("A"),))
    state = Fold.fresh(spec, {}).state()

    def check(instance: str, group: str | None, port: str, value: object) -> object:
        assert (instance, group, port) == ("A", None, "in")
        if type(value) is not int:
            raise preparation.ValueRefused("", "integer required")
        return value + 1

    changes = [
        Inject("A", "in", 1, Fraction(3)),
        ReplacePending("in:3.0:awere:change-0:A:in", value="bad", replace_value=True),
    ]
    with pytest.raises(Refused, match="change_value_invalid"):
        preparation._placed_changes(spec, state, changes, 1, check)
    changes[1] = ReplacePending(
        "in:3.0:awere:change-0:A:in", value=3, replace_value=True
    )
    changed, recorded = preparation._placed_changes(spec, state, changes, 1, check)
    assert [entry["value"] for entry in recorded] == [2, 4]
    assert changed == change_state(spec, state, recorded, 1)
