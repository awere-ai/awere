"""S7 7.9: L2 continuation and empty changes, with each family/stratum budgeted."""

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from tests.support.run_continuation import run_continuation
from tests.support.run_l2_fixtures import property_image as property_image  # noqa: F401
from tests.support.run_properties import FAMILIES, Action, Case
from tests.support.run_strategies import continuation_cases
from tests.support.sandbox_image import network_backend as network_backend  # noqa: F401

pytestmark = pytest.mark.timeout(600)
EXTENDED = settings.get_current_profile_name() == "extended"


@pytest.mark.parametrize("family", FAMILIES)
@settings(max_examples=40 if EXTENDED else 2)
@given(data=st.data())
def test_generated_restore_and_empty_derive(family: str, property_image, data) -> None:
    case = data.draw(continuation_cases(family, extended=EXTENDED))
    result = run_continuation(case, image=property_image)
    assert result["executions"] == 4 and result["digest_reads"] == 8
    assert all(len(c["hypotheses"]) == 8 for c in result["checks"].values())


@pytest.mark.parametrize("stratum", ("sequential", "tagged", "open-task"))
@settings(max_examples=20 if EXTENDED else 1)
@given(data=st.data())
def test_generated_recorded_network(stratum: str, property_image, data) -> None:
    case = data.draw(continuation_cases("graph", network=stratum, extended=EXTENDED))
    result = run_continuation(case, image=property_image)
    assert result["preparation"]["executions"] == 1
    assert result["preparation"]["requests"] == 2 * len(case.actions)
    assert result["preparation"]["recording_digest"]
    assert result["reply_outputs"]
    assert all(len(c["hypotheses"]) == 8 for c in result["checks"].values())


def test_old_cut_second_restore_and_two_level_empty_derive(property_image) -> None:
    result = run_continuation(
        Case(family="request", actions=(Action(1, 3), Action(6, 5)), horizon=10),
        "restore-boundaries",
        image=property_image,
    )
    assert result["executions"] == 6 and result["digest_reads"] == 10
    assert len(result["checks"]["R"]["attempts"]) == 3


def test_repeated_untagged_recording_continuation(property_image) -> None:
    run_continuation(
        Case(
            network="sequential",
            repeated_requests=True,
            nodes=1,
            edges=(),
            actions=(Action(1, 3), Action(3, 5)),
            horizon=4,
        ),
        image=property_image,
    )


def test_busy_network_call_crosses_checkpoint(property_image) -> None:
    case = Case(
        network="sequential",
        actions=(Action(1, 3), Action(6, 5)),
        horizon=12,
        statuses=(200, 200, 200, 200),
        network_duration="3/2",
    )
    result = run_continuation(case, image=property_image)
    cut = result["selected_cuts"][0]["cut"]
    assert cut["components"]["n0"]["busy_until"] > case.checkpoint
    source = result["comparisons"][0]["expected"]
    assert [o["position"][0] for o in source["outputs"] if o["sender"] == "n0"] == [
        4,
        9,
    ]
