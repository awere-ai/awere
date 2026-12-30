# Routes and credentials

Choose which services your program may contact and which keys AWERE may use on its behalf.

<div class="awere-figure" role="img" aria-labelledby="network-path-desc">
--8<-- "docs/assets/diagrams/network-path.svg"
</div>

Use [L2](containment.md) to enforce the routes. At `debug` a component can bypass the proxy.

## Before a paid run

1. Run `awere containment check` on the machine that will run the hosts.
2. Install the pinned [image](images.md) ahead of time with `awere install REFERENCE`.
3. Plan with the same credential bindings you will use for the run, for example
   `awere run drafts/model-live.json --plan --credential provider=OPENROUTER_API_KEY`.
   Check each key’s destination in the plan and the request limits in the
   spec before removing `--plan`.

## Declare the names

On a Python component class, declare `network` with `sdk.Need`:

```python
import awere_sdk as sdk

# Class attribute of sdk.Component[Config, State]:
network = (
    sdk.Need(
        "api.example.org",
        credentials=(
            sdk.Mediated(
                "api", header="authorization", prefix="Bearer ", environment="API_KEY"
            ),
        ),
    ),
    sdk.Need("docs.example.org", optional=True),
)
```

`optional=True` lets an instance run without a route for that name. `sdk.Need("*")` declares
arbitrary names, but grants none. A required name without a route is `network_need_unrouted`;
an instance that lists an undeclared name is `network_name_undeclared`.

`sdk.Mediated` names a credential need, its position (`header` with optional `prefix`, `query`,
or `body` as a JSON pointer), and where the program reads its placeholder (`environment` or
`file`, below the working directory). Send the placeholder where the service expects the key.

Declare one `sdk.Need` per network name and one `sdk.Mediated` per
credential position. Give each credential need a distinct name. One
instance can use only one position on a route. For example, to put a key
in a header on one host and in the query on another, declare two needs
and grant separate routes.

## Bind the routes

This is a fragment to merge into a run spec with component `client` already defined. The
component declares the need above; its configuration is omitted here:

```{.json}
--8<-- "docs/_snippets/guides/routes.json"
```

[Full example](https://github.com/awere-ai/awere/blob/main/docs/_snippets/guides/routes.json)

At `debug`, other local users can use the instance's proxy while an execution
is open. Supply a real key only if every local user may use it.
See [loopback routes](loopback-routes.md) for how that access works.

You can also plan before supplying a key. The plan shows the destination,
for example `key provider → api.example.org`. AWERE repeats it before hosts
start.

Passing a key lets the study's code spend money and read data with it at the study's
hosts. For someone else's study, use a separate key with a spending limit set at the provider.

Pass `--credential provider=ENV_VAR` explicitly on every invocation that
can go live. Keep values out of the run spec. Use a unique placeholder
unrelated to the key. Credentialed live routes need HTTPS and explicit
policy lists. A recorded-only route needs no credential key.

You may add `data_policy`
to describe how the provider handles requests. This text is optional.
AWERE records it in the lock and cannot enforce the provider’s policy.

Set timeouts and request and byte limits. Concurrent replies can exceed
the byte budget because AWERE counts bytes at settlement. Set `side_effects: false`
only when repeating a request needs no acknowledgement. See [route
policy and limits](../../reference/network-limits.md#route-policy) and
[recorded misses](recorded-replies.md).

- [Bind a configurable provider](bind-a-provider.md)
- [Reach a service on the machine’s loopback](loopback-routes.md)
- [Connect clients to the mediator](mediated-clients.md)
- [Set logical durations for network exchanges](../time/network-time.md)

Specification — [S4 §4.5](../../spec/S4-time-and-scheduling.md), [S6A Run spec](../../spec/S6A-run-spec-format.md), [S9 §§9.6–9.10](../../spec/S9-containment.md)
