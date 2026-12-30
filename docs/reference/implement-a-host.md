---
description: Connect a component to AWERE using the host protocol.
---

# Implement a host without the Python SDK

A host is the program that talks to AWERE on behalf of your code. Write one to connect code in another language.

## Another language, or no SDK

A host program implements the protocol of [S5](../spec/S5-host-protocol.md):

1. Read the bootstrap file whose path is the last argument, after the fixed arguments of the manifest's `host` (`-` means standard input),
   and check its `format` (`awere.bootstrap`) and `version` (`"1.0"`: refuse another
   major version; ignore members you do not know, so that a later minor version does not break your
   host). Its `bundle` member is the absolute path
   of the launched bundle root; a program that loads code from its bundle takes it from there.
   Connect to the inherited socket, and send `hello` with the manifest's declarations, the protocol
   versions and features you support, and your limits. An omitted `deterministic` is false in
   both the manifest and `hello`: a deterministic component declares `"deterministic": true` in
   its manifest and restates it, and only then gets retries and automatic catch-up.
2. Answer the lifecycle calls (`initialize`, `restore`, `advance`, `capture`, `close`), check
   everything you receive, and exit after `close`.
   A derive can change `config`. AWERE sends only the configuration to use now.
   Save the original in the snapshot if you need to compare them. Apply the new
   settings on `restore`, or answer `refused` if they differ and only
   `initialize` can apply them.
   On a protocol violation after `welcome`, send at most one `failure` with class
   `protocol_violation` and finder `host`, then close and exit nonzero. For an offending
   call, answer on its instance with `re` set to its id and `call` giving its kind and,
   for `advance`, its execution id. For other violations use instance `""` and omit
   `re` and `call`, even during a pending call. Before `welcome`, send one
   `protocol_error` and exit nonzero.
3. Test it with the black-box suite, which serves your host the
   [probe component](../spec/conformance/probe.md) and sends it what a host must refuse:

```bash
awere protocol check --command "/path/to/your/host" --bundle /path/to/your/probe
```

`--bundle` is the code directory of your implementation of the probe, which the suite gives
your host as the bootstrap file's `bundle`; there is no default host or probe.

Check your packaged component with its conformance scenario and its schema release.
The component suite runs your declared host and prints the
[grade and next step](conformance-checks.md#grades) for each subject.

```bash
awere component check PACKAGE --schemas RELEASE
```

The schemas of the protocol's minor versions, up to
[`host-protocol-1.0.json`](../spec/schema/awere/schemas/host-protocol-1.0.json), are the normative
description of every message, and the `host-protocol-1-*.json` files of the
[test vectors](../spec/vectors/README.md) hold the encodings. The
[`own_host` example](own-host.md) shows how to implement a complete host
with Python’s standard library.

Specification — [S2 Component model](../spec/S2-component-model.md), [S5 Host protocol](../spec/S5-host-protocol.md), [S9 Containment](../spec/S9-containment.md)
