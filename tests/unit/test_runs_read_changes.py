"""`awere.runs.read_changes`: a change set read strictly from its JSON document."""

from __future__ import annotations

import json
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from awere import runs as runs
from awere.attempt import changes as engine
from awere.attempt.changes import SetConfig, Settings
from awere.base.refusal import Refusal, RefusalClass, Refused


def change_set(*changes: Any) -> dict[str, Any]:
    return {"format": "awere.change-set", "version": 1, "changes": list(changes)}


def refusal_of(document: Any) -> Refusal:
    with pytest.raises(Refused) as raised:
        runs.read_changes(document)
    return raised.value.refusal


def test_every_kind_of_change_is_read() -> None:
    found = runs.read_changes(
        change_set(
            {"kind": "rebind", "instance": "agent", "component": "agent-v2"},
            {
                "kind": "rebind",
                "instance": "agent",
                "component": {"package_digest": ("sha256:" + "a" * 64)},
            },
            {"kind": "set_config", "instance": "agent", "config": {"k": [1, None]}},
            {
                "kind": "inject",
                "instance": "world",
                "port": "action",
                "value": 7,
                "at": "5/2",
            },
            {"kind": "inject", "instance": "world", "port": "action", "value": None},
            {"kind": "replace_pending", "input": "i1", "at": "3"},
            {"kind": "replace_pending", "input": "i2", "value": None},
            {
                "kind": "settings",
                "failure_preset": "hold",
                "hold_timeout": 5,
                "watchdog": {"agent": {"advance": 3, "queue": None}},
                "retry": {"agent": "none"},
            },
        )
    )
    assert found[0] == runs.Rebind("agent", "agent-v2")
    assert found[1] == runs.Rebind("agent", ("sha256:" + "a" * 64))
    assert found[2] == SetConfig("agent", {"k": [1, None]})
    assert found[3] == runs.Inject("world", "action", 7, "5/2")
    assert found[4] == runs.Inject("world", "action", None, None)
    assert found[5] == runs.ReplacePending("i1", "3") and found[5].value is runs.KEEP
    assert found[6] == runs.ReplacePending("i2", None, None)
    assert found[7] == Settings(
        failure_preset="hold",
        hold_timeout=5.0,
        watchdog={"agent": {"advance": 3, "queue": None}},
        retry={"agent": "none"},
    )


def test_the_recorded_form_of_a_change_set_reads_back(tmp_path: Path) -> None:
    recorded = engine.change_document(
        [
            engine.SetConfig("agent", {"a": 1}),
            engine.Inject("world", "action", 2, Fraction(9, 2)),
            engine.ReplacePending("i1", Fraction(1), 4, True),
            engine.Settings(recording="digest", retry={"agent": "none"}),
        ]
    )
    path = tmp_path / "changes.json"
    document: dict[str, Any] = {
        "format": engine.CHANGE_SET_FORMAT,
        "version": engine.CHANGE_SET_VERSION,
        "changes": recorded,
    }
    path.write_text(json.dumps(document), encoding="utf-8")
    assert runs.read_changes(path) == runs.read_changes(document)
    # Times are recorded in seconds, as they are written.
    assert recorded[1]["at"] == "9/2" and recorded[2]["at"] == "1"
    assert runs.read_changes(str(path))[1] == runs.Inject("world", "action", 2, "9/2")
    recorded_rebind = {
        "kind": "rebind",
        "instance": "agent",
        "component": {
            "package_digest": ("sha256:" + "a" * 64),
            "manifest": ("sha256:" + "b" * 64),
        },
    }
    assert runs.read_changes(change_set(recorded_rebind)) == (
        runs.Rebind("agent", ("sha256:" + "a" * 64)),
    )


def test_the_framework_never_writes_a_null_time() -> None:
    earliest = engine.Inject("world", "action", 1).document()
    assert "at" not in earliest
    assert "at" not in engine.ReplacePending("i1", None, 4, True).document()
    assert "at" not in engine.ReplacePending("i1").document()
    assert runs.read_changes(change_set(earliest)) == (
        runs.Inject("world", "action", 1, None),
    )
    refusal = refusal_of(change_set({**earliest, "at": None}))
    assert refusal.pointer == "/changes/0/at"


