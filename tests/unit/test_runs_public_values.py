"""The public values of `awere.runs`: engineering settings, changes, keys and the
rule that no public type exposes a private one."""

from __future__ import annotations

import dataclasses
import typing
from fractions import Fraction

import pytest

from awere import runs as runs
from awere.attempt import changes as engine
from awere.attempt.snapshots import BinaryEntry, JsonEntry, entry_id
from awere.attempt.values import AttemptEngineering as ControllerEngineering
from awere.base.refusal import Refusal, RefusalClass, Refused
from awere.export_key import export_key
from awere.localrun.component_pool import PackageResolver
from awere.lock.lock import Lock
from awere.lock.runspec import EagerAdvance, EngineeringSettings
from awere.logical_time.position import Position
from awere.runs.changes import engine_changes
from awere.runs.engineering import attempt_engineering, spec_engineering
from awere.runs.trajectory import end_from_document
from awere.schedule.records import EndRecord


def refusal_of(call: typing.Callable[[], object]) -> Refusal:
    with pytest.raises(Refused) as raised:
        call()
    return raised.value.refusal


# Engineering -------------------------------------------------------------------------


def test_engineering_has_three_public_settings() -> None:
    assert [f.name for f in dataclasses.fields(runs.Engineering)] == [
        "workers",
        "eager_advance",
        "delta_min",
    ]
    assert runs.Engineering() == runs.Engineering(4, "never", None)
    threshold = runs.Engineering(2, "threshold", "1/10")
    assert threshold.delta_min == "1/10"


@pytest.mark.parametrize(
    "arguments",
    [
        {"workers": 0},
        {"workers": True},
        {"eager_advance": "adaptive"},
        {"eager_advance": "sometimes"},
        {"eager_advance": "threshold"},
        {"delta_min": "1/10"},
        {"eager_advance": "threshold", "delta_min": "soon"},
        {"eager_advance": "threshold", "delta_min": "-1"},
    ],
)
def test_invalid_engineering_is_an_engineering_refusal(
    arguments: dict[str, object],
) -> None:
    refusal = refusal_of(lambda: runs.Engineering(**arguments))  # ty: ignore[invalid-argument-type]
    assert refusal.code == "engineering_invalid"
    assert refusal.refusal_class is RefusalClass.ENGINEERING
    assert refusal.stopped and refusal.why and refusal.fix
    if arguments.get("eager_advance") == "adaptive":
        assert "never" in refusal.fix and "threshold" in refusal.fix


def test_engineering_becomes_the_controllers_settings() -> None:
    assert attempt_engineering(None, 1000) is None
    plain = attempt_engineering(runs.Engineering(workers=2), 1000)
    assert plain == ControllerEngineering(workers=2)
    eager = attempt_engineering(runs.Engineering(1, "threshold", "1/3"), 1000)
    assert eager == ControllerEngineering(workers=1, eager="threshold", eager_delta=334)
    # The private hook of conformance and tests passes through.
    private = ControllerEngineering(backoff_base=0.0, bounds="smallest")
    assert attempt_engineering(private, 1000) is private


def test_the_run_spec_settings_become_public_engineering() -> None:
    assert spec_engineering(EngineeringSettings()) == runs.Engineering()
    settings = EngineeringSettings(
        eager_advance=EagerAdvance("threshold", Fraction(1, 4)), workers=3
    )
    assert spec_engineering(settings) == runs.Engineering(3, "threshold", "1/4")


# Changes ----------------------------------------------------------------------------


def test_replace_pending_uses_a_sentinel_for_an_unchanged_value() -> None:
    keep = runs.ReplacePending("i")
    assert keep.value is runs.KEEP and repr(runs.KEEP) == "KEEP"
    none = runs.ReplacePending("i", value=None)
    components = typing.cast(PackageResolver, None)
    lock = typing.cast(Lock, None)
    kept, replaced = engine_changes([keep, none], components, lock)
    assert isinstance(kept, engine.ReplacePending) and not kept.replace_value
    assert isinstance(replaced, engine.ReplacePending)
    assert replaced.replace_value and replaced.value is None
    assert kept.document() == {"kind": "replace_pending", "input": "i"}
    assert replaced.document()["value"] is None


