# Contributing to AWERE

Bug reports, fixes, documentation and SDKs in other languages are welcome.
For a small fix, open a pull request. Before a large change, open an issue
so we can agree on the direction. Use the spec issue form to discuss unclear
wording in the specification.

## Set up

Development needs Git and uv on Linux x86-64. The checkout's `.python-version` selects the development
interpreter. Run these commands from the repository root.

```sh
uv sync
tools/check.sh fast
```

uv installs the development dependencies into `.venv`. To use an environment
elsewhere, set `UV_PROJECT_ENVIRONMENT` to its absolute path before syncing.
Run project commands with `uv run` or activate the environment in your shell.
Keep `uv.lock` current with `uv lock` when changing dependencies.
Install bubblewrap for local L2 containment checks or Apptainer to exercise
that backend. The unit tier runs without either backend.

## Verify a change

During development, run the tests that exercise your change. Keep bytecode and
tool caches out of the checkout. When invoking pytest directly, put its base
temporary directory outside the checkout.

```sh
scratch=$(mktemp -d "${TMPDIR:-${XDG_CACHE_HOME:-$HOME/.cache}}/awere-test.XXXXXX")
PYTHONDONTWRITEBYTECODE=1 uv run pytest -p no:cacheprovider \
  --basetemp "$scratch/base" tests/unit/test_version.py
```

Remove the temporary directory after reviewing the results. The gates manage
their own scratch directories under `TMPDIR`, which must be outside the
checkout.

Run the fast gate while developing and the branch gate before opening a pull
request. Add a regression test for every fix. See [Testing](notes/TESTING.md)
for the gate commands and [Releasing](RELEASING.md) for release verification.

CI runs the unit tier and independent verifier checks on Python 3.12.3 and
3.12 through 3.15. It runs integration and conformance tests and containment
probes on Linux with bubblewrap. It also checks the documentation and
distributions. The Apptainer workflow runs weekly and on selected changes.

## Code style

Ruff formats and lints the Python code using the repository's configuration.
A docstring says what a function does and what callers need to know.
It leaves the signature and types to the function definition.
A comment explains why the code works that way.

If you have pre-commit installed, run `pre-commit install` to enable the
repository's lint, file hygiene, layering, and lockfile hooks.

## Layering

- `src/awere` stays independent of the SDK and must never name it.
- The SDK never imports `awere`. Authoring commands that need the runtime call
  its CLI.
- The independent verifier implements the specification and imports neither
  `awere` nor `awere_sdk`.

## Public contracts

Start changes to a serialized format or to the meaning of a public contract
in the relevant [specification chapter](spec/README.md). Review new public names
against the [vocabulary](notes/VOCABULARY.md) and update it when they are adopted.
Package releases have a separate version.

### Changing a serialized format

Register a new framework format or module-level `*VERSION` constant for a
format in `src/awere/formats.py`. Name the version the writer uses with a
module constant. Use the same constant if the reader checks for that exact
version. Keep current format versions in the [format table](spec/formats.md)
and link to it from prose.

For a version constant, `released` records its value at the last release tag.
Before the first public release, leave `released` empty. After that, use `new`
for a format added since the last tag. Advance a changed format once per
package release and keep an unchanged format's version. Use the starting
version set by [S0 §0.2](spec/S0-versioning.md#02-format-versions) for a new
format. After tagging a release, record its versions as the next release's
baseline.

From the repository root, with the project environment active, regenerate the
format table and the module table.

```sh
python -m awere.formats spec/formats.md
python -m awere.formats --modules notes/ARCHITECTURE.md
```

The export fixtures under `spec/vectors/exports/` and the record examples are
written by generators with a fixed version, fixed creation times and fixed
entropy. Writing them again gives the same bytes, except for the three
turn-based exports: they come from real host processes, whose start records
can change places. Regenerate fixtures only when a format changes, and then
update every digest the specification quotes.

```sh
python -m tests.support.export_fixtures DIRECTORY    # an empty directory; copy the result to spec/vectors/exports
python -m tests.support.export_audit_vectors spec/vectors
python -m tests.support.record_vectors
```

`tests/unit/test_formats.py` checks both tables and the registry's version
constant coverage.

## Commits and pull requests

Add a changelog entry for every user-visible change. Sign off each commit
with `git commit -s` to certify the [Developer Certificate of Origin](https://developercertificate.org/).
Contributions are submitted under the repository's [Apache 2.0 licence](LICENSE).
AI assistance is allowed. The human submitter is responsible for reviewing and
verifying the contribution and for having the rights to submit it. Disclosure
via an `Assisted-by:` commit trailer is optional.

Open a pull request with any proposed specification wording for maintainer review.

## Security reports

Report suspected vulnerabilities privately through GitHub.
See the [security policy](SECURITY.md) for scope and reporting instructions.