def test_a_null_settings_member_is_refused_and_absent_means_unchanged() -> None:
    for key, value in (
        ("failure_preset", "strict"),
        ("recording", "full"),
        ("durability", "fsync"),
        ("hold_timeout", 30),
    ):
        refusal = refusal_of(change_set({"kind": "settings", key: None}))
        assert refusal.pointer == f"/changes/0/{key}"
        assert "leave the member out" in refusal.why
        (kept,) = runs.read_changes(change_set({"kind": "settings"}))
        assert getattr(kept, key) is None
        (given,) = runs.read_changes(change_set({"kind": "settings", key: value}))
        assert getattr(given, key) is not None


def test_a_change_set_without_its_header_is_refused_with_a_fix() -> None:
    inject = {"kind": "inject", "instance": "w", "port": "p", "value": 1}
    for document, pointer in (
        ([inject], ""),
        ({"kind": "rebind"}, "/format"),
        ({"changes": [inject]}, "/format"),
        ({"format": "awere.change-set", "changes": [inject]}, "/version"),
        ({"format": "awere.change-set", "version": 1}, "/changes"),
        ({"format": "awere.lock", "version": 1, "changes": []}, "/format"),
    ):
        refusal = refusal_of(document)
        assert refusal.code == "document_invalid" and refusal.pointer == pointer
    assert "awere.change-set" in refusal_of([inject]).fix
    assert "awere.change-set" in refusal_of({"changes": []}).fix
    assert runs.read_changes(change_set()) == ()
    assert refusal_of(change_set(inject) | {"version": 0}).code == "version_unsupported"
    assert refusal_of(change_set() | {"extra": 1}).pointer == "/extra"


@pytest.mark.parametrize(
    ("document", "pointer"),
    [
        ([[]], "/changes/0"),
        ([{"instance": "a"}], "/changes/0/kind"),
        ([{"kind": "swap"}], "/changes/0/kind"),
        ([{"kind": "rebind", "instance": "a"}], "/changes/0/component"),
        ([{"kind": "rebind", "instance": "", "component": "c"}], "/changes/0/instance"),
        ([{"kind": "rebind", "instance": "a", "component": 4}], "/changes/0/component"),
        (
            [
                {
                    "kind": "rebind",
                    "instance": "a",
                    "component": {"package_digest": "x", "path": "p"},
                }
            ],
            "/changes/0/component/path",
        ),
        ([{"kind": "set_config", "instance": "a"}], "/changes/0/config"),
        (
            [{"kind": "set_config", "instance": "a", "config": 1, "extra": 2}],
            "/changes/0/extra",
        ),
        (
            [{"kind": "inject", "instance": "a", "port": "p", "value": 1, "at": 5}],
            "/changes/0/at",
        ),
        (
            [{"kind": "inject", "instance": "a", "port": "p", "value": 1, "at": "-1"}],
            "/changes/0/at",
        ),
        (
            [{"kind": "inject", "instance": "a", "port": "p", "value": 1, "at": True}],
            "/changes/0/at",
        ),
        ([{"kind": "replace_pending", "input": "i", "at": 1.5}], "/changes/0/at"),
        (
            [
                {
                    "kind": "replace_component_snapshot",
                    "instance": "w",
                    "expected_source_digest": "d",
                    "entries": {"k": {"json": 1}},
                }
            ],
            "/changes/0/kind",  # the type was removed: it is refused as an unknown one
        ),
        ([{"kind": "settings", "failure_preset": 3}], "/changes/0/failure_preset"),
        (
            [{"kind": "settings", "private_evidence": "yes"}],
            "/changes/0/private_evidence",
        ),
        ([{"kind": "settings", "hold_timeout": "soon"}], "/changes/0/hold_timeout"),
        ([{"kind": "settings", "retry": {"a": 1}}], "/changes/0/retry/a"),
        (
            [{"kind": "settings", "watchdog": {"a": {"advance": 1.5}}}],
            "/changes/0/watchdog/a/advance",
        ),
        (
            [{"kind": "settings", "watchdog": {"a": {"advance": 0}}}],
            "/changes/0/watchdog/a/advance",
        ),
        (
            [{"kind": "settings", "watchdog": {"a": {"call": 1}}}],
            "/changes/0/watchdog/a/call",
        ),
        ([{"kind": "settings", "isolation": {"a": "L2"}}], "/changes/0/isolation"),
        ([{"kind": "settings", "hold_timeout": 0}], "/changes/0/hold_timeout"),
        ([{"kind": "settings", "unknown": 1}], "/changes/0/unknown"),
        ([{"kind": "set_config", "instance": "a"}], "/changes/0/config"),
        (
            [{"kind": "set_config", "instance": "a", "config": {}, "set": {}}],
            "/changes/0/set",
        ),
        ([{"kind": "set_config", "instance": "a", "set": [1]}], "/changes/0/set"),
    ],
)
def test_a_document_that_breaks_the_format_is_refused_with_a_pointer(
    document: object, pointer: str
) -> None:
    refusal = refusal_of(change_set(*cast(list[Any], document)))
    assert refusal.code == "document_invalid"
    assert refusal.refusal_class is RefusalClass.VALIDITY
    assert refusal.pointer == pointer


