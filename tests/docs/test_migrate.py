"""Replay the migration transcripts from built wheels."""

from pathlib import Path

import pytest

from docs._tools.migrate_sessions import (
    SESSIONS,
    TRANSCRIPTS,
    replay,
    wheel_environment,
)

pytestmark = pytest.mark.integration


@pytest.fixture(scope="module")
def installed_wheels(tmp_path_factory: pytest.TempPathFactory) -> dict[str, str]:
    return wheel_environment(tmp_path_factory.mktemp("migrate-wheels"))


@pytest.mark.parametrize("name", SESSIONS)
def test_migration_session(
    name: str, tmp_path: Path, installed_wheels: dict[str, str]
) -> None:
    actual = replay(name, tmp_path, installed_wheels)
    expected = (TRANSCRIPTS / f"{name}.txt").read_text(encoding="utf-8")
    assert actual == expected, (
        "Review the diff and regenerate with python -m docs._tools.migrate_sessions --update."
    )
