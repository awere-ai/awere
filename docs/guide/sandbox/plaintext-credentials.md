# Grant a plaintext credential

Grant a plaintext key only when the component must read it directly.
For HTTP use [mediated credentials](routes-and-credentials.md).

A manifest declares credential needs. The run spec declares identities and grants
each need an id; for example, these are members of the same run spec:

```json
{
  "credential_identities": {
    "lab-api-v2": {"use": "insecure_plaintext", "scope": "https://example.test", "account": "test-account"}
  },
  "instances": {
    "worker": {
      "component": "worker",
      "credentials": {"api": "lab-api-v2"}, "allow_insecure_credentials": true
    }
  }
}
```

Match each grant’s use and scope exactly. Pass
`--credential lab-api-v2=LAB_TOKEN` on every invocation that needs it.
You can plan without a key. If you pass `--credential`, AWERE checks the
supplied value without printing it. The plan lists values it could not check. See [grant rules
and recorded recipients](../../reference/network-limits.md#plaintext-grants).

`awere component check` takes `--credential NEED=ENV`, where `NEED` is the name
declared by the component, such as `api`. See [which recipients get the value](../../reference/network-limits.md#plaintext-grants).

Before writing a mediated request record, AWERE replaces known plaintext
credentials in its URL path and query, headers and body with markers naming the
credential identities. This covers literal, Base64, URL-escaped and JSON-escaped
forms. The upstream service receives the original request. A recording can match
the same request after a key rotation.

A service can reflect a credential in its reply. A component can also disclose
it by transforming it beyond the forms AWERE checks. Decisions must not depend on credentials
or secure randomness. The framework's `--key` and `--source-key` supply export
encryption keys separately; task keys and decoys are recorded experiment data.

Specification — [S9 §9.8](../../spec/S9-containment.md), [S11 §11.2](../../spec/S11-command-line.md)