def test_an_unknown_change_is_invalid_and_no_snapshot_replacement_exists() -> None:
    assert not hasattr(runs, "ReplaceComponentSnapshot")
    assert "ReplaceComponentSnapshot" not in runs.__all__
    assert not hasattr(engine, "ReplaceComponentSnapshot")
    assert (
        refusal_of(
            lambda: engine_changes(
                ["nonsense"],  # ty: ignore[invalid-argument-type]
                typing.cast(PackageResolver, None),
                typing.cast(Lock, None),
            )
        ).code
        == "change_invalid"
    )


def test_entries_read_their_bytes_and_values() -> None:
    inner = JsonEntry({"b": 1})
    value = runs.Entry._of(inner, lambda: b"unused")
    assert value.kind == "json" and value.ref is None
    assert value.media_type == "application/json"
    assert value.read() == b'{"b":1}' and value.size == 7
    assert value.value() == {"b": 1}
    assert value.id == entry_id(inner)
    same = runs.Entry._of(JsonEntry({"b": 1}), lambda: b"")
    assert value == same and hash(value) == hash(same)
    raw = BinaryEntry("sha256:" + "1" * 64, 8, "image/png")
    binary = runs.Entry._of(raw, lambda: b"abcdefgh")
    assert binary.kind == "binary" and binary.size == 8 and binary.read() == b"abcdefgh"
    assert binary.media_type == "image/png"
    assert binary.ref == {
        "digest": raw.digest,
        "media_type": "image/png",
        "size": 8,
    }
    assert binary.id == entry_id(raw) and binary != value
    with pytest.raises(ValueError):
        binary.value()


# Keys -------------------------------------------------------------------------------


def test_a_key_is_a_plain_hex_string() -> None:
    assert export_key(None) is None
    assert export_key("ab" * 32) is not None
    for bad in ("short", "zz" * 32, "ab" * 33, b"ab" * 32):
        refusal = refusal_of(lambda bad=bad: export_key(bad))  # ty: ignore[invalid-argument-type]
        assert refusal.code == "key_invalid"
        assert "64 hexadecimal" in refusal.fix
    for name in ("ExportKey", "DeclarationError"):
        assert not hasattr(runs, name) and name not in runs.__all__


# The end record ----------------------------------------------------------------------


def test_an_end_record_reads_back_from_its_document() -> None:
    document = {
        "ends": [
            {
                "condition": "end_time",
                "position": [4000, 0],
                "component": None,
                "outcome": None,
                "reason": None,
            }
        ],
        "held": {},
        "unanswered": {"a": ["x"]},
        "violations": {},
        "final_tau": {"a": [4000, 0], "b": [5000, 1]},
        "ran_past": ["b"],
        "after_end": [["b", [4500, 0], 2]],
        "pending": {"b": ["y"]},
    }
    end = end_from_document(document)
    assert isinstance(end, EndRecord) and end.condition == "end_time"
    assert end.position == Position(4000, 0) and end.cutoff == Position(4000, 0)
    assert end.final_tau["b"] == Position(5000, 1) and end.ran_past == ("b",)
    assert end.after_end == (("b", Position(4500, 0), 2),)
    assert end.unanswered == {"a": ("x",)} and end.pending == {"b": ("y",)}
    assert end.to_json() == document
    assert Position(1, 2) < Position(1, 3) < Position(2, 0)
    with pytest.raises(ValueError):
        Position(-1)


def test_values_made_by_the_library_are_not_constructed_by_callers() -> None:
    for cls in (runs.Entry, runs.RunHistory, runs.Run):
        with pytest.raises(TypeError):
            cls()  # type: ignore[call-arg]
