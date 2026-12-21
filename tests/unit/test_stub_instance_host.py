"""The stub dynamic instance of the component checks ends an idle call as an SDK host does: at its
bound. Ending at the batch time made an eager-advance policy call it again at once, for
ever, once the stub was connected to the subject's outputs (directed delivery)."""

from __future__ import annotations

import asyncio
from typing import cast

from awere.base.generated import host_protocol_1 as wire
from awere.base.protocol.host import CallContext
from awere.component_conformance.stub_instance_host import StubInstance


def advance(bound: wire.Bound, t: int = 5) -> wire.AdvancedBody:
    body = wire.AdvanceBody(bound=bound, execution="e", t=t)
    return asyncio.run(StubInstance().advance(cast(CallContext, None), body))


def test_an_idle_call_ends_at_its_bound() -> None:
    assert advance(wire.BoundTime(at=70)).t_end == 70


def test_a_call_without_a_bound_ends_at_the_batch_time() -> None:
    assert advance(wire.BoundNone()).t_end == 5


def test_a_bound_before_the_batch_time_does_not_move_it_back() -> None:
    assert advance(wire.BoundTime(at=3)).t_end == 5
