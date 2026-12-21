"""Observing a run, finished or live (spec S8 8.1): the views on its history, its
progress, and the end of the attempt that is followed.

Everything here reads the documents the run left, as a reader process does; a working
store is opened read-only, so a run in progress can be read. Nothing here tells the run
that it is read.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, cast

from awere.attempt.records import ATTEMPT_ENDED, COMMIT, NETWORK
from awere.attempt.viewreader import (
    ViewItem,
    ViewTail,
    chain_of,
    iter_items,
)
from awere.base.refusal import RefusalClass
from awere.base.refusing import refuse
from awere.base.viewfiles import ViewsUnreadable
from awere.runs.network import controlled_bits

if TYPE_CHECKING:
    from awere.runs.history import RunHistory


def view_items(
    history: RunHistory, *, instance: str | None = None, format: str | None = None
) -> Iterator[ViewItem]:
    """The views on the run's history (S8 8.2): of every attempt that continues into
    the latest, up to the checkpoint its successor restored from, merged in commit
    order. A checkpoint file has no history and no views.

    Raises:
        Refused: a view file holds a line that is no view.
    """
    source = history.observed
    with _reading_views(history.path):
        yield from iter_items(
            source.view_files(), chain_of(source), instance=instance, format=format
        )


@contextmanager
def _reading_views(path: Path) -> Iterator[None]:
    try:
        yield
    except ViewsUnreadable as error:
        refuse(
            "views_unreadable",
            f"reading the views of {path}",
            str(error),
            "the view files are not part of the run's evidence: remove them with"
            " `awere remove views`, or export the run again",
            RefusalClass.ENGINEERING,
        )


def view_body(item: ViewItem) -> dict[str, object]:
    """The members of the `awere.cli.views` line of a view."""
    return {
        "instance": item.instance,
        "format_name": item.format,
        "format_version": item.version,
        "position": {
            "attempt": item.attempt,
            "commit": item.commit,
            "t": item.t,
            "microstep": item.microstep,
            "sequence": item.sequence,
        },
        "sync": item.sync,
        "gap": item.gap,
        "data": item.data,
    }


class ViewFollower:
    """The new views of a run in progress, poll by poll (S8 8.1)."""

    def __init__(
        self, history: RunHistory, *, instance: str | None, format: str | None
    ) -> None:
        self._history = history
        self._instance = instance
        self._format = format
        self._tail = ViewTail()

    def poll(self) -> list[ViewItem]:
        source = self._history.observed
        with _reading_views(self._history.path):
            return self._tail.poll(
                source.view_files,
                chain_of(source),
                instance=self._instance,
                format=self._format,
            )


@dataclass(slots=True)
class Progress:
    """The state of a run computed from its journal, record by record (S8 8.1).

    `advance` reads what is new in the attempts of the run's history since the last call,
    so a follower does not read a long journal again at every poll.
    """

    chain: dict[str, int | None] = field(default_factory=dict)
    next_sequence: dict[str, int] = field(default_factory=dict)
    commits: int = 0
    messages: int = 0
    t: int = 0
    instances: dict[str, dict[str, int]] = field(default_factory=dict)
    routes: dict[str, dict[str, int]] = field(default_factory=dict)
    ended: Mapping[str, object] | None = None
    """The payload of the latest attempt's `run.attempt_ended`, once there is one."""

    def reset(self, chain: dict[str, int | None]) -> None:
        """Start over: the attempts of the history changed (a new attempt began)."""
        self.chain = chain
        self.next_sequence = {}
        self.commits = self.messages = self.t = 0
        self.instances = {}
        self.routes = {}
        self.ended = None

    def advance(self, history: RunHistory) -> None:
        source = history.observed
        chain = chain_of(source)
        if chain != self.chain:
            self.reset(chain)
        latest = list(source.attempts())[-1][0] if chain else None
        for attempt in sorted(chain, key=lambda name: int(name.rpartition("-")[2])):
            stop = chain[attempt]
            start = self.next_sequence.get(attempt, 1)
            for sequence, record in source.iterate(
                attempt, start, only={COMMIT, ATTEMPT_ENDED, NETWORK}
            ):
                self.next_sequence[attempt] = sequence + 1
                if stop is not None and sequence > stop:
                    break
                payload = record.payload
                if record.record_type == ATTEMPT_ENDED:
                    if attempt == latest:
                        self.ended = payload
                    continue
                if record.record_type == NETWORK:
                    self._network(payload)
                    continue
                self._commit(payload)

    def _network(self, payload: Mapping[str, object]) -> None:
        """Calls and bytes per route, and the instance-controlled bits of each live
        request, counted at its intent (S9 9.7.3, 9.11)."""
        if payload["phase"] == "intent":
            entry = self._instance(cast(str, payload["source"]))
            entry["controlled_bits"] += controlled_bits(payload)
            return
        if payload["phase"] == "segment":  # counted with its settlement
            return
        route = payload.get("route")
        if isinstance(route, str):
            sizes = cast(Mapping[str, int], payload["bytes"])
            counted = self.routes.setdefault(route, {"calls": 0, "bytes": 0})
            counted["calls"] += 1
            counted["bytes"] += sizes["request"] + sizes["response"]

    def _instance(self, name: str) -> dict[str, int]:
        return self.instances.setdefault(
            name, {"commits": 0, "t": 0, "controlled_bits": 0}
        )

    def _commit(self, payload: Mapping[str, object]) -> None:
        self.commits += 1
        self.messages += len(cast(list[object], payload.get("deliveries", [])))
        position = cast(list[int], payload["position"])
        self.t = max(self.t, position[0])
        entry = self._instance(cast(str, payload["instance"]))
        entry["commits"] += 1
        entry["t"] = max(entry["t"], position[0])

    def state(self, history: RunHistory) -> str:
        if self.ended is not None:
            return cast(str, self.ended["state"])
        attempts = history.attempts()
        if attempts and attempts[-1].hold is not None:
            return "held"
        return "running"

    def body(self, history: RunHistory) -> dict[str, object]:
        """The members of the `awere.cli.progress` document."""
        attempts = history.attempts()
        return {
            "run_id": history.run_id,
            "attempt": attempts[-1].id if attempts else "",
            "state": self.state(history),
            "t": self.t,
            "commits": self.commits,
            "messages": self.messages,
            "routes": {key: dict(entry) for key, entry in sorted(self.routes.items())},
            "instances": {name: dict(entry) for name, entry in self.instances.items()},
            "views_dropped": sum(
                item.gap for item in view_items(history) if item.sync or item.closes_gap
            ),
        }


def ended_body(history: RunHistory, progress: Progress) -> dict[str, object] | None:
    """The members of the `awere.cli.ended` line, once the latest attempt has ended."""
    if progress.ended is None:
        return None
    attempts = history.attempts()
    body: dict[str, object] = {
        "run_id": history.run_id,
        "attempt": attempts[-1].id,
        "state": progress.ended["state"],
    }
    end = attempts[-1].end
    if end is not None:
        body["end"] = end.to_json()
    return body