def test_a_file_that_is_not_json_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "changes.json"
    path.write_text("[{", encoding="utf-8")
    assert refusal_of(path).code == "document_invalid"
    assert refusal_of(tmp_path / "missing.json").code == "document_invalid"
    assert refusal_of(str(path)).pointer == ""


def test_set_merges_into_the_locked_configuration_in_order() -> None:
    locked = {"name": "ben", "busy": ["Wed", "Thu"], "limits": {"a": 1, "b": 2}}
    lock: Any = SimpleNamespace(
        instances={
            "ben": SimpleNamespace(config=locked),
            "room": SimpleNamespace(config=None),
        }
    )
    changes = runs.read_changes(
        change_set(
            {"kind": "set_config", "instance": "ben", "set": {"busy": ["Thu"]}},
            {"kind": "set_config", "instance": "ben", "set": {"limits": {"b": 3}}},
        )
    )
    first, second = runs.changes.engine_changes(changes, cast(Any, None), lock)
    assert first == SetConfig("ben", {**locked, "busy": ["Thu"]}, {"busy": ["Thu"]})
    assert second == SetConfig(
        "ben",
        {"name": "ben", "busy": ["Thu"], "limits": {"a": 1, "b": 3}},
        {"limits": {"b": 3}},
    )
    # The run records the merged whole configuration.
    assert engine.change_document([second])[0] == {
        "kind": "set_config",
        "instance": "ben",
        "config": {"name": "ben", "busy": ["Thu"], "limits": {"a": 1, "b": 3}},
    }
    # A whole configuration earlier in the set is the base of a later set.
    whole = runs.read_changes(
        change_set(
            {"kind": "set_config", "instance": "ben", "config": {"name": "x"}},
            {"kind": "set_config", "instance": "ben", "set": {"limits": {"b": 3}}},
        )
    )
    merged = runs.changes.engine_changes(whole, cast(Any, None), lock)[1]
    assert merged == SetConfig(
        "ben", {"name": "x", "limits": {"b": 3}}, {"limits": {"b": 3}}
    )
    with pytest.raises(Refused) as raised:
        runs.changes.engine_changes(
            [SetConfig("ben", {}), runs.MergeConfig("room", {"a": 1})],
            cast(Any, None),
            lock,
        )
    refusal = raised.value.refusal
    assert (refusal.code, refusal.pointer) == ("config_invalid", "/changes/1/set")
    assert refusal.refusal_class is RefusalClass.VALIDITY
