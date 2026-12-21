# The conformance probe

The protocol conformance suite (`awere protocol check`) plays the framework
against a host implementation. To make the host's answers predictable it asks the host to serve
one small, fixed component, the **probe**. Every host implementation provides the probe once,
in its own idiom and in a bundle of its own, and loads it through the entry name that the suite
puts in the bootstrap file (`--entry`).

[`probe-manifest.json`](probe-manifest.json) is the probe's manifest. The framework carries a
copy of it: the
suite compares the declarations that `hello` restates with it. The manifest declares a `host`
because every manifest declares one ([S2 2.3](../S2-component-model.md#23-declarations)), but the suite does not launch it. `awere protocol check`
has no default host: it starts the host under test from `--command`,
and gives the host the code directory of that host's probe (`--bundle`, both required) as the
bootstrap file's `bundle` and as `AWERE_PROBE_BUNDLE` in the host's environment. It sets no
variable of any programming language; a host that needs one is given it with `--environment`.

## Declarations

The [probe manifest](probe-manifest.json) defines the port directions, roles,
schemas and component declarations. The probe uses host protocol 1.0 with
`wake_on` and uses `directed_delivery` when negotiated
([S5 §5.6.1](../S5-host-protocol.md#561-versions-and-features)).
Its configuration and port schemas resolve from the
[built-in schema package](../schema/README.md#built-in-schemas).

`hello` MUST restate the probe declarations with the resolved retry
`single_step`. Express the declared 1/10 s lookahead in ticks of the
bootstrap file's timebase, rounded up.

## State

The probe keeps `keys` (a map) and `count` (an integer, the number of commands handled). Its
snapshot holds exactly this state (the entries are the SDK's choice) and restores it.

`config` is `null` or a map. `initialize` reads:

| Key | Effect |
|---|---|
| `fail_initialize` | a text: `initialize` fails with that message (a component error) |
| `timers` | a list of `{name, after}`: timers set by `initialize` (seconds, as text `"n"` or `"n/d"`) |

`restore` refuses (`refused`, a normal answer) when `config.refuse_restore` is true.

## Commands

A command is a map on `command` with a text member `kind`. Every output is `after` seconds after the
batch time (default `"1/10"`, never less than the lookahead). `count` is incremented first,
by every command except `append`.

| `kind` | Members | Effect |
|---|---|---|
| `emit` | `value`, `after?`, `name?` | output `value` on `out`, with `name` as a directed output to that receiver (feature `directed_delivery`) |
| `set` | `key`, `value` | `keys[key] = value` |
| `append` | `key`, `value` | append `value` to the list `keys[key]` (made if absent), in place |
| `get` | `key`, `after?` | output `{"key": key, "value": keys.get(key)}` on `out` |
| `count` | `after?` | output `{"count": count}` on `out` |
| `timer` | `name`, `after` | set timer `name`, `after` seconds from now |
| `cancel` | `name` | cancel timer `name` |
| `evidence` | `n`, `size?` | send `n` evidence records `{"i": i, "count": count}`, i from 0; if `size` is present, include `image`, an image/png object of that size, byte j = j mod 251 |
| `binary` | `size`, `after?` | output on `binary` an object of `size` bytes, byte i = i mod 251, media type `application/octet-stream` |
| `document` | `caption`, `size`, `after?` | output on `document` the document `{"caption": caption, "image": I}`, I an object of `size` bytes, byte i = i mod 251, media type `image/png` (an object inside a value, [S5 5.7.2](../S5-host-protocol.md#572-advance-and-advanced)) |
| `ask` | `query` | send the request `{"query": query}` on `ask`, remember `query` as its tag, and wait for its reply (`wake_on`) |
| `end` | `after?` | end the component with outcome `done`, reason `probe` |
| `fail` | `message` | fail with a component error whose message is `message` |
| `leak` | `need` | fail with a component error whose message contains the credential of need `need` |
| `credential_length` | `need`, `after?` | output `{"length": n}`, n the length of the credential of that need |

A timer that fires outputs `{"fired": name}` on `out` at the timer's time.
A timer's `name` names it within the probe; the timer id on the wire is the
implementation's choice, since the protocol treats timer ids as opaque ([S4 4.5.4](../S4-time-and-scheduling.md#454-what-a-result-carries)): the
Python SDK's probe sets the keyed timer `named/<name>`, a hand-written host may use
`name` itself.
A reply on `answer` outputs `{"answer": value, "query": tag}` on `out`, 1/10 s after it.
An object on `binary_in` outputs `{"size": n, "sha256": hex}` on `out`, 1/10 s after it.
A document on `document_in` outputs `{"caption": caption, "size": n, "sha256": hex}` on `out`, 1/10 s
after it, n and hex of the bytes of its `image` object.
