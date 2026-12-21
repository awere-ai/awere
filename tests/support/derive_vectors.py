"""Generate the pure derive vectors of S7 7.11.6 and S7B."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, cast

from awere.attempt.changes import ChangeError, change_state
from awere.attempt.fold import Fold, state_digest
from awere.attempt.specdoc import spec_document, spec_from_document
from awere.schedule.model import ComponentDecl, ScheduleSpec


def evaluate(value: dict[str, Any]) -> dict[str, Any]:
    try:
        state = change_state(
            spec_from_document(value["spec"]),
            value["state"],
            value["change_set"],
            value["timebase"],
        )
        return {"state": state, "state_digest": state_digest(state, full=True)}
    except ChangeError as error:
        return {"error": error.code}


def document() -> dict[str, Any]:
    spec = ScheduleSpec(instances=(ComponentDecl("world"),), end_time=100)
    fold = Fold.fresh(spec, {"world": []}, keep=False)
    state = fold.state()
    with_input = change_state(
        spec,
        state,
        [
            {
                "kind": "inject",
                "instance": "world",
                "port": "in",
                "value": {"n": 1},
                "at": "3",
            }
        ],
        10,
    )
    pending = cast(Any, with_input)["components"]["world"]["pending"][0]["id"]
    cases = []
    for name, source, changes in [
        ("empty", state, []),
        (
            "no-placement",
            state,
            [{"kind": "set_config", "instance": "world", "config": {"n": 1}}],
        ),
        (
            "inject-at",
            state,
            [
                {
                    "kind": "inject",
                    "instance": "world",
                    "port": "in",
                    "value": 2,
                    "at": "1/3",
                }
            ],
        ),
        (
            "inject-earliest",
            state,
            [{"kind": "inject", "instance": "world", "port": "in", "value": 2}],
        ),
        (
            "replace-position",
            with_input,
            [{"kind": "replace_pending", "input": pending, "at": "4"}],
        ),
        (
            "replace-value",
            with_input,
            [{"kind": "replace_pending", "input": pending, "value": None}],
        ),
        (
            "ordered-changes",
            with_input,
            [
                {"kind": "replace_pending", "input": pending, "at": "4"},
                {"kind": "replace_pending", "input": pending, "value": 7},
                {"kind": "inject", "instance": "world", "port": "in", "value": 3},
            ],
        ),
        (
            "unknown-input",
            state,
            [{"kind": "replace_pending", "input": "absent", "value": 2}],
        ),
        (
            "unknown-instance",
            state,
            [{"kind": "inject", "instance": "absent", "port": "in", "value": 2}],
        ),
        (
            "after-end",
            state,
            [
                {
                    "kind": "inject",
                    "instance": "world",
                    "port": "in",
                    "value": 2,
                    "at": "10",
                }
            ],
        ),
    ]:
        value = {
            "spec": spec_document(spec),
            "state": source,
            "change_set": changes,
            "timebase": 10,
        }
        cases.append({"name": name, "input": value, "expected": evaluate(value)})
    advanced = json.loads(json.dumps(state))
    advanced["components"]["world"]["tau"] = [20, 0]
    value = {
        "spec": spec_document(spec),
        "state": advanced,
        "change_set": [
            {"kind": "inject", "instance": "world", "port": "in", "value": 2, "at": "1"}
        ],
        "timebase": 10,
    }
    cases.append({"name": "before-tau", "input": value, "expected": evaluate(value)})
    for name in ("sampled", "sampled-after-end", "waiting", "replace-object"):
        timing = ScheduleSpec(
            (
                ComponentDecl(
                    "world", sampled=10 if name.startswith("sampled") else None
                ),
            ),
            end_time=18,
        )
        source = json.loads(
            json.dumps(with_input if name == "replace-object" else state)
        )
        component = source["components"]["world"]
        entry: dict[str, Any] = {
            "kind": "inject",
            "instance": "world",
            "port": "in",
            "value": 1,
            "at": "13" if name.endswith("end") else "3",
        }
        if name == "waiting":
            component["wake_on"] = {"kind": "timers"}
        if name == "replace-object":
            component["pending"][0].update(
                value={
                    "digest": "sha256:" + "0" * 64,
                    "size": 0,
                    "media_type": "text/plain",
                },
                object_pointers=[""],
            )
            timing = spec
            entry = {"kind": "replace_pending", "input": pending, "value": 7}
        value = {
            "spec": spec_document(timing),
            "state": source,
            "change_set": [entry],
            "timebase": 1,
        }
        expected = evaluate(value)
        if name == "sampled-after-end":
            assert expected == {"error": "change_after_end"}
        cases.append({"name": name, "input": value, "expected": expected})
    return {
        "description": "S7 7.11.6: change(source state, recorded change set), S4 4.11.3.",
        "layout": {
            "case": "{name, input, expected}",
            "input": "{spec, state, change_set, timebase}; times in seconds, timebase in ticks per second",
            "expected": "{state, state_digest}, or {error}",
        },
        "cases": cases,
    }


def render() -> str:
    return json.dumps(document(), indent=2, ensure_ascii=False) + "\n"


if __name__ == "__main__":
    (Path(__file__).resolve().parents[2] / "spec/vectors/derive-1.json").write_text(
        render(), encoding="utf-8"
    )
