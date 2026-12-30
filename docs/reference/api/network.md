---
description: Find the Python methods for making network requests through AWERE.
---

# Network

## Routes and requests

::: awere_sdk
    options:
      heading_level: 3
      members:
        - Need
        - Mediated
        - FetchRequest
        - Fetched
        - Fetching
        - NetworkError
        - network_error

## Fetch in a handler

With `ctx.fetch(method, url, headers=…, body=…)`, a synchronous handler sends
one blocking exchange and gets a `Fetched` reply. A coroutine handler starts
the exchange immediately and gets an awaitable `Fetching`. Awaiting it takes
the reply after a turn of the SDK task loop, which lets other ready coroutines
send their requests first. Both forms use absolute HTTP request targets on
the proxy listener, so this API does not require the mediator CA.

Supply at most one `Host` header. The SDK adds it from the URL when omitted.
Duplicate `Host` headers raise `AuthorError`, including in the Driver.

Both forms of `ctx.fetch` send `awere-mark: 1`. The SDK reserves the
`awere-mark` and `awere-task` headers and reports
author-supplied values as `AuthorError`. A fetch outside an advance with a
batch, unless a replay list applies, reports `outside_execution` as a
`NetworkError`. Use the synchronous transports in plain handlers and the
async transports in coroutine handlers. Each transport needs its matching
httpx or httpx2 dependency.

A plain handler can use threads, child processes or an event loop of its own.
The execution lasts until the handler returns. The SDK's coroutine loop
refuses loop-based sockets, threads and name resolution so that tasks can
re-execute on restore. A blocking client can run inside a coroutine handler,
as can a child process the handler waits for.

### Conditions reported from a handler

An explicit `sdk.Fail` keeps its code and diagnosis. Otherwise, when an
unhandled exception is a `NetworkError` or the displayed traceback contains
one, the SDK reports `component_error` with code `network_condition` and
diagnosis `{"network": ID, "code": CODE}`. This includes explicit causes,
visible exception contexts and exception groups. A hidden context from
`raise … from None` is excluded.

## Client transports

For a mediator-generated condition, the SDK exposes `NetworkError`, a
`ConnectionError` with
`code`, `status`, `network` and `resolved`. The httpx and httpx2 transports
raise the client's `ProxyError` with the SDK error as its `__cause__`.
See [S9 §9.10.6](../../spec/S9-containment.md#9106-failures-at-the-network-boundary)
for the meaning of `resolved`.

::: awere_sdk.httpx_sync_transport
    options:
      show_root_heading: true
      show_root_full_path: false
      heading_level: 3
      show_signature_annotations: false

::: awere_sdk.httpx_transport
    options:
      show_root_heading: true
      show_root_full_path: false
      heading_level: 3
      show_signature_annotations: false

::: awere_sdk.httpx2_sync_transport
    options:
      show_root_heading: true
      show_root_full_path: false
      heading_level: 3
      show_signature_annotations: false

::: awere_sdk.httpx2_transport
    options:
      show_root_heading: true
      show_root_full_path: false
      heading_level: 3
      show_signature_annotations: false

## Bound names

The instance (or dynamic group) supplies both
`"network": ["api.example.org"]` and
`"network_bindings": {"provider": "api.example.org"}`. Its `credentials` map still
grants `api` an identity. That route must name the identity, and its scope must cover
`api.example.org` and the route’s paths. The component can build its endpoint from the read-only
`ctx.network_bindings["provider"]`, for example `"https://" + host + "/v1"`.
A component without the Python interface reads the same map with
`json.loads(os.environ["AWERE_NETWORK_BINDINGS"])`. The environment contains one JSON
object of bound names to route keys, `{}` without bindings. It carries only hosts,
not schemes, paths, pins or credentials; choose the scheme and path in the component
and bracket an IPv6 literal when building a URL. An optional unbound name is absent.
The map comes from the attempt’s lock, including a dynamic instance’s group; restore,
derive and runs from recordings see that attempt’s bindings. It is not saved in the component snapshot;
use `ctx.network_bindings.get("provider")` to check an optional name. The SDK reads the
variable once, when the host creates the component engine. The framework sets this variable
after the launch environment, so neither that environment nor the invoker overrides it;
do not use it for a credential placeholder or set it in `launch.environment`.
Two instances can bind
one component’s name to different hosts. A binding cannot point to `*` or grant a
route missing from `network` (`network_binding_invalid`).

`bound=True` names are ASCII Names, starting with a letter and containing only
letters, digits, `_` and `-`. Pack selects a manifest format that supports all declarations,
including any bound data entries. See the [format table](../../spec/formats.md). A
keyless configurable service uses `sdk.Need("provider", bound=True)`, and `*` can meet it.
A package conformance scenario cannot bind a name or grant network credentials: use a
run-spec scenario on the packed component to exercise these routes. Every granted credential on one
route shares one position; several placeholders select among those credentials.

## Client configuration

One mediator per attempt serves the sandboxes through three processes outside them: the parsing
process handles client HTTP and TLS and releases replies; the credential process checks policy,
inserts credentials and handles credentialed upstream exchanges; the broker resolves destinations
and connects sockets against its own table. Real credential values and substitution keys are held
only by the credential process, never in a component sandbox, the parsing process or the broker.
The credential process is omitted when there are no live credentialed routes. Responses are
scrubbed of credential values before recording or delivery.

Both forms of `ctx.fetch`, including the httpx and httpx2 transports, move an exact placeholder
from a conventional key header or query parameter to the position in `sdk.Mediated`. This lets a
client supply the placeholder through its usual API-key option. The SDK resolves bound names from the attempt's bindings and compares
canonical hosts. It reads a placeholder from the declared environment
variable or caches the declared file on first use, resolving relative paths
against scratch. A missing placeholder or a different value already at the
destination leaves the request as written. Otherwise, the SDK removes
matching occurrences from movable channels and fills the destination when
absent, preserving the bytes and order of other query items. Place a
placeholder intended for a request body explicitly.

| Provider | Common declared position |
|---|---|
| OpenAI | `header="authorization", prefix="Bearer "` |
| Anthropic | `header="x-api-key"` |
| Google | `header="x-goog-api-key"` |

Unmodified clients that honour proxy settings also work in synchronous handlers and child processes.
The launcher sets `HTTP_PROXY`, `HTTPS_PROXY` and their lowercase forms; at L2 they point to
`http://127.0.0.1:18080`. It sets `NO_PROXY` to `127.0.0.1,localhost`, supplies the attempt's CA
at `/awere/net/ca.pem`, sets common CA variables including `SSL_CERT_FILE`, `CURL_CA_BUNDLE`
and `REQUESTS_CA_BUNDLE`, and overlays supported system CA bundles. HTTPS is terminated by the
mediator and verified again upstream. Certificate-pinned clients require adaptation; Java's
trust store is not configured by these variables.

A client that ignores the proxy fails closed at L2. Configure its proxy explicitly, or give a
named route `"base": {"port": 18100}` and set the client's base URL to
`http://127.0.0.1:18100` at L2. At `debug`, base listeners bind ephemeral ports,
so a fixed `launch.environment` URL cannot address them; use `HTTP_PROXY` instead.
That listener is plain HTTP; the route supplies the upstream authority
and policy. No wider DNS/TCP takeover is offered.

Java clients do not read `SSL_CERT_FILE`. They are not covered by the mediator's certificate
authority; the CA environment variables used by the supported clients do not configure a
Java trust store.
