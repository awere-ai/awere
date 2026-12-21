# Connect clients to the mediator

Send HTTP requests through the mediator using the SDK or a proxy-aware client.

## Clients and the mediator

Supply the exact placeholder through the client’s normal API key option.
Check the [provider positions and proxy settings](../../reference/api/network.md#client-configuration)
when declaring `sdk.Mediated`.

In a synchronous SDK handler, use blocking `ctx.fetch`:

```python
reply = ctx.fetch("GET", "https://api.example.org/v1/status")
```

It returns `sdk.Fetched`: `reply.status`, ordered `reply.headers` pairs and complete
`reply.body` bytes. The request is marked and untagged. It goes to the proxy listener
in absolute form, so no CA is needed, and an AWERE condition raises `sdk.NetworkError`
with `code`, `status`, `network` and `resolved`. `resolved` says whether the external
outcome is known. A request denied before sending has `resolved=True`. A timeout after
sending with no complete reply has `resolved=False`. For a synchronous httpx client:

```python
import httpx
import awere_sdk as sdk

with httpx.Client(transport=sdk.httpx_sync_transport(ctx)) as client:
    reply = client.get("https://api.example.org/v1/status")
```

For `httpx2.Client`, use `sdk.httpx2_sync_transport(ctx)`. The transports buffer the
reply and raise the client's `ProxyError` caused by `sdk.NetworkError` for an AWERE
condition. Each client library is an optional dependency installed by the component author.

If an AWERE-aware gateway serves an AWERE-unaware component, translate marked conditions
into the behavior that component would see in the real environment, such as a closed
connection or a provider-native error. Keep AWERE condition headers, bodies and details
inside the aware component.

Changing a component's HTTP client changes its requests. A recording matches the
effective request, so a client that sends other headers — another `user-agent`, an extra
`accept` — can stop the run with `recording_miss`, even when the
component's logic is the same. Re-record, or list what changed in the route's
`match_ignore` (`"match_ignore": {"headers": ["user-agent"]}`), which then holds for every
request on that route.

Configure the proxy explicitly if the client ignores the environment.
At L2 a named route can also expose a local base URL such as
`http://127.0.0.1:18100`. At debug level use the proxy because listener
ports vary. Adapt certificate-pinned clients and configure Java’s trust
store separately.

In coroutine handlers the SDK task loop refuses ordinary client sockets. Use `ctx.fetch`:

```python
import os

# Inside an async component handler:
reply = await ctx.fetch(
    "POST",
    "https://api.example.org/v1/chat",
    headers={
        "authorization": "Bearer " + os.environ["API_KEY"],
        "content-type": "application/json",
    },
    body='{"message":"hello"}',
)
```

Here too, `reply` is `sdk.Fetched`. A recorded route matches the first eligible
entry by request content. Requests that were in flight together in the source
run may arrive in any order. During recovery AWERE uses
task and send numbers to serve the earlier exchanges when it runs an open task
again. These requests cannot go live. A mismatch fails restoration with
`task_diverged`.
Use `httpx.AsyncClient(transport=sdk.httpx_transport(ctx))` or
`httpx2.AsyncClient(transport=sdk.httpx2_transport(ctx))`.
Network access is allowed during an `advance` with a batch, not `initialize`, `restore`,
`capture`, `close` or eager calls. A stray request outside an execution is denied
(`outside_execution`) and counted; through `ctx.fetch` it raises `sdk.NetworkError`.

Make identical concurrent requests distinguishable: include an index or seed in each request,
or send one request with `n` when the service supports it. Request matching cannot tell otherwise identical
concurrent requests apart, so it cannot reliably assign different recorded replies to them.

Specification — [S4 §4.5](../../spec/S4-time-and-scheduling.md), [S6A Run spec](../../spec/S6A-run-spec-format.md), [S9 §§9.6–9.10](../../spec/S9-containment.md)
