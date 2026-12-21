# Network packages

Supply a local HTTP service for an experiment or a program that calculates how long a request should take.

Pack the HTTP server and its image declaration with `awere component pack`
and install it with `awere install`. Select it under `network.packages` and
point a route at `{"package": "KEY"}`. Keep credentials out of the package.

A package runs at L2 even in a debug run. Restore starts a fresh server
with the saved `keep` directories. Open requests can be lost. See
[package startup and checkpoint rules](../../reference/network-limits.md#network-package-lifecycle).

The [local HTTP service example](https://github.com/awere-ai/awere/tree/main/examples/network/package/site)
uses an all-zero placeholder in `image.digest`. Replace it with the digest of a
suitable imported image before packing the example.

Check a packed package on the intended backend before running:

```bash
awere containment check --network-package DIR --backend bubblewrap --json
awere containment check --network-package DIR --backend apptainer --json
```

The command starts it at L2, checks readiness and runs the package containment probes; exit
status 1 means a readiness or probe failure. This also checks a latency-model package.

Specification — [S9 Containment](../../spec/S9-containment.md)

[See the network examples](https://github.com/awere-ai/awere/tree/main/examples/network).
