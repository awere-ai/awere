"""``spec/vectors/network-1-time.json``, ``network-1-clock.json`` and
``network-1-records.json`` reproduce through the reference: the charge of a call from its
settled requests (S4 4.5.6, 4.8 item 3), the in-call clock of SDK components (4.5.7),
and the tags and instance-controlled bits that network records give (S9 9.16.3, 9.11)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import cast

import pytest

from awere.base.duration import parse_duration
from awere.runs.network import calls, controlled_bits, record_tags
from awere.schedule.network import Exchange, charge, cost_of, recorded_charge
from tests.support.vectors import VectorCase, vector_cases


def _exchange(item: Mapping[str, object]) -> Exchange:
    duration = item.get("duration")
    wall = cast(Sequence[int] | None, item.get("wall"))
    task = cast(Mapping[str, object] | None, item.get("task"))
    return Exchange(
        duration=None if duration is None else parse_duration(str(duration)),
        wall=None if wall is None else (wall[0], wall[1]),
        source=cast(str | None, item.get("source")),
        task=None if task is None else str(task["id"]),
        sent=0 if task is None else cast(int, task["sent"]),
        taken=None if task is None else cast(int | None, task["taken"]),
    )


@pytest.mark.parametrize("case", vector_cases("network-1-time.json"))
def test_network_time(case: VectorCase) -> None:
    given = case.input
    if "settlements" in given:
        exchanges = [
            exchange
            for item in cast(list[Mapping[str, object]], given["settlements"])
            if (exchange := cost_of(item)) is not None
        ]
    else:
        exchanges = [
            _exchange(item)
            for item in cast(list[Mapping[str, object]], given["exchanges"])
        ]
    timebase = cast(int, given["timebase"])
    if given["component"] == "declared":
        assert {"charge": charge(exchanges, timebase)} == case.expected
        return
    try:
        found: object = {"charge": recorded_charge(exchanges, timebase)}
    except ValueError:
        found = {"refused": "route_time_unprovable"}
    assert found == case.expected


@pytest.mark.parametrize("case", vector_cases("network-1-clock.json"))
def test_the_in_call_clock(case: VectorCase) -> None:
    given = case.input
    exchanges = [
        _exchange(item) for item in cast(list[Mapping[str, object]], given["exchanges"])
    ]
    try:
        found: object = {"charge": charge(exchanges, cast(int, given["timebase"]))}
    except ValueError:
        found = {"refused": "task_tag_repeated"}
    assert found == case.expected


@pytest.mark.parametrize("case", vector_cases("network-1-records.json"))
def test_network_records(case: VectorCase) -> None:
    given = case.input
    if given["kind"] == "bits":
        intent = cast(Mapping[str, object], given["intent"])
        assert {"bits": controlled_bits(intent)} == case.expected
        return
    records = cast(list[Mapping[str, object]], given["records"])
    tags = record_tags(
        calls(records),
        repeated=bool(given.get("repeated", False)),
        exempt=cast(int, given.get("exempt", 0)),
        retried=cast(list[str], given.get("retried", [])),
    )
    assert {"tags": tags} == case.expected
