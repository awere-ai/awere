# Test a credentialed route offline

Test a program that needs an API key by running a local stand-in for the service. AWERE still handles the key and checks the encrypted connection.

## Prepare the fixture

Use a **run-spec scenario** to exercise a live HTTPS route with a local fake server.
`awere-sdk check` checks a package scenario and does not forward `--pin` or `--test-ca`;
pack the component and use `awere component check` for this test. The in-process driver
starts no mediator.

Create a directory with an empty `src/offline/__init__.py` and put this in
`pyproject.toml` at its root.

```toml title="pyproject.toml"
--8<-- "docs/_snippets/guides/offline/project.toml"
```

[Full project settings](https://github.com/awere-ai/awere/blob/main/docs/_snippets/guides/offline/project.toml)

Put this configuration in `src/offline/schemas.py`.

```{.python title="src/offline/schemas.py"}
--8<-- "docs/_snippets/guides/offline/schemas.py"
```

[Full fixture](https://github.com/awere-ai/awere/blob/main/docs/_snippets/guides/offline/schemas.py)

Put the component in `src/offline/fetcher.py`. Its declared position is the
`authorization` header with the `Bearer ` prefix. The component receives a placeholder in
`API_KEY`; the mediator replaces that placeholder with the check's synthetic value.

```{.python title="src/offline/fetcher.py"}
--8<-- "docs/_snippets/guides/offline/fetcher.py"
```

[Full fixture](https://github.com/awere-ai/awere/blob/main/docs/_snippets/guides/offline/fetcher.py)

Pack it, adding a verified image when testing at L2 (`--image sha256:...`); see
[own environment](../../reference/own-host.md). The run spec below uses `debug` so the example
also works without an image. With an image, set `isolation` to `L2`.

```sh
awere-sdk pack --component offline.fetcher:Fetcher
```

Write `run-spec.json` beside `build/`. It grants the declared need to a mediated
identity and restricts the HTTPS route to the one method and path:

```{.json}
--8<-- "docs/_snippets/guides/offline/run-spec.json"
```

[Full fixture](https://github.com/awere-ai/awere/blob/main/docs/_snippets/guides/offline/run-spec.json)

Write `scenario.json` beside it:

```{.json}
--8<-- "docs/_snippets/guides/offline/scenario.json"
```

[Full fixture](https://github.com/awere-ai/awere/blob/main/docs/_snippets/guides/offline/scenario.json)

Make a short-lived test CA and a server certificate for the route's name. The port
belongs to the endpoint; TLS still verifies `secure.test`.

```sh
openssl req -x509 -newkey rsa:2048 -nodes -keyout ca.key -out ca.pem -days 1 \
  -subj /CN=offline-test-CA -addext basicConstraints=critical,CA:TRUE
openssl req -newkey rsa:2048 -nodes -keyout server.key -out server.csr \
  -subj /CN=secure.test
```

Create `server.ext` with these two lines.

```ini title="server.ext"
subjectAltName=DNS:secure.test
extendedKeyUsage=serverAuth
```

Sign the certificate with those settings.

```sh
openssl x509 -req -in server.csr -CA ca.pem -CAkey ca.key -CAcreateserial \
  -out server.pem -days 1 -extfile server.ext
```

Run the fake in another terminal. It asserts the synthetic value at the declared
position, returns a fixed body, and prints its assigned port when ready.

```sh
python fake.py | tee fake.port
```

```{.python}
--8<-- "docs/_snippets/guides/offline/fake.py"
```

[Full example](https://github.com/awere-ai/awere/blob/main/docs/_snippets/guides/offline/fake.py)

```sh
port=$(cat fake.port)
awere component check scenario.json --schemas build \
  --pin "secure.test=127.0.0.1:$port" --test-ca ca.pem --verbose
```

The baseline and policy-invariance runs call the fake; bound invariance is skipped
for a component with routes (S4 4.14). Re-execution checks use the baseline's recorded
exchanges and make no live calls. Without `--test-ca`, the untrusted server fails with
`upstream_certificate`. For a chosen test value, pass `--credential api=TEST_API_KEY`
and have the fake assert that exact value after `Bearer ` instead. Credentials in a
run-spec scenario are granted by its run spec, and every granted identity gets a fresh
synthetic value unless explicitly supplied by need name.

Use loopback addresses and a dedicated test CA. See [pinning and certificate rules](../../reference/conformance-scenarios.md#offline-route-options).

Specification — [S2 §2.13](../../spec/S2-component-model.md#213-sdks-and-conformance), [S5 Host protocol](../../spec/S5-host-protocol.md), [S9 Containment](../../spec/S9-containment.md)
