# Test a component through AWERE

Pack once per test session and run each group of tests in a scratch experiment with real hosts.

In the [meeting experiment](../projects/index.md#the-experiment-directory),
put both files in the component project's `meeting/tests/` directory.
The experiment's `drafts/meeting-setup.json` selects the two installed
components and uses `debug`.

```python title="tests/conftest.py"
from pathlib import Path

import pytest
from awere_sdk import testing

PROJECT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="session")
def packed(tmp_path_factory):
    return testing.pack(
        PROJECT,
        "meeting.room:Room",
        "meeting.attendee:Attendee",
        out=tmp_path_factory.mktemp("packed") / "build",
    )


@pytest.fixture(scope="module")
def experiment(packed, tmp_path_factory):
    return testing.scratch_experiment(tmp_path_factory.mktemp("exp"), install=[packed])


@pytest.fixture
def spec_path():
    return PROJECT.parent / "drafts" / "meeting-setup.json"
```

```python title="tests/test_run.py"
from awere_sdk import testing


def test_the_run_succeeds(experiment, spec_path):
    result = experiment.run(spec_path)
    testing.assert_succeeded(result)
```

`testing.pack` is `awere-sdk pack` in process, memoized per process; `awere` is found beside your
interpreter, so no `PATH` set-up is needed. Use one experiment per test module to share setup costs. Each call through
[the Python client](../runs/python.md) starts a separate `awere` process.

See the [test experiment API](../../reference/api/testing.md#test-experiments).

Specification — [S2 §2.13](../../spec/S2-component-model.md#213-sdks-and-conformance), [S5 Host protocol](../../spec/S5-host-protocol.md), [S9 Containment](../../spec/S9-containment.md)
