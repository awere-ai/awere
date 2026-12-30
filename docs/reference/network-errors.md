---
description: Identify a failed network operation and interpret its error.
---

# Network errors

Background: [Sandbox and network](../guide/sandbox/index.md#the-mediator)

Find out why a request to an external service was denied, failed, timed out or closed without an answer.

## Denials and failures

`ctx.fetch` marks every request with the reserved header `awere-mark: 1`. Only marked
requests see AWERE's `x-awere-network` response header and JSON condition body: 403 for
a denial, 502 for a failure and 504 for a timeout. The SDK raises `sdk.NetworkError`, a
`ConnectionError` with `code`, `status` and `network` (the settlement's network number,
or `None` when unavailable), and `resolved`. Use `sdk.network_error(exc)` to find a
wrapped condition.

| `outcome` | What happened |
|---|---|
| `denied` | AWERE refused the request before sending it (403). |
| `failed` | AWERE returned a resolved 502 or 504. The request was unsent or a complete upstream reply arrived. Repeating the request may still have effects. |
| `uncertain` | Treat the request as possibly sent. This includes a 502 or 504 without `resolved: true`. |

`sdk.httpx_sync_transport(ctx)` and `sdk.httpx_transport(ctx)` raise an
`httpx.ProxyError` caused by that `NetworkError`.
`ctx.fetch` refuses author-supplied `awere-mark` and
`awere-task` headers; the SDK adds its own marker. The marker counts toward the parser's header count and head size limits and is
stripped before policy, forwarding, matching and recording. The TAKE that takes a
tagged reply carries the marker too.

For clients outside the SDK's fetch transports, an AWERE-aware client may mark its own
requests. This includes an unmodified library configured with a marked client/session.
Connect through `HTTP_PROXY`, sending
`awere-mark: 1` both as a **proxy header** (so a refused `CONNECT` is marked) and on
**every request inside the tunnel**. In forward mode, put it on the request. Setting
only the ordinary request header leaves `CONNECT` unmarked.

For [httpx](https://www.python-httpx.org/advanced/proxies/), configure the proxy and
request headers separately, and trust the launcher-provided CA:

```python
import os
import ssl

import httpx

marker = {"awere-mark": "1"}
proxy = httpx.Proxy(os.environ["HTTP_PROXY"], headers=marker)
trust = ssl.create_default_context(cafile=os.environ["SSL_CERT_FILE"])
with httpx.Client(proxy=proxy, headers=marker, verify=trust, trust_env=False) as client:
    reply = client.get("https://api.example.org/v1/status")
```

For [requests](https://requests.readthedocs.io/en/latest/api/#requests.adapters.HTTPAdapter.proxy_headers),
set the proxy headers through an adapter and the request headers through the session:

```python
import os

import requests
from requests.adapters import HTTPAdapter


class MarkedProxyAdapter(HTTPAdapter):
    def proxy_headers(self, proxy):
        return {**super().proxy_headers(proxy), "awere-mark": "1"}


with requests.Session() as client:
    client.trust_env = False
    client.proxies.update(
        {scheme: os.environ["HTTP_PROXY"] for scheme in ("http", "https")}
    )
    client.verify = os.environ["SSL_CERT_FILE"]
    client.headers["awere-mark"] = "1"
    client.mount("http://", MarkedProxyAdapter())
    client.mount("https://", MarkedProxyAdapter())
    reply = client.get("https://api.example.org/v1/status", timeout=30)
```

These clients expose marked HTTP conditions through their normal response handling;
a refused `CONNECT` uses their proxy-error handling. They do not automatically raise
`sdk.NetworkError`. Marking matters for retries: without it, an AWERE condition is a
closed connection, which retry policies treat as a read-phase fault.

A program that does not know AWERE sees a closed connection when AWERE denies or fails
its request, including at `CONNECT` and inside TLS. No AWERE HTTP response is sent;
inside TLS the mediator sends `close_notify` and closes. A timeout closes after the
route's timeout. AWERE passes through a destination's HTTP 429 or 5xx reply
without retrying it. Keep any handler retry and wall-clock backoff within the
[call watchdog](../spec/S4-time-and-scheduling.md#415-timeouts).
Closing an unmarked client's reused keep-alive connection may make it retry an idempotent request;
each attempt is recorded, and denials cost nothing.

If your component uses marked requests while serving an AWERE-unaware component, keep
AWERE condition details inside your component. Translate the condition into the behavior
the caller would see in the real environment, such as a closed connection or a
provider-native error.

The per-source connection cap and a parser refusal before the marker is readable
close the connection for every client. A marked request whose body is refused at
the head may see a reset before it can read the response. On a credentialed route,
`source_buffer` or `reply_malformed` rendered after the credential process settled
`ok` is not in that settlement's code. Segments or a `100 Continue` already released
cannot be retracted.

Most denials and network failures are model events. An ordered recording miss ends
the attempt with `recording_miss` under every preset. The requester receives neither an
HTTP response nor a model event. A lost mediator fails in-flight executions with
`mediator_lost`. For settled exchanges, find their outcome, code, network number and
route in `run.network` settlements (`awere read network`). `awere read summary` lists the
AWERE conditions met by each failed call, including calls from hosts that do not use
the SDK. These lists are derived from the records. An uncaught `NetworkError`, including
one wrapped by a client or nested in an exception group, stays a `component_error`
with code `network_condition` and diagnosis `{"network": ID, "code": CODE}`. The host
follows the exception chain as a traceback shows it: a context hidden by
`raise … from None` is not followed. An unrelated error raised while handling a
caught `NetworkError` also reports `network_condition` when its context is visible;
the diagnosis is the component's claim, not a judgment of cause. An explicit
`sdk.Fail` keeps its own code.

A recorded reply uses the new request's marking. Recordings hold outcomes and
codes. If a stream timed out after sending a segment, a marked request gets
504 with the original code and resolution flag. An unmarked request gets the
original status and segments before the connection closes. AWERE refuses a
recording with `source_not_recorded` if a reply to `HEAD` or a 204 or 304
reply includes a nonempty body or segments.
Both live and recorded replies drop a
destination's or recording's own `x-awere-network` header, so it cannot forge a
condition.

Specification — [S9 §§9.10–9.11](../spec/S9-containment.md)
