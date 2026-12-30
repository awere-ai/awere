import awere_sdk as sdk
from awere_sdk import dynamic_instances as group

# --8<-- [start:ports]
Names = sdk.alias("arena.names", "1.0", list[str])
Message = sdk.alias("arena.message", "1.0", str)


class World(sdk.Component[Names, list[str]]):
    obs = sdk.Out(Message)
    act = sdk.In(Message)
    dyn = sdk.Request(group.DynamicInstance, group.DynamicInstance)
    replace = sdk.In(Names)
    # --8<-- [end:ports]

    # --8<-- [start:inputs]

    def initialize(self, ctx: sdk.Context, config: list[str]) -> list[str]:
        return []

    @act.handler
    def on_act(self, ctx: sdk.Context, event: sdk.Input[str]) -> None:
        ctx.evidence({"action": event.value})

    # --8<-- [end:inputs]

    # --8<-- [start:remove]
    @replace.handler
    async def on_replace(
        self, ctx: sdk.TaskContext, event: sdk.Input[list[str]]
    ) -> None:
        for member in event.value:
            request = group.DynamicInstanceRemove(instance=member)
            reply = await ctx.call(self.dyn, request)
            if not isinstance(reply, group.DynamicInstanceRemoved):
                raise sdk.Fail(reply.reason)
        await self.fill(ctx)

    # --8<-- [end:remove]

    # --8<-- [start:add]
    async def fill(self, ctx: sdk.TaskContext) -> None:
        self.state.clear()
        for name in self.config:
            request = group.DynamicInstanceAdd(group="agents", config={"name": name})
            reply = await ctx.call(self.dyn, request)
            if not isinstance(reply, group.DynamicInstanceAdded):
                raise sdk.Fail(reply.reason)
            self.state.append(reply.instance)
        ctx.emit(self.obs, "ready")

    # --8<-- [end:add]
