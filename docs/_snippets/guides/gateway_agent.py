# ruff: noqa: F821
# --8<-- [start:transport]
class GatewayTransport(httpx.AsyncBaseTransport):
    def __init__(self, call) -> None:
        self._call = call

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        await request.aread()
        reply = await self._call(
            HttpRequest(
                method=request.method,
                path=request.url.path,
                body=request.content.decode(),
            )
        )
        return httpx.Response(
            reply.status, content=reply.body.encode(), request=request
        )


# --8<-- [end:transport]


# --8<-- [start:pilot]
class Pilot(sdk.Component[PilotConfig, PilotState]):
    task = sdk.In(Task)
    model = sdk.Request(HttpRequest, HttpResponse)
    result = sdk.Out(Result)

    @task.handler
    async def on_task(self, ctx: sdk.TaskContext, input: sdk.Input[Task]) -> None:
        async def call(value: HttpRequest) -> HttpResponse:
            return await ctx.call(self.model, value)

        client = AsyncOpenAI(
            base_url=GATEWAY,
            api_key="placeholder",
            max_retries=0,
            http_client=httpx.AsyncClient(transport=GatewayTransport(call)),
        )
        agent = Agent(
            OpenAIChatModel(MODEL, provider=OpenAIProvider(openai_client=client)),
            tools=TOOLS,
        )
        try:
            with pydantic_ai._utils.disable_threads():
                output = await agent.run(input.value.prompt)
        finally:
            await client.close()
        ctx.emit(self.result, Result(text=output.output))
        self.state.turns = self.state.turns + 1  # after the last await


# --8<-- [end:pilot]
