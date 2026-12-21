# AWERE examples

These nine projects come with `awere-sdk`. Install `awere` and `awere-sdk`
in the same Python environment.

| Example | What it shows | Where it is used |
|---|---|---|
| `turn-based` | A world and an agent take turns and record evidence. The agent has a coroutine variant. | [Components](../docs/guide/components/component.md) and [Tasks](../docs/guide/time/tasks.md) |
| `simultaneous` | A world waits for both agents before it advances. | [Four smaller examples](../docs/examples.md#four-smaller-examples) |
| `timer-driven` | A timer drives a world. A converter retags its outputs, and an agent reads them in batches. | [Four smaller examples](../docs/examples.md#four-smaller-examples) |
| `mixed-timing` | Two receivers see the same ticks at different times because of conversion delay and sampling. | [Four smaller examples](../docs/examples.md#four-smaller-examples) |
| `chess` | Two policies play chess. A converter lets a text policy play. | [Examples](../docs/examples.md#chess) |
| `warehouse` | Three robots move packages on a grid, send radio messages and hold actions between ticks. | [Examples](../docs/examples.md#warehouse) and [Evidence and views](../docs/guide/evidence/evidence-and-views.md#read-the-warehouse-views) |
| `meeting` | Three attendees try to agree on a day. After a checkpoint, one forgets an objection. | [Tutorial 1](../docs/tutorial/run-a-study.md) |
| `memory-bot` | A bot remembers facts from a user that reads a script. | [Tutorial 2](../docs/tutorial/write-an-agent.md) |
| `model-bot` | A bot uses a language model. A recorded run supplies replies without calling the provider. | [Use a language model](../docs/tutorial/use-a-language-model.md) and [Examples](../docs/examples.md#model-bot) |

Use `awere-sdk example NAME DIR` to create an experiment and write the
project into `DIR/NAME/`. From `DIR`, pack the project, install its release
and run the saved run spec. Here is the full sequence for `meeting`.

```sh
awere-sdk example meeting my-meeting
cd my-meeting
awere-sdk pack meeting
awere install meeting/build/
awere run meeting-setup
```

For the other examples, use the example name in the commands above. The
first eight save a run spec named `NAME-setup`. Chess also needs
`python-chess` in the same Python environment. For `model-bot`, follow
the [model-bot setup](../docs/examples.md#model-bot). It uses the same
pack and install steps and runs `drafts/model-recorded.json` after you set
up L2, install the sandbox release of `memory-bot` and import the recording.

## Layout

- `pyproject.toml` lists the components and names the release under
  `[tool.awere-sdk]`.
- `src/<package>/` holds the components and their Python schema classes.
  A project can also carry generated bindings for schemas from another
  release, as `model-bot` does.
- `conformance.py` holds scenarios for `awere-sdk check`. Some projects
  also have a `tests/` directory.
- `drafts/`, when present, holds run specs and change sets.
  `awere-sdk example` puts these in the experiment's `drafts/` directory.
  For projects without `drafts/`, it makes saved run specs from
  `run-spec*.json` and refers to the installed components by name and version.
- When present, `run-spec*.json` files refer to component packages under
  `build/components/` by path. The matching `conformance*.json` files
  use those run specs for `awere component check`.
- Some projects include other files. `memory-bot` ships prompt scripts and
  `model-bot` ships the run export with recorded replies.
- `awere-sdk pack` writes the release to `build/`, with its component
  packages in `build/components/` and any schemas in `build/schemas/`.

## Examples in the repository

Clone the [AWERE repository](https://github.com/awere-ai/awere) to use these
examples. Work from the root of the clone.

- [`minimal_host`](minimal_host/README.md) is the smallest hand-written host
  and comes from `awere component init`. With `awere` installed, run
  `python -m examples minimal_host` to see it record its inputs.
- [`own_host`](own_host/README.md) runs a component whose host speaks the
  protocol using only the Python standard library. With `awere` installed,
  run `python -m examples own_host`.
- [`viewer`](viewer/__main__.py) draws the warehouse floor from its views.
  After running the warehouse study, use the same Python environment as
  `awere` and run `python -m examples.viewer warehouse-setup -e my-warehouse`.
- [`network`](network/) contains a local HTTP service and a token latency
  model. Set up L2, replace the placeholder image digests with a suitable
  imported image's digest and pack them as shown in the
  [network packages guide](../docs/guide/sandbox/network-packages.md).
- [`images`](images/README.md) builds a Python OCI image offline. To run the
  builder, use Linux x86-64, Python 3.12, a local Python distribution and a
  static BusyBox as described in its README.

## For maintainers

Run `python -m examples NAME` from the repository root with `awere`,
`awere-sdk` and `python-chess` installed. It packs and runs the eight
shipped examples other than `model-bot`, plus `minimal_host` and `own_host`, and prints a
summary. It uses a temporary experiment by default. Both model drafts
need L2 and the sandbox release of `memory-bot`. The recorded draft also
needs the imported run export, and the live draft needs a provider key.
Follow the website's setup to run those drafts.

[`tests/integration/test_examples.py`](../tests/integration/test_examples.py)
exercises the projects covered by the runner and checks that `minimal_host`
matches the template.
[`tests/integration/test_own_host.py`](../tests/integration/test_own_host.py)
exercises the host, and
[`tests/integration/test_sdk_studies.py`](../tests/integration/test_sdk_studies.py)
covers the model bot.
