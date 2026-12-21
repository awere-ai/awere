"""The binding view is immutable and belongs to this attempt, not the snapshot."""

from collections.abc import Mapping
from typing import Any

import pytest
from engine_support import Base, Config

import awere_sdk as sdk
from awere_sdk.testing import Driver


class Bound(Base):
    network = (sdk.Need("provider", bound=True, optional=True),)
    tick = sdk.Timer()

    def initialize(self, ctx: sdk.Context, config: Config) -> Any:
        ctx.set_timer(self.tick, after=1)
        return dict(ctx.network_bindings)

    def restore(
        self, ctx: sdk.Context, config: Config, state: Any, *, previous: Config
    ) -> Any:
        return dict(ctx.network_bindings)

    @tick.handler
    async def on_tick(self, ctx: sdk.TaskContext, event: sdk.TimerEvent) -> None:
        self.state = dict(ctx.network_bindings)


def test_context_and_task_context_share_a_read_only_attempt_view(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AWERE_NETWORK_BINDINGS", '{"provider":"first.test"}')
    with Driver(Bound, config=Config()) as driver:
        assert driver.state == {"provider": "first.test"}
        bindings = driver._engine.plain_context(0).network_bindings
        assert isinstance(bindings, Mapping)
        with pytest.raises(TypeError):
            bindings["provider"] = "wrong.test"  # type: ignore[index]
        monkeypatch.setenv("AWERE_NETWORK_BINDINGS", '{"provider":"second.test"}')
        driver.run_until(1)
        assert driver.state == {"provider": "first.test"}
        snapshot = driver.capture()
        with driver.restored(snapshot) as restored:
            assert restored.state == {"provider": "second.test"}


def test_absent_optional_binding_is_absent(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AWERE_NETWORK_BINDINGS", raising=False)
    with Driver(Bound, config=Config()) as driver:
        assert driver.state == {}


@pytest.mark.parametrize(
    "value",
    ['{"provider":"a","provider":"b"}', '{"provider":NaN}', "[]", '{"provider":1}'],
)
def test_invalid_binding_environment_is_refused(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("AWERE_NETWORK_BINDINGS", value)
    with pytest.raises(sdk.AuthorError, match="AWERE_NETWORK_BINDINGS"):
        Driver(Bound, config=Config())
