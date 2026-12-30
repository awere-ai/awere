---
description: Check the limits on network calls and streamed replies.
---

# Network limits and streaming

Background: [Sandbox and network](../guide/sandbox/index.md)

## Streamed replies and limits

The proxy delivers streamed HTTP replies, including SSE, incrementally. Released body segments
are recorded before delivery. A run from the recording receives them in the same order. Credentialed
streams are scrubbed before release. AWERE checks retained headers and text bodies
for both the UTF-8 value and the Latin-1 bytes used to send a credential in a header. The whole exchange has one duration and one final body;
segments have no separate logical arrival times or time-to-first-token model. `ctx.fetch` and
its httpx adapter collect that body before returning it. A model failure after segments have
already been sent terminates the stream without its final chunk. Bodies with a known content
length, compressed bodies, and credentialed routes with JSON field substitutions are buffered
whole instead of being released in segments.

AWERE supports HTTP/1.1, including HTTPS termination and streamed response bodies. WebSocket
upgrades, HTTP/2, non-HTTP protocols and TLS passthrough are not supported. A package port with
another protocol is refused at planning (`network_protocol_unsupported`). Direct DNS/TCP
takeover and transparent support for clients ignoring proxy configuration are not built.

For command forms see the [CLI reference](cli/awere.md) and
[S11](../spec/S11-command-line.md); for route and containment contracts see
[S9](../spec/S9-containment.md), and for Python declarations see the
[SDK reference](python-api.md).

## Limits

| Scope | Limit |
| --- | --- |
| Connections held per source | 256 |
| HTTP line | 8 KiB |
| HTTP header section | 64 KiB and up to 128 headers |
| Chunked body | Up to 1,048,576 chunks and the same body-byte limit as other framing |
| Request or response body | Route `max_body`, 64 MiB by default and at most 64 MiB |
| Buffered bodies per source | Up to 256 MiB of request and response bytes per mediator process (`source_buffer`) |
| Request after plaintext credential replacement | Up to 64 MiB for the body, 64 KiB for the header names and values together and 64 KiB for the target. An overflow gives `source_buffer` before matching or sending. The settlement omits the request. |
| Denied request body retention | Up to 4 KiB. Larger bodies are journaled by digest only and cannot enter a reply list, even with full recording. |
| Live route usage | Configured request and body-byte quotas per source and route for the run |
| Exchange duration | Route `timeout` limits wall time. The lock's declared or measured duration controls logical time. |

A closed connection or truncated stream can accompany a limit or parse failure. See [Network errors](network-errors.md) for how the mediator reports the outcome to clients.

## Exchange durations

Every route used by a component, except `deny`, needs `duration_source`:

| Value | Logical duration of one exchange |
|---|---|
| `{"kind": "declared", "duration": "1/2"}` | A constant, in seconds |
| `{"kind": "declared", "from": "package"}` | The target package's `awere-duration` response header |
| `{"kind": "declared", "model": {"package": "tokens", "parameters": {"base": "1"}}}` | A selected latency model's result for the request and reply |
| `{"kind": "measured"}` | Upstream wall time, from first byte written to last byte read |

Declared time separates logical latency from how fast a live server happens to respond.
Measured time excludes framework work such as recording, credential placement, DNS, connecting
and delivery, but retains upstream and measuring-machine variation and loses re-execution
reproducibility. A component with measured duration can use only measured routes.

