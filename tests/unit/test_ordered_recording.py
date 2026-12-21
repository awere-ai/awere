"""Interval order and sparse positions, without a mediator or a scheduler."""

from dataclasses import replace

from hypothesis import given
from hypothesis import strategies as st

from awere.base.recording_positions import advance_position
from awere.network.replay import Entry, Recording, entry_of_exchange


def entry(group: int, index: int, start: int, length: int) -> Entry:
    return Entry(
        network=f"attempt/{index}",
        source="client",
        route="api.test",
        execution=f"source-{group}",
        content=str(index),
        outcome="ok",
        code=None,
        response=None,
        interval=(0, 0),
        resolved=True,
        order_interval=(start, start + length),
    )


def bounds(candidate: Entry) -> tuple[int, int]:
    assert candidate.order_interval is not None
    return candidate.order_interval


@st.composite
def lists_and_arrivals(draw):
    groups = draw(
        st.lists(
            st.lists(
                st.tuples(st.integers(0, 12), st.integers(0, 6)), min_size=1, max_size=6
            ),
            min_size=1,
            max_size=4,
        )
    )
    entries = []
    topological = []
    for group, intervals in enumerate(groups):
        pending = []
        for start, length in intervals:
            pending.append(len(entries))
            entries.append(entry(group, len(entries), start, length))
        while pending:
            earliest = min(bounds(entries[index])[1] for index in pending)
            index = draw(
                st.sampled_from(
                    [
                        index
                        for index in pending
                        if bounds(entries[index])[0] <= earliest
                    ]
                )
            )
            topological.append(index)
            pending.remove(index)
    return entries, topological, draw(st.permutations(range(len(entries))))


@given(lists_and_arrivals())
def test_selections_follow_source_happened_before(case):
    entries, valid_order, arbitrary = case
    for order in (valid_order, arbitrary):
        recording = Recording(tuple(entries), lambda _: b"")
        served = set()
        for index in order:
            candidate = entries[index]
            start, _ = bounds(candidate)
            predecessors = {
                j
                for j, prior in enumerate(entries)
                if int(prior.execution.split("-")[-1])
                < int(candidate.execution.split("-")[-1])
                or prior.execution == candidate.execution
                and bounds(prior)[1] < start
            }
            selected = recording.take_ordered(candidate.content, candidate.execution)
            if predecessors - served:
                assert selected is None
                break
            assert selected == index
            assert selected not in served
            served.add(selected)
            assert (
                recording.take_ordered(candidate.content, candidate.execution) is None
            )
        else:
            assert served == set(range(len(entries)))
            assert recording.position == len(entries)


def test_ties_choose_list_order_and_unserved_gap_persists():
    first = entry(0, 0, 2, 4)
    other = entry(0, 1, 3, 5)
    entries = (first, other, replace(other, content=other.content))
    recording = Recording(entries, lambda _: b"", cursor="route")
    assert recording.take_ordered(other.content, "call") == 1
    assert recording.take_ordered(other.content, "call") == 2
    consumed = advance_position(advance_position(0, 1), 2)
    assert consumed == [0, 1, 2]
    restored = Recording(entries, lambda _: b"", cursor="route")
    restored.restore({"route": consumed})
    assert restored.served == {1, 2}
    assert restored.take_ordered(first.content, "next") is None
    recording.end("call")
    assert recording.take_ordered(first.content, "call") is None
    assert advance_position(consumed, 0) == 3


def test_exchange_preserves_order_interval_beside_charge_interval():
    original = replace(
        entry(0, 0, 2, 4),
        request={"digest": "request", "headers": []},
        authority="http://api.test:80",
    )
    from_exchange = entry_of_exchange(original.exchange(), lambda _: b"")
    assert from_exchange.order_interval == (2, 6)
    assert from_exchange.interval == (0, 0)
