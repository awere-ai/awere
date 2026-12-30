# Releasing AWERE

Use this checklist for each tagged candidate and final release. AWERE publishes
`awere`, `awere-sdk` and `awere-verify` in lockstep. The first public release
is `0.9.0`.

## Set up the public repository once

- Create the public `main` from a single commit of the reviewed release tree.
  Keep the original history in the private archive and create the public tag
  from the public history.

- In the GitHub repository `awere-ai/awere`, create the Actions environments
  `pypi`, `pypi-sdk` and `pypi-verify`, one for each package. Restrict each to `v*`
  tags and require a reviewer. This step is mandatory: GitHub creates a missing
  environment without protection, and a tag would then publish to PyPI with no
  approval. The GitHub release waits for the same approvals.
- For each of `awere`, `awere-sdk` and `awere-verify`, configure a PyPI
  [Trusted Publisher](https://docs.pypi.org/trusted-publishers/adding-a-publisher/).
  Use the pending-publisher form before the project exists. Enter owner
  `awere-ai`, repository `awere`, workflow `release.yml` and the package's
  environment: `pypi` for `awere`, `pypi-sdk` for `awere-sdk` and `pypi-verify` for
  `awere-verify`. PyPI accepts only one pending publisher for a configuration, which
  is why the environments differ. The workflow obtains short-lived OIDC credentials.
- In GitHub settings, enable private vulnerability reporting and Discussions.
  Confirm that the link in [SECURITY.md](SECURITY.md) opens the private form.
- Set the GitHub Pages source to GitHub Actions. In the `github-pages` environment, allow
  `v*` tags to deploy (by default only `main` may) and require a reviewer, so that the
  site does not go live before the packages. The workflow writes the deployed artifact to
  `gh-pages` for the next deployment. The first deployment creates the branch.
- Enable Dependabot alerts.
- Set the Pages custom domain to `awere.dev` and enforce HTTPS. At the DNS
  provider, point the apex `awere.dev` at GitHub Pages (its A and AAAA records,
  or an ALIAS to `awere-ai.github.io`). The docs are then served at
  `https://awere.dev/`, with the series below it (`/latest/` and `/0.9/` for the first release).
- Enable the Zenodo GitHub integration if releases will receive DOIs.

## Prepare the candidate

- [ ] Integrate the approved changes on `dev` and select the exact candidate revision.
  Keep ongoing development on `dev`; reserve `main` for the released revision. The release
  manager should confirm this branch policy before moving either shared branch.
- [ ] Run `uv run --locked python tools/bump_version.py VERSION` to update the
  three distributions, version literals and lockfile. The verifier reports
  this version as `verifier.version`. Update any exact pins, generated scaffolds,
  examples and documentation as needed. Set `version` and `date-released` in
  `CITATION.cff` before tagging. Run `uv sync --locked`.
- [ ] After the bump and sync, refresh Tutorial stages 0 and 1 and their colour records (both
  print the version), then regenerate all three explorer recordings before running the gates.

  ```bash
  uv run --locked python -m docs._tools.sessions --update --stage 0 --stage 1
  uv run --locked python -m docs._tools.explorer
  uv run --locked python tools/bump_version.py --check-recordings
  ```
- [ ] Finalise `CHANGELOG.md`, the one changelog of all three distributions (the SDK's and
  the verifier's point to it), with the release date, supported isolation levels and
  known limits. Replace `Unreleased` in the heading with the date using
  `## 0.9.0 - YYYY-MM-DD` for the first release. CI uses the text beneath it
  through the next level-two heading as the GitHub release notes.
  Review the [independent verifier](docs/guide/reproducibility/verify.md),
  the [network guide](docs/guide/sandbox/routes-and-credentials.md) and [status](docs/reference/guarantees-and-status.md).
- [ ] Prefix the relative logo and diagram paths in the root `README.md` (both `src`
  and `srcset`) with `https://raw.githubusercontent.com/awere-ai/awere/main/`.
  The root README is also the `awere` description on PyPI, where
  relative image paths do not resolve. The repository must be public for these URLs to load.
- [ ] Review the format registry's `released` values against the last release tag.
  Follow [Changing a serialized format](CONTRIBUTING.md#changing-a-serialized-format)
  to check the versions and regenerate both tables.
  Publish the current built-in schemas and record their read versions in the table.
- [ ] Review the contents of new direct and transitive dependencies, including
  tools used only by CI or the docs. The workspace resolver uses
  `exclude-newer = "30 days"` in [pyproject.toml](pyproject.toml), and Dependabot
  waits 30 days before proposing version updates. For an urgent fix, add an
  entry such as `exclude-newer-package = { example = "7 days" }` under
  `[tool.uv]` so the resolver can select the fixed release. Record the reason
  in the commit message and remove the entry once the release is 30 days old.

## Run the release gate

- [ ] Use a clean candidate checkout with Python 3.12.3 or newer. The gate
  requires Git, a C compiler, and Node.js for pyright. Synchronise the default
  environment with `uv sync --locked` and install the alternate interpreters
  (Python 3.12.3, 3.13, 3.14 and 3.15). Set `PYTHONDONTWRITEBYTECODE=1` and keep caches and
  `TMPDIR` outside the checkout.
- [ ] Before merging, run `tools/check.sh branch`. It runs the default suite and
  checks tar limits, argument parsing, published help, error text and resource
  limits on 3.12.3, 3.13, 3.14 and 3.15.
  Run just those compatibility checks with `tools/check.sh step python-compat`.
- [ ] Run the release gate with the complete test selection.

  ```bash
  tools/check.sh release
  # Select a specific release of the newest interpreter when needed
  tools/check.sh release --python-newest 3.15.3
  ```

  The default Python 3.12, floor 3.12.3 and newest supported Python 3.15 each run the whole
  framework and SDK suite and the independent verifier suite. The default
  interpreter also runs lint, formatting, typing, layering, verifier vectors,
  containment probes, and the serial soak on a quiet machine. Preserve the logs
  and resolve failures. Exit 75 means the machine did not become quiet enough
  for the soak.
- [ ] Confirm the verifier gate in the release gate's log. The steps `verifier suite`
  (`packages/awere-verify/tests` with the verifier's own pytest configuration and its import
  hook that refuses the runtime) and `verifier vectors`
  (`python -m awere_verify --vectors spec` from `packages/awere-verify/src`) must pass, and so must
  `tests/integration/test_independent_verifier.py` in the suite: on every corpus export the
  verifier says `valid`, its trajectory and lineage digests equal the runtime's, the states it
  folds at published checkpoints equal the runtime's byte for byte, and every disagreement on
  the semantic mutations is a known finding. The verifier's suite also fails when the verifier
  imports anything but the standard library or outgrows its size budget.
- [ ] Run the documentation reference and link checks and a strict documentation build.
  Put the generated site outside the checkout. The build stages `spec/` and
  runs the pinned Zensical and Pagefind tools from `docs/_tools/zensical-requirements.txt`.

  ```bash
  tools/check.sh step release-tests
  tools/check.sh step docs
  bash docs/_snippets/build_docs.sh --site-dir "$TMPDIR/awere-docs-site"
  ```

## Verify containment on both backends

Every release must pass the full probe suite on a bubblewrap host and on an Apptainer host
with a GPU, and on one kernel per supported line. A patched, supported
kernel is an L2 precondition. Record the candidate revision, configuration, backend versions,
kernel versions and complete probe results.

- [ ] On a bubblewrap host, preserve a probe report (the release gate also runs the local
  suite):

  ```bash
  uv run awere containment check --level L2 --backend bubblewrap --json > "$TMPDIR/bubblewrap-report.json"
  ```

- [ ] On an Apptainer host with a GPU, run the existing Apptainer verification tool with scratch
  space outside its checkout:

  ```bash
  tools/apptainer_verify.sh "$TMPDIR/apptainer-release"
  ```

  Install `mksquashfs` and `unsquashfs`. Preserve the printed `report/REPORT.md` path
  and referenced evidence from the run directory. The tool runs the full Apptainer
  probe suite, component lifecycle and backend tests (including a GPU grant by identity when
  the machine has two GPUs or more), network integration tests and package checks.
  Step 7 runs `tests/integration/test_sif_l2.py` on an imported SIF (set `AWERE_TEST_SIF`
  to add a read-only site SIF) and the L2 cohort of the continuation property tests on
  Apptainer: restore and empty derive equal the uninterrupted run, with recorded network and
  witnesses. Status 0 requires steps 2 to 5 and 7. Review skips and ensure they do not leave a
  release claim untested.

  The grant of one GPU among several needs two GPUs or more. On a machine with one, those
  tests are skipped: run them when such a machine is at hand, and let `SECURITY.md` name the
  release that last verified the grant. The bare CUDA test wants an idle GPU and skips when
  `nvidia-smi` reports any load; run it again by itself if it was skipped.
- [ ] Repeat the full suite on one kernel per supported kernel line. Enumerate those lines
  in the release evidence; the gate on one machine does not cover the other lines.
- [ ] Require passing probes for the release configuration. `--accept-probe-failure ID` is
  a per-attempt user override with a recorded loss of the containment claim; it does not
  satisfy this release rule.
- [ ] Update the release checks in [SECURITY.md](SECURITY.md) with the probe counts and the
  backend and kernel versions they ran on. Publish the tested configurations and counts, never
  an unqualified claim of "secure".

## Tag and advance the release branches

- [ ] Review all evidence for the exact final candidate. If a fix changes a tested boundary,
  rerun the affected gates before approval. Confirm that the changelogs, documentation and
  built distributions for all three packages agree on the release version, and that the verifier's report names it as `verifier.version`.
- [ ] Have the release manager commit the approved release changes and create an
  annotated tag (`vVERSION`) on the verified release revision. Record that
  revision with the gate and benchmark evidence.
- [ ] Advance `main` to the approved released revision according to the confirmed branch
  policy. Keep `dev` as the integration branch and carry the release changes back into it
  before subsequent development.
- [ ] Push the tag when ready to publish. The release workflow checks the tag
  and changelog, builds all three wheels and source distributions, runs strict
  metadata and wheel smoke checks and attests the artifacts. It then waits for
  approval in the three `pypi` environments before it publishes to PyPI, and creates the
  GitHub release from the root changelog after publication succeeds. Candidate
  tags create prereleases.
  After publication the same workflow builds stable documentation from the tagged revision
  and waits for a last approval in the `github-pages` environment,
  so `v0.9.0` publishes under `/0.9/`. It writes `versions.json` for the
  version selector and records each patch before deployment to prevent downgrades. A build of the newest stable series also updates
  `/latest/`. A patch to an older series updates its own mount. The site root
  opens `/latest/` and advertises its sitemap. Versioned pages use the matching
  `/latest/` canonical address when it exists. Pages that exist only in an
  older series use their own address.
- [ ] To rehearse the Pages artifact locally, run the docs build with
  `--site-url https://awere.dev/0.9/`, then run `docs/_tools/stage_pages.py`
  with `--site`, `--output` and `--version 0.9.0`. After the first deployment,
  extract `git archive gh-pages` to a scratch directory and pass that directory
  with `--previous`. Check search and the selector under the updated series
  and `/latest/`.
- [ ] Check the published PyPI versions, GitHub release, attestations and versioned
  docs. If a run stops partway through publication, check which artifacts
  reached PyPI before retrying. Rerun only the failed jobs if a whole package
  is missing. PyPI filenames can only be published once.
