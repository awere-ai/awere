"""Preserves a non-causal handle only in the framework's directory capture."""

import awere_sdk as sdk
from fixture_schemas import ConfConfigRoot as Config
from fixture_schemas import ConfNumberRoot as Number


class DirectoryHandle(sdk.Component[Config, int]):
    deterministic = True
    snapshot_directories = ("workspace",)
    inbound = sdk.In(Number, name="in")

    def initialize(self, ctx: sdk.Context, config: Config) -> int:
        (ctx.scratch / "workspace").mkdir()
        return 0

    @inbound.handler
    def save(self, ctx: sdk.Context, input: sdk.Input[Number]) -> None:
        (ctx.scratch / "workspace/file").write_text(str(ctx.workspace.get("data", "")))
