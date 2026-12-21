"""Bound-independent summaries of 4.0 trajectories, for equality checks in tests."""

from __future__ import annotations

from typing import Any

from tests.support.schedule_harness import is_step_timer, pair


def trajectory_summary(trajectory: Any) -> dict[str, object]:
    """The position-ordered trajectory without the SDK's bound-dependent timers.

    The same fields as `schedule_harness.summary`, from an engine or a public `Trajectory`.
    """
    end = trajectory.end
    return {
        "batches": [
            [
                b.component,
                pair(b.position),
                [name for name, _ in b.timers if not is_step_timer(name)],
                [
                    [i.sender, pair(i.origin), pair(i.effective), i.value, i.reply_to]
                    for i in b.inputs
                ],
            ]
            for b in trajectory.batches
            if b.inputs or any(not is_step_timer(name) for name, _ in b.timers)
        ],
        "outputs": [
            [o.sender, pair(o.position), o.port, o.value]
            + ([] if o.receiver is None else [o.receiver])
            for o in trajectory.outputs
        ],
        "ends": [[e.component, pair(e.position), e.outcome] for e in trajectory.ends],
        "drops": [[d.receiver, pair(d.effective), d.reason] for d in trajectory.drops],
        "dynamic_instances": [
            [p.requester, pair(p.position), p.kind, p.instance, p.outcome]
            for p in trajectory.dynamic_instances
        ],
        "cuts": [
            [
                cut.time,
                {
                    name: {
                        "timers": [
                            [t[0], pair(t[2])]
                            for t in c.timers
                            if not is_step_timer(t[0])
                        ],
                        "steps": [pair(t[2]) for t in c.timers if is_step_timer(t[0])],
                        "status": c.status,
                        "pending": [pair(e) for _, e in c.pending],
                        "held": [pair(e) for _, e in c.held],
                    }
                    for name, c in sorted(cut.components.items())
                },
            ]
            for cut in trajectory.cuts
        ],
        "end": None
        if end is None
        else [
            [e.condition, pair(e.position), e.component, e.outcome] for e in end.ends
        ],
        "violations": {} if end is None else dict(sorted(end.violations.items())),
    }
