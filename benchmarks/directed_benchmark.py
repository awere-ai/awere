"""Directed delivery against fan-out in the scheduler: inputs and wall time per turn.

Run from the repository root in the development environment::

    uv run python -m benchmarks.directed_benchmark --members 200 --turns 5

One World sends each of ``--members`` receivers its own observation every turn, on one
port connected to all of them: with `Output.receiver`, or by fan-out, where every
receiver gets every observation. A turn is the World's call and one call of each
receiver. The figures come from the engine alone, without hosts or a journal, so they
show what routing costs. It is a benchmark, not a gate.
"""

from __future__ import annotations

import argparse
import json
import time

from awere.schedule.engine import Scheduler
from awere.schedule.model import (
    ComponentDecl,
    Connection,
    Output,
    Result,
    ScheduleSpec,
    TimerSet,
)


def turns(members: int, count: int, *, directed: bool) -> dict[str, float]:
    names = [f"m{i}" for i in range(members)]
    spec = ScheduleSpec(
        instances=(ComponentDecl("W"), *(ComponentDecl(name) for name in names)),
        connections=tuple(Connection("W", "obs", name, "in") for name in names),
    )
    scheduler = Scheduler(spec, {"W": [TimerSet("t", 1)]})
    started = time.perf_counter()
    inputs = 0
    for turn in range(1, count + 1):
        scheduler.build_call("W")
        outputs = tuple(
            Output("obs", name, receiver=name if directed else None) for name in names
        )
        timers = (TimerSet("t", turn + 1),) if turn < count else ()
        scheduler.accept("W", Result(t_end=turn, outputs=outputs, timers=timers))
        for name in names:
            call = scheduler.build_call(name)
            inputs += len(call.inputs)
            scheduler.accept(name, Result(t_end=turn))
    seconds = time.perf_counter() - started
    return {"inputs_per_turn": inputs / count, "seconds_per_turn": seconds / count}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--members", type=int, default=200)
    parser.add_argument("--turns", type=int, default=5)
    options = parser.parse_args()
    result = {
        "members": options.members,
        "fan_out": turns(options.members, options.turns, directed=False),
        "directed": turns(options.members, options.turns, directed=True),
    }
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
