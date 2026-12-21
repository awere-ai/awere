# Development directories

A development directory holds the files AWERE needs to launch your program. Assemble one directly when you build without the Python SDK.

```sh
awere component init host
awere component check host --schemas host-schemas
awere component pack host -o build/host
```

Start in an empty or new directory. The template puts schemas in
`host-schemas` and passes conformance as written. Replace `bundle/host`
with your executable and adjust `manifest.json`. Remove both `data/example/`
and its manifest entry if you need no data. Packing skips dotfiles.

The framework checks the handshake against the manifest. Run the check
again to test behaviour before packing. See [layout and packing refusals](../../reference/own-host.md#development-directory-layout).

Specification — [S2 Component model](../../spec/S2-component-model.md)
