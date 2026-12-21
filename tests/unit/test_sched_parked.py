"""Parked deliveries (S4 4.6.3 item 3): ownership, digest comparison, request ids.

A busy call of a dynamic instance ends after the position at which its manager may
remove it, so its outputs wait in `ComponentState.parked`.
"""

from __future__ import annotations

import copy
import hashlib
from typing import Any, cast

import pytest

from awere.attempt.fold import Fold, comparable, state_digest
from awere.attempt.records import value_digest
from awere.base.canonical import canonical_bytes
from awere.schedule.engine import Scheduler
from awere.schedule.model import (
    INSTANCE,
    ComponentDecl,
    Connection,
    DurationSource,
    DynamicGroup,
    Output,
    PortKind,
    Result,
    ReturnViolation,
    ScheduleSpec,
    TimerSet,
    ViolationKind,
)
from awere.storage.record_roles import (
    FRAMEWORK_STATE_DOCUMENT,
    document_reader,
    journal_roots,
    validate_document,
)
from awere.values.common import CitedObjectReference
from awere.values.storage import cited_object_document

IMAGE = {
    "digest": "sha256:" + "5" * 64,
    "size": 3,
    "media_type": "application/octet-stream",
}
VALUE = {"image": IMAGE}
ASK = Output("ask", "q", request_id="q1")


def _spec() -> ScheduleSpec:
    ports = {
        "pop": PortKind.DYNAMIC_INSTANCE_REQUEST,
        "pop-reply": PortKind.DYNAMIC_INSTANCE_REPLY,
        "ask": PortKind.REQUEST,
    }
    group = DynamicGroup(
        id="agents",
        instance=ComponentDecl(
            INSTANCE,
            duration=DurationSource.MEASURED,
            ports={"answer": PortKind.REPLY},
        ),
        connections=(
            Connection("W", "ask", INSTANCE, "req"),
            Connection(INSTANCE, "answer", "W", "reply"),
        ),
        max_instances=1,
        managers=("W",),
    )
    return ScheduleSpec(
        instances=(ComponentDecl("W", ports=ports),),
        connections=(),
        dynamic_instances=(group,),
        end_time=100,
    )


def test_request_with_no_active_member_stays_unanswered() -> None:
    s = Scheduler(_spec(), {"W": [TimerSet("start", 0)]})
    s.build_call("W")
    commit = s.accept(
        "W", Result(0, (ASK, Output("pop", {"kind": "add", "group": "agents"})))
    )
    assert not commit.outputs[0].deliveries
    s.initialize_instance("agents-1", [])
    assert not s.queued_inputs("agents-1")
    assert "q1" in s._component("W").outstanding


def _parked() -> Scheduler:
    """The member's reply to W waits in `parked`: W may still remove the member."""
    s = Scheduler(_spec(), {"W": [TimerSet("t", 0)]})
    s.build_call("W")
    add = Output("pop", {"kind": "add", "group": "agents", "name": "a"})
    s.accept("W", Result(t_end=0, outputs=(add,), timers=(TimerSet("t2", 5),)))
    s.initialize_instance("agents-1", [])
    call = s.build_call("W")
    s.accept("W", Result(t_end=call.t, outputs=(ASK,), timers=(TimerSet("t3", 9),)))
    request = s.build_call("agents-1")
    reply = Output(
        "answer", VALUE, reply_to=request.inputs[0].id, object_pointers=("/image",)
    )
    s.accept("agents-1", Result(t_end=None, outputs=(reply,)), measured_duration=40)
    assert len(s._component("agents-1").parked) == 1
    return s


