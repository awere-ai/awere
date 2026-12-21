"""One locally built image per xdist worker; no backend availability skip."""

from pathlib import Path

import pytest

from awere.image.store import Store
from tests.support.sandbox_image import install_host_image


@pytest.fixture(scope="session")
def property_image(tmp_path_factory) -> tuple[Path, str]:
    root = tmp_path_factory.mktemp("continuation-image")
    store = Store(root / "images")
    return store.root, install_host_image(store, root / "build")
