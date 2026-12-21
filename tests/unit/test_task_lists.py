"""The restore lists of open tasks (spec S7 7.12.5): which exchanges belong to
which open task, what a checkpoint carries, what cannot be attributed, and the equal
overlapping requests a restore tags."""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace
from typing import Any, cast

from awere.attempt.checkpoints import Checkpoint, ComponentCapture
from awere.attempt.netrecovery import Effects
from awere.attempt.tasklists import ambiguous
from awere.network.replay import (
    NO_IGNORE,
    Entry,
    TaskList,
    entry_of_exchange,
    list_document,
    lists_of,
    overlapped,
    task_lists,
)
from awere.schemas.documents import REPLAY_LIST_FORMAT, read_document
from awere.storage.objects.store import OBJECT_SCHEME
from awere.values.common import CitedObjectReference


def entry(n: int, execution: str, content: str = "c", reply: str = "r") -> Entry:
    return Entry(
        f"run:attempt-1/{n}",
        "a",
        "api.example",
        execution,
        content,
        "ok",
        None,
        {"status": 200, "headers": [["x", reply]], "body": None},
        (n * 10, n * 10 + 5),
        True,
        "https://api.example:443",
        {
            "digest": "sha256:" + "0" * 64,
            "method": "GET",
            "target": f"/{n}",
            "headers": [],
            "body": None,
        },
    )


def test_an_exchange_belongs_to_a_task_only_when_it_ran_alone() -> None:
    exchanges = {
        "e1": [entry(1, "e1")],
        "e2": [entry(2, "e2")],
        "e3": [entry(3, "e3")],
    }
    steps: list[tuple[str, Any]] = [
        ("e1", ("1",)),
        ("e2", ("2", "1")),  # task 2 opened in a call task 1 also ran in
        ("e3", ("2",)),
        ("e4", ("1", "handler")),  # shared, but with no exchange: no matter
    ]
    first, second = task_lists(["1", "2"], {}, steps, exchanges)
    assert [e["network"] for e in first.exchanges] == ["run:attempt-1/1"]
    assert first.unattributed == ("e2",)
    assert [e["network"] for e in second.exchanges] == ["run:attempt-1/3"]
    assert second.unattributed == ("e2",)


def test_a_list_carries_what_the_previous_checkpoint_held_while_the_task_is_open() -> (
    None
):
    carried = {"1": TaskList("1", (entry(1, "e1").exchange(),))}
    (made,) = task_lists(["1"], carried, [("e5", ("1",))], {"e5": [entry(5, "e5")]})
    assert [e["network"] for e in made.exchanges] == [
        "run:attempt-1/1",
        "run:attempt-1/5",
    ]
    # A host below 1.2 names no steps: its exchanges belong to no task.
    (none,) = task_lists(["1"], {}, [("e5", None)], {"e5": [entry(5, "e5")]})
    assert none.exchanges == () and none.unattributed == ()


def test_the_document_is_a_replay_list_and_reads_back() -> None:
    lists = (
        TaskList("1", (entry(1, "e1").exchange(),)),
        TaskList("2", (), ("e2",)),
    )
    document = list_document(lists)
    tasks = cast(list[dict[str, Any]], document["tasks"])
    assert "unattributed" not in tasks[0]  # written only when not empty
    read = read_document(REPLAY_LIST_FORMAT, document)
    assert lists_of(read) == {"1": lists[0], "2": lists[1]}
    served = entry_of_exchange(lists[0].exchanges[0], lambda ref: b"", NO_IGNORE)
    assert (served.execution, served.status) == ("e1", 200)


def test_equal_overlapping_requests_with_different_replies_are_counted() -> None:
    same = [entry(1, "e1"), entry(1, "e1", reply="other")]
    assert overlapped(same) == 1
    assert overlapped([entry(1, "e1"), entry(1, "e1")]) == 0  # the same reply
    condition = replace(
        entry(1, "e1"), outcome="failed", code="decoding_failed", response=None
    )
    assert overlapped([condition, replace(condition, condition_resolved=False)]) == 1
    assert overlapped([entry(1, "e1"), entry(2, "e1", reply="other")]) == 0  # apart
    assert overlapped([entry(1, "e1"), entry(1, "e1", "d", "other")]) == 0
    effects = Effects(overlapped=2).document(True)
    assert effects["restore_duplicates_overlapped"] == 2
    assert "restore_duplicates_overlapped" not in Effects().document(True)


def test_a_checkpoint_whose_list_cannot_be_attributed_is_refused() -> None:
    lists = list_document((TaskList("1", (), ("e2",)),))
    ref = CitedObjectReference(OBJECT_SCHEME, "sha256:" + "1" * 64)
    checkpoint = cast(
        Checkpoint,
        SimpleNamespace(
            name="cp-1-1",
            components={
                "a": ComponentCapture("author", network=ref),
                "b": ComponentCapture("author"),
            },
        ),
    )
    (refusal,) = ambiguous(checkpoint, lambda _: lists, "derive")
    assert (refusal.code, refusal.refusal_class.value) == (
        "network_restore_ambiguous",
        "validity",
    )
    assert "derive from a checkpoint between tasks" in refusal.fix
    assert ambiguous(checkpoint, lambda _: lists, "restore", "b") == []
