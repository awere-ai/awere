---
description: Check how values are represented and validated against a schema.
---

# Work with schema values

Build a message in Python, check it against its schema (the rules for its fields) and convert it to JSON.

## Instances

A schema class is a frozen dataclass with keyword arguments: `Move(source="e2", target="e4")`.
It is validated when it is built, so a wrong value fails at the line that builds it, with
`sdk.SchemaError` and its `pointer`. `value.encode()` gives the canonical JSON bytes,
`Move.decode(data)` reads them back with the defaults applied, and `Observation.decode(data)`
gives an instance of the variant's class. Fields equal to their default are left out of the
encoding.

The framework delivers a value exactly as it was committed. It does not insert the defaults of
omitted optional fields, so the value matches the record and its digest; the SDK applies them
when it decodes the value for your handler. Two ports are compatible when the ids are equal,
the major versions are equal, and the sender's minor version is not newer than the
receiver's. A minor version only adds optional fields, enum values and union variants;
anything else is a new major version. Planning compares the two documents when a receiver's
minor version is newer than the sender's, and refuses a connection whose newer schema is not
such a minor.

### The JSON form

Some components hold their values as JSON anyway: a World that forwards a model's reply, a
component driven by a configuration that other tools write. Such a port or configuration can
carry the JSON value of its schema's type instead of an instance:

```python
class Referee(sdk.Component[sdk.JsonValue, State]):
    config_schema = RefereeConfig  # the schema class, or an sdk.alias
    moves = sdk.In(Move, json=True)  # handlers get Input[sdk.JsonValue]
    verdicts = sdk.Out(
        Move, json=True
    )  # ctx.emit(self.verdicts, {"source": "e2", ...})
    ask = sdk.Request(Query, Reply, json=True)
```

- **Ports.** `json=True` on `sdk.In`, `sdk.Out`, `sdk.Request` and `sdk.Serve` (the last two
  apply it to both directions, so a port has one form). The manifest is unchanged: it names
  the schema as before, so a JSON port and a class-typed port connect.
- **In.** The value arrives exactly as it was committed, validated against the schema: no
  defaults are inserted, and a field that was left out is absent. Hand it on, or read it with
  `Move.from_json(value)` when you want the instance.
- **Out.** The value is validated when you emit, request or reply (`sdk.SchemaError` at the
  call, with the `pointer`), and sent as given.
- **Configuration.** `Component[sdk.JsonValue, State]` with `config_schema` (required then)
  gives `initialize`, `restore(config, previous=)` and `Driver(config=)` the validated JSON
  value, as the lock holds it, and so does `sdk.Scenario(config=...)`: plain JSON, not an
  instance of the schema class (that is refused with `sdk.SchemaError`). With a schema class, or
  an `sdk.alias` whose type is `Config`, they are instances, as before. Any other pair is refused when the class is created: a
  `config_schema` whose type is neither `Config` nor `sdk.JsonValue`, or `sdk.JsonValue`
  without a `config_schema`.
- **Objects.** A schema with an `object` position has no JSON form: `json=True` on its port,
  and a `sdk.JsonValue` configuration of it, raise `sdk.AuthorError` ("a port with
  object positions takes the schema class"). `to_json` and `from_json` are refused too, also
  for a value that holds no object. The bytes of an object arrive through a port, so `decode`
  cannot read a value with an object reference elsewhere.
- **Tests.** `sdk.inject`, `sdk.send_request` and the `Driver` take and return a port's form.
- **Typing.** `json=True` gives `In[sdk.JsonValue]`, `Out[sdk.JsonValue]`,
  `Request[sdk.JsonValue, sdk.JsonValue]` and `Serve[sdk.JsonValue, sdk.JsonValue]` (checked
  with mypy and pyright). ty 0.0.69 does not apply the self-typed overloads of `Out` and
  `Request` and reads their `json=True` as `Any`.

To convert on your own, a schema class has `value.to_json()` (what `json.loads(value.encode())`
gives) and `Move.from_json(value)` (what `Move.decode` gives for the canonical bytes of
`value`: validated, defaults applied; `Observation.from_json` gives the variant), and a root
that is not a class has `schema.to_json(value)` and `schema.from_json(json)`, for example for
the `sdk.alias` of a `list[Move]`. They raise `sdk.SchemaError` for a value that does not
conform, and for a schema with an `object` position.

Specification — [S2 Component model](../spec/S2-component-model.md), [S3 Ports and compatibility](../spec/S3-ports-and-compatibility.md), [Schema language](../spec/schema/README.md)

## Port values

A port's values are instances of its schema class: `input.value.turn`, and
`ctx.emit(self.observation, Board(turn=0))`. An instance is checked when it is built and again
when it is sent. A value that does not conform raises `sdk.SchemaError`, whose `pointer`
locates the fault. A received value has the defaults of its omitted optional fields applied.
In an `any` field `None` is JSON `null`; an optional `any` field without a default that a
value leaves out holds `sdk.ABSENT`, so `null` and absence come back apart.
A port whose schema is an `sdk.alias` carries plain values of its type: an `int`, a `list`, an
`sdk.JsonValue`.

`sdk.Object(data, media_type)` holds bytes that travel by reference. Put one wherever the
schema declares an object (an `object` with its `media_types`): as the whole value, or as a
member at any depth, for example an image inside a chat message. The SDK sends each object by
reference and lists it with the value; the framework refuses an object where the schema
declares none. A received value has an `sdk.Object` at each such place. Durations are seconds:
an `int`, a `Fraction`, text such as `"1/4"`, or a `float` (read as its decimal text).

The JSON on the wire is what the schema document says. Two components that agree on a schema
document exchange the same bytes, whatever language or SDK each one uses.
