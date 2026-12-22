---
description: Choose a sandbox level and grant components the network routes and credentials they need.
---

# Sandbox and network

A **sandbox** limits what a component can read, change and contact.
Outside the sandbox, AWERE’s **mediator** checks, makes and records network
requests on its behalf. Recording the inputs that influence a component
helps you [repeat the run](../reproducibility/index.md).

## Levels

Every run spec states an isolation level. There is no default. This release has
two:

| | `debug` | `L2` |
|---|---|---|
| Process | A separate process under your user | A separate process in its own sandbox |
| Files | Everything you can access | A read-only image and code, its own working directory, `/tmp` and the declared data |
| Network | Open. Routes work but can be bypassed | Only the granted routes |
| Needs | Python | Linux on x86-64, bubblewrap or Apptainer, and an image for each component |

`debug` is for development. Such a run still shows what AWERE scheduled and
recorded, but it is no evidence that a component was confined, and it is tagged
accordingly. The specification also names L1, L3 and L4, which AWERE refuses.

If the requested level is not available, AWERE refuses to start. It never falls
back to a weaker one. Before a sandbox configuration is first used, probes try
forbidden actions in it. They run again after a reboot or a change. A failed probe
stops the run unless it is an individual failure from a completed suite and
you accept it by name. See [When a probe fails](containment.md#when-a-probe-fails).

## The mediator

<div class="awere-figure" role="img" aria-labelledby="containment-desc">
--8<-- "docs/assets/diagrams/containment.svg"
</div>

At L2 a component has no network interface except loopback and no name resolution.
The mediator listens there as a proxy, so ordinary HTTP clients work if they
respect the usual proxy settings. Others fail to connect.

For HTTPS, the mediator ends the encrypted connection, reads the request and opens
a new one to the destination. To make this possible the sandbox trusts a
certificate authority created for that attempt. This lets AWERE check the
exchange and record it at the selected recording level. A client that insists
on the original certificate cannot use the mediator, and the component can
notice it. HTTP/2, WebSocket and protocols other than HTTP are not supported.

A component may make requests only while it handles an input or timer.
See [retries and backoff in a handler](../time/time.md#blocking-on-the-real-world)
for how those requests affect time, recordings and limits.

## Routes

A **route** allows requests to one host name and says what answers them, how long
they take in [logical time](../time/index.md#durations) and which limits apply.
The component declares the names it needs. Only the run spec grants them, for each
instance. At L2 an instance without a route has no network at all.

A route can lead to the real service, to a **recording** of earlier replies, or to
a [network package](network-packages.md), a server that runs in a sandbox of its
own. The component stays the same in all three cases.

A recorded route serves replies in order. If a request does not match the next
entry or the list is exhausted, the run [fails](../runs/failures.md) with
`recording_miss`. The route never contacts the live service.

## Credentials

A component normally holds a **placeholder** and never the real key. It sends the
placeholder where the key belongs, and the mediator replaces it on the way to the
granted destination. The value is not written to the lock, journal, checkpoints
or exports. You pass it at each start with `--credential`; AWERE reads no
environment variable unasked.

A component cannot take the key elsewhere, but it can use it on the route and so
spend money. Route limits count requests and bytes, not costs. Set a spending
limit with the provider.

A key can also be given to the component directly, as a
[plaintext credential](plaintext-credentials.md). That needs explicit permission,
is tagged, and gives up this protection.

## What the sandbox does not protect against

- **Flaws in the kernel or the hardware.** L2 shares the computer’s kernel, which
  you have to keep up to date.
- **Misuse of what you granted.** A component can send anything it knows to a live
  destination, and can get help from there. Tools that a provider runs on its
  side are out of AWERE’s sight.
- **Requests through another component.** A World that fetches a page for an agent
  does so with its own routes. Its author must decide what agents may ask for.
- **Hidden signals.** Agents on one computer can influence each other’s timing,
  and agents with live access can meet on the Internet.
- **Heavy load.** Processes, open files and, if you set a limit, memory are
  bounded. CPU use is not.
- **Your own account.** Another program running as your user can read the run’s
  files.
- **Discovery.** An agent may find out that it runs in a sandbox.

AWERE records live access and tags the instances that had it. It does not
promise that nothing leaked.

## Related ideas

At L2 AWERE builds on Linux
[namespaces](https://man7.org/linux/man-pages/man7/namespaces.7.html) and
[seccomp](https://docs.kernel.org/userspace-api/seccomp_filter.html) filters.
[bubblewrap](https://github.com/containers/bubblewrap) sets them up but, as its
documentation says, is no complete sandbox with a policy. AWERE supplies the
policy and tests it.

The mediator handles TLS as
[mitmproxy](https://docs.mitmproxy.org/stable/concepts/how-mitmproxy-works/)
does, and adds routes for each instance, credentials and logical durations.
Recordings resemble those of [VCR](https://github.com/vcr/vcr) in software tests,
but are made outside the client and fixed by the lock.

The danger of a World acting for an agent is the
[confused deputy problem](https://en.wikipedia.org/wiki/Confused_deputy_problem).

## See also

- [Containment levels and checks](containment.md) and [Images](images.md): set up
  L2.
- [Routes and credentials](routes-and-credentials.md) and
  [Record and reuse replies](recorded-replies.md): write and reuse routes.
- [Network limits](../../reference/network-limits.md): sizes and time-outs.
- [S9 Containment](../../spec/S9-containment.md): the threat model and the exact
  rules.