Select a model in `network.packages`, for example
`"tokens": {"package": "sha256:..."}`; `model.package` names that selection. A latency model
is a network package with a `duration` interface (`port`, `path`, parameter defaults), and may
serve no names. It receives the effective request and sanitised reply at settlement and returns
`{"duration": "TEXT"}`. Only declared parameters can be overridden. Package digests pin the
model and defaults. The [latency model example](https://github.com/awere-ai/awere/tree/main/examples/network/latency-tokens)
has an all-zero placeholder image digest. Import a suitable image, put its digest in the
manifest’s `image.digest`, and pack the example before selecting it.

Package durations require exactly one `awere-duration` header; the mediator consumes it.
Computed durations must be nonnegative, represent whole nanoseconds and be at most one day.
Invalid package durations fail the exchange with
`duration_invalid`; a failed model or one exceeding its 30-second wall deadline gives
`latency_model_failed`. Models must be deterministic in request, reply and parameters.

With coroutine `ctx.fetch`, requests awaited sequentially add their durations; requests sent together
(for example with `asyncio.gather`) can overlap. The SDK task clock determines the charge.
Synchronous `ctx.fetch` and other untagged proxy clients use the same rules
(S4 §4.5.6). Declared durations add. Measured intervals that overlap within the
source execution count their overlap once. A declared constant comes from the
consuming route. AWERE reuses a computed duration when the package or model
and its parameters match, and computes it again otherwise. Measured replay
uses the recorded upstream interval.
On a declared route, an exchange without a delivered reply costs zero logical
time. HTTP 408, 429, 502, 503 and 504 also cost zero. A delivered HTTP 500
charges the normal duration.

## Route policy

Supply `--credential provider=ENV_VAR` on each `run`, `rerun`, `restore` or `derive`
that can use the live route. No variable is read automatically. A recorded-only route
needs no credential key. Never put a value in the run spec. Choose a unique
placeholder unrelated to the real value. A credentialed real route must state all five policy lists:
`methods`, `paths`, `query`, `request_headers`, and `response_headers`. The declared credential position
is handled separately from ordinary allowed headers or query keys. The five
lists are optional for a recording target. A query allow-list also permits
the route's request substitution query names. Any other query name causes `query_not_allowed`, with
the name in the journal. Omit the list on an uncredentialed route to allow every query name.
Credentialed live requests
require HTTPS. `side_effects: false` is appropriate only when repeating the request needs no
external-effect acknowledgement; choose it deliberately.

A route key is a host name, `*` for otherwise unmatched names, or an explicitly allowed private
address. The instance or dynamic group's `network` list grants its routes; an unlisted route
does not exist for it. `scheme` defaults to `https`, and `port` to the scheme's standard port.
Targets are `real`, `{"package": "KEY"}`, `{"recording": {"run": "RUN_ID"}}`, or `deny`.
Run specs use the full id from `awere list runs` for both recordings and caches so
the source stays fixed when runs with the same name are added or removed.
For a recording target, remove `timeout`, `limits`, `side_effects` (even when false),
`pin` and any route-level `recording` or `cache` selector. Keep its authority and
`duration_source`. Selecting `--source ROUTE=recorded` leaves the real route
declaration intact. The recording uses the same route key by default. Give `"route"` inside `"recording"` to select another key from the source run.
`awere run SPEC --plan` lists route targets, needs and placeholder locations before a run.

Real and package targets require `timeout` (wall seconds)
and `limits`. Set each of `requests` and `bytes` to an integer or `"none"`. These count
use per source and route across attempts. Bytes count bodies at settlement, so concurrent
requests can exceed that bound. `max_body` limits each body to a value from 1 to 67,108,864
bytes and defaults to 64 MiB. Use the provider's own controls for spending caps.

Real routes also require `side_effects`.
The optional `data_policy` text describes the destination’s policy. AWERE
records it in the lock without enforcing it ([S9 §9.7](../spec/S9-containment.md#97-egress-policy)).

`*` takes no credentials or substitutions. An explicit private-address route uses
`"private": true` and an RFC 1918 IPv4 or `fc00::/7` IPv6 literal. Loopback, link-local and
metadata addresses are refused, as are public names resolving to private addresses.

## Loopback pins and trust

The pin refers to the loopback seen by `awere`’s broker: the machine’s when AWERE
runs there, or its container’s if AWERE runs inside a container. The sandbox’s
loopback is separate. The route’s authority remains `http://vllm.local:80`; the pin
is only the connected destination. Name recordings by the route key, not the
bound name. Recorded replies use that same name with the pin removed and the service
stopped. Changing a binding to another host changes the authority and misses that
host’s old recording. Bindings and pins stay in the lock for restore, derive and
rerun; a rerun on another machine uses that machine’s loopback.

Pins accept canonical `127.0.0.0/8` or `::1` only. They require a name key and a
route that can go live; `*`, address keys, `private: true`, package targets, `deny`
and recording targets are refused. Port 18080 and every `base` port of
the run are reserved. Each pin adds `loopback_network_route` to containment tags.

HTTP pins take no mediated credential or substitution (`credential_without_tls`).
For a credential, use HTTPS with a certificate valid for the route’s name and
trusted by the invoker’s machine. Upstream TLS trusts the machine’s store plus
the invoker’s `SSL_CERT_FILE` bundle and `SSL_CERT_DIR` hashed directory. TLS
verifies that name before injection, even though the broker connects to loopback. A local process occupying the port cannot receive the key
without that trusted certificate. At `debug`, other users of the machine can
use your credentialed routes while an execution is open without learning the key.
Use real credentials only if every local user may use them.

Before hosts start, a TLS-terminated route with no resolvable upstream trust root
refuses with `network_trust_empty`. Install the system CA certificates, or set
`SSL_CERT_FILE` to a CA bundle and `SSL_CERT_DIR` to a hashed CA directory.

Each attempt with TLS-terminated routes records `containment.network.upstream_trust`
in `run.attempt_started`: a digest of the sorted distinct DER certificate digests
actually loaded from the machine’s store, the invoker’s `SSL_CERT_FILE` and
`SSL_CERT_DIR`, and any test CA. Both upstream processes load that same snapshot
before confinement. Compare these digests across attempts to detect a change of
trust roots; neither certificate bytes nor file paths are recorded. Restore and
derive resolve trust again on their machine. This is separate from the attempt’s
own proxy CA, which components use to trust the mediator.

## Network package lifecycle

A network package is ordinary HTTP server code with an image and an `awere.network-package`
manifest, packed with `awere component pack` and installed with `awere install`. It has no
component handlers or logical schedule. Select it under `network.packages`, then bind each
claimed name to `{"package": "KEY"}`. The manifest declares names, HTTP ports, `start`,
`readiness`, optional `keep` directories and `concurrency`. A selected package can narrow names
and grant its own declared outbound routes; it holds no credentials or substitutions.

Packages always run in their own L2 sandbox, including in a debug run. Only packages needed live
start; latency models start whenever a route selects them. Readiness is checked before use.
All package traffic goes through the mediator. At a checkpoint, all package processes stop
while `keep` is copied, then continue; this does not drain background requests. Restore starts
a fresh server with those directories. Open background requests are lost and counted as
`package_requests_lost`; possibly unread replies are counted as `package_requests_unconsumed`.

## Plaintext grants

The identity's use and scope must match the need's use and destination or scope.
Every need requires a grant; extra needs in grants and unknown ids are refused.
Besides the uses that routes name (S9 9.8), only `insecure_plaintext` is supported; other
uses are refused with "not supported by this implementation". The `allow_insecure_credentials` allowance is required
for every instance and dynamic group that receives a plaintext value.
The run record carries the fixed `insecure_plaintext` tag and the structured
`credential_recipients: [{instance, need, credential_id}]`, including dynamic instances.

Give `--credential ID=ENV` for each required value every time you use `run`, `rerun`,
`restore` or `derive`. For example, `--credential lab-api-v2=LAB_TOKEN` reads
`LAB_TOKEN` for that invocation. No variable name is assumed.
Planning can proceed without a key. It checks values supplied through
`--credential` without printing them and lists unavailable values. Commands
that start hosts resolve values at invocation and refuse a missing or empty
required value. AWERE records credential identities and checks for known credential
values. A component that receives plaintext can still disclose it, including
through transformed data. Grant plaintext only to trusted code. Invocation errors
can name a variable to explain the fix. IDs match
`[a-z][a-z0-9-]*`, and identity scopes must equal need scopes exactly.

`awere component check` takes `--credential NEED=ENV`, where `NEED` is the name
declared by the component, such as `api`. The value applies across all instances
and groups sharing an ID granted under that need name, regardless of `--subject`.
The suite supplies a synthetic value per remaining ID. See [Conformance credentials](conformance-checks.md#choose-and-interpret-conformance-checks).

## Recording selection and matching

`rerun`, `restore` and `derive` accept repeatable `--source ROUTE=live|recorded|cached`.
This option applies only to real routes. Rerun and derive default to live
for real routes. Rerun takes committed exchanges from the source run's
effective history. Derive takes committed exchanges from the checkpoint
attempt after the cut. Restore uses the locked copies and checkpoint positions
unless a new source selection requires a new list from after the cut. New lists
require the source journal and `options.recording.messages: full`. A digest-only
source or a checkpoint file alone cannot supply them (`source_not_recorded`).

A recording is a list of exchanges from one route of one run. All instances
using the route share its list. A recording target and `--source ROUTE=recorded`
both match the first eligible entry of equal content. Executions are served in
batch position and instance-name order. Requests that were in flight together
in the source run may arrive in any order. Sequential requests keep their order.
A request without an eligible match fails immediately with `recording_miss`.
A partially served execution leaves a gap for later calls. An unused tail at
run end is allowed.
A cached route takes the next reply of the same request content and goes live when
it has none. In a new run spec, add `"cache": {"run": "RUN_ID"}` to a real route
to use the same route of that run.

AWERE copies the list and bodies into the new run and locks the list digest, source ID,
and route key. The result reports the source run and date, replies reused and live
calls per route. `match_ignore` can omit volatile headers or JSON fields named by
a pointer beginning with `/`, such as `"fields": ["/id"]`. For equal concurrent
requests on a cached route, which request gets which reply can depend on arrival order.
