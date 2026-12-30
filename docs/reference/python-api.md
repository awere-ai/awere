---
description: Find the public Python interfaces for writing components and running experiments.
seo_title: Python SDK reference
---

# Python API

To start a Python component, run [`awere-sdk init chess`](cli/awere-sdk.md#awere-sdk-init).
Edit the class in `chess/src/chess/chess.py`.

The public Python interface is `awere_sdk` and the public exports of its
documented submodules. The Python modules of the `awere` package are
**internal**. Experiment clients can use `awere_sdk.runs` or call the
[command line](cli/awere.md) directly.

`awere_sdk.dynamic_instances` and `awere_sdk.probe` are public modules
outside the compatibility snapshot.

- [Components and context](api/components.md) covers the component lifecycle,
  handler inputs, timers and effects.
- [Declarations](api/declarations.md) covers ports, credentials, data and
  conformance scenarios.
- [Schemas and values](api/schemas.md) covers typed schemas, binary objects
  and file state.
- [Network](api/network.md) covers route declarations, fetch responses and
  client transports.
- [Testing](api/testing.md) covers the in-process driver and experiment fixtures.
- [Runs client](api/runs.md) covers planning, controlling and reading experiments.
- [Built-ins and canonical JSON](api/extras.md) covers built-in schemas, the
  conformance probe and canonical serialization.

See the [API stability policy](api-stability.md) for compatibility guarantees.
