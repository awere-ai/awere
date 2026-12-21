"""A pydantic-ai agent with tools runs as a task: openai, pydantic-ai, anyio and an httpx
client with a custom transport whose every exchange is `await ctx.call(...)` (Pilot's
stack, docs/component-authoring/tasks.md). pydantic-ai is a test-only dependency."""

from __future__ import annotations

import asyncio
import contextlib
import json
from typing import Any

import pytest

import awere_sdk as sdk
from awere_sdk.testing import Driver

pytest.importorskip("pydantic_ai")
pytest.importorskip("openai")

import anyio  # noqa: E402
import httpx2  # noqa: E402
from openai import AsyncOpenAI  # noqa: E402
from pydantic_ai import Agent  # noqa: E402
from pydantic_ai import _utils as pydantic_ai_utils  # noqa: E402
from pydantic_ai.models.openai import OpenAIChatModel  # noqa: E402
from pydantic_ai.providers.openai import OpenAIProvider  # noqa: E402


@sdk.schema(id="stack.config", version="1.0")
class Config(sdk.Struct):
    threads: bool = False
    """Leave pydantic-ai's worker threads on (refused)."""


@sdk.schema(id="stack.text", version="1.0")
class Text(sdk.Struct):
    text: str


@sdk.schema(id="stack.http-request", version="1.0")
class HttpRequest(sdk.Struct):
    method: str
    path: str
    body: str


@sdk.schema(id="stack.http-response", version="1.0")
class HttpResponse(sdk.Struct):
    status: int
    body: str


class CallTransport(httpx2.AsyncBaseTransport):
    """Each exchange is one call of the task."""

    def __init__(self, ctx: sdk.TaskContext, port: sdk.BoundRequest[Any, Any]) -> None:
        self._ctx = ctx
        self._port = port

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        await request.aread()
        reply: HttpResponse = await self._ctx.call(
            self._port,
            HttpRequest(
                method=request.method,
                path=request.url.path,
                body=request.content.decode(),
            ),
        )
        return httpx2.Response(
            reply.status,
            content=reply.body.encode(),
            headers={"content-type": "application/json"},
            request=request,
        )


class Pilot(sdk.Component[Config, None]):
    deterministic = True
    task = sdk.In(Text)
    model = sdk.Request(HttpRequest, HttpResponse)
    answer = sdk.Out(Text)

    def initialize(self, ctx: sdk.Context, config: Config) -> None:
        return None

    @task.handler
    async def on_task(self, ctx: sdk.TaskContext, input: sdk.Input[Text]) -> None:
        client = AsyncOpenAI(
            base_url="https://model-gateway.awere.invalid/v1",
            api_key="placeholder",
            max_retries=0,  # the gateway owns retries; openai's back off with jitter
            http_client=httpx2.AsyncClient(transport=CallTransport(ctx, self.model)),
        )
        model = OpenAIChatModel(
            "test-model", provider=OpenAIProvider(openai_client=client)
        )
        agent = Agent(
            model,
            instructions="Answer with the tools.",
            model_settings={"temperature": 0.0, "timeout": None},
        )

        @agent.tool_plain
        async def lookup(key: str) -> str:
            """Look a key up."""
            await asyncio.sleep(2)
            found: list[str] = []

            async def later(part: str) -> None:
                await anyio.sleep(1)
                found.append(part)

            with anyio.fail_after(10):
                async with anyio.create_task_group() as group:
                    for part in (key, key.upper()):
                        group.start_soon(later, part)
            return ",".join(sorted(found))

        @agent.tool_plain
        def add(a: int, b: int) -> int:
            """Add two numbers (sync: pydantic-ai hands it to a thread)."""
            return a + b

        # Read through self.config: a restore re-executes the task under the
        # configuration it ran with, which the SDK sets there.
        threads = (
            contextlib.nullcontext()
            if self.config.threads
            else pydantic_ai_utils.disable_threads()
        )
        try:
            with threads:
                async with asyncio.timeout(600):  # logical seconds
                    result = await agent.run(input.value.text)
            ctx.emit(self.answer, Text(text=str(result.output)))
        finally:
            await client.close()


def completion(n: int, *, text: str | None = None, calls: tuple[Any, ...] = ()) -> str:
    message: dict[str, Any] = {"role": "assistant", "content": text}
    if calls:
        message["tool_calls"] = [
            {
                "id": call_id,
                "type": "function",
                "function": {"name": name, "arguments": json.dumps(arguments)},
            }
            for call_id, name, arguments in calls
        ]
    return json.dumps(
        {
            "id": f"chatcmpl-{n}",
            "object": "chat.completion",
            "created": 1_700_000_000 + n,
            "model": "test-model",
            "choices": [
                {
                    "index": 0,
                    "message": message,
                    "finish_reason": "tool_calls" if calls else "stop",
                }
            ],
            "usage": {
                "prompt_tokens": 10 * n,
                "completion_tokens": 5,
                "total_tokens": 10 * n + 5,
            },
        }
    )


SCRIPT = [
    completion(
        1,
        calls=(
            ("c1", "lookup", {"key": "a"}),
            ("c2", "add", {"a": 1, "b": 2}),
            ("c3", "lookup", {"key": "b"}),
        ),
    ),
    completion(2, calls=(("c4", "add", {"a": 3, "b": 4}),)),
    completion(3, text="done: A,a B,b 3 7"),
]


def drive(d: Driver[Config, None]) -> list[HttpRequest]:
    """Answer each model request in turn, a logical second later."""
    d.inject(Pilot.task, Text(text="look up a and b, add 1 and 2"), at=1)
    d.run_until(1)
    for body in SCRIPT:
        waited = [w for view in d.tasks for w in view.waiting if w[0] == "call"]
        assert len(waited) == 1, d.tasks
        [sent] = [s for s in d.requests(Pilot.model) if s.id == waited[0][2]]
        d.reply(sent, HttpResponse(status=200, body=body), at=d.now + 1)
        d.run_until(d.now + 30)  # the tools sleep 3 logical seconds
    assert d.tasks == ()
    return [s.value for s in d.requests(Pilot.model)]


def test_a_pydantic_ai_agent_with_tools_runs_as_a_task() -> None:
    # check_restore re-executes the task at every boundary and compares each batch
    # with an uninterrupted instance: requests are reproduced byte for byte.
    with Driver(Pilot, config=Config(), check_restore=True) as d:
        requests = drive(d)
        assert [o.value.text for o in d.outputs(Pilot.answer)] == ["done: A,a B,b 3 7"]
    assert [r.path for r in requests] == ["/v1/chat/completions"] * 3
    second = json.loads(requests[1].body)
    results = {
        m["tool_call_id"]: m["content"]
        for m in second["messages"]
        if m["role"] == "tool"
    }
    assert results == {"c1": "A,a", "c2": "3", "c3": "B,b"}


def test_pydantic_ai_worker_threads_are_refused() -> None:
    with Driver(Pilot, config=Config(threads=True)) as d:
        with pytest.raises(sdk.AuthorError, match="a task uses no threads"):
            drive(d)
