# Reach a service on the machine’s loopback

Connect your program to a service running on the same machine as AWERE.

For a local vLLM or Ollama service, choose a name and pin its broker destination in
the run spec. Requests still use the route’s name. For example, with vLLM listening on port 8000:

```{.json}
--8<-- "docs/_snippets/guides/loopback.json"
```

[Full example](https://github.com/awere-ai/awere/blob/main/docs/_snippets/guides/loopback.json)

Merge this into `network.routes`; list `vllm.local` in the instance’s `network` and
bind `provider` to it if the component uses a bound name. Configure the client for
`http://vllm.local/v1` through the proxy. At L2, a client that cannot use a proxy can
use the base URL `http://127.0.0.1:18100/v1`. At `debug`, listener ports are ephemeral;
use the proxy variables. For Ollama, choose a name such as `ollama.local` and set the
pin’s port to the port where that service actually listens (often 11434).

Pin the broker’s loopback. Inside a container this means the container’s
own loopback. Derive and rerun keep the pin. Rerunning on another machine reaches that machine’s service.
Name recordings by route key and keep the same authority for playback.

Use HTTPS with a trusted certificate for the route name when supplying a
credential. Compare `containment.network.upstream_trust` digests across
attempts to detect changes. See [pin restrictions and trust roots](../../reference/network-limits.md#loopback-pins-and-trust).

Before hosts start, a TLS-terminated route with no resolvable upstream trust root
refuses with `network_trust_empty`. Install the system CA certificates, or set
`SSL_CERT_FILE` to a CA bundle and `SSL_CERT_DIR` to a hashed CA directory.

At `debug`, the proxy listens on the machine’s loopback and promises no containment.
While an execution is open, any local user can use that instance’s routes,
including credentialed routes: the mediator uses the credential value without
disclosing it. Use real credentials at `debug` only on a machine whose local users
may use them.

Specification — [S4 §4.5](../../spec/S4-time-and-scheduling.md), [S6A Run spec](../../spec/S6A-run-spec-format.md), [S9 §§9.6–9.10](../../spec/S9-containment.md)
