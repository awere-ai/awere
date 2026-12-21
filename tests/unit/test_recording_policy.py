"""The recording vocabulary: a consistent-prefix window is validated, normalized and labelled."""

from typing import Any, cast

import pytest

from awere.values.errors import ContractValidationError
from awere.values.recording import ConsistentPrefix


def test_consistent_prefix_window_normalizes_and_labels_only_raised_windows() -> None:
    assert ConsistentPrefix(max_delay=2) == ConsistentPrefix(64, 2.0)
    assert type(ConsistentPrefix(max_delay=2).max_delay) is float
    assert not ConsistentPrefix().raised
    # Lowering a bound makes the window stricter; it is not labelled.
    assert not ConsistentPrefix(8, 0.1).raised
    assert ConsistentPrefix(65).raised
    assert ConsistentPrefix(max_delay=1.5).raised
    assert ConsistentPrefix(256, 5).tag == (
        "consistent-prefix durability window raised: max_commits=256, max_delay=5 s"
    )


@pytest.mark.parametrize(
    "build",
    [
        lambda: ConsistentPrefix(0),
        lambda: ConsistentPrefix(64, 0),
        lambda: ConsistentPrefix(64, float("inf")),
        lambda: ConsistentPrefix(64, cast(Any, True)),
        lambda: ConsistentPrefix(cast(Any, 1.5)),
    ],
)
def test_invalid_windows_rejected(build) -> None:
    with pytest.raises(ContractValidationError):
        build()
