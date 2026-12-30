---
description: Look up the schemas that ship with AWERE.
---

# Use the built-in schemas

A schema defines what a message can contain. Use a built-in schema when AWERE already defines the message you need.

## Built-in schemas in Python

The SDK ships the classes of the built-in schemas that a component uses as port types:
`awere_sdk.dynamic_instances` holds `awere.dynamic-instances` 1.0, the schema of dynamic-instance ports (S3 3.8),
as the union `DynamicInstance` (`by="kind"`) with the requests `DynamicInstanceAdd` (`group`, `name`,
`config`, `reference`) and `DynamicInstanceRemove` (`instance`, `reason`, `reference`) and the framework's
replies `DynamicInstanceAdded`, `DynamicInstanceRemoved` and `DynamicInstanceRefused`, each with `reference`;
`SCHEMA` is `DynamicInstance`. A manager declares `dyn = sdk.Request(DynamicInstance, DynamicInstance)` and
sends `DynamicInstanceAdd(group="agents", config={...})`. It is a generated module like those of schema
sync, and the framework resolves the built-in schemas without a package. The probe's schemas
are the probe's own (`awere_sdk.probe`, [conformance](conformance.md#hosts)).

`ctx.request` returns a `Pending`. The reply handler receives an `sdk.Reply`
and can use `reply.request.tag` to distinguish replies. A
`DynamicInstanceRefused` has `request` (`"add"` or `"remove"`), `reason` and
the optional echoed `reference`. It has no name or instance field.
`await ctx.call` returns the decoded reply variant directly. Leave `reference`
unset for `ctx.call`. Supplying your own raises `AuthorError`.

How the SDK does it: `reference` is an optional text of every variant, and the framework's reply
repeats the `reference` of its request. When a request goes out on a dynamic-instance request port with
`ctx.request` or `ctx.call` and you left `reference` unset, the SDK sets it to the request id, and a
reply on the reply port whose `reference` names an open request of the component is matched to
it by that id. So the match does not depend on the order in which requests were emitted or answered:
it holds with `after=`, with several requests in flight, and across a checkpoint and a restore. A
reply without a matching `reference` reaches the handler with no `Pending` (an empty `request.id`,
no tag): the reply to a request sent on a plain `sdk.Out`, to a request that you gave your own
`reference` (the SDK matches only the request ids). `ctx.wake_on_replies` cannot wait for a dynamic-instance reply (a wait is released
by the `reply_to` of a reply, which the framework's reply does not carry, so the SDK
refuses it with an `AuthorError`): match the reply by its tag in the handler. `Driver.reply` answers a
dynamic-instance request the way the framework does, with the request's `reference` and no `reply_to`.

An output with `after=` that the SDK still holds when its dynamic instance is removed never happens: the
SDK hands it to the framework only at its time, the framework never saw it, and so there is no
drop record for it. Outputs that the dynamic instance had already sent remain (S3 3.8).

## The schema language

The documents have `"format": "awere.schema"` and `"format_version": 1`. The full reference,
with a table by type and examples, is the [schema language](../spec/schema/README.md), and [schemas and
types](schema-constructs.md#every-construct-of-the-language) gives the Python form of
every construct. In short:

- **Types.** Every type position is an object with `type`: `bool`, `int`, `float`, `number`,
  `string`, `any`, a constructor (`struct`, `enum`, `union`, `list`, `set`, `map`, `object`) or
  the name of a type in `types`. Definitions may be inline, anywhere; use `types` to reuse or
  recurse.
- **Unions** name their variant member with `by`, for example `"by": "kind"`.
- **Constraints**: `min`, `max`, `min_length`, `max_length` and `pattern` (an I-Regexp, RFC
  9485, that matches the whole string).
- **Evolution.** A minor version only adds optional fields, enum values and union variants;
  anything else is a new major version. That includes adding or changing a constraint.



Specification — [S2 §2.3.1](../spec/S2-component-model.md), [S3 Ports and compatibility](../spec/S3-ports-and-compatibility.md), [Schema language](../spec/schema/README.md)
