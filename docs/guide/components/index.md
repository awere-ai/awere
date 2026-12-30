---
description: Design agents and environments as components and connect them through ports that exchange typed messages.
---

# Components, ports and messages

A **component** is a packaged program with a manifest that declares how it can be
used. An **instance** is one running copy of it in a run, with its own name,
configuration and state. Each instance runs in its own process and talks only to
AWERE.

Separate processes let a component be written in any language and put in a
sandbox of its own. The cost is that every message is encoded and crosses a
process boundary.

To write a Python component, start with `awere-sdk init chess`. Open the
generated project and [edit the component](component.md#the-project).

## The manifest

The manifest declares the component’s ports, configuration schema, timing,
network names, data and whether it supports
[snapshots](../state/index.md). With the Python SDK you declare these on the
class, and `awere-sdk pack` writes the manifest.

Declarations are claims. AWERE compares them with what the running program
reports at the start, and checks at run time what it can: an output that does not
fit its schema, or that comes earlier than the declared lookahead allows, is
refused. [Conformance checks](../testing/index.md#the-component-check) exercise the rest.

## Worlds and agents

AWERE needs no World or agent. Every participant is a component. Connect
any number of them in any arrangement, from a single service to a network
of simulators and routers or a group of agents on their own.

A World models the environment. An agent makes decisions in it. The roles
have the same rules for ports, scheduling and recovery.

An evaluator is a different category. It reads exports and checkpoints after the
run and cannot be an instance in it, so an evaluation can be repeated or replaced
without touching the run.

## Ports and connections

A **port** is a named input or output with a schema. A **connection** joins one
output port to an input port of another instance.

<div class="awere-figure" role="img" aria-labelledby="ports-desc">
--8<-- "docs/assets/diagrams/ports.svg"
</div>

The run spec lists every connection. AWERE never infers one from names and never
inserts a converter. An output normally goes to all connections of its port, or
to one receiver if the component
[names it](directed-outputs.md). An input port can have several senders, and each
input says who sent it.

A sender and a receiver are compatible if their schemas have the same id and the
same major version, and the sender’s minor version is not the newer one. A new
minor version may only add optional fields, enum values and union variants.
Planning refuses any other connection. AWERE checks each output against its
port’s schema before it records the result, so an invalid value never becomes
part of the run.

Schemas say what a message looks like. What it means is between the components.

## Requests and replies

A **request** is an output that expects an answer, and AWERE returns the
**reply** to the instance that asked. A request goes to at most one receiver and
gets at most one reply.

There is no blocking call between components. The requester returns from its
handler and receives the reply in a later call, so an instance that waits can
still be saved in a checkpoint. If other inputs should wait until the reply
arrives, the component can
[ask for that](requests-and-replies.md).

A [network request](../sandbox/index.md) is different. It is made inside a
handler, which waits for the answer, and it is not a message.

## When a component runs

AWERE calls a component to initialize or restore it, to handle the inputs and
timers due at one [position](../time/index.md#positions-and-batches), to capture
its state, and to close it. Between calls the component does nothing. This is why
AWERE can save it between any two calls and repeat its inputs after a failure.

- Initialization produces no messages. A component that acts first sets a timer,
  which may fire at once.
- Every input handed over is consumed. Keep it in the state to act on it later.
- Do not base decisions on handles such as credentials, execution ids or
  directory paths. They can differ between attempts.
- Instance names are part of the model. They are visible to the component and
  take part in ordering simultaneous messages, so renaming an instance can change
  a run.

A component can end itself. It ends the whole run only if the run spec marks the
instance as `run_ending`.

## Related ideas

Components resemble [actors](https://en.wikipedia.org/wiki/Actor_model): private
state, changed only in response to messages. Actors may address any actor they
know and create new ones. In AWERE the connections are fixed by the run spec,
delivery follows logical time, and only a
[group’s manager](dynamic-instances.md) adds instances. Named ports and
connections defined outside the programs are also the basis of
[flow-based programming](https://en.wikipedia.org/wiki/Flow-based_programming),
whose processes run asynchronously.

Co-simulation standards solve a similar coordination problem. In
[FMI](https://fmi-standard.org/docs/3.0.1/) an importer advances each model with
`fmi3DoStep`, and in the
[High Level Architecture](https://en.wikipedia.org/wiki/High_Level_Architecture)
a federate is granted time up to which it may advance. An AWERE call also has an
upper time bound, but the component returns as soon as it produces an output.

The host protocol plays the part that the
[Language Server Protocol](https://microsoft.github.io/language-server-protocol/)
plays for editors: a program in any language can take part if it speaks the
protocol.

## See also

- [A component in full](component.md) and [Implement component handlers](component-handlers.md): how
  to write one.
- [Schemas, constraints and config checks](schemas-and-config.md): how to define message types.
- [Hand-written hosts](../../reference/own-host.md): components without the Python SDK.
- [S2 Component model](../../spec/S2-component-model.md),
  [S3 Ports and compatibility](../../spec/S3-ports-and-compatibility.md) and
  [S5 Host protocol](../../spec/S5-host-protocol.md): the exact rules.
