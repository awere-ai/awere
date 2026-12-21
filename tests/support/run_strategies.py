"""Constructive Case draws; family remains outside the draw for separate budgets."""

from hypothesis import strategies as st

from tests.support.run_properties import FAMILIES, Action, Case


@st.composite
def cases(draw, family: str, *, extended: bool = False):
    if family not in FAMILIES:
        raise ValueError(family)
    nodes = draw(st.integers(1 if family == "graph" else 2, 8 if extended else 4))
    horizon = draw(st.integers(4, 40 if extended else 12))
    # S3 3.3 allows cycles between instances, but no connection to self.
    endpoints = [(a, b) for a in range(nodes) for b in range(nodes) if a != b]
    edges = (
        draw(st.sets(st.sampled_from(endpoints), max_size=min(len(endpoints), 8)))
        if endpoints
        else set()
    )
    actions = draw(
        st.lists(
            st.tuples(st.integers(1, horizon - 1), st.integers(-8, 8)),
            min_size=1,
            max_size=6 if extended else 3,
        )
    )
    return Case(
        family=family,
        nodes=nodes,
        edges=tuple(sorted(edges)),
        actions=tuple(Action(at, value) for at, value in sorted(actions)),
        horizon=horizon,
        checkpoint=draw(st.integers(1, horizon - 1)),
        shuffle_seed=draw(st.integers(0, 255)),
        behaviour_seed=draw(st.integers(0, 255)),
        executor_seed=draw(st.integers(0, 255)),
        workers=draw(st.integers(1, 3)),
        lookahead=draw(st.integers(0, 2)),
        sample=draw(st.sampled_from((None, 2, 3))),
        priority=draw(st.booleans()),
    )


@st.composite
def prefix_cases(draw, family: str, *, extended: bool = False):
    """Keep a future input and two usable cuts while shrinking structure.

    Acyclic plain edges bound the source's work before its scheduled cut; replay
    still exercises arbitrary cycles. Extra request/group edges remain causal.
    """
    from dataclasses import replace

    case = draw(cases(family, extended=extended))
    horizon = max(8, case.horizon)
    checkpoint = draw(st.integers(1, horizon - 4 - case.lookahead))
    # A first output precedes the cut; another action follows it. The planned
    # future input in the prefix builder prevents premature quiescence.
    return replace(
        case,
        edges=tuple((a, b) for a, b in case.edges if a < b),
        actions=(
            Action(0, draw(st.integers(-8, 8))),
            Action(checkpoint + 1, draw(st.integers(-8, 8))),
        ),
        horizon=horizon,
        checkpoint=checkpoint,
        sample=None,
    )


@st.composite
def continuation_cases(
    draw, family: str, *, network: str = "none", extended: bool = False
):
    """Two separated actions straddle an interior cut; no rejection sampling.

    Request release at 3 leaves a pending reply at cut 2. A member added at 1
    is live at 2 and retired by the second action. Network tasks sleep across 2.
    """
    if family not in FAMILIES or (network != "none" and family != "graph"):
        raise ValueError("recorded network strata use the graph script variant")
    nodes = draw(st.integers(2, 8 if extended else 3))
    count = draw(st.integers(2, 6)) if extended else 2
    horizon = draw(
        st.integers(max(10, 6 + 4 * (count - 2) + 3), 40 if extended else 12)
    )
    pairs = [(a, b) for a in range(nodes) for b in range(a + 1, nodes)]
    edges = draw(st.sets(st.sampled_from(pairs), max_size=min(len(pairs), 8)))
    if network != "none":
        edges.add((0, 1))
    return Case(
        family=family,
        nodes=nodes,
        edges=tuple(sorted(edges)),
        actions=(
            Action(1, draw(st.integers(-8, 8))),
            *(Action(6 + 4 * i, draw(st.integers(-8, 8))) for i in range(count - 1)),
        ),
        group_count=draw(st.integers(1, 2)) if extended else 1,
        group_size=draw(st.integers(1, 3 if extended else 2))
        if family == "group"
        else 1,
        extra_checkpoints=tuple(
            sorted(draw(st.sets(st.integers(3, horizon - 1), max_size=3)))
        )
        if extended
        else (),
        horizon=horizon,
        checkpoint=2,
        shuffle_seed=draw(st.integers(0, 255)),
        behaviour_seed=draw(st.integers(0, 255)),
        executor_seed=draw(st.integers(0, 255)),
        workers=draw(st.integers(2, 3)),
        network=network,
        statuses=tuple(
            draw(
                st.lists(
                    st.sampled_from((200, 201, 429, 500, 503)), min_size=4, max_size=4
                )
            )
        ),
        bodies=tuple(
            draw(
                st.lists(
                    st.text(alphabet="abc", min_size=1, max_size=3),
                    min_size=4,
                    max_size=4,
                )
            )
        ),
        network_duration=draw(st.sampled_from(("0", "1/3", "1/2")))
        if extended
        else "1/3",
        repeated_requests=draw(st.booleans()),
    )
