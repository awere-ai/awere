"""Provisional gate counts pending measurements on an L2 backend."""

import os
from pathlib import Path

from hypothesis import settings
from hypothesis.database import DirectoryBasedExampleDatabase


def register() -> None:
    # CHECK's disposable scratch must not own either failures or the database.
    root = Path(
        os.environ.get(
            "AWERE_PROPERTY_ARTIFACTS", Path.home() / ".cache" / "awere-properties"
        )
    )
    os.environ.setdefault("HYPOTHESIS_STORAGE_DIRECTORY", str(root / "storage"))
    settings.register_profile(
        "branch",
        max_examples=12,
        derandomize=True,
        database=None,
        deadline=None,
        print_blob=True,
    )
    settings.register_profile(
        "extended",
        max_examples=300,
        derandomize=False,
        database=DirectoryBasedExampleDatabase(root / "database"),
        deadline=None,
        print_blob=True,
    )
    settings.load_profile(os.environ.get("HYPOTHESIS_PROFILE", "branch"))
