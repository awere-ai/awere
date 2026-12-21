"""The SDK fixtures' schema classes are what their generator writes."""

from tests.support.fixture_schema_modules import main


def test_fixture_schema_modules_are_current() -> None:
    assert main(["--check"]) == 0, "run python -m tests.support.fixture_schema_modules"
