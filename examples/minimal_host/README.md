# A small component without the SDK

`echo/` and `echo-schemas/` are the output of `awere component init echo`.
The 150-line host uses only the Python standard library. The framework starts
it for one instance of a component that records the strings it receives.
Its first line, `#!/usr/bin/env python3`, uses the `python3` on `PATH`.

| File | What it does |
|---|---|
| `echo/manifest.json` | Declares the host program, its input port and its data entry. |
| `echo/bundle/host` | Connects to the framework and speaks the host protocol. |
| `echo/conformance.json` | Checks the component with one input. |
| `echo/data/example/README.md` | Supplies the example data entry mounted at `data/example`. |
| `echo-schemas/awere-release.json` and `echo-schemas/schemas/` | Supply the message and config schemas as a release source. |
| `run-spec.json` | Sends three strings to the component. |

The host sends `hello` and receives `welcome` and `credentials`. It
answers `initialize`, `advance` and `close`. During `advance` it records
each input as evidence and waits for its receipt.

With `awere` and `python3` on `PATH`, run these commands from
`examples/minimal_host/` in a repository clone.

```sh
awere component check echo --schemas echo-schemas
awere init ~/echo-study
awere release pack echo-schemas -o ~/echo-study/echo-release
awere install ~/echo-study/echo-release -e ~/echo-study
awere run run-spec.json --name minimal-echo -e ~/echo-study
awere read evidence minimal-echo -e ~/echo-study
```

The check earns grade 1 (Recorded). For your own component, start with
`awere component init DIR`. Change how `bundle/host` handles `advance` or
replace it with an executable in your language. Keep its declarations and
the manifest in step. Change the scenario to exercise your component.
