# Bind a configurable provider

Let the person running your code choose which service answers its requests.

## Configure a provider host

For a component whose host is configuration, declare a bound name:

```python
network = (
    sdk.Need(
        "provider",
        bound=True,
        credentials=(
            sdk.Mediated(
                "api", header="authorization", prefix="Bearer ", environment="API_KEY"
            ),
        ),
    ),
)
```

Grant `"network": ["api.example.org"]` and
`"network_bindings": {"provider": "api.example.org"}` on the instance
or dynamic group. Grant `api` an identity on the route with matching
host and path scope.

Read `ctx.network_bindings["provider"]` and build the URL with the
scheme and path, for example `"https://" + host + "/v1"`. Bracket IPv6
literals. Use `.get("provider")` for optional names. Other hosts can read
`json.loads(os.environ["AWERE_NETWORK_BINDINGS"])`. Reserve that variable
for AWERE.

For a keyless service use `sdk.Need("provider", bound=True)`. Test bindings
with a run-spec scenario on the packed component. See [bound names and
validation](../../reference/api/network.md#bound-names).

Specification — [S4 §4.5](../../spec/S4-time-and-scheduling.md), [S6A Run spec](../../spec/S6A-run-spec-format.md), [S9 §§9.6–9.10](../../spec/S9-containment.md)
