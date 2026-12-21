# Type-check component code

Use a Python type checker to catch mistakes in the methods that receive messages and send replies.

## Typing

Run ty from the project directory. Check the component, its scenarios and
the tests together so a change to a port type also checks its callers.

```sh
ty check --python "$VIRTUAL_ENV" src conformance.py tests
```

Annotate aliases when inference loses the schema type.

```python
Level: sdk.Schema[str] = sdk.alias("bob.demo.level", "1.0", str)
```

Keep runtime checks too. See [checker differences and limitations](../../reference/api/declarations.md#static-checks).

Specification — [S2 §2.13](../../spec/S2-component-model.md#213-sdks-and-conformance), [S5 Host protocol](../../spec/S5-host-protocol.md), [S9 Containment](../../spec/S9-containment.md)
