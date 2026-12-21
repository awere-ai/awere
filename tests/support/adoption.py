"""Prepare the SDK adoption fixture and its offline network scenario."""

from __future__ import annotations

import shutil
from pathlib import Path

from awere.image.store import Store
from tests.support.sandbox_image import install_host_image

PROJECT = (
    Path(__file__).resolve().parents[2] / "packages/awere-sdk/tests/projects/adoption"
)


def adoption_project(destination: Path) -> Path:
    """Copy the counter project."""
    return shutil.copytree(PROJECT, destination, dirs_exist_ok=True)


def adoption_image(project: Path, image_store: Path) -> None:
    """Declare a local test image for the recorded network scenario."""
    image = install_host_image(Store(image_store), image_store.parent / "image-build")
    config = project / "pyproject.toml"
    config.write_text(
        config.read_text().replace(
            "[tool.awere-sdk]", f'[tool.awere-sdk]\nimage = "{image}"'
        )
    )
