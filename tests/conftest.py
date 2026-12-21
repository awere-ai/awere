"""Repository-wide test preparation."""

from __future__ import annotations

import os
import sys
from collections.abc import Iterator
from importlib.util import find_spec
from pathlib import Path
from typing import Any

import pytest

# Keep existing tests usable in an unsynced environment; generated tests still
# require Hypothesis at collection. Register before its pytest plugin configures.
if find_spec("hypothesis") is not None:
    from tests.support.property_profiles import register

    register()

PROJECT_ROOT = Path(__file__).parents[1]
_RELEASE_MODULES = {
    "test_public_documentation.py",
    "test_release_examples.py",
}


def pytest_ignore_collect(collection_path: Path, config: pytest.Config) -> bool | None:
    """Leave the soak tier (`tests/soak`) out unless the marker expression names it.

    Its tests run for minutes, so `pytest` alone neither collects nor reports them;
    `pytest -m soak` runs them. A file named on the command line is collected anyway.
    """
    relative = collection_path.resolve().relative_to(PROJECT_ROOT)
    if relative.parts[:2] == ("tests", "soak"):
        return "soak" not in (config.getoption("markexpr", default="") or "")
    return None


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Classify tests at directory and module granularity."""
    for item in items:
        relative = Path(str(item.path)).resolve().relative_to(PROJECT_ROOT)
        if relative.parts[:2] == ("tests", "integration"):
            item.add_marker(pytest.mark.integration)
        elif relative.parts[:2] == ("tests", "conformance"):
            item.add_marker(pytest.mark.conformance)
        if relative.name in _RELEASE_MODULES:
            item.add_marker(pytest.mark.release)


from tests.support.sdk_examples import example_path  # noqa: E402,F401 - fixture


@pytest.fixture(scope="session", autouse=True)
def _activate_test_environment() -> Iterator[None]:
    """Put the test environment's bin directory first on PATH."""
    bin_directory = str(Path(sys.executable).parent)
    with pytest.MonkeyPatch.context() as environment:
        if os.environ.get("PATH", "").split(os.pathsep)[0] != bin_directory:
            environment.setenv("PATH", bin_directory, prepend=os.pathsep)
        yield


def pytest_configure(config: pytest.Config) -> None:
    """Wrap the format readers and writers so that the spec's schemas stay executable
    (`tests/support/format_schemas.py`)."""
    from tests.support import format_schemas

    format_schemas.install()


@pytest.fixture(autouse=True)
def _formats_match_their_schemas(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Fail a test that read or wrote a document, journal payload or state that its
    schema in `spec/schema/awere/schemas/` refuses."""
    from tests.support import cli_documents, format_schemas

    format_schemas.VIOLATIONS.clear()
    cli_documents.install(monkeypatch)
    yield
    found = list(format_schemas.VIOLATIONS)
    format_schemas.VIOLATIONS.clear()
    assert not found, "documents outside their spec schema:\n" + "\n".join(found[:5])


def pytest_sessionfinish(session: pytest.Session) -> None:
    """Send validation counts from each parallel worker to the manager."""
    from tests.support import format_schemas

    workeroutput = getattr(session.config, "workeroutput", None)
    if workeroutput is not None:
        workeroutput["format_schemas_seen"] = format_schemas.SEEN


@pytest.hookimpl(optionalhook=True)
def pytest_testnodedown(node: Any) -> None:
    """Retain the validation summary with pytest-xdist enabled."""
    from tests.support import format_schemas

    # A worker that crashed has no output.
    output = getattr(node, "workeroutput", {})
    for key, count in output.get("format_schemas_seen", {}).items():
        format_schemas.SEEN[key] = format_schemas.SEEN.get(key, 0) + count


def pytest_terminal_summary(terminalreporter: Any) -> None:
    """Show validation counts, including every emitted journal payload."""
    from tests.support import format_schemas

    if format_schemas.SEEN:
        terminalreporter.write_line(
            "documents checked against the spec schemas: "
            + ", ".join(
                f"{key} {count}" for key, count in sorted(format_schemas.SEEN.items())
            )
        )
