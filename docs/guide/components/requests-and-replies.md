# Send requests and reply to them

Ask a question with `sdk.Request` and answer it with `sdk.Serve`. The run spec connects the
request port of one to the request port of the other, and the reply ports the other way. A
request needs exactly one reverse reply connection. The schemas of these examples are on
[Schema classes](schemas-and-config.md#schema-classes).

<!-- file: src/chess/oracle.py -->
```{.python title="src/chess/oracle.py"}
"""The oracle: it answers every question after half a second."""

import awere_sdk as sdk
from chess.schemas import AgentConfig, Answer, Ask

class Oracle(sdk.Component[AgentConfig, None]):
    lookahead = "1/2"
    ask = sdk.Serve(Ask, Answer)  # ports ask (in, request) and ask_reply (out, reply)

    def initialize(self, ctx: sdk.Context, config: AgentConfig) -> None:
        return None

    @ask.handler
    def answer(self, ctx: sdk.Context, request: sdk.Requested[Ask, Answer]) -> None:
        ctx.reply(request, Answer(text="e2e4"), after="1/2")
```

The asking side stores the `Pending` in its state. `ctx.wake_on_replies(pending)`
holds the agent’s other inputs until the reply arrives. Without that call,
AWERE delivers other inputs as usual.

<!-- file: src/chess/agent.py -->
```{.python title="src/chess/agent.py"}
--8<-- "docs/_snippets/guides/chess_agent.py:declarations"
```

```{.python title="src/chess/agent.py"}
--8<-- "docs/_snippets/guides/chess_agent.py:handlers"
```

[Full example](https://github.com/awere-ai/awere/blob/main/docs/_snippets/guides/chess_agent.py)

The request is effective `1/10` s after the observation because the agent passes
`after="1/10"`, the smallest delay its [lookahead](../time/time.md#react-then-return) allows.

Check `awere run SPEC --plan` for `port_unconnected`. An unconnected request
port gives a notice and the run can start. If you send a request there, it
stays open and the task waiting for a reply can stall.

## Values

Send an instance of the declared schema class, or a plain value for an
`sdk.alias`. The SDK checks it at construction and again on send. Use
`sdk.SchemaError.pointer` to locate a bad field. For bytes such as an image,
declare an object in the schema and send `sdk.Object(data, media_type)`.
The bytes travel separately. The rest of the message, including the
reference, must fit in one frame (16 MiB for local hosts).

See [port values and defaults](../../reference/schema-values.md#port-values)
and [handler errors](../../reference/api/components.md#handler-errors).

Specification — [S2 Component model](../../spec/S2-component-model.md), [S3 Ports and compatibility](../../spec/S3-ports-and-compatibility.md)
