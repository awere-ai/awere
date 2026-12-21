"""The stop of a network package before a cut (S9 9.6.9 item 5): each of its processes
is seen stopped, or the cut is refused."""

from __future__ import annotations

import os
import signal
from typing import Any, cast

import pytest

from awere.base.refusal import Refused
from awere.launch import netpackage
from awere.launch.netpackage import RunningPackage


def package() -> RunningPackage:
    return RunningPackage(
        "p",
        cast(Any, None),
        cast(Any, None),
        1,
        cast(Any, None),
        cast(Any, None),
        {},
        [],
    )


def test_a_process_that_is_continued_again_is_stopped_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A sibling continues process 11 once after its first `SIGSTOP`: it is stopped
    again, and the stop ends once two listings find the same, each stopped."""
    state = {10: True, 11: False, 12: False}
    continued = []
    sent: list[int] = []

    def kill(pid: int, number: int) -> None:
        assert number == signal.SIGSTOP
        sent.append(pid)
        state[pid] = True
        if pid == 11 and not continued:
            continued.append(pid)
            state[11] = False  # continued by its sibling

    monkeypatch.setattr(netpackage, "namespace_processes", lambda first: sorted(state))
    monkeypatch.setattr(netpackage, "_stopped", lambda pid: state[pid])
    monkeypatch.setattr(os, "kill", kill)
    running = package()
    running.stop()
    assert running.stopped == [10, 11, 12]
    assert sent.count(11) == 2 and all(state.values())


def test_a_process_that_never_stops_refuses_the_cut(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(netpackage, "STOP_SECONDS", 0.05)
    monkeypatch.setattr(netpackage, "namespace_processes", lambda first: [10, 11])
    monkeypatch.setattr(netpackage, "_stopped", lambda pid: pid == 10)
    monkeypatch.setattr(os, "kill", lambda pid, number: None)
    with pytest.raises(Refused) as refused:
        package().stop()
    assert refused.value.refusals[0].code == "package_not_stopped"