def test_a_parked_reply_keeps_its_request_open_until_it_is_released() -> None:
    s = _parked()
    asker = s._component("W")
    assert "q1" in asker.outstanding
    assert s._request_open(asker, "q1")
    call = s.build_call("W")
    assert call.batch_position is not None
    t = call.batch_position.t_ticks
    with pytest.raises(ReturnViolation) as error:
        s.accept("W", Result(t_end=t, outputs=(ASK,)))
    assert error.value.kind is ViolationKind.REQUEST_ID_REUSED
    # Once W can no longer remove the member the reply is released, and the
    # request is closed by the reply it waits for in the pending inputs.
    s.accept("W", Result(t_end=t))
    while s._component("agents-1").parked:
        later = s.build_call("W").batch_position
        assert later is not None
        s.accept("W", Result(t_end=later.t_ticks))
    assert not asker.outstanding
    assert [i.reply_to for i in asker.pending] == ["q1"]
    assert s._request_open(asker, "q1")


def test_a_parked_object_is_owned_by_the_checkpoint_and_survives_a_restore() -> None:
    s = _parked()
    state = cast(dict[str, Any], s.state())
    validate_document(FRAMEWORK_STATE_DOCUMENT, state)
    stored: dict[str, bytes] = {}

    def add(data: bytes, media_type: str) -> CitedObjectReference:
        digest = "sha256:" + hashlib.sha256(data).hexdigest()
        stored[digest] = data
        return CitedObjectReference(
            "awere-object", digest, digest=digest, media_type=media_type, size=len(data)
        )

    document = add(canonical_bytes(state), "application/vnd.awere.framework-state+json")
    checkpoint = {
        "format": "awere.checkpoint",
        "version": 1,
        "run_id": "run",
        "attempt_id": "run:attempt-1",
        "name": "cp",
        "kind": "on_demand",
        "lock_digest": "sha256:" + "4" * 64,
        "cut": {"kind": "single", "time": 0, "components": state["components"]},
        "framework_state": cited_object_document(document),
        "state_digest": "sha256:" + "5" * 64,
        "components": {
            name: dict(
                capture="none", snapshot=None, entries={}, directories={}, network=None
            )
            for name in state["components"]
        },
        "recording": {},
        "excluded": [],
        "journal": {"attempt": "run:attempt-1", "sequence": 3},
        "packages": {},
    }
    owner = add(canonical_bytes(checkpoint), "application/vnd.awere.checkpoint+json")

    class Objects:
        def get(self, cited_object: CitedObjectReference) -> bytes:
            assert cited_object.digest is not None
            return stored[cited_object.digest]

    owned = journal_roots(
        "run.checkpoint_published",
        {"checkpoint": cited_object_document(owner)},
        read=document_reader(cast(Any, Objects())),
    )
    assert IMAGE["digest"] in {reference.digest for _, reference in owned}
    # The restored scheduler still holds the object with the delivery.
    restored = Scheduler.from_state(_spec(), state)
    (item,) = restored._component("agents-1").parked
    assert item.value == VALUE and item.object_pointers == ("/image",)
    assert "q1" in restored._component("W").outstanding


def test_the_state_digest_of_parked_deliveries_ignores_the_recording_level() -> None:
    state = cast(dict[str, Any], _parked().state())
    replayed = copy.deepcopy(state)
    for component in replayed["components"].values():
        for item in component.get("parked", []):
            item["value_digest"] = value_digest(item.pop("value"))
    assert state["components"]["agents-1"]["parked"][0]["value"] == VALUE
    assert comparable(state, full=False) == comparable(replayed, full=False)
    assert state_digest(state, full=False) == state_digest(replayed, full=False)
    # A fold that digest-records the live state and one that replays it agree.
    live = Fold.from_state(_spec(), state, full=False)
    again = Fold.from_state(_spec(), replayed, full=False)
    assert live.digest() == again.digest()
    from awere.attempt.checkpoints import checkpoint_state
    from awere.attempt.records import RecordError

    with pytest.raises(RecordError, match="exact message"):
        checkpoint_state(replayed)


def test_unplanned_group_cannot_multiply_a_request() -> None:
    from dataclasses import replace

    from awere.schedule.model import SchedulerError

    spec = _spec()
    group = replace(spec.dynamic_instances[0], max_instances=2)
    with pytest.raises(SchedulerError, match="fan-out"):
        Scheduler(replace(spec, dynamic_instances=(group,)))
